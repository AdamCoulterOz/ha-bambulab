## What this changes

Uses Bambu's own recommended drying settings for the filament loaded in an AMS.

- Bambu's filament profiles (the ones Bambu Studio ships) hold a drying temperature and time for each AMS type, for an idle printer and while printing. A new script, `scripts/fetch_filament_drying.py`, writes them to `pybambu/filament_drying.json` (89 filaments today). Like `filaments.json`, the file is bundled and refreshed by re-running the script, so nothing is fetched at runtime.
- `AMSInstance.recommended_drying(printing)` looks up the loaded spools by filament id, for this AMS's type, using the same column layout as Bambu Studio (`DevUtilBackend.cpp`). With different filaments loaded it uses the lowest temperature and the longest time, capped at the AMS's own limit.
- The AMS "Drying" sensor shows them as attributes: `recommended_temperature` / `recommended_duration` (idle) and `recommended_printing_temperature` / `recommended_printing_duration`.
- The `start_filament_drying` action's temperature and duration are now optional. Left out, they come from the recommendation (the printing one while a print is running). If no loaded spool has a recommendation, the action asks for both.

Builds on #2524 (it uses that PR's AMS type and drying limits), so this branch contains #2524's commits until that merges.

## Tested on

- **Printer(s):** none for this exact change. Unit tests only.
- **Firmware:** n/a
- **AMS / accessories (if relevant):** AMS 2 Pro and AMS HT payloads (X2D fixture)
- **Connection:** n/a

## Evidence

- `tests/pybambu/test_ams_can_dry.py`: recommendations from the bundled profiles for the X2D's AMS 2 Pro (PLA + PETG HF mixed: lowest temperature, longest time, 65 °C cap) and AMS HT (ABS, its own column); unknown filaments ignored; every bundled preset has all 8 values.
- `tests/test_filament_drying.py`: the action uses the recommendation when temperature/duration are left out, the printing one while printing, and asks for values when there's none.

## Checklist

- [x] Tests added or updated for this change (or explained below why not)
- [x] `python -m pytest tests` passes locally
- [x] `python scripts/lint_changed_lines.py` is clean
- [ ] New user-facing strings are added to `translations/en.json`: none added (service field text is in services.yaml)
- [x] Docs updated, or no doc change needed

## Notes for the reviewer

- The profiles also list `filament_dev_ams_drying_ams_limitations` and a softening temperature. I've left both out because I'm not sure what the limitations list means, and I'd rather not guess.
- Claude (an AI coding agent) wrote most of this change. I've reviewed it and I stand behind it.
