"""Root conftest for the unit test suite.

pybambu/ is a plain-Python library nested inside custom_components/bambu_lab/,
whose own __init__.py imports Home Assistant. Tests intentionally live here at
the repo root, outside custom_components/, rather than under
pybambu/tests/: that keeps pytest's package-collection from ever needing to
import custom_components/bambu_lab/__init__.py (and therefore homeassistant)
just to reach these tests. See docs/misc/contributing for details.

This just puts custom_components/bambu_lab on sys.path so tests can
`import pybambu` as a top-level package, the same way Home Assistant imports
it via a relative import from within the integration at runtime.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "custom_components", "bambu_lab"))


import types

import pytest


@pytest.fixture(autouse=True)
def _fake_printer_device_registry(monkeypatch):
    """Let fake-hass tests target a printer as device "device-<entry id>".

    The account actions turn their device target into a config entry through the
    device registry, which the lightweight fake hass objects in these tests lack.
    """
    try:
        from custom_components.bambu_lab import service_target
    except ImportError:
        yield
        return

    class _Devices:
        def async_get(self, device_id):
            if isinstance(device_id, str) and device_id.startswith("device-"):
                return types.SimpleNamespace(
                    config_entries={device_id.removeprefix("device-")}
                )
            return None

    class _Entities:
        def async_get(self, entity_id):
            return None

    monkeypatch.setattr(service_target, "_device_registry", lambda hass: _Devices())
    monkeypatch.setattr(service_target, "_entity_registry", lambda hass: _Entities())
    yield
