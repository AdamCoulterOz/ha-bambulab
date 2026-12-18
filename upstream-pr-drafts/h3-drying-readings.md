## What this changes

- **Which AMS can dry is read from what it reports, not from its name.** `AMSInstance.can_dry` follows Bambu Studio's `DevAms::SupportDrying`: the AMS 2 Pro and AMS HT types (`info` & 0xF = 3, 4) always can, and a rack AMS can when it reports a zone holding two `zone_slots` (the AMS 3H on the H3C). Before a unit reports its type, the existing `AMS_DRYING_MODELS` list is used. The "Drying" binary sensor, "Remaining drying time" sensor and the drying action now use it instead of model names.
- **New diagnostic sensor "Drying blocked by"** on each AMS that can dry. It shows why the AMS can't start drying now, from `dry_sf_reason` (Bambu Studio's `CannotDryReason` codes), for example "Not enough power". A rack AMS reports it per zone, so the drying zone's value is used. All current reasons are in the `reasons` attribute.
- `bambu_client.py` is not touched.

The AMS 3P drying add-on is not covered: in Bambu Studio it's a separate dryer module (`print.device.ht`), and we have no real report from one yet.

## Tested on

- **Printer(s):** none for this exact change. Unit tests only, on the repo's existing payloads (X2D, H3C, P3C, A2L).
- **Firmware:** n/a
- **AMS / accessories (if relevant):** AMS 2 Pro, AMS HT, AMS 3H, AMS 3P, AMS Lite payloads
- **Connection:** n/a

## Evidence

`tests/pybambu/test_ams_can_dry.py`:
- X2D: AMS 2 Pro and AMS HT can dry; the AMS 2 Pro's `dry_sf_reason: [1]` reads as "insufficient_power", the AMS HT's `[]` as nothing.
- H3C: the AMS 3H dries in its two-slot zone `[5, 7]`.
- P3C: the AMS 3P (one 7-slot zone) can't dry.
- A2L: the AMS Lite can't dry, even though it sends `dry_sf_reason` and `dry_setting`.
- Before the type is reported, the known drying models are used; unknown reason codes show as "unknown".

`tests/test_p3c_entities.py` and `tests/test_filament_drying.py` were adapted in setup only (a real `AMSInstance`, and `can_dry` on the fake AMS) plus the new error wording.

## Checklist

- [x] Tests added or updated for this change (or explained below why not)
- [x] `python -m pytest tests` passes locally
- [x] `python scripts/lint_changed_lines.py` is clean
- [x] New user-facing strings are added to `translations/en.json`
- [x] Docs updated, or no doc change needed

## Notes for the reviewer

- Reworked after review: the snapshot sensor, the lock and all client changes are gone.
- Not changed: the drying action still caps the AMS 3H at 65 °C, while Bambu Studio's dryer specs allow 85 °C. Happy to change that separately.
- English only. Other languages are left to your auto-translation.
- Claude (an AI coding agent) wrote most of this change. I've reviewed it and I stand behind it.
