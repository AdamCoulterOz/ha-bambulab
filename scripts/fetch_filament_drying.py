"""Write the AMS drying settings of Bambu's own filament profiles to pybambu/filament_drying.json.

The profiles are the ones Bambu Studio ships (resources/profiles/BBL/filament). Each holds
the drying temperature and time Bambu recommends for every AMS type, separately for an
idle printer and while printing, plus the temperature the filament softens at.

    python3 scripts/fetch_filament_drying.py                 # download Bambu Studio's profiles
    python3 scripts/fetch_filament_drying.py /path/to/BambuStudio   # or use a local checkout
"""

from __future__ import annotations

import io
import json
import sys
import tarfile
import urllib.request
from pathlib import Path

ARCHIVE = "https://codeload.github.com/bambulab/BambuStudio/tar.gz/refs/heads/master"
PROFILES = "resources/profiles/BBL/filament/"
OUTPUT = (
    Path(__file__).resolve().parent.parent
    / "custom_components/bambu_lab/pybambu/filament_drying.json"
)
FIELDS = {
    "filament_dev_ams_drying_temperature": "temperature",
    "filament_dev_ams_drying_time": "time",
    "filament_dev_drying_softening_temperature": "softening_temperature",
}


def load_profiles(source: str | None) -> dict[str, dict]:
    profiles = {}
    if source:
        for path in (Path(source) / PROFILES).glob("*.json"):
            profile = json.loads(path.read_text(encoding="utf-8"))
            profiles[profile.get("name", path.stem)] = profile
        return profiles
    with urllib.request.urlopen(ARCHIVE, timeout=120) as response:
        archive = tarfile.open(fileobj=io.BytesIO(response.read()), mode="r:gz")
    for member in archive.getmembers():
        name = member.name.split("/", 1)[-1]
        if member.isfile() and name.startswith(PROFILES) and name.endswith(".json"):
            profile = json.load(archive.extractfile(member))
            profiles[profile.get("name", name)] = profile
    return profiles


def resolve(profiles: dict[str, dict], name: str, field: str):
    seen = set()
    while name and name not in seen:
        seen.add(name)
        profile = profiles.get(name) or {}
        if field in profile:
            return profile[field]
        name = profile.get("inherits")
    return None


def numbers(values) -> list[float | int] | None:
    try:
        result = [float(value) for value in values]
    except TypeError, ValueError:
        return None
    return [int(value) if value.is_integer() else value for value in result]


def main() -> None:
    profiles = load_profiles(sys.argv[1] if len(sys.argv) > 1 else None)
    presets = {}
    for name, profile in profiles.items():
        filament_id = profile.get("filament_id")
        # One profile per filament: the base one, not its per-printer copies.
        if not filament_id or (" @" in name and " @base" not in name):
            continue
        preset = {}
        for field, key in FIELDS.items():
            value = resolve(profiles, name, field)
            value = numbers(value) if isinstance(value, list) else None
            if value:
                preset[key] = value
        # A first value of 0 means the profile has no drying settings (Bambu Studio's rule).
        if preset.get("temperature", [0])[0] > 0 and preset.get("time", [0])[0] > 0:
            presets[filament_id] = preset
    OUTPUT.write_text(json.dumps(dict(sorted(presets.items())), indent=1) + "\n")
    print(f"Wrote drying settings for {len(presets)} filaments to {OUTPUT}")


if __name__ == "__main__":
    main()
