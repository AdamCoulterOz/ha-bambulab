# SPDX-License-Identifier: MIT
"""Shared options/repair workflow for operator-owned signing credentials."""

from __future__ import annotations

import asyncio
from pathlib import Path

import voluptuous as vol
from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.selector import (
    BooleanSelector,
    FileSelector,
    FileSelectorConfig,
)

from .const import DOMAIN
from .pybambu.signing_package import acquire_reviewed_bootstrap
from .pybambu.signing_policy import (
    SIGNED_CONTROL_MODELS,
    resolve_signed_write_transport,
)
from .pybambu.signing_provision import (
    ProvisionError,
    encode_bootstrap,
    extract_reviewed_apk,
    request_credentials,
)
from .pybambu.signing_store import (
    CredentialImportError,
    capture_generation,
    inspect_credentials,
    signing_directory,
)


class SigningFlowMixin:
    """A flow owns only the selected entry's signing option, never cloud auth."""

    def _signing_directory(self) -> Path:
        return signing_directory(
            self.hass.config.path(".storage"), self._config_entry.data["serial"]
        )

    def _signing_supported(self) -> bool:
        config = dict(self._config_entry.data)
        config.update(self._config_entry.options)
        model = config.get("device_type", "").upper()
        if (
            getattr(self, "_signing_option", "enable_signed_fans")
            == "enable_signed_controls"
        ):
            return model in SIGNED_CONTROL_MODELS
        return model == "X1C"

    def _broad_scope(self) -> bool:
        return (
            getattr(self, "_signing_option", "enable_signed_fans")
            == "enable_signed_controls"
        )

    def _config(self) -> dict:
        config = dict(self._config_entry.data)
        config.update(self._config_entry.options)
        return config

    def _transport_default(self) -> str:
        config = self._config()
        current = config.get("signed_write_transport")
        if current in ("local", "cloud"):
            return current
        return (
            "cloud" if config.get("username") and config.get("auth_token") else "local"
        )

    def _validate_transport(self, user_input: dict) -> str | None:
        if not self._broad_scope():
            return None
        transport = user_input.get("signed_write_transport")
        if transport not in ("local", "cloud"):
            return "signing_transport_required"
        config = self._config()
        keys = (
            ("host", "access_code")
            if transport == "local"
            else ("username", "auth_token")
        )
        if not all(
            isinstance(config.get(key), str) and config[key].strip() for key in keys
        ):
            return f"signing_{transport}_credentials_missing"
        return None

    def _signing_form_fields(self, *, upload: bool = False) -> dict:
        fields = {}
        if upload:
            fields[vol.Required("credential_bundle")] = FileSelector(
                FileSelectorConfig(accept=".zip")
            )
        if self._broad_scope():
            fields[
                vol.Required(
                    "signed_write_transport", default=self._transport_default()
                )
            ] = vol.In(["local", "cloud"])
        fields[
            vol.Optional(
                "automatic_signing_refresh",
                default=self._config_entry.options.get(
                    "automatic_signing_refresh", False
                ),
            )
        ] = BooleanSelector()
        fields[vol.Required("consent", default=False)] = BooleanSelector()
        return fields

    async def _signing_status(self) -> dict:
        return await self.hass.async_add_executor_job(
            inspect_credentials, self._signing_directory()
        )

    async def async_step_signed_controls(self, user_input=None):
        self._signing_option = "enable_signed_controls"
        return await self._signing_menu("signed_controls")

    async def async_step_signed_fans(self, user_input=None):
        self._signing_option = "enable_signed_fans"
        return await self._signing_menu("signed_fans")

    async def _signing_menu(self, step_id):
        status = await self._signing_status()
        actions = [
            "signing_automatic",
            "signing_provision",
            "signing_import",
            "signing_retry",
            "signing_disable",
        ]
        if not self._signing_supported():
            actions = ["signing_disable"]
        display_status = (
            "valid" if status["configured"] else status["reason"].replace("_", " ")
        )
        coordinator = self.hass.data.get(DOMAIN, {}).get(self._config_entry.entry_id)
        if (
            coordinator is not None
            and self._config_entry.options.get(
                getattr(self, "_signing_option", "enable_signed_fans")
            )
            is True
        ):
            display_status = coordinator.client.signing_status()["reason"].replace(
                "_", " "
            )
        return self.async_show_menu(
            step_id=step_id,
            menu_options=actions,
            description_placeholders={
                "status": display_status,
                "expires": status.get("valid_until") or "—",
                "enabled": str(
                    self._config_entry.options.get(
                        getattr(self, "_signing_option", "enable_signed_fans")
                    )
                    is True
                ),
            },
        )

    async def async_step_signing_provision(self, user_input=None):
        """Explicit opt-in provisioning from the operator's recognized APK."""
        return await self._signing_provision(user_input, automatic=False)

    async def async_step_signing_automatic(self, user_input=None):
        """Explicit opt-in acquisition from the fixed official package."""
        return await self._signing_provision(user_input, automatic=True)

    async def _signing_provision(self, user_input, *, automatic):
        if not self._signing_supported():
            return self.async_abort(reason="signing_unsupported")
        errors = {}
        if user_input is not None:
            try:
                if user_input.get("consent") is not True:
                    raise ProvisionError("signing_consent_required")
                transport_error = self._validate_transport(user_input)
                if transport_error:
                    raise ProvisionError(transport_error)
                if automatic:
                    bootstrap = await acquire_reviewed_bootstrap(
                        executor=self.hass.async_add_executor_job
                    )
                else:
                    app_path = Path(user_input["app_package_path"])
                    if (
                        not app_path.is_absolute()
                        or not self.hass.config.is_allowed_path(str(app_path))
                    ):
                        raise ProvisionError("signing_path_not_allowed")
                    bootstrap = await self.hass.async_add_executor_job(
                        extract_reviewed_apk, app_path
                    )
                generation = await self.hass.async_add_executor_job(
                    capture_generation, self._signing_directory()
                )
                material = await request_credentials(
                    *bootstrap, self._config().get("region", "Other")
                )
                encoded = await self.hass.async_add_executor_job(
                    encode_bootstrap, *bootstrap
                )
                coordinator = self.hass.data.get(DOMAIN, {}).get(
                    self._config_entry.entry_id
                )
                if coordinator is None:
                    raise ProvisionError("signing_entry_unavailable")
                publication = asyncio.ensure_future(
                    self.hass.async_add_executor_job(
                        coordinator.client.provision_signing_credentials,
                        self._signing_directory(),
                        material,
                        encoded,
                        generation,
                    )
                )
                try:
                    outcome = await asyncio.shield(publication)
                except asyncio.CancelledError:
                    # A publication already running in an executor cannot be
                    # stopped safely; drain it before returning cancellation.
                    try:
                        await publication
                    except Exception:
                        pass
                    raise
                if outcome != "updated":
                    raise ProvisionError(
                        "signing_publication_busy"
                        if outcome == "busy"
                        else "signing_entry_unavailable"
                    )
            except (ProvisionError, CredentialImportError) as error:
                errors["base"] = (
                    "signing_unrecognized_app"
                    if str(error) == "unrecognized_app_package"
                    else str(error)
                    if str(error).startswith("signing_")
                    else "signing_provision_failed"
                )
            except OSError, ValueError, KeyError:
                errors["base"] = "signing_provision_failed"
            else:
                return await self._finish_signing(
                    True, user_input.get("signed_write_transport"), True
                )
        fields = self._signing_form_fields()
        fields.pop(
            next(
                (
                    key
                    for key in fields
                    if getattr(key, "schema", None) == "automatic_signing_refresh"
                ),
                None,
            ),
            None,
        )
        if not automatic:
            fields[vol.Required("app_package_path")] = str
        return self.async_show_form(
            step_id="signing_automatic" if automatic else "signing_provision",
            data_schema=vol.Schema(fields),
            errors=errors,
        )

    async def async_step_signing_import(self, user_input=None):
        if not self._signing_supported():
            return self.async_abort(reason="signing_unsupported")
        errors = {}
        if user_input is not None:

            def consume_upload():
                # Both reading and cleanup belong on the executor, including on
                # invalid archives or declined consent. Never save the upload ID.
                with process_uploaded_file(
                    self.hass, user_input["credential_bundle"]
                ) as path:
                    if user_input.get("consent") is not True:
                        raise CredentialImportError("signing_consent_required")
                    transport_error = self._validate_transport(user_input)
                    if transport_error:
                        raise CredentialImportError(transport_error)
                    coordinator = self.hass.data.get(DOMAIN, {}).get(
                        self._config_entry.entry_id
                    )
                    if coordinator is None:
                        raise CredentialImportError("signing_entry_unavailable")
                    return coordinator.client.import_signing_credentials(
                        path, self._signing_directory()
                    )

            try:
                await self.hass.async_add_executor_job(consume_upload)
            except CredentialImportError as error:
                errors["base"] = str(error)
            except OSError, ValueError, KeyError:
                errors["base"] = "signing_invalid_archive"
            else:
                return await self._finish_signing(
                    True,
                    user_input.get("signed_write_transport"),
                    user_input.get("automatic_signing_refresh"),
                )
        return self.async_show_form(
            step_id="signing_import",
            description_placeholders={
                "extractor_url": "https://github.com/danielwoz/BambuSlicerKeySaver",
                "docs_url": "https://github.com/greghesp/ha-bambulab/blob/main/SIGNING_DESIGN.md",
            },
            data_schema=vol.Schema(self._signing_form_fields(upload=True)),
            errors=errors,
        )

    async def async_step_signing_retry(self, user_input=None):
        if not self._signing_supported():
            return self.async_abort(reason="signing_unsupported")
        errors = {}
        if user_input is not None:
            status = await self._signing_status()
            if not status["configured"] or status["crl_stale"]:
                errors["base"] = "signing_credentials_rejected"
            elif user_input.get("consent") is not True:
                errors["base"] = "signing_consent_required"
            elif transport_error := self._validate_transport(user_input):
                errors["base"] = transport_error
            else:
                return await self._finish_signing(
                    True,
                    user_input.get("signed_write_transport"),
                    user_input.get("automatic_signing_refresh"),
                )
        return self.async_show_form(
            step_id="signing_retry",
            data_schema=vol.Schema(self._signing_form_fields()),
            errors=errors,
        )

    async def async_step_signing_disable(self, user_input=None):
        if user_input is not None:
            return await self._finish_signing(False)
        return self.async_show_form(
            step_id="signing_disable", data_schema=vol.Schema({})
        )

    async def _finish_signing(
        self,
        enabled: bool,
        transport: str | None = None,
        automatic_refresh: bool | None = None,
    ):
        # Copy at commit time: preserve concurrent usage/auth/connection updates.
        options = dict(self._config_entry.options)
        previous_transport = resolve_signed_write_transport(self._config())
        if enabled:
            options[getattr(self, "_signing_option", "enable_signed_fans")] = True
            if automatic_refresh is not None:
                options["automatic_signing_refresh"] = automatic_refresh is True
            if self._broad_scope():
                options["signed_write_transport"] = transport
        else:
            options["enable_signed_fans"] = False
            options["enable_signed_controls"] = False
        self.hass.config_entries.async_update_entry(self._config_entry, options=options)
        route_changed = (
            enabled and self._broad_scope() and transport != previous_transport
        )
        if not enabled or route_changed:
            coordinator = self.hass.data.get(DOMAIN, {}).get(
                self._config_entry.entry_id
            )
            if coordinator is not None:
                await self.hass.async_add_executor_job(
                    coordinator.client.disable_signing
                )
        if not enabled:
            ir.async_delete_issue(
                self.hass, DOMAIN, f"signing_{self._config_entry.entry_id}"
            )
        # Only re-establish certificate provisioning; never send/replay fan commands.
        if not await self.hass.config_entries.async_reload(self._config_entry.entry_id):
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                f"signing_{self._config_entry.entry_id}",
                is_fixable=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key="signing_credentials",
                translation_placeholders={
                    "reason": "entry reload failed",
                    "expires": "—",
                },
                data={"entry_id": self._config_entry.entry_id},
            )
            return self.async_abort(reason="signing_reload_failed")
        return self.async_create_entry(title="", data=None)
