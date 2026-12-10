"""Reference safety and one-shot dispatch with synthetic provider and printer."""

import json
import threading
from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from pybambu import cloud_reprint_dispatch as dispatch
from pybambu.cloud_reprint import OriginalFileRequired
from pybambu.project_jobs import ProjectAuthority, ProjectDispatchTracker
from test_project_inspection import good_report


def reference():
    return {
        "sourceTaskId": "123",
        "fingerprint": "a" * 64,
        "verification": "provider_completed_job_reference",
        "payload": {
            "mode": "auto_repeat",
            "deviceId": "SERIAL",
            "modelId": "model",
            "profileId": 44,
            "instanceId": 55,
            "plateIndex": 1,
            "useAms": True,
            "amsMapping": [3],
            "amsMapping2": [{"amsId": 0, "slotId": 3}],
        },
        "declared": {
            "deviceModel": "X2D",
            "nozzleDiameters": [0.4, 0.4],
            "materials": [{"id": 1, "type": "PLA"}],
            "physicalNozzleIndices": [1],
            "mappingSource": "historical",
        },
    }


def test_reference_plan_rejects_missing_nozzle_and_inconsistent_physical_mapping():
    ref = reference()
    assert dispatch.reference_plan(ref).mapping == (3,)
    changed = deepcopy(ref)
    changed["declared"].pop("physicalNozzleIndices")
    with pytest.raises(OriginalFileRequired):
        dispatch.reference_plan(changed)
    changed = deepcopy(ref)
    changed["payload"]["amsMapping2"][0]["slotId"] = 2
    with pytest.raises(OriginalFileRequired):
        dispatch.reference_plan(changed)


def test_non_ams_reference_checks_exact_emitted_external_slot():
    ref = reference()
    ref["payload"].update(
        useAms=False, amsMapping=[254], amsMapping2=[{"amsId": 254, "slotId": 0}]
    )
    plan = dispatch.reference_plan(ref)
    raw = good_report()
    raw["vir_slot"] = [{"id": "254", "tray_type": "PLA"}]
    dispatch.validate_reference_preflight(
        SimpleNamespace(serial="SERIAL", model="X2D", raw=raw), plan, "SERIAL"
    )
    wrong = deepcopy(ref)
    wrong["payload"]["amsMapping"] = [3]
    wrong["payload"]["amsMapping2"] = [{"amsId": 0, "slotId": 3}]
    with pytest.raises(OriginalFileRequired):
        dispatch.reference_plan(wrong)
    wrong = deepcopy(ref)
    wrong["payload"]["amsMapping"] = [255]
    wrong["payload"]["amsMapping2"] = [{"amsId": 255, "slotId": 0}]
    with pytest.raises(OriginalFileRequired):
        dispatch.reference_plan(wrong)
    raw["vir_slot"][0]["tray_type"] = "PETG"
    with pytest.raises(OriginalFileRequired):
        dispatch.validate_reference_preflight(
            SimpleNamespace(serial="SERIAL", model="X2D", raw=raw), plan, "SERIAL"
        )


def test_live_safety_rejects_model_nozzle_and_material_mismatch():
    ref = reference()
    plan = dispatch.reference_plan(ref)
    raw = good_report()
    snap = SimpleNamespace(serial="SERIAL", model="X2D", raw=raw)
    dispatch.validate_reference_preflight(snap, plan, "SERIAL")
    for mutate in (
        lambda s: setattr(s, "model", "A1"),
        lambda s: s.raw["device"]["nozzle"]["info"][1].update(diameter=0.6),
        lambda s: s.raw["ams"]["ams"][0]["tray"][0].update(tray_type="PETG"),
    ):
        changed = deepcopy(snap)
        mutate(changed)
        with pytest.raises(OriginalFileRequired):
            dispatch.validate_reference_preflight(changed, plan, "SERIAL")


class Response:
    status_code = 200

    def __init__(self, value):
        self.value = value

    def iter_content(self, _):
        yield json.dumps(self.value).encode()

    def close(self):
        pass


class Session:
    def __init__(self):
        self.cookies = SimpleNamespace(clear=lambda: None)
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        return Response({"id": 456} if method == "POST" else {})


