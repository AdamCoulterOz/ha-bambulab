# Filament Manager actions

The `bambu_lab.filament_manager` action uses the Bambu account attached to the
specified Home Assistant `entry_id`. It returns an operation, status and a
bounded account response. Use the account inventory entities to inspect saved
reel IDs and quantities. The caller chooses each write explicitly. AMS sync
does not infer missing spools or slots from incomplete printer telemetry.

The `operation` and `payload` fields accept these forms:

| Operation | Payload |
| --- | --- |
| `config` | `{}` reads the available filament catalogue. |
| `pending` | Optional `devId` and `amsSn` filters read pending spool matches. |
| `create` | Filament attributes including `filamentName`, `filamentId`, `filamentType`, `filamentVendor`, `color`, `totalNetWeight` and `createType`. The server returns no new ID, so inspect inventory after refresh. |
| `update` | The exact numeric `id`, `filamentName` and explicit attributes to change. |
| `delete` | `{"ids": [42]}`. Every ID is explicit. |
| `bind` | `{"devId": "PRINTER_SERIAL", "mapping": {"amsId": 0, "amsSn": "AMS_SERIAL", "amsType": 3, "slotId": "0", "spoolId": 42, "rfid": "32_HEX_SPOOL_UUID"}}`. Use `null` for `rfid` when the selected reel has no RFID. |
| `unbind` | `{"devId": "PRINTER_SERIAL", "mapping": {"amsId": 0, "amsSn": "AMS_SERIAL", "amsType": 3, "slotId": "0"}}`. This explicitly clears the selected cloud slot mapping. |
| `sync_mappings` | `{"devId": "PRINTER_SERIAL", "mappings": [MAPPING]}`. Each mapping includes the same fields as `bind` or `unbind`, plus `operation` set explicitly to `bind` or `unbind`. The result reports each returned slot code. |
| `sync_ams` | `{"devId": "PRINTER_SERIAL", "items": [ITEM]}` using the complete item described below. |
| `resolve_pending` | `{"action": "accept", "spoolId": 42}`. Actions are `accept`, `create_new`, and `link_other`. For `link_other`, include the selected `targetSpoolId`. |

For `sync_ams`, each item requires `RFID` (the 32-digit spool UUID), `amsId`,
`amsSn`, `amsType`, `slotId`, `color`, `colorType`, `colors`, `filamentId`,
`filamentName`, `filamentType`, `filamentVendor`, `isSupport`, `netWeight`,
`totalNetWeight`, `note` and `trayIdName`. Provide values from a complete
current observation or an explicit user selection. For an existing spool include
the selected `spoolId`, which is used to verify the result. To explicitly
create a new spool, set `createNew: true` and omit `spoolId`. Do not send an
unidentified or empty slot as a spool.

The response status `accepted` means the server returned a documented success
form. `rejected` means the returned application or slot code indicates failure.
`partial` means some slot mappings succeeded and others failed.
`unknown` means the result did not establish the outcome. Check the account
inventory before deliberately retrying an uncertain operation. HTTP or transport
failures are returned as Home Assistant errors. For a transport failure after a
write, the error reports the outcome as uncertain.
