"""Optional filament drying service checks: run in a Home Assistant Python environment.

The lightweight pybambu CI suite does not install Home Assistant. These tests
skip when it is absent and make no MQTT connection: the published command is
captured from a mocked client.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("homeassistant")

from homeassistant.exceptions import ServiceValidationError

from custom_components.bambu_lab import coordinator as coordinator_module
from custom_components.bambu_lab.coordinator import BambuDataUpdateCoordinator
from custom_components.bambu_lab.pybambu.const import Features


def _call_filament_drying(
    model: str | None,
    data: dict,
    ams_index: int | None = 32,
    remote_drying: bool = True,
    client: MagicMock | None = None,
    recommended: tuple[int, int] | None = None,
    gcode_state: str = "IDLE",
) -> tuple[bool, list]:
    """Invoke _service_call_filament_drying for a mocked AMS device and return (result, published)."""
    ams_serial = "AMS3H_SERIAL"
    ams_device = (
        None
        if model is None
        else SimpleNamespace(
            id="ams-device",
            model=model,
            identifiers={("bambu_lab", ams_serial)},
        )
    )
    device_reg = MagicMock()
    device_reg.async_get.return_value = ams_device

    coordinator = object.__new__(BambuDataUpdateCoordinator)
    coordinator._hass = MagicMock()
    coordinator.client = client or MagicMock()
    ams_data = (
        {}
        if ams_index is None
        else {
            ams_index: SimpleNamespace(
                serial=ams_serial,
                can_dry=model in ("AMS 2 Pro", "AMS HT", "AMS 3H"),
                max_drying_temperature=65 if model == "AMS 2 Pro" else 85,
                recommended_drying=lambda printing: (
                    None
                    if recommended is None
                    else (recommended[0] - 10, recommended[1])
                    if printing
                    else recommended
                ),
            )
        }
    )
    coordinator.get_model = lambda: SimpleNamespace(
        ams=SimpleNamespace(data=ams_data),
        print_job=SimpleNamespace(gcode_state=gcode_state),
        supports_feature=lambda feature: (
            feature == Features.AMS_REMOTE_DRYING and remote_drying
        ),
    )

    with patch.object(
        coordinator_module.device_registry, "async_get", return_value=device_reg
    ):
        result = coordinator._service_call_filament_drying(
            {"device_id": "ams-device", **data}
        )

    published = [call.args[0] for call in coordinator.client.publish.call_args_list]
    return result, published


def _rejected(model: str | None, data: dict, **kwargs) -> str:
    """Return the error the user sees, checking that nothing was published."""
    client = MagicMock()
    with pytest.raises(ServiceValidationError) as err:
        _call_filament_drying(model, data, client=client, **kwargs)
    client.publish.assert_not_called()
    return str(err.value)


def test_start_filament_drying_accepts_ams_3h():
    result, published = _call_filament_drying(
        "AMS 3H",
        {
            "service": "start_filament_drying",
            "temp": 50,
            "duration": 6,
            "rotate_tray": False,
        },
    )

    assert result is True
    assert len(published) == 1
    assert published[0]["print"]["command"] == "ams_filament_drying"
    assert published[0]["print"]["ams_id"] == 32
    assert published[0]["print"]["temp"] == 50
    assert published[0]["print"]["cooling_temp"] == 45
    assert published[0]["print"]["duration"] == 6
    assert published[0]["print"]["mode"] == 1
    assert published[0]["print"]["rotate_tray"] is False


def test_stop_filament_drying_accepts_ams_3h():
    result, published = _call_filament_drying(
        "AMS 3H",
        {"service": "stop_filament_drying"},
    )

    assert result is True
    assert len(published) == 1
    assert published[0]["print"]["command"] == "ams_filament_drying"
    assert published[0]["print"]["ams_id"] == 32
    assert published[0]["print"]["mode"] == 0


def test_start_filament_drying_accepts_85c_for_ams_3h():
    result, published = _call_filament_drying(
        "AMS 3H",
        {"service": "start_filament_drying", "temp": 85, "duration": 6},
    )

    assert result is True
    assert published[0]["print"]["temp"] == 85


def test_start_filament_drying_rejects_excessive_temp_for_ams_2_pro():
    result, published = _call_filament_drying(
        "AMS 2 Pro",
        {"service": "start_filament_drying", "temp": 70, "duration": 6},
    )

    assert result is False
    assert published == []


def test_start_filament_drying_rejects_unsupported_ams():
    message = _rejected(
        "AMS",
        {"service": "start_filament_drying", "temp": 50, "duration": 6},
        ams_index=0,
    )

    assert "can't dry filament" in message


def test_filament_drying_rejects_the_printer_device():
    # Issue #2109: the printer device was picked instead of the AMS.
    message = _rejected(
        "A1", {"service": "start_filament_drying", "temp": 55, "duration": 1}
    )

    assert "not the printer" in message


def test_filament_drying_rejects_unknown_device():
    message = _rejected(None, {"service": "stop_filament_drying"})

    assert "Select the AMS device to dry" in message


@pytest.mark.parametrize("service", ["start_filament_drying", "stop_filament_drying"])
def test_filament_drying_rejected_when_firmware_lacks_remote_drying(service):
    # Issue #2109: an A1 with an AMS 2 Pro acknowledges the command but never dries.
    message = _rejected(
        "AMS 2 Pro",
        {"service": service, "temp": 55, "duration": 1},
        remote_drying=False,
    )

    assert "does not support" in message


def test_filament_drying_rejected_when_ams_is_not_reported():
    message = _rejected(
        "AMS 2 Pro", {"service": "stop_filament_drying"}, ams_index=None
    )

    assert "not currently reported" in message


def test_start_filament_drying_uses_the_recommended_settings_when_left_out():
    result, published = _call_filament_drying(
        "AMS HT", {"service": "start_filament_drying"}, recommended=(80, 8)
    )

    assert result is True
    assert published[0]["print"]["temp"] == 80
    assert published[0]["print"]["duration"] == 8


def test_start_filament_drying_uses_the_printing_recommendation_while_printing():
    result, published = _call_filament_drying(
        "AMS HT",
        {"service": "start_filament_drying", "duration": 4},
        recommended=(80, 8),
        gcode_state="RUNNING",
    )

    assert result is True
    assert published[0]["print"]["temp"] == 70
    assert published[0]["print"]["duration"] == 4


def test_start_filament_drying_needs_settings_without_a_recommendation():
    message = _rejected("AMS HT", {"service": "start_filament_drying"})

    assert "Give a temperature and a duration" in message
