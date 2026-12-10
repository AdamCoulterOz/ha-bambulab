"""Upload and dispatch orchestration with controlled offline fixtures."""

import hashlib
import time
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from pybambu.project_jobs import (
    ProjectAuthority,
    ProjectDispatchTracker,
    run_project_job,
)
from pybambu.project_transfer import ProjectTransferError
from test_project_inspection import good_report, write_project
from test_publish_delivery import make_client


def client_with_reports(*reports):
    client = MagicMock(unsafe=True)
    client._device_type = "X2D"
    client.signed_controls_ready = True
    client.collect_project_preflight.side_effect = [
        SimpleNamespace(raw=report, writer_generation=7) for report in reports
    ]
    client.publish_with_receipt.return_value = SimpleNamespace(
        status="locally_written", reload_required=False
    )
    return client


def transfer_receipt(client, path, **kwargs):
    data = path.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    assert sha == kwargs["expected_sha256"]
    return SimpleNamespace(
        name="checked-fixture.gcode.3mf",
        storage="emmc",
        size=len(data),
        sha256=sha,
        md5=hashlib.md5(data).hexdigest(),
        url="brtc://emmc/checked-fixture.gcode.3mf",
    )


def test_upload_only_does_not_require_signer_or_dispatch(tmp_path):
    source = tmp_path / "part.3mf"
    write_project(source)
    client = client_with_reports(good_report())
    client.signed_controls_ready = False
    with patch(
        "pybambu.project_jobs.upload_verified_project", side_effect=transfer_receipt
    ):
        result = run_project_job(
            client, lambda _: True, {"file_path": str(source)}, ProjectAuthority()
        )
    assert result["status"] == "uploaded"
    assert result["dispatch"] == "not_requested"
    assert result["upload"]["sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    client.publish_with_receipt.assert_not_called()


def test_explicit_print_uses_fresh_preflights_and_verified_mappings(tmp_path):
    source = tmp_path / "part.3mf"
    write_project(source)
    client = client_with_reports(good_report(), good_report())
    # Validator behavior has its own executable G-code tests.
    with (
        patch(
            "pybambu.project_jobs.upload_verified_project", side_effect=transfer_receipt
        ),
        patch("pybambu.project_gcode.validate_project_gcode"),
    ):
        result = run_project_job(
            client,
            lambda _: True,
            {
                "file_path": str(source),
                "print": True,
                "use_ams": True,
                "ams_mapping": "3",
            },
            ProjectAuthority(),
            ProjectDispatchTracker(),
        )
    assert result["status"] == "dispatched"
    assert result["dispatch"] == "locally_written"
    assert client.collect_project_preflight.call_count == 2
    command = client.publish_with_receipt.call_args.args[0]["print"]
    assert command["url"] == result["upload"]["url"]
    assert command["param"] == "Metadata/plate_1.gcode"
    assert command["md5"] == "from_sd_card"
    assert command["file"] == "checked-fixture.gcode.3mf"
    assert command["nozzle_mapping"] == [1]
    assert command["ams_mapping"] == [3]
    assert command["ams_mapping2"] == [{"ams_id": 0, "slot_id": 3}]


def test_publication_handoff_rechecks_preflight_and_prevents_late_enqueue(tmp_path):
    source = tmp_path / "part.3mf"
    write_project(source)
    client = client_with_reports(good_report(), good_report())
    authority = ProjectAuthority()

    def publish(command, **kwargs):
        authority.cancel()
        with kwargs["publication_guard"]():
            raise AssertionError("revoked authority reached publication")

    client.publish_with_receipt.side_effect = publish
    with (
        patch(
            "pybambu.project_jobs.upload_verified_project", side_effect=transfer_receipt
        ),
        patch("pybambu.project_gcode.validate_project_gcode"),
    ):
        result = run_project_job(
            client,
            lambda _: True,
            {
                "file_path": str(source),
                "print": True,
                "use_ams": True,
                "ams_mapping": "3",
            },
            authority,
            ProjectDispatchTracker(),
        )
    assert result["status"] == "failed"
    # A failure at the handoff boundary is conservatively unknown.
    assert result["print_outcome"] in ("not_sent", "unknown")
    assert authority.handoff_started is False


def test_project_job_integrates_with_real_signed_publication_boundary(tmp_path):
    source = tmp_path / "part.3mf"
    write_project(source)
    client, writer = make_client(split=True)
    observed = SimpleNamespace(
        raw=good_report(), writer_generation=7, generation=(1, 1)
    )
    client.collect_project_preflight = MagicMock(return_value=observed)
    client.assert_project_preflight_current = MagicMock()
    client.project_preflight_guard = MagicMock(return_value=nullcontext())
    writer.publish.return_value = SimpleNamespace(rc=0, is_published=lambda: True)
    with (
        patch(
            "pybambu.project_jobs.upload_verified_project", side_effect=transfer_receipt
        ),
        patch("pybambu.project_gcode.validate_project_gcode"),
    ):
        result = run_project_job(
            client,
            lambda _: True,
            {
                "file_path": str(source),
                "print": True,
                "use_ams": True,
                "ams_mapping": "3",
            },
            ProjectAuthority(),
            ProjectDispatchTracker(),
        )
    assert result["dispatch"] == "locally_written"
    assert client.assert_project_preflight_current.call_count == 2
    client.project_preflight_guard.assert_called_once_with(observed)
    assert writer.publish.call_count == 1
    signed_command = client.command_signer.sign_print_command.call_args.args[0]["print"]
    assert signed_command["url"] == "brtc://emmc/checked-fixture.gcode.3mf"
    assert signed_command["nozzle_mapping"] == [1]
    assert signed_command["ams_mapping"] == [3]


def test_newer_status_at_enqueue_blocks_project_dispatch(tmp_path):
    source = tmp_path / "part.3mf"
    write_project(source)
    client, writer = make_client(split=True)
    observed = SimpleNamespace(
        raw=good_report(), writer_generation=7, generation=(1, 1)
    )
    client.collect_project_preflight = MagicMock(return_value=observed)
    client.assert_project_preflight_current = MagicMock()

    @contextmanager
    def changed(_):
        raise RuntimeError("newer status invalidated preflight")
        yield

    client.project_preflight_guard = changed
    with (
        patch(
            "pybambu.project_jobs.upload_verified_project", side_effect=transfer_receipt
        ),
        patch("pybambu.project_gcode.validate_project_gcode"),
    ):
        result = run_project_job(
            client,
            lambda _: True,
            {
                "file_path": str(source),
                "print": True,
                "use_ams": True,
                "ams_mapping": "3",
            },
            ProjectAuthority(),
            ProjectDispatchTracker(),
        )
    assert result["print_outcome"] == "not_sent"
    assert result["upload"]["storage"] == "emmc"
    writer.publish.assert_not_called()


def test_local_write_blocks_next_print_until_matching_job_actually_finishes(tmp_path):
    source = tmp_path / "part.3mf"
    write_project(source)
    client, writer = make_client(split=True)
    observed = SimpleNamespace(
        raw=good_report(), writer_generation=7, generation=(1, 1)
    )
    client.collect_project_preflight = MagicMock(return_value=observed)
    client.assert_project_preflight_current = MagicMock()
    client.project_preflight_guard = MagicMock(side_effect=nullcontext)
    writer.publish.return_value = SimpleNamespace(rc=0, is_published=lambda: True)
    tracker = ProjectDispatchTracker()
    data = {
        "file_path": str(source),
        "print": True,
        "use_ams": True,
        "ams_mapping": "3",
    }
    with (
        patch(
            "pybambu.project_jobs.upload_verified_project", side_effect=transfer_receipt
        ) as transfer,
        patch("pybambu.project_gcode.validate_project_gcode"),
    ):
        first = run_project_job(
            client, lambda _: True, data, ProjectAuthority(), tracker
        )
        assert first["print_outcome"] == "locally_written"
        assert tracker.blocked()
        blocked = run_project_job(
            client, lambda _: True, data, ProjectAuthority(), tracker
        )
        assert blocked["print_outcome"] == "not_sent"
        assert transfer.call_count == 1 and writer.publish.call_count == 1
        now = time.monotonic() + 1
        tracker.observe(
            {"subtask_name": "checked-fixture", "gcode_state": "FINISH"}, now, (1, 1)
        )
        assert tracker.blocked()  # A stale/old FINISH is not acceptance.
        tracker.observe(
            {"subtask_name": "other", "gcode_state": "RUNNING"}, now, (1, 1)
        )
        assert tracker.blocked()
        tracker.observe(
            {"subtask_name": "checked-fixture", "gcode_state": "RUNNING"}, now, (1, 1)
        )
        assert tracker.blocked()
        tracker.observe(
            {"subtask_name": "checked-fixture", "gcode_state": "FINISH"},
            now + 1,
            (1, 2),
        )
        assert tracker.blocked()  # A reconnect needs a new active observation.
        tracker.observe(
            {"subtask_name": "checked-fixture", "gcode_state": "RUNNING"},
            now + 2,
            (1, 2),
        )
        tracker.observe(
            {"subtask_name": "checked-fixture", "gcode_state": "FINISH"},
            now + 3,
            (1, 2),
        )
        assert not tracker.blocked()
        second = run_project_job(
            client, lambda _: True, data, ProjectAuthority(), tracker
        )
        assert (
            second["print_outcome"] == "locally_written"
            and writer.publish.call_count == 2
        )


def test_unique_job_buffers_fast_handoff_reports_but_legacy_does_not():
    tracker = ProjectDispatchTracker()
    token = tracker.arm("checked-uuid", (1, 1), allow_during_handoff=True)
    tracker.observe(
        {"subtask_name": "checked-uuid", "gcode_state": "RUNNING"},
        time.monotonic(),
        (1, 1),
    )
    tracker.observe(
        {"subtask_name": "checked-uuid", "gcode_state": "FINISH"},
        time.monotonic(),
        (1, 1),
    )
    tracker.handed_off(token)
    assert not tracker.blocked()

    token = tracker.arm("legacy.3mf", (1, 1))
    tracker.observe(
        {"subtask_name": "legacy.3mf", "gcode_state": "RUNNING"},
        time.monotonic(),
        (1, 1),
    )
    tracker.handed_off(token)
    tracker.observe(
        {"subtask_name": "legacy.3mf", "gcode_state": "FINISH"},
        time.monotonic() + 1,
        (1, 1),
    )
    assert tracker.blocked()


def test_buffer_overflow_keeps_pending_instead_of_claiming_confirmation():
    tracker = ProjectDispatchTracker()
    token = tracker.arm("checked-uuid", (1, 1), allow_during_handoff=True)
    for _ in range(18):
        tracker.observe(
            {"subtask_name": "checked-uuid", "gcode_state": "RUNNING"},
            time.monotonic(),
            (1, 1),
        )
    tracker.handed_off(token)
    tracker.observe(
        {"subtask_name": "checked-uuid", "gcode_state": "FINISH"},
        time.monotonic() + 1,
        (1, 1),
    )
    assert tracker.blocked()


def test_job_name_then_ordered_state_only_deltas_complete_within_epoch():
    tracker = ProjectDispatchTracker()
    token = tracker.arm("checked-uuid", (1, 1))
    tracker.handed_off(token)
    now = time.monotonic() + 1
    tracker.observe({"gcode_state": "RUNNING"}, now, (1, 1))
    tracker.observe({"subtask_name": "checked-uuid"}, now + 1, (1, 1))
    tracker.observe({"gcode_state": "FINISH"}, now + 2, (1, 1))
    assert tracker.blocked()  # Earlier active cannot be inherited by later identity.
    tracker.observe({"gcode_state": "RUNNING"}, now + 3, (1, 1))
    tracker.observe({"gcode_state": "FINISH"}, now + 4, (1, 1))
    assert not tracker.blocked()


def test_other_job_epoch_change_and_reordered_packets_do_not_clear_hold():
    tracker = ProjectDispatchTracker()
    token = tracker.arm("checked-uuid", (1, 1))
    tracker.handed_off(token)
    now = time.monotonic() + 1
    tracker.observe(
        {"subtask_name": "checked-uuid", "gcode_state": "RUNNING"}, now, (1, 1)
    )
    tracker.observe({"subtask_name": "other"}, now + 1, (1, 1))
    tracker.observe({"subtask_name": "checked-uuid"}, now + 2, (1, 1))
    tracker.observe({"gcode_state": "FINISH"}, now + 3, (1, 1))
    assert tracker.blocked()
    tracker.observe({"gcode_state": "RUNNING"}, now + 4, (1, 1))
    tracker.observe({"gcode_state": "FINISH"}, now + 3.5, (1, 1))
    assert tracker.blocked()  # Out-of-order stale FINISH is ignored.
    tracker.observe({"gcode_state": "FINISH"}, now + 5, (1, 2))
    assert tracker.blocked()  # New session has no observed matching identity.
    tracker.observe({"subtask_name": "checked-uuid"}, now + 6, (1, 2))
    tracker.observe({"gcode_state": "RUNNING"}, now + 7, (1, 2))
    tracker.observe({"gcode_state": "FINISH"}, now + 8, (1, 2))
    assert not tracker.blocked()


def test_new_busy_state_after_upload_prevents_dispatch(tmp_path):
    source = tmp_path / "part.3mf"
    write_project(source)
    busy = good_report()
    busy["gcode_state"] = "RUNNING"
    client = client_with_reports(good_report(), busy)
    with (
        patch(
            "pybambu.project_jobs.upload_verified_project", side_effect=transfer_receipt
        ),
        patch("pybambu.project_gcode.validate_project_gcode"),
    ):
        result = run_project_job(
            client,
            lambda _: True,
            {
                "file_path": str(source),
                "print": True,
                "use_ams": True,
                "ams_mapping": "3",
            },
            ProjectAuthority(),
            ProjectDispatchTracker(),
        )
    assert result["status"] == "failed" and result["print_outcome"] == "not_sent"
    assert result["upload"]["storage"] == "emmc"
    client.publish_with_receipt.assert_not_called()


def test_cancel_during_upload_cannot_dispatch(tmp_path):
    source = tmp_path / "part.3mf"
    write_project(source)
    client = client_with_reports(good_report())
    authority = ProjectAuthority()

    def cancel_after_transfer(client, path, **kwargs):
        receipt = transfer_receipt(client, path, **kwargs)
        authority.cancel()
        return receipt

    with (
        patch(
            "pybambu.project_jobs.upload_verified_project",
            side_effect=cancel_after_transfer,
        ),
        patch("pybambu.project_gcode.validate_project_gcode"),
    ):
        result = run_project_job(
            client,
            lambda _: True,
            {
                "file_path": str(source),
                "print": True,
                "use_ams": True,
                "ams_mapping": "3",
            },
            authority,
            ProjectDispatchTracker(),
        )
    assert result["status"] == "failed" and result["print_outcome"] == "not_sent"
    assert result["upload_may_exist"] is True
    client.publish_with_receipt.assert_not_called()


def test_transfer_failure_and_explicit_false_do_not_publish(tmp_path):
    source = tmp_path / "part.3mf"
    write_project(source)
    client = client_with_reports(good_report())
    with patch(
        "pybambu.project_jobs.upload_verified_project",
        side_effect=ProjectTransferError("upload", "timeout", True),
    ):
        result = run_project_job(
            client,
            lambda _: True,
            {"file_path": str(source), "print": False},
            ProjectAuthority(),
        )
    assert result == {
        "status": "failed",
        "print_outcome": "not_sent",
        "stage": "upload",
        "reason": "timeout",
        "upload_may_exist": True,
    }
    client.publish_with_receipt.assert_not_called()


def test_unsafe_flags_rejected_without_network(tmp_path):
    source = tmp_path / "part.3mf"
    write_project(source)
    client = client_with_reports(good_report())
    result = run_project_job(
        client,
        lambda _: True,
        {"file_path": str(source), "print": "false"},
        ProjectAuthority(),
    )
    assert result["status"] == "failed" and result["print_outcome"] == "not_sent"
    client.collect_project_preflight.assert_not_called()


def test_unsafe_selected_gcode_stops_before_preflight_or_upload(tmp_path):
    from pybambu.project_gcode import ProjectGcodeError

    source = tmp_path / "part.3mf"
    write_project(source)
    client = client_with_reports(good_report())
    with (
        patch(
            "pybambu.project_gcode.validate_project_gcode",
            side_effect=ProjectGcodeError("rejected"),
        ),
        patch("pybambu.project_jobs.upload_verified_project") as transfer,
    ):
        result = run_project_job(
            client,
            lambda _: True,
            {
                "file_path": str(source),
                "print": True,
                "use_ams": True,
                "ams_mapping": "3",
            },
            ProjectAuthority(),
            ProjectDispatchTracker(),
        )
    assert result["status"] == "failed" and result["stage"] == "inspection"
    client.collect_project_preflight.assert_not_called()
    transfer.assert_not_called()
    client.publish_with_receipt.assert_not_called()


def test_publication_guard_rejects_revoked_ticket():
    authority = ProjectAuthority()
    client = MagicMock(unsafe=True)
    authority.cancel()
    try:
        with authority.publication_guard(client, object()):
            raise AssertionError("revoked request entered publication")
    except ValueError:
        pass
    client.project_preflight_guard.assert_not_called()


def test_cloud_post_failure_is_uncertain_and_blocks_replay(tmp_path):
    import threading

    from pybambu.cloud_print import CloudPrintError

    source = tmp_path / "part.3mf"
    write_project(source)
    client = client_with_reports(good_report(), good_report())
    client._serial = "TEST"
    client.collect_project_preflight.side_effect = [
        SimpleNamespace(raw=good_report(), writer_generation=7, generation=(1, 1))
        for _ in range(2)
    ]
    client._config = {"signing_path": str(tmp_path)}
    client._signing_lock = threading.RLock()
    client._signing_shutdown = False
    client._signed_publications_active = 0
    from types import MethodType

    from pybambu.bambu_client import BambuClient

    client._publication_activity_lock = threading.Lock()
    client._publication_started = MethodType(BambuClient._publication_started, client)
    client._publication_finished = MethodType(BambuClient._publication_finished, client)
    client.signed_controls_enabled = True
    client.command_signer.configured = True
    client.signed_write_transport = "local"
    client.signed_controls_ready = False
    client.project_preflight_guard.return_value = nullcontext()
    tracker = ProjectDispatchTracker()

    def submit(**kwargs):
        final = kwargs["before_dispatch"]()
        with kwargs["dispatch_guard"](final):
            pass
        try:
            assert client._signed_publications_active == 1
            raise CloudPrintError("fixture_http_failure")
        finally:
            held = threading.Event()
            release = threading.Event()

            def hold():
                with client._signing_lock:
                    held.set()
                    release.wait(2)

            holder = threading.Thread(target=hold)
            holder.start()
            assert held.wait(1)
            finished = threading.Event()

            def settle():
                kwargs["settle_dispatch"]()
                finished.set()

            worker = threading.Thread(target=settle)
            worker.start()
            assert finished.wait(0.4)
            assert client._signed_publications_active == 0
            release.set()
            holder.join()
            worker.join()

    with (
        patch("pybambu.project_jobs.submit_cloud_print", side_effect=submit) as sender,
        patch("pybambu.cloud_print.http_proof", return_value={}),
        patch("pybambu.project_gcode.validate_project_gcode"),
    ):
        data = {
            "file_path": str(source),
            "route": "cloud",
            "print": True,
            "use_ams": True,
            "ams_mapping": "3",
            "handy_os_version": "14",
        }
        result = run_project_job(
            client, lambda _: True, data, ProjectAuthority(), tracker
        )
        assert result["print_outcome"] == "unknown" and result["reload_required"]
        assert tracker.blocked()
        again = run_project_job(
            client, lambda _: True, data, ProjectAuthority(), tracker
        )
        assert again["print_outcome"] == "not_sent" and sender.call_count == 1
        client.publish_with_receipt.assert_not_called()


def test_cloud_task_is_not_posted_if_account_rotated_during_upload(tmp_path):
    import threading

    source = tmp_path / "part.3mf"
    write_project(source)
    client = client_with_reports(good_report(), good_report())
    client._serial = "TEST"
    client.collect_project_preflight.side_effect = [
        SimpleNamespace(raw=good_report(), writer_generation=7, generation=(1, 1))
        for _ in range(2)
    ]
    client._config = {"signing_path": str(tmp_path), "auth_token": "old"}
    client._account_token_generation = 1
    client._signing_lock = threading.RLock()
    client._signing_shutdown = False
    client.signed_controls_enabled = True
    client.command_signer.configured = True
    client.project_preflight_guard.return_value = nullcontext()
    task_posts = []

    def upload_then_rotate(**kwargs):
        client._config["auth_token"] = "new"
        client._account_token_generation = 2
        final = kwargs["before_dispatch"]()
        with kwargs["dispatch_guard"](final):
            task_posts.append("POST")

    with (
        patch(
            "pybambu.project_jobs.submit_cloud_print", side_effect=upload_then_rotate
        ),
        patch("pybambu.cloud_print.http_proof", return_value={}),
        patch("pybambu.project_gcode.validate_project_gcode"),
    ):
        data = {
            "file_path": str(source),
            "route": "cloud",
            "print": True,
            "use_ams": True,
            "ams_mapping": "3",
            "handy_os_version": "14",
        }
        result = run_project_job(
            client, lambda _: True, data, ProjectAuthority(), ProjectDispatchTracker()
        )
    assert not task_posts and result["print_outcome"] == "not_sent"


def test_cloud_task_checks_durable_generation_after_upload(tmp_path):
    import threading
    import time

    from pybambu.account_refresh import AccountCredentials
    from pybambu.account_store import AccountStore

    storage = tmp_path / ".storage"
    directory = storage / "bambu_lab_signing" / "TEST"
    directory.mkdir(parents=True)
    store = AccountStore(storage, "global", "u_123")
    store.establish(AccountCredentials("old", "refresh"), time.time() + 600, None)
    source = tmp_path / "part.3mf"
    write_project(source)
    client = client_with_reports(good_report(), good_report())
    client._serial = "TEST"
    client.collect_project_preflight.side_effect = [
        SimpleNamespace(raw=good_report(), writer_generation=7, generation=(1, 1))
        for _ in range(2)
    ]
    client._config = {
        "signing_path": str(directory),
        "auth_token": "old",
        "username": "u_123",
        "region": "Other",
        "account_store_id": store.identity,
    }
    client._account_token_generation = 0
    client._signing_lock = threading.RLock()
    client._signing_shutdown = False
    client.signed_controls_enabled = True
    client.cloud_account_authorized = True
    client.command_signer.configured = True
    client.project_preflight_guard.return_value = nullcontext()
    posts = []

    def rotate_after_upload(**kwargs):
        store.establish(
            AccountCredentials("new", "new-refresh"), time.time() + 600, None
        )
        final = kwargs["before_dispatch"]()
        with kwargs["dispatch_guard"](final):
            posts.append(1)

    with (
        patch(
            "pybambu.project_jobs.submit_cloud_print", side_effect=rotate_after_upload
        ),
        patch("pybambu.cloud_print.http_proof", return_value={}),
        patch("pybambu.project_gcode.validate_project_gcode"),
    ):
        result = run_project_job(
            client,
            lambda _: True,
            {
                "file_path": str(source),
                "route": "cloud",
                "print": True,
                "use_ams": True,
                "ams_mapping": "3",
                "handy_os_version": "14",
            },
            ProjectAuthority(),
            ProjectDispatchTracker(),
        )
    assert not posts and result["print_outcome"] == "not_sent"