def fixture(tmp_path):
    ref = reference()
    raw = good_report()
    snapshot = SimpleNamespace(serial="SERIAL", model="X2D", raw=raw, generation=(1, 1))
    client = MagicMock(unsafe=True)
    client._serial = "SERIAL"
    client._account_token_generation = 3
    client._signing_shutdown = False
    client._signing_lock = threading.RLock()
    client._config = {
        "region": "Other",
        "username": "u_123",
        "auth_token": "token",
        "signing_path": str(tmp_path),
    }
    client.signed_controls_enabled = True
    client.cloud_account_authorized = True
    client.command_signer.configured = True
    client.collect_project_preflight.return_value = snapshot
    client.project_preflight_guard.return_value = nullcontext()
    cloud = SimpleNamespace(_auth_token="token", _username="u_123")
    session = Session()
    tracker = ProjectDispatchTracker()
    return ref, client, cloud, session, tracker


def test_single_signed_post_and_tracker_binds_returned_task(tmp_path):
    ref, client, cloud, session, tracker = fixture(tmp_path)
    authority = ProjectAuthority()

    def resolve(_id, _serial, task, profile, **_):
        task("123")
        profile("model", 44)
        return deepcopy(ref)

    def revalidate(_ref, task, profile, **_):
        task("123")
        profile("model", 44)
        return deepcopy(ref)

    with (
        patch.object(dispatch, "resolve_completed_job_reference", side_effect=resolve),
        patch.object(
            dispatch, "revalidate_completed_job_reference", side_effect=revalidate
        ),
        patch.object(dispatch, "handy_headers", return_value={}),
        patch.object(dispatch, "http_proof", return_value={"proof": "ok"}),
    ):
        result = dispatch.execute_reference(
            client,
            cloud,
            "123",
            "14",
            authority,
            tracker,
            lambda: True,
            session_factory=lambda: session,
        )
    posts = [x for x in session.calls if x[0] == "POST"]
    assert (
        result["status"] == "dispatched"
        and result["task_id"] == "456"
        and result["verification"] == "provider_completed_job_reference"
    )
    assert (
        len(posts) == 1
        and posts[0][2]["json"] == ref["payload"]
        and client._publication_started.call_count
        == client._publication_finished.call_count
        == 1
    )
    assert tracker.blocked()
    tracker.observe({"task_id": "456", "gcode_state": "RUNNING"}, 10**10, (1, 1))
    tracker.observe({"task_id": "456", "gcode_state": "FINISH"}, 10**10 + 1, (1, 1))
    assert not tracker.blocked()


def test_reference_hold_requires_returned_id_on_active_and_terminal_reports():
    tracker = ProjectDispatchTracker()
    token = tracker.arm("reference:fixture", (1, 1), True)
    tracker.handed_off(token)
    tracker.bind_reference_task(token, "456")
    tracker.observe({"task_id": "456", "gcode_state": "RUNNING"}, 10**10, (1, 1))
    tracker.observe({"gcode_state": "FINISH"}, 10**10 + 1, (1, 1))
    assert tracker.blocked()
    tracker.observe({"task_id": "999", "gcode_state": "FINISH"}, 10**10 + 2, (1, 1))
    assert tracker.blocked()
    tracker.observe({"task_id": "456", "gcode_state": "RUNNING"}, 10**10 + 3, (1, 1))
    tracker.observe({"task_id": "456", "gcode_state": "FINISH"}, 10**10 + 4, (1, 1))
    assert not tracker.blocked()


@pytest.mark.parametrize(
    "change", ["account", "nozzle", "material", "cancel", "reference"]
)
def test_preflight_changes_never_post(change, tmp_path):
    ref, client, cloud, session, tracker = fixture(tmp_path)
    authority = ProjectAuthority()

    def resolve(*_, **__):
        return deepcopy(ref)

    def revalidate(*_, **__):
        if change == "account":
            cloud._auth_token = "changed"
        if change == "nozzle":
            client.collect_project_preflight.return_value.raw["device"]["nozzle"][
                "info"
            ][1]["diameter"] = 0.8
        if change == "material":
            client.collect_project_preflight.return_value.raw["ams"]["ams"][0]["tray"][
                0
            ]["tray_type"] = "PETG"
        if change == "cancel":
            authority.cancel()
        if change == "reference":
            raise OriginalFileRequired("requires_original_file")
        return deepcopy(ref)

    with (
        patch.object(dispatch, "resolve_completed_job_reference", side_effect=resolve),
        patch.object(
            dispatch, "revalidate_completed_job_reference", side_effect=revalidate
        ),
        patch.object(dispatch, "handy_headers", return_value={}),
        patch.object(dispatch, "http_proof", return_value={}),
    ):
        result = dispatch.execute_reference(
            client,
            cloud,
            "123",
            "14",
            authority,
            tracker,
            lambda: True,
            session_factory=lambda: session,
        )
    assert (
        result["print_outcome"] == "not_sent"
        and not any(x[0] == "POST" for x in session.calls)
        and not tracker.blocked()
    )


