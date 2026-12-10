"""One bounded upload and optional signed project dispatch."""

from __future__ import annotations

import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path

from .cloud_print import CloudPrintError, submit_cloud_print
from .const import LOGGER
from .project_inspection import (
    ProjectInspectionError,
    checked_project_snapshot,
    inspect_project,
    normalize_mapping,
    validate_preflight,
)
from .project_transfer import ProjectTransferError, upload_verified_project
from .utils import build_print_project_file_command

PROJECT_AUTHORITIES = "bambu_lab_project_authorities"


class ProjectDispatchTracker:
    """Hold subsequent project dispatches until this job is observed finishing."""

    def __init__(self):
        self._lock = threading.Lock()
        self._pending = None

    def blocked(self) -> bool:
        with self._lock:
            return self._pending is not None

    def requires_recovery(self) -> bool:
        with self._lock:
            return self._pending is not None and self._pending["unknown"]

    def arm(self, expected_name: str, generation=None, allow_during_handoff=False):
        if not isinstance(expected_name, str) or not expected_name:
            raise ProjectInspectionError("project job identity is unavailable")
        with self._lock:
            if self._pending is not None:
                raise ProjectInspectionError(
                    "a previous project dispatch awaits confirmation"
                )
            token = object()
            self._pending = {
                "token": token,
                "name": expected_name,
                "sent_at": None,
                "generation": generation,
                "armed_at": time.monotonic(),
                "allow_early": allow_during_handoff,
                "buffer": [],
                "overflow": False,
                "identity": False,
                "active": False,
                "last_at": None,
                "unknown": False,
                "reference": expected_name.startswith("reference:"),
                "task_id": None,
            }
            return token

    def handed_off(self, token):
        with self._lock:
            if self._pending is not None and self._pending["token"] is token:
                pending = self._pending
                pending["sent_at"] = (
                    pending["armed_at"] if pending["allow_early"] else time.monotonic()
                )
                if not pending["overflow"]:
                    if not pending["reference"]:
                        for name, state, generation, received_at, task_id in pending[
                            "buffer"
                        ]:
                            self._apply(
                                pending, name, state, generation, received_at, task_id
                            )
                            if self._pending is None:
                                break
                        pending["buffer"].clear()

    def bind_reference_task(self, token, task_id):
        """Correlate only fresh telemetry reporting the returned cloud task ID."""
        if not isinstance(task_id, str) or not task_id.isdecimal():
            raise ValueError("invalid task identity")
        with self._lock:
            pending = self._pending
            if (
                pending is None
                or pending["token"] is not token
                or not pending["reference"]
                or pending["unknown"]
            ):
                raise ValueError("reference hold unavailable")
            pending["task_id"] = task_id
            if not pending["overflow"]:
                for name, state, generation, received_at, observed_id in pending[
                    "buffer"
                ]:
                    self._apply(
                        pending, name, state, generation, received_at, observed_id
                    )
                    if self._pending is None:
                        break
            pending["buffer"].clear()

    def not_sent(self, token):
        with self._lock:
            if self._pending is not None and self._pending["token"] is token:
                self._pending = None

    def uncertain(self, token):
        with self._lock:
            if self._pending is not None and self._pending["token"] is token:
                self._pending["unknown"] = True

    def mark_current_uncertain(self):
        """Keep a request whose caller lost its post-handoff result blocked."""
        with self._lock:
            if self._pending is not None:
                self._pending["unknown"] = True

    def observe(self, report, received_at: float, generation=None):
        """Consume fresh non-retained job deltas in their monitor-session order."""
        if not isinstance(report, dict) and not hasattr(report, "get"):
            return
        name = report.get("subtask_name")
        state = report.get("gcode_state")
        task_id = report.get("task_id")
        if type(task_id) is int:
            task_id = str(task_id)
        if not isinstance(task_id, str) or not task_id.isdecimal():
            task_id = None
        if not isinstance(name, str):
            name = None
        if not isinstance(state, str):
            state = None
        if name is None and state is None and task_id is None:
            return
        with self._lock:
            pending = self._pending
            if pending is None or pending["unknown"]:
                return
            state = state.upper() if state is not None else None
            if pending["sent_at"] is None or (
                pending["reference"] and pending["task_id"] is None
            ):
                if pending["allow_early"] and received_at >= pending["armed_at"]:
                    if len(pending["buffer"]) >= 16:
                        pending["overflow"] = True
                        pending["buffer"].clear()
                    elif not pending["overflow"]:
                        pending["buffer"].append(
                            (name, state, generation, received_at, task_id)
                        )
                return
            if received_at >= pending["sent_at"]:
                self._apply(pending, name, state, generation, received_at, task_id)

    def _apply(self, pending, name, state, generation, received_at, task_id=None):
        if pending["last_at"] is not None and received_at < pending["last_at"]:
            return
        pending["last_at"] = received_at
        if pending["generation"] != generation:
            pending["generation"] = generation
            pending["identity"] = False
            pending["active"] = False
        if pending["reference"]:
            if task_id is None:
                return
            if task_id != pending["task_id"]:
                pending["identity"] = False
                pending["active"] = False
                return
            pending["identity"] = True
        elif name is not None:
            if name != pending["name"]:
                pending["identity"] = False
                pending["active"] = False
                return
            if not pending["identity"]:
                pending["active"] = False
            pending["identity"] = True
        if not pending["identity"] or state is None:
            return
        if state in ("PREPARE", "RUNNING", "PAUSE", "PAUSED"):
            pending["active"] = True
        elif pending["active"] and state in ("FINISH", "FAILED"):
            self._pending = None


