"""Every committed zone-content file (data/raids/content/**/*.json) parses and has the shape
scripts/dev/apply_zone_content.py loads. Passes when the directory is empty or absent.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CONTENT_DIR = REPO / "data" / "raids" / "content"


def _load_script():
    key = "_dev_apply_zone_content"
    if key in sys.modules:
        return sys.modules[key]
    spec = importlib.util.spec_from_file_location(key, REPO / "scripts" / "dev" / "apply_zone_content.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    spec.loader.exec_module(module)
    return module


loader = _load_script()


def test_every_content_file_matches_the_shape():
    problems: list[str] = []
    for path in loader.collect_files(CONTENT_DIR):
        rel = path.relative_to(REPO).as_posix()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            problems.append(f"{rel}: not valid JSON ({exc})")
            continue
        problems += [f"{rel}: {err}" for err in loader.validate_content(data)]
    assert not problems, "\n".join(problems)


def test_missing_directory_has_no_files(tmp_path):
    assert loader.collect_files(tmp_path / "absent") == []
    assert loader.collect_files(tmp_path) == []


# The validator itself: a valid sample passes and each rule catches its case.

_VALID = {
    "zone_name": "Vexing Spire",
    "overview_md": "Clear the courtyard first.",
    "sources": ["https://example.invalid/zone"],
    "dungeon": True,
    "encounters": [
        {
            "primary_mob": "Zelka",
            "other_mobs": ["Morrun"],
            "stage": None,
            "wiki_url": "https://example.invalid/zelka",
            "strategy_md": "Burn.",
            "sources": ["https://example.invalid/zelka"],
            "name_confidence": "parse",
        },
        {"primary_mob": "Gorvath", "other_mobs": [], "stage": "Wing 2", "sources": [], "name_confidence": "wiki"},
    ],
}


def _variant(**changes) -> dict:
    data = json.loads(json.dumps(_VALID))
    for key, value in changes.items():
        if key.startswith("enc0_"):
            data["encounters"][0][key.removeprefix("enc0_")] = value
        else:
            data[key] = value
    return data


def test_valid_sample_passes():
    assert loader.validate_content(_VALID) == []
    minimal = _variant()
    del minimal["overview_md"], minimal["dungeon"]
    del minimal["encounters"][0]["wiki_url"], minimal["encounters"][0]["strategy_md"]
    assert loader.validate_content(minimal) == []


def test_validator_catches_each_rule():
    def errors(data) -> str:
        return "\n".join(loader.validate_content(data))

    assert "top level must be an object" in errors([])
    no_name = _variant()
    del no_name["zone_name"]
    assert "missing key 'zone_name'" in errors(no_name)
    no_stage = _variant()
    del no_stage["encounters"][0]["stage"]
    assert "missing key 'stage'" in errors(no_stage)
    assert "unknown key 'overview'" in errors(_variant(overview="x"))
    assert "dungeon: must be true or false" in errors(_variant(dungeon="yes"))
    assert "name_confidence" in errors(_variant(enc0_name_confidence="guess"))
    assert "other_mobs" in errors(_variant(enc0_other_mobs="Morrun"))
    assert "repeats a name" in errors(_variant(enc0_other_mobs=["zelka"]))
    assert "duplicate primary_mob" in errors(_variant(enc0_primary_mob="gorvath"))
    assert "primary_mob: must be a non-empty string" in errors(_variant(enc0_primary_mob=" "))
    assert "strategy_md: must be a string or null" in errors(_variant(enc0_strategy_md=3))