def test_expired_authority_never_reads_or_posts(tmp_path):
    _, client, cloud, session, tracker = fixture(tmp_path)
    authority = ProjectAuthority()
    authority.cancel()
    result = dispatch.execute_reference(
        client,
        cloud,
        "123",
        "14",
        authority,
        tracker,
        lambda: True,
        session_factory=lambda: session,
    )
    assert (
        result["print_outcome"] == "not_sent"
        and not session.calls
        and not tracker.blocked()
    )


def test_http_error_after_handoff_is_unknown_and_never_replayed(tmp_path):
    ref, client, cloud, session, tracker = fixture(tmp_path)

    def request(method, url, **kw):
        session.calls.append((method, url, kw))
        if method == "POST":
            raise __import__("requests").ConnectionError("private response")
        return Response({})

    session.request = request
    with (
        patch.object(
            dispatch, "resolve_completed_job_reference", return_value=deepcopy(ref)
        ),
        patch.object(
            dispatch, "revalidate_completed_job_reference", return_value=deepcopy(ref)
        ),
        patch.object(dispatch, "handy_headers", return_value={}),
        patch.object(dispatch, "http_proof", return_value={}),
    ):
        result = dispatch.execute_reference(
            client,
            cloud,
            "123",
            "14",
            ProjectAuthority(),
            tracker,
            lambda: True,
            session_factory=lambda: session,
        )
    assert (
        result["print_outcome"] == "unknown"
        and result["reload_required"]
        and tracker.requires_recovery()
    )
    assert (
        result["verification"] == "provider_completed_job_reference"
        and len([x for x in session.calls if x[0] == "POST"]) == 1
    )
    assert (
        "private response" not in repr(result)
        and client._publication_finished.call_count == 1
    )


def test_account_generation_flip_at_final_boundary_prevents_post(tmp_path):
    ref, client, cloud, session, tracker = fixture(tmp_path)
    checks = []

    def current_preflight(_):
        checks.append(1)
        if len(checks) == 2:
            client._account_token_generation += 1

    client.assert_project_preflight_current.side_effect = current_preflight
    with (
        patch.object(
            dispatch, "resolve_completed_job_reference", return_value=deepcopy(ref)
        ),
        patch.object(
            dispatch, "revalidate_completed_job_reference", return_value=deepcopy(ref)
        ),
        patch.object(dispatch, "handy_headers", return_value={}),
        patch.object(dispatch, "http_proof", return_value={}),
    ):
        result = dispatch.execute_reference(
            client,
            cloud,
            "123",
            "14",
            ProjectAuthority(),
            tracker,
            lambda: True,
            session_factory=lambda: session,
        )
    assert (
        result["print_outcome"] == "not_sent"
        and not any(c[0] == "POST" for c in session.calls)
        and not tracker.blocked()
    )


def test_authority_rechecked_after_http_proof_before_handoff(tmp_path):
    ref, client, cloud, session, tracker = fixture(tmp_path)
    active = [True]

    def proof(_):
        active[0] = False
        return {}

    with (
        patch.object(
            dispatch, "resolve_completed_job_reference", return_value=deepcopy(ref)
        ),
        patch.object(
            dispatch, "revalidate_completed_job_reference", return_value=deepcopy(ref)
        ),
        patch.object(dispatch, "handy_headers", return_value={}),
        patch.object(dispatch, "http_proof", side_effect=proof),
    ):
        result = dispatch.execute_reference(
            client,
            cloud,
            "123",
            "14",
            ProjectAuthority(),
            tracker,
            lambda: active[0],
            session_factory=lambda: session,
        )
    assert (
        result["print_outcome"] == "not_sent"
        and not tracker.blocked()
        and not any(c[0] == "POST" for c in session.calls)
    )