class ProjectAuthority:
    """Cancellation and the publication handoff share one synchronization point."""

    def __init__(self, timeout: float = 270.0):
        self.deadline = time.monotonic() + timeout
        self.cancel_event = threading.Event()
        self._lock = threading.Lock()
        self._handoff = False
        self._upload_started = False
        self._upload = None

    def remaining(self) -> float:
        return max(0.0, self.deadline - time.monotonic())

    def cancelled(self) -> bool:
        return self.cancel_event.is_set() or self.remaining() <= 0

    @property
    def handoff_started(self) -> bool:
        with self._lock:
            return self._handoff

    def check(self) -> None:
        if self.cancelled():
            raise ProjectInspectionError("request expired or was cancelled")

    def mark_upload_started(self) -> None:
        with self._lock:
            self.check()
            self._upload_started = True

    def remember_upload(self, receipt: dict) -> None:
        with self._lock:
            self._upload = dict(receipt)

    @contextmanager
    def publication_guard(
        self,
        client=None,
        snapshot=None,
        tracker=None,
        expected_name=None,
        token_holder=None,
        allow_during_handoff=False,
    ):
        """Authorize immediately before enqueue, atomically against revocation."""
        with self._lock:
            self.check()
            ingress_guard = (
                client.project_preflight_guard(snapshot)
                if snapshot is not None
                else nullcontext()
            )
            with ingress_guard:
                self.check()
                token = (
                    tracker.arm(
                        expected_name,
                        snapshot.generation if snapshot is not None else None,
                        allow_during_handoff,
                    )
                    if tracker is not None
                    else None
                )
                if token_holder is not None:
                    token_holder.append(token)
                self._handoff = True
                try:
                    yield
                finally:
                    if tracker is not None:
                        tracker.handed_off(token)

    def cancel(self) -> dict:
        """Revoke a request without blocking the HA event loop indefinitely."""
        self.cancel_event.set()
        if not self._lock.acquire(blocking=False):
            return {
                "status": "failed",
                "print_outcome": "unknown",
                "upload_may_exist": True,
                "reload_required": True,
                "reason": "request expired during a publication boundary",
            }
        try:
            result = {
                "status": "failed",
                "print_outcome": "unknown" if self._handoff else "not_sent",
                "upload_may_exist": self._upload_started,
                "reason": "request expired or was cancelled",
            }
            if self._handoff:
                result["reload_required"] = True
            if self._upload is not None:
                result["upload"] = self._upload
            return result
        finally:
            self._lock.release()


