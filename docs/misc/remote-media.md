# Remote camera and file actions

The installed direct TUTK implementation exposes response-only `bambu_lab.remote_camera_snapshot`, `bambu_lab.remote_list_files`, and `bambu_lab.remote_download_file`. The action names, inputs and outputs remain unchanged. These are explicit remote reads; existing local camera and file transports keep their current behavior.

See [configuration](#configuration), [actions](#actions), and [operation and evidence](#operation-and-evidence).

## Configuration

The cloud-linked printer chosen as `device_id` (or one of its entities as `entity_id`) selects the account and printer. Supply `handy_os_version` for the Handy-compatible client profile. The entry must already have validated application signing credentials enabled; account login alone does not create them. Managed signing setup and optional renewal retain their existing behavior; see [native cloud signing](native-cloud-signing.md).

The operator enables `BAMBU_TUTK_ENABLED=true` and configures `BAMBU_TUTK_OPERATION_LOCK_FILE` as an absolute, pre-created stable regular file shared with cooperating HA and MCP consumers. Grant only required owner/group access. Camera decoding also needs `ffmpeg` in the Home Assistant runtime.

The direct remote path needs no vendor networking binary, separate helper service, URL or bearer-token file. Its UDP/IOTC, DTLS, FEC, AV and file-control modules are packaged ahead of time with the integration. Cryptography uses OS crypto and the camera codec uses local `ffmpeg`. Keep account and signing credentials private.

## Actions

Camera takes `file_path`, an absolute destination allowed by Home Assistant. It returns JPEG metadata, size and SHA-256. List takes `kind` (`model`, `video`, `timelapse`) and optional `storage` (`internal`, `external`, `emmc`, `udisk`, `sdcard`, `usb`, or empty printer default); it returns bounded allowlisted file metadata. Download takes the explicitly selected printer `path` and an allowed absolute destination `file_path`, returning size, SHA-256 and the verified printer-reported MD5. Camera and download create a new file only; existing files are never overwritten. Downloaded files are data, not print authorization.

Snapshots are single JPEGs, bounded to 4 MiB. Downloads are bounded to 16 MiB; lists project at most 4,096 entries. A snapshot is not a continuous video stream.

The installed integration also provides `remote_upload_file`, `remote_delete_file`, `remote_archive_members` and `remote_archive_extract`. Upload uses a bounded local file, targets internal storage and requires explicit consent because printer history can rotate. Delete requires an exact freshly listed selection and explicit confirmation; the list and deletion are not atomic. Archive listing and extraction use a checked bounded download and an exact member, with no overwrite of an existing destination. Extracted members are data only and do not authorize printing. A timeout or interrupted mutation may have changed printer storage: inspect it before a deliberate new attempt. Normal API qualification listed 32 archive members and extracted a 9,084-byte PNG, independently read back and hash checked before removal. Upload and delete have not been live-tested.

## Operation and evidence

Each request verifies account binding and current authority, acquires the shared operation lock and mints one Handy TUTK ticket with application proof. It then attempts an authenticated direct TUTK session. It does not open a per-operation MQTT readiness watcher, send a duplicate prepare command, or automatically remint or replay a request. A successful ticket response does not establish printer readiness.

The request owns its direct networking state. Cancellation and errors settle the connection and other request-owned resources before releasing the lock; cancellation also blocks later file publication. Other applications do not share the lock and can still interfere. An image or checksum does not establish physical print readiness.

The [TUTK wire reference](../protocol/tutk-wire.md) records pinned public protocol sources and synthetic vectors. Independent wire and native crypto oracles, an OpenSSL peer, and isolated tests in the actual Home Assistant image qualify tested implementation paths. The broad Home Assistant signing, project, account, service and direct suite passed 485 tests before later fixes; the final direct and lifecycle combined suite passed 162 tests.

Normal Home Assistant camera, list and download actions succeeded on one selected printer; output bytes were verified and temporary files removed. Later normal API qualification also covered bounded archive listing and extraction. These reads do not establish support on other models or firmware or physical print success.

An entry reload does not reload Python modules already imported by HA; loading updated integration source required a full process restart. The corrected action tracks the actual executor future so request cleanup and the shared lock remain bound to the operation's lifetime.
