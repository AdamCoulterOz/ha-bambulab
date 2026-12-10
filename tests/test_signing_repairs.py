# SPDX-License-Identifier: MIT
"""Entry-scoped lifecycle repairs, including expired credentials while offline."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("homeassistant")
from custom_components.bambu_lab import async_remove_entry, async_setup
from custom_components.bambu_lab.coordinator import BambuDataUpdateCoordinator


def coordinator(reason, enabled=True, **fields):
    obj = BambuDataUpdateCoordinator.__new__(BambuDataUpdateCoordinator)
    obj._hass = MagicMock()
    obj._shutdown = False
    obj._last_signing_issue = None
    obj._entry = SimpleNamespace(
        entry_id="fixture",
        data={"device_type": "X1C"},
        options={"enable_signed_fans": enabled},
    )
    obj.client = MagicMock()
    obj.client.signing_status.return_value = {
        "reason": reason,
        "configured": False,
        "valid_until": None,
        **fields,
    }
    return obj


@pytest.mark.parametrize(
    "reason",
    [
        "credentials_missing",
        "credentials_invalid",
        "credentials_expired",
        "provisioning_required",
        "device_trust_failed",
    ],
)
def test_unavailable_signer_creates_owned_fixable_issue(reason):
    obj = coordinator(reason)
    with patch(
        "custom_components.bambu_lab.coordinator.issue_registry.async_create_issue"
    ) as create:
        obj._sync_signing_issue()
    assert create.call_args.args == (obj._hass, "bambu_lab", "signing_fixture")
    assert create.call_args.kwargs["is_fixable"] is True
    assert create.call_args.kwargs["data"] == {"entry_id": "fixture"}
    obj.client.publish.assert_not_called()


def test_upcoming_expiry_creates_renewal_issue():
    obj = coordinator(
        "ready", configured=True, review_due=True, valid_until="fixture-deadline"
    )
    with patch(
        "custom_components.bambu_lab.coordinator.issue_registry.async_create_issue"
    ) as create:
        obj._sync_signing_issue()
    assert (
        create.call_args.kwargs["translation_placeholders"]["reason"] == "renewal due"
    )


@pytest.mark.parametrize(
    "enabled,reason", [(True, "ready"), (False, "credentials_missing")]
)
def test_disabled_or_ready_clears_only_own_issue(enabled, reason):
    obj = coordinator(reason, enabled=enabled)
    with patch(
        "custom_components.bambu_lab.coordinator.issue_registry.async_delete_issue"
    ) as delete:
        obj._sync_signing_issue()
    delete.assert_called_once_with(obj._hass, "bambu_lab", "signing_fixture")


def test_completed_but_unresolved_repair_reappears():
    obj = coordinator("provisioning_required")
    with (
        patch(
            "custom_components.bambu_lab.coordinator.issue_registry.async_create_issue"
        ) as create,
        patch(
            "custom_components.bambu_lab.coordinator.issue_registry.async_get"
        ) as registry,
    ):
        obj._sync_signing_issue()
        registry.return_value.async_get_issue.return_value = object()
        obj._sync_signing_issue()
        assert create.call_count == 1
        registry.return_value.async_get_issue.return_value = None
        obj._sync_signing_issue()
        assert create.call_count == 2


def test_remove_entry_deletes_only_its_owned_signing_issue():
    async def run():
        hass = MagicMock()
        entry = SimpleNamespace(
            entry_id="01H00000000000000000000001", data={}, options={}
        )
        with (
            patch(
                "custom_components.bambu_lab.issue_registry.async_delete_issue"
            ) as delete,
            patch(
                "custom_components.bambu_lab._async_unregister_unused_cards",
                AsyncMock(),
            ),
        ):
            await async_remove_entry(hass, entry)
            delete.assert_called_once_with(
                hass, "bambu_lab", f"signing_{entry.entry_id}"
            )

    asyncio.run(run())


def test_remove_entry_deletes_its_printer_left_account_issue():
    async def run():
        hass = MagicMock()
        entry = SimpleNamespace(
            entry_id="01H00000000000000000000001",
            options={},
            data={"serial": "A1-SERIAL"},
        )
        with patch(
            "custom_components.bambu_lab.issue_registry.async_delete_issue"
        ) as delete:
            await async_remove_entry(hass, entry)
            assert [c.args[2] for c in delete.call_args_list] == [
                f"signing_{entry.entry_id}",
                "printer_not_on_account_A1-SERIAL",
            ]

    asyncio.run(run())


def test_startup_reconciles_only_canonical_orphan_signing_issues_idempotently():
    async def run():
        hass = MagicMock()
        orphan = "01H00000000000000000000001"
        current = "01H00000000000000000000002"
        other_entry = "01H00000000000000000000003"
        issues = {
            ("bambu_lab", f"signing_{orphan}"): object(),
            ("bambu_lab", f"signing_{current}"): object(),
            ("bambu_lab", f"signing_{other_entry}"): object(),
            ("other_domain", f"signing_{orphan}"): object(),
            ("bambu_lab", "signing_not-a-canonical-id"): object(),
            ("bambu_lab", f"other_{orphan}"): object(),
            ("bambu_lab", f"signing_8{orphan[1:]}"): object(),
        }
        registry = SimpleNamespace(issues=issues)
        hass.config_entries.async_get_entry.side_effect = lambda entry_id: (
            object() if entry_id in {current, other_entry} else None
        )

        def delete(_hass, domain, issue_id):
            issues.pop((domain, issue_id), None)

        with (
            patch(
                "custom_components.bambu_lab.issue_registry.async_get",
                return_value=registry,
            ),
            patch(
                "custom_components.bambu_lab.issue_registry.async_delete_issue",
                side_effect=delete,
            ) as delete_issue,
        ):
            assert await async_setup(hass, {})
            assert await async_setup(hass, {})
            delete_issue.assert_called_once_with(hass, "bambu_lab", f"signing_{orphan}")
            assert len(issues) == 6
            assert ("bambu_lab", f"signing_{current}") in issues
            assert ("bambu_lab", f"signing_{other_entry}") in issues
            assert ("other_domain", f"signing_{orphan}") in issues
            assert ("bambu_lab", "signing_not-a-canonical-id") in issues

    asyncio.run(run())
