# Cloud print history action

`bambu_lab.cloud_print_history` reads one recent account task page and returns
only records whose `deviceId` matches the printer chosen as `device_id`.
Results contain selected task fields, never camera or thumbnail addresses.
The response includes the page size, reported account-wide total when present,
retrieval time and cache indicator. The source page is account-wide, so a
printer with older jobs can have more history than the returned subset.

The installed action supports bounded `offset` and `limit` inputs (default
0 and 50; maximum 100 rows), account-page continuation and completeness
metadata. Rows are filtered to the selected printer after the account page is
read, so an empty filtered page does not by itself establish the end. Each
page is cached separately for 60 seconds; requests share an account lifecycle
and server rate-limit responses are honored. The pages are not an atomic
snapshot. Normal API reads at offsets 0 and 1 with limit 1 each returned one owned-printer record.

The installed `bambu_lab.cloud_history_thumbnail` action selects
an exact entry and owned task and saving a validated image to an allowed new
file. It returns file metadata, not a signed URL, and does not overwrite an
existing file. One normal API read produced an 8,633-byte thumbnail, independently read back and hash checked before the unique output was removed. Existing latest-task
cover-image behavior remains separate.

## Completed-job reference reprint

`bambu_lab.cloud_reprint_completed_job` is an installed action. Choose the cloud-linked printer as `device_id` and supply a successful owned `task_id`, `handy_os_version` and `confirm_original_job_reference: true`. It requests the original provider job reference for the same printer, without reslicing. It does not inspect the original G-code bytes or establish byte identity; results identify `provider_completed_job_reference`. An unavailable or ambiguous original reference requires the original sliced file.

If historical slot assignments conflict, `current_mapping` can supply one row per used original filament, for example:

```yaml
current_mapping:
  - filamentId: 1
    ams: 1
    amsId: 0
    slotId: 1
```

The numeric row identifies a current slot, not a nozzle. The original job determines the nozzle, and the integration checks fresh printer identity, model, nozzle, material, mapping, idle and error evidence before the one cloud task handoff. Confirm that the bed and physical materials are ready. Current selection alone does not verify hardware. No second MQTT print or automatic retry is sent; inspect history and printer state after an uncertain handoff. The ordinary file route still inspects the selected file. This action has not been live print-qualified. External-spool selections are checked against the exact emitted slot and fresh external-slot telemetry.