def _boolean(data: dict, name: str, default: bool) -> bool:
    value = data.get(name, default)
    if type(value) is not bool:
        raise ProjectInspectionError(f"{name} must be true or false")
    return value


def _receipt(receipt) -> dict:
    return {
        key: getattr(receipt, key)
        for key in ("url", "name", "storage", "size", "sha256", "md5")
    }


def _wire_mapping(values: tuple[int, ...], dual: bool):
    flat = []
    structured = []
    for value in values:
        flat.append(-1 if dual and value in (254, 255) else value)
        if value < 0:
            structured.append({"ams_id": 255, "slot_id": 255})
        elif value in (254, 255):
            structured.append({"ams_id": value, "slot_id": 0 if dual else value})
        elif value >= 128:
            structured.append({"ams_id": value, "slot_id": 0})
        else:
            unit, slot = divmod(value, 4)
            structured.append({"ams_id": unit, "slot_id": slot})
    return flat, structured


def run_project_job(
    client,
    is_allowed_path,
    data: dict,
    authority: ProjectAuthority,
    tracker: ProjectDispatchTracker | None = None,
) -> dict:
    """Perform a checked upload and optionally request one signed project print.

    This synchronous function must run in an executor. ``status`` describes
    dispatch progress, never physical printer acceptance or completion.
    """
    stage = "validation"
    upload = None
    upload_may_exist = False
    try:
        authority.check()
        requested_print = _boolean(data, "print", False)
        route = data.get("route", "local")
        if route not in ("local", "cloud"):
            raise ProjectInspectionError("unsupported project route")
        if route == "cloud" and not requested_print:
            raise ProjectInspectionError(
                "cloud route requires an explicit print request"
            )
        if requested_print and (tracker is None or tracker.blocked()):
            raise ProjectInspectionError(
                "a previous project dispatch awaits confirmation"
                if tracker
                else "project dispatch tracking is unavailable"
            )
        use_ams = _boolean(data, "use_ams", False)
        options = {
            name: _boolean(data, name, default)
            for name, default in (
                ("timelapse", False),
                ("bed_leveling", True),
                ("flow_cali", True),
                ("vibration_cali", True),
                ("layer_inspect", True),
            )
        }
        plate = data.get("plate", 1)
        if type(plate) is not int or not 1 <= plate <= 100:
            raise ProjectInspectionError("plate must be an integer from 1 to 100")
        if requested_print and route == "local" and not client.signed_controls_ready:
            raise ProjectInspectionError("signed controls are not ready")
        if (
            requested_print
            and route == "cloud"
            and (
                not client.signed_controls_enabled
                or not client.cloud_account_authorized
                or not client.command_signer.configured
            )
        ):
            raise ProjectInspectionError("signed control credentials are not ready")
        with checked_project_snapshot(
            data.get("file_path"), is_allowed_path, authority.cancelled
        ) as snapshot_path:
            stage = "inspection"
            plan = inspect_project(
                snapshot_path,
                plate,
                client._device_type,
                validate_gcode=requested_print,
            )
            if (
                not plan.bed_type
                or len(plan.bed_type) > 64
                or not all(
                    c.isascii() and (c.isalnum() or c == "_") for c in plan.bed_type
                )
            ):
                raise ProjectInspectionError("unsupported plate type")
            mapping = (
                normalize_mapping(plan, use_ams, data.get("ams_mapping"))
                if requested_print
                else None
            )
            authority.check()
            stage = "initial_preflight"
            initial = client.collect_project_preflight(
                timeout=min(15.0, authority.remaining()),
                cancel_event=authority.cancel_event,
            )
            validate_preflight(initial.raw, plan, mapping)
            client.assert_project_preflight_current(initial)
            authority.check()
            if route == "cloud":
                config = dict(client._config)
                account_generation = client._account_token_generation
                config["handy_os_version"] = data.get("handy_os_version")
                directory = Path(config["signing_path"])
                filename = f"ha-{uuid.uuid4().hex}.gcode.3mf"
                title = filename[: -len(".gcode.3mf")]
                flat, structured = _wire_mapping(
                    mapping, len(plan.nozzle_diameters) == 2
                )
                task = {
                    "deviceId": client._serial,
                    "title": title,
                    "bedType": plan.bed_type,
                    "useAms": use_ams,
                    "amsMapping": flat,
                    "amsMapping2": [
                        {"amsId": v["ams_id"], "slotId": v["slot_id"]}
                        for v in structured
                    ],
                    "bedLeveling": options["bed_leveling"],
                    "flowCali": options["flow_cali"],
                    "vibrationCali": options["vibration_cali"],
                    "timelapse": options["timelapse"],
                    "layerInspect": options["layer_inspect"],
                    "filamentSettingIds": [],
                    "amsDetailMapping": [],
                    "nozzleInfos": [],
                    "cover": "",
                }
                if len(plan.nozzle_diameters) == 2:
                    task["nozzleMapping"] = list(plan.filament_nozzles)
                token_holder = []
                stage = "cloud_upload"

                def final_preflight():
                    nonlocal stage
                    authority.check()
                    stage = "final_preflight"
                    final = client.collect_project_preflight(
                        timeout=min(15.0, authority.remaining()),
                        cancel_event=authority.cancel_event,
                    )
                    validate_preflight(final.raw, plan, mapping)
                    if (
                        not client.signed_controls_enabled
                        or not client.cloud_account_authorized
                        or not client.command_signer.configured
                    ):
                        raise ProjectInspectionError(
                            "signed control credentials are not ready"
                        )
                    if config.get("account_store_id"):
                        from .account_store import AccountStore

                        store = AccountStore(
                            directory.parent.parent,
                            "china" if config.get("region") == "China" else "global",
                            config.get("username"),
                        )
                        record = store.read()
                        if (
                            store.identity != config["account_store_id"]
                            or not record
                            or record["refresh_pending"]
                            or record["generation"] != account_generation
                            or record["access_token"] != config.get("auth_token")
                        ):
                            raise ProjectInspectionError(
                                "account session changed during upload"
                            )
                    client.assert_project_preflight_current(final)
                    return final

                @contextmanager
                def cloud_guard(final):
                    nonlocal stage
                    with client._signing_lock:
                        if (
                            client._signing_shutdown
                            or not client.signed_controls_enabled
                            or not client.cloud_account_authorized
                            or not client.command_signer.configured
                        ):
                            raise ProjectInspectionError(
                                "signed control credentials are not ready"
                            )
                        if (
                            client._account_token_generation != account_generation
                            or client._config.get("auth_token")
                            != config.get("auth_token")
                        ):
                            raise ProjectInspectionError(
                                "account session changed during upload"
                            )
                        from .cloud_print import http_proof

                        proof = http_proof(directory)
                        with authority.publication_guard(
                            client, final, tracker, title, token_holder, True
                        ):
                            client._publication_started()
                            stage = "dispatch"
                            yield proof

                def settle_cloud():
                    client._publication_finished()

                try:
                    receipt = submit_cloud_print(
                        config=config,
                        directory=directory,
                        snapshot=snapshot_path,
                        plan=plan,
                        filename=filename,
                        task=task,
                        authority=authority,
                        before_dispatch=final_preflight,
                        dispatch_guard=cloud_guard,
                        settle_dispatch=settle_cloud,
                    )
                except Exception:
                    if token_holder:
                        tracker.uncertain(token_holder[0])
                    raise
                # Task creation is the sole dispatch; printer acceptance remains unconfirmed.
                return {
                    "status": "dispatched",
                    "dispatch": "unconfirmed",
                    "print_outcome": "unconfirmed",
                    "route": "cloud",
                    "project_id": receipt["project_id"],
                    "task_id": receipt["task_id"],
                }
            stage = "upload"
            authority.mark_upload_started()
            upload_may_exist = True
            receipt = upload_verified_project(
                client,
                snapshot_path,
                expected_sha256=plan.sha256,
                timeout=min(120.0, authority.remaining()),
                cancelled=authority.cancelled,
            )
            upload = _receipt(receipt)
            if receipt.sha256 != plan.sha256 or receipt.size != plan.size:
                raise ProjectInspectionError(
                    "uploaded project verification does not match the inspected snapshot"
                )
            authority.remember_upload(upload)
            authority.check()
            if not requested_print:
                return {
                    "status": "uploaded",
                    "upload": upload,
                    "dispatch": "not_requested",
                    "print_outcome": "not_sent",
                }

            stage = "final_preflight"
            final = client.collect_project_preflight(
                timeout=min(15.0, authority.remaining()),
                cancel_event=authority.cancel_event,
            )
            validate_preflight(final.raw, plan, mapping)
            if not client.signed_controls_ready or final.writer_generation is None:
                raise ProjectInspectionError("signed controls are not ready")
            client.assert_project_preflight_current(final)
            authority.check()
            command_data = {
                "filepath": receipt.url,
                "plate": plate,
                "use_ams": use_ams,
                "ams_mapping": ",".join(str(value) for value in mapping),
                **options,
            }
            command = build_print_project_file_command(
                client._device_type, command_data
            )
            project = command["print"]
            dual = len(plan.nozzle_diameters) == 2
            flat, structured = _wire_mapping(mapping, dual)
            project.update(
                {
                    "file": receipt.name,
                    "md5": "from_sd_card",
                    "bed_type": plan.bed_type,
                    "ams_mapping": flat,
                    "ams_mapping2": structured,
                }
            )
            if not receipt.name.endswith(".gcode.3mf"):
                raise ProjectInspectionError("verified project name is invalid")
            project["subtask_name"] = receipt.name[: -len(".gcode.3mf")]
            if dual:
                project["nozzle_mapping"] = list(plan.filament_nozzles)
            stage = "dispatch"
            token_holder = []
            result = client.publish_with_receipt(
                command,
                expected_generation=final.writer_generation,
                timeout=min(5.0, authority.remaining()),
                cancel_event=authority.cancel_event,
                publication_guard=lambda: authority.publication_guard(
                    client, final, tracker, project["subtask_name"], token_holder, True
                ),
            )
            status = result.status
            if status not in ("not_sent", "locally_written", "unknown"):
                raise RuntimeError("invalid publication outcome")
            if token_holder and status == "not_sent":
                tracker.not_sent(token_holder[0])
            elif token_holder and status == "unknown":
                tracker.uncertain(token_holder[0])
            return {
                "status": "dispatched" if status == "locally_written" else "failed",
                "upload": upload,
                "dispatch": status,
                "print_outcome": status,
                "reload_required": bool(result.reload_required),
            }
    except CloudPrintError as error:
        if authority.handoff_started:
            return {
                "status": "failed",
                "print_outcome": "unknown",
                "stage": stage,
                "reason": "cloud dispatch outcome is uncertain",
                "upload_may_exist": True,
                "reload_required": True,
            }
        return {
            "status": "failed",
            "print_outcome": "not_sent",
            "stage": stage,
            "reason": str(error),
            "upload_may_exist": authority._upload_started,
        }
    except ProjectTransferError as error:
        return {
            "status": "failed",
            "print_outcome": "not_sent",
            "stage": error.stage,
            "reason": error.reason,
            "upload_may_exist": error.upload_may_exist,
        }
    except ProjectInspectionError as error:
        result = {
            "status": "failed",
            "print_outcome": "unknown" if authority.handoff_started else "not_sent",
            "stage": stage,
            "reason": str(error),
            "upload_may_exist": upload_may_exist,
        }
        if upload is not None:
            result["upload"] = upload
        return result
    except Exception as error:
        LOGGER.warning("Project job failed at %s (%s)", stage, type(error).__name__)
        result = {
            "status": "failed",
            "print_outcome": "unknown" if stage == "dispatch" else "not_sent",
            "stage": stage,
            "reason": "project operation failed",
            "upload_may_exist": upload_may_exist,
        }
        if upload is not None:
            result["upload"] = upload
        return result
