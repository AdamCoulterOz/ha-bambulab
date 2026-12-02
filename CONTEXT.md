# Current context

This repository provides the Bambu Lab Home Assistant integration: printer telemetry, controls, camera, actions and dashboard cards. Availability depends on model, firmware and cloud/LAN mode. [INTERFACE.md](INTERFACE.md) defines integration contracts; [HISTORY.md](HISTORY.md) records major decisions and evidence.

## Signing and print safety

Signed controls are experimental and explicitly enabled for supported A1, X1C and X2D configurations; legacy X1C fan-only consent remains separate. Application signing uses a pinned issuer CA, a matching key and fresh revocation data; device trust is independent. Cloud or local writers can be selected separately from monitoring. Direct credential import and reviewed Handy app-package provisioning are available, with managed renewal and persistent sequence reservations. The independently written changes use the repository MIT license; protocol research remains attributed.

Project upload inspects a bounded immutable 3MF snapshot and verifies internal-storage readback. Optional printing requires signed authority, fresh printer identity, idle and error checks, and appropriate model, nozzle and material mapping. Cloud-file printing sends one task request; uncertain handoffs are held without replay. Completed-job reference reprint is a separately confirmed route which verifies the original provider reference and current safety evidence; it does not claim G-code byte inspection. Ordinary file printing retains its inspection requirements. See [cloud dispatch](docs/misc/cloud-project-dispatch.md).

## Accounts and remote media

A fresh cloud sign-in can retain refresh material in a private account record. Refresh uses an exchange journal and atomic generation updates; uncertain outcomes require reauthentication and are not replayed. A local signed writer remains independent of cloud account availability. Access-only sessions need a fresh sign-in for refresh material. Account inventory and bounded task-history pages are shared per account; owned historical thumbnails and explicit filament-management actions are available. Account-reported stock and printer telemetry are distinct, and RFID matches require unique identity evidence.

Remote camera snapshots, file lists, downloads, bounded archive reads and explicit upload/delete actions use request-scoped direct TUTK networking, a shared operation lock and application proof. Downloads and extracted files do not authorize printing. Upload and delete require explicit consent and may have uncertain outcomes; upload can rotate printer history. See [remote media](docs/misc/remote-media.md) and the [wire reference](docs/protocol/tutk-wire.md).

AMS 2 Pro and HT drying diagnostics expose a coherent report and receipt freshness, not physical sampling time, proof of dryness or a drying recipe. Adaptive drying is not a native integration feature. Shared Lovelace resources and signing repairs follow entry lifecycle boundaries.

## Print queue

The printer service's per-printer print queue appears on each printer device as a status sensor and command buttons. The queue, its setup notifications and every print decision stay in that service; this integration holds only the latest published snapshot and fires command events. A to-do list and a sensor show every printer's queue together. See [INTERFACE.md](INTERFACE.md#print-queue-entities).

## Evidence and constraints

Private HA qualification included normal camera, list, download, history, thumbnail and archive reads on one printer; a fresh account sign-in captured refresh material. A limited A1 fan test observed matching telemetry on both signed writer routes. These results do not establish universal firmware support, live automatic account refresh, cloud print or reprint, catalogue writes, remote mutations, cover processing, heat or motion execution. Source suites and focused regression results are recorded in [HISTORY.md](HISTORY.md). Keep credentials, ticket material and operator runtime state private; telemetry and file reads do not authorize physical action.
