"""Contract tests for account filament cloud actions."""

from types import SimpleNamespace

import pytest
import requests
from pybambu.filament_actions import (
    FilamentCloudError,
    _project,
    _result_status,
    perform_action,
    prepare_action,
)


def mapping():
    return {
        "amsId": 0,
        "amsType": 1,
        "amsSn": "ams-a",
        "slotId": "0",
        "spoolId": 42,
        "rfid": "ab" * 16,
    }


def test_account_update_and_delete_require_exact_id():
    assert prepare_action(
        "update", {"id": "42", "filamentName": "PLA", "netWeight": 500}
    ) == ("PUT", "", {"id": 42, "filamentName": "PLA", "netWeight": 500}, None)
    assert prepare_action("delete", {"ids": [42]}) == (
        "DELETE",
        "/batch",
        {"ids": ["42"]},
        None,
    )
    with pytest.raises(ValueError):
        prepare_action("delete", {"ids": [42, "42"]})
    with pytest.raises(ValueError):
        prepare_action("update", {"filamentName": "PLA"})


def test_bind_and_explicit_unbind_cannot_be_confused():
    item = mapping()
    _, suffix, body, _ = prepare_action("bind", {"devId": "printer", "mapping": item})
    assert suffix == "/slot-mappings/sync" and body["mappings"][0]["spoolId"] == 42
    missing = {k: v for k, v in item.items() if k != "spoolId"}
    with pytest.raises(ValueError):
        prepare_action("bind", {"devId": "printer", "mapping": missing})
    with pytest.raises(ValueError):
        prepare_action("unbind", {"devId": "printer", "mapping": item})
    empty = {k: v for k, v in item.items() if k not in ("spoolId", "rfid")}
    _, _, body, _ = prepare_action("unbind", {"devId": "printer", "mapping": empty})
    assert body["mappings"][0]["rfid"] is None
    assert body["mappings"][0]["spoolId"] is None
    _, _, body, _ = prepare_action(
        "sync_mappings",
        {
            "devId": "printer",
            "mappings": [
                {**item, "operation": "bind"},
                {**empty, "slotId": "1", "operation": "unbind"},
            ],
        },
    )
    assert len(body["mappings"]) == 2 and body["mappings"][1]["spoolId"] is None
    with pytest.raises(ValueError, match="explicitly"):
        prepare_action("sync_mappings", {"devId": "printer", "mappings": [item]})


def test_sync_requires_nonzero_identity_and_rejects_duplicate_slots():
    item = {k: v for k, v in mapping().items() if k not in ("spoolId", "rfid")}
    item["RFID"] = "ab" * 16
    item.update(
        filamentName="PLA",
        filamentId="GFA00",
        filamentType="PLA",
        filamentVendor="Bambu Lab",
        color="#FFFFFFFF",
        colorType=2,
        colors=["#FFFFFFFF"],
        isSupport=False,
        netWeight=800,
        totalNetWeight=1000,
        note="",
        trayIdName="0",
        spoolId=42,
    )
    _, _, body, _ = prepare_action("sync_ams", {"devId": "p", "items": [item]})
    assert body["items"][0]["createNew"] is False
    with pytest.raises(ValueError):
        prepare_action("sync_ams", {"devId": "p", "items": [item, item]})
    with pytest.raises(ValueError):
        prepare_action(
            "sync_ams", {"devId": "p", "items": [{**item, "RFID": "0" * 32}]}
        )
    with pytest.raises(ValueError):
        prepare_action(
            "sync_ams", {"devId": "p", "items": [{**item, "createNew": True}]}
        )
    fresh = {key: value for key, value in item.items() if key != "spoolId"}
    _, _, body, _ = prepare_action(
        "sync_ams", {"devId": "p", "items": [{**fresh, "createNew": True}]}
    )
    assert body["items"][0]["createNew"] is True
    with pytest.raises(ValueError, match="duplicate spool RFID"):
        prepare_action(
            "sync_ams", {"devId": "p", "items": [item, {**item, "slotId": "1"}]}
        )


class Response:
    def __init__(self, status, body=b"{}"):
        self.status_code = status
        self.body = body
        self.closed = False

    def iter_content(self, _):
        yield self.body

    def close(self):
        self.closed = True


def test_http_uses_account_identity_and_no_redirect(monkeypatch):
    captured = {}
    reply = Response(200)

    def request(method, url, **kwargs):
        captured.update(method=method, url=url, **kwargs)
        return reply

    monkeypatch.setattr(requests, "request", request)
    cloud = SimpleNamespace(
        _auth_token="user-token",
        _region="Global",
        _get_headers=lambda: {"X-BBL-Client-Name": "ha-bambulab"},
    )
    assert perform_action(cloud, "delete", {"ids": [42]}) == {
        "status": "accepted",
        "data": {},
    }
    assert captured["headers"]["Authorization"] == "Bearer user-token"
    assert captured["headers"]["X-BBL-Client-Name"] == "ha-bambulab"
    assert captured["method"] == "DELETE" and captured["json"] == {"ids": ["42"]}
    assert captured["allow_redirects"] is False and reply.closed


def test_http_failure_is_not_retried_and_unknown_outcomes_are_reported(monkeypatch):
    calls = []

    def request(*args, **kwargs):
        calls.append(args)
        return Response(403)

    monkeypatch.setattr(requests, "request", request)
    cloud = SimpleNamespace(
        _auth_token="user-token", _region="Global", _get_headers=dict
    )
    with pytest.raises(FilamentCloudError) as exc:
        perform_action(cloud, "delete", {"ids": [42]})
    assert exc.value.status == 403 and not exc.value.uncertain and len(calls) == 1

    def timed_out(*args, **kwargs):
        raise requests.Timeout()

    monkeypatch.setattr(requests, "request", timed_out)
    with pytest.raises(FilamentCloudError) as exc:
        perform_action(cloud, "delete", {"ids": [42]})
    assert exc.value.uncertain


def test_row_outcomes_and_unknown_responses_are_distinct():
    _, _, body, _ = prepare_action("bind", {"devId": "printer", "mapping": mapping()})
    assert (
        _result_status(
            "bind", body, {"results": [{"amsSn": "ams-a", "slotId": "0", "code": 0}]}
        )
        == "accepted"
    )
    assert (
        _result_status(
            "bind", body, {"results": [{"amsSn": "ams-a", "slotId": "0", "code": 3}]}
        )
        == "rejected"
    )
    bulk = {
        "mappings": [
            {"amsSn": "ams-a", "slotId": "0"},
            {"amsSn": "ams-a", "slotId": "1"},
        ]
    }
    assert (
        _result_status(
            "sync_mappings",
            bulk,
            {
                "results": [
                    {"amsSn": "ams-a", "slotId": "0", "code": 0},
                    {"amsSn": "ams-a", "slotId": "1", "code": 2},
                ]
            },
        )
        == "partial"
    )
    assert _result_status("bind", body, {"results": []}) == "unknown"
    assert _result_status("resolve_pending", {}, {}) == "unknown"
    sync = {"items": [{"amsSn": "ams-a", "slotId": "0"}]}
    returned = {"results": [{"amsSn": "ams-a", "slotId": "0", "spoolId": 43}]}
    assert _result_status("sync_ams", sync, returned, {("ams-a", "0"): 42}) == "unknown"
    projected = _project(
        {
            "error": "secret",
            "url": "https://private",
            "results": [{"code": 3, "secret": "x"}],
        }
    )
    assert projected == {"results": [{"code": 3}]}