def test_real_reference_resolver_through_one_provider_post(tmp_path):
    from test_cloud_reprint import fixture as provider_fixture

    task, profile, _, _, _ = provider_fixture()
    _, client, cloud, _, tracker = fixture(tmp_path)
    client._serial = "20PTEST"
    raw = good_report()
    raw["ams"]["ams"][0]["tray"] = [
        {"id": "0", "state": 1, "tray_type": "PLA"},
        {"id": "1", "state": 1, "tray_type": "PETG"},
    ]
    snapshot = SimpleNamespace(
        serial="20PTEST", model="X2D", raw=raw, generation=(1, 1)
    )
    client.collect_project_preflight.return_value = snapshot

    class Provider(Session):
        def request(self, method, url, **kw):
            self.calls.append((method, url, kw))
            if method == "POST":
                return Response({"id": 456})
            if "/my/task/" in url:
                return Response(task)
            if "/my/model/profile?" in url:
                return Response(profile)
            raise AssertionError("unexpected provider request")

    session = Provider()
    with (
        patch.object(dispatch, "handy_headers", return_value={}),
        patch.object(dispatch, "http_proof", return_value={}),
    ):
        result = dispatch.execute_reference(
            client,
            cloud,
            task["id"],
            "14",
            ProjectAuthority(),
            tracker,
            lambda: True,
            session_factory=lambda: session,
        )
    assert (
        result["status"] == "dispatched"
        and len([c for c in session.calls if c[0] == "POST"]) == 1
    )
    assert len([c for c in session.calls if c[0] == "GET"]) == 4


@pytest.mark.parametrize(
    "mapping",
    [
        [{"filamentId": 1, "ams": 0, "amsId": 0, "slotId": 0}],
        [
            {"filamentId": 1, "ams": 0, "amsId": 0, "slotId": 0},
            {"filamentId": 1, "ams": 1, "amsId": 0, "slotId": 1},
        ],
        [
            {"filamentId": 1, "ams": 0, "amsId": 0, "slotId": 1},
            {"filamentId": 2, "ams": 1, "amsId": 0, "slotId": 1},
        ],
    ],
)
def test_invalid_current_mapping_never_posts(mapping, tmp_path):
    from test_cloud_reprint import fixture as provider_fixture

    task, profile, _, _, _ = provider_fixture()
    _, client, cloud, _, tracker = fixture(tmp_path)
    client._serial = "20PTEST"

    class Provider(Session):
        def request(self, method, url, **kw):
            self.calls.append((method, url, kw))
            return Response(
                {"id": 456}
                if method == "POST"
                else task
                if "/my/task/" in url
                else profile
            )

    session = Provider()
    with (
        patch.object(dispatch, "handy_headers", return_value={}),
        patch.object(dispatch, "http_proof", return_value={}),
    ):
        result = dispatch.execute_reference(
            client,
            cloud,
            task["id"],
            "14",
            ProjectAuthority(),
            tracker,
            lambda: True,
            mapping,
            session_factory=lambda: session,
        )
    assert result["print_outcome"] == "not_sent" and not any(
        c[0] == "POST" for c in session.calls
    )


def test_live_mapping_change_before_handoff_never_posts(tmp_path):
    ref, client, cloud, session, tracker = fixture(tmp_path)
    first = client.collect_project_preflight.return_value
    second = deepcopy(first)
    second.raw["ams"]["ams"][0]["tray"][0]["tray_type"] = "PETG"
    client.collect_project_preflight.side_effect = [first, second]
    with (
        patch.object(
            dispatch, "resolve_completed_job_reference", return_value=deepcopy(ref)
        ),
        patch.object(
            dispatch, "revalidate_completed_job_reference", return_value=deepcopy(ref)
        ),
        patch.object(dispatch, "handy_headers", return_value={}),
        patch.object(dispatch, "http_proof", return_value={}),
    ):
        result = dispatch.execute_reference(
            client,
            cloud,
            "123",
            "14",
            ProjectAuthority(),
            tracker,
            lambda: True,
            session_factory=lambda: session,
        )
    assert result["print_outcome"] == "not_sent" and not any(
        c[0] == "POST" for c in session.calls
    )
