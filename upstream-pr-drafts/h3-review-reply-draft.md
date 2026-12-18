Thanks, you're right on all three. I've replaced the change with a much smaller one:

- **Out of the client.** `bambu_client.py` is untouched now. Everything is read in `AMSList.print_update` / `AMSInstance`, next to the existing drying fields.
- **No lock.** Gone, along with the epoch, the retained-message check and the snapshot sensor. I dropped the snapshot entirely: it was over-built for what it gave.
- **AMS 3H, and no model names.** Whether an AMS can dry is now read from what it reports, following Bambu Studio's `DevAms::SupportDrying`: the AMS 2 Pro and AMS HT types (`info` & 0xF = 3, 4) always can, and a rack AMS can when it reports a zone with two `zone_slots` (the H3C's AMS 3H zone 0 is `[5, 7]`; the P3C's AMS 3P has one 7-slot zone, so it doesn't). Before a unit has reported its type, the existing `AMS_DRYING_MODELS` list is the fallback. The drying sensors and the drying action use this instead of model names, so an AMS that reports a drying zone in future is picked up without a code change.
- **New, small:** a diagnostic "Drying blocked by" sensor per drying AMS, from `dry_sf_reason`, with Bambu Studio's `CannotDryReason` codes (for example "Not enough power"). The X2D fixture already has `[1]` on its AMS 2 Pro.

On the AMS 3P drying add-on: in Bambu Studio it isn't part of the AMS report at all. It's a separate dryer module in `print.device.ht` (`temp_cur`, `remain_time`, `state`, `forbid_reason`, ...), bound to the AMS 3P on the P3C (slots 2 and 4), and drying it sends `is_ht: 1`. We don't have a real report from one, so I've left it out rather than guess. It could be a follow-up once someone has the add-on.

One thing I noticed but didn't change: Bambu Studio's dryer specs allow up to 85 °C on the AMS 3H, while the drying action here caps it at 65 °C (`test_start_filament_drying_rejects_excessive_temp_for_ams_3h`). Happy to change that separately if you think the 65 °C cap is wrong.

Tests: new `tests/pybambu/test_ams_can_dry.py` uses the existing X2D, H3C, P3C and A2L payloads (the A2L's AMS Lite also sends `dry_sf_reason`, which is why field presence alone isn't used). Full suite and `lint_changed_lines.py` pass.
