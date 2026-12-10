"""Signed control routing and AMS drying bounds without hardware."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("homeassistant")
from custom_components.bambu_lab.coordinator import BambuDataUpdateCoordinator


def setup(model="AMS 2 Pro", ready=True, publish=True):
    obj = BambuDataUpdateCoordinator.__new__(BambuDataUpdateCoordinator)
    obj._hass = MagicMock()
    obj.client = MagicMock(
        signed_controls_ready=ready, command_authorization_required=True
    )
    obj.client.publish.return_value = publish
    obj.get_model = MagicMock(
        return_value=SimpleNamespace(
            print_fun=SimpleNamespace(mqtt_signature_required=True),
            supports_feature=lambda feature: True,
        )
    )
    obj._get_ams_index_from_device = MagicMock(return_value=3)
    registry = MagicMock()
    registry.async_get.return_value = SimpleNamespace(model=model)
    return obj, registry


def call(obj, registry, **changes):
    data = {
        "service": "start_filament_drying",
        "device_id": "fixture",
        "temp": 65,
        "duration": 24,
        **changes,
    }
    with patch(
        "custom_components.bambu_lab.coordinator.device_registry.async_get",
        return_value=registry,
    ):
        return obj._run_service_call(data)


def test_drying_routes_and_propagates_failure():
    obj, registry = setup(publish=False)
    assert call(obj, registry) is False
    cmd = obj.client.publish.call_args.args[0]["print"]
    assert cmd["ams_id"] == 3 and cmd["temp"] == 65 and cmd["duration"] == 24
    obj.client.publish.return_value = True
    assert call(obj, registry, service="stop_filament_drying") is True
    assert obj.client.publish.call_args.args[0]["print"]["mode"] == 0


@pytest.mark.parametrize(
    "changes", [{"temp": 66}, {"temp": 44}, {"duration": 0}, {"duration": 25}]
)
def test_ams2_limits_never_publish(changes):
    obj, registry = setup()
    assert call(obj, registry, **changes) is False
    obj.client.publish.assert_not_called()


def test_ht_limit_and_unready():
    obj, registry = setup(model="AMS HT")
    assert call(obj, registry, temp=85) is True
    obj.client.publish.reset_mock()
    obj.client.signed_controls_ready = False
    assert call(obj, registry) is False
    obj.client.publish.assert_not_called()


def test_service_preparation_on_event_loop_and_publication_in_executor():
    import asyncio
    import threading

    from homeassistant.core import Event

    from custom_components.bambu_lab.const import (
        DOMAIN,
        SERVICE_CALL_FUTURES,
        SERVICE_CALL_ID,
    )
    from custom_components.bambu_lab.pybambu.project_jobs import (
        PROJECT_AUTHORITIES,
        ProjectAuthority,
    )

    async def run():
        loop_thread = threading.get_ident()
        obj, registry = setup()
        future = asyncio.get_running_loop().create_future()
        obj._hass.data = {
            DOMAIN: {SERVICE_CALL_FUTURES: {"call": future}},
            PROJECT_AUTHORITIES: {"call": ProjectAuthority()},
        }
        obj._project_authorities = set()
        obj._is_service_call_for_me = lambda data: True
        registry.async_get.side_effect = lambda _: (
            threading.get_ident() == loop_thread and SimpleNamespace(model="AMS 2 Pro")
        )
        obj.client.publish_service_with_receipt.side_effect = lambda *_, **__: (
            SimpleNamespace(
                status="locally_written"
                if threading.get_ident() != loop_thread
                else "not_sent"
            )
        )
        event = Event(
            "service",
            {
                "service": "start_filament_drying",
                "device_id": "x",
                "temp": 55,
                "duration": 1,
                SERVICE_CALL_ID: "call",
            },
        )
        with patch(
            "custom_components.bambu_lab.coordinator.device_registry.async_get",
            return_value=registry,
        ):
            await obj._handle_service_call_event(event)
        assert future.result() is True

    asyncio.run(run())


def test_extrude_pending_result_is_resolved_before_response():
    import asyncio

    from homeassistant.core import Event

    from custom_components.bambu_lab.const import (
        DOMAIN,
        SERVICE_CALL_FUTURES,
        SERVICE_CALL_ID,
    )
    from custom_components.bambu_lab.pybambu.project_jobs import (
        PROJECT_AUTHORITIES,
        ProjectAuthority,
    )

    async def run():
        obj, _ = setup(publish=False)
        obj.get_model().temperature = SimpleNamespace(active_nozzle_temperature=210)
        future = asyncio.get_running_loop().create_future()
        obj._hass.data = {
            DOMAIN: {SERVICE_CALL_FUTURES: {"call": future}},
            PROJECT_AUTHORITIES: {"call": ProjectAuthority()},
        }
        obj._project_authorities = set()
        obj.client.publish_service_with_receipt.return_value = SimpleNamespace(
            status="not_sent"
        )
        obj._is_service_call_for_me = lambda data: True
        event = Event(
            "service",
            {"service": "extrude_retract", "type": "EXTRUDE", SERVICE_CALL_ID: "call"},
        )
        await obj._handle_service_call_event(event)
        assert future.result() == {"Success": False}
        assert obj._defer_service_publish is False

    asyncio.run(run())


def test_missing_ticket_fails_closed_for_write_event():
    import asyncio

    from homeassistant.core import Event

    from custom_components.bambu_lab.const import (
        DOMAIN,
        SERVICE_CALL_FUTURES,
        SERVICE_CALL_ID,
    )

    async def run():
        obj, registry = setup()
        future = asyncio.get_running_loop().create_future()
        obj._hass.data = {DOMAIN: {SERVICE_CALL_FUTURES: {"call": future}}}
        obj._project_authorities = set()
        obj._is_service_call_for_me = lambda data: True
        event = Event(
            "service",
            {
                "service": "start_filament_drying",
                "device_id": "x",
                "temp": 55,
                "duration": 1,
                SERVICE_CALL_ID: "call",
            },
        )
        with patch(
            "custom_components.bambu_lab.coordinator.device_registry.async_get",
            return_value=registry,
        ):
            await obj._handle_service_call_event(event)
        assert future.result() is False
        obj.client.publish.assert_not_called()
        obj.client.publish_service_with_receipt.assert_not_called()

    asyncio.run(run())
