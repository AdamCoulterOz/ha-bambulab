# SPDX-License-Identifier: MIT
"""Explicit opt-in policy for experimental signed printer commands."""

from collections.abc import Mapping

SIGNED_CONTROL_MODELS = frozenset({"X1C", "X2D", "A1"})


def signing_scope(config: Mapping) -> str:
    """Return the authorized scope without inferring consent from credentials."""
    model = config.get("device_type", "")
    model = model.upper() if isinstance(model, str) else ""
    if (config.get("enable_signed_controls") is True
            and model in SIGNED_CONTROL_MODELS):
        return "controls"
    if config.get("enable_signed_fans") is True and model == "X1C":
        return "fans"
    return "disabled"


def resolve_signed_write_transport(config: Mapping) -> str | None:
    """Select a writer explicitly or preserve the existing monitor connection."""
    if "signed_write_transport" in config:
        value = config["signed_write_transport"]
        return value if value in ("local", "cloud") else None
    return "local" if config.get("local_mqtt", False) is True else "cloud"
