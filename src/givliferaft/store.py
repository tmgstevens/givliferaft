"""
File-based raw data store.

Keeps fetched API responses on disk so the fetch and process phases are
fully decoupled. Re-running process never hits the APIs again.

Layout:
    data/
        givenergy/
            2023-12-13.json   ← list of raw data-point dicts from GivEnergy API
            2023-12-14.json
            ...
        octopus/
            import_rates.json ← list of {valid_from, valid_to, value_inc_vat} dicts
            export_rates.json
"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

_DATA_DIR = Path("data")
_GE_DIR = _DATA_DIR / "givenergy"
_OCT_DIR = _DATA_DIR / "octopus"


# ------------------------------------------------------------------
# GivEnergy
# ------------------------------------------------------------------

def givenergy_path(day: date) -> Path:
    return _GE_DIR / f"{day.isoformat()}.json"


def givenergy_exists(day: date) -> bool:
    return givenergy_path(day).exists()


def save_givenergy(day: date, points: list[dict]) -> None:
    _GE_DIR.mkdir(parents=True, exist_ok=True)
    givenergy_path(day).write_text(json.dumps(points))


def load_givenergy(day: date) -> list[dict]:
    return json.loads(givenergy_path(day).read_text())


def givenergy_dates_fetched() -> set[date]:
    if not _GE_DIR.exists():
        return set()
    return {date.fromisoformat(p.stem) for p in _GE_DIR.glob("*.json")}


# ------------------------------------------------------------------
# Octopus
# ------------------------------------------------------------------

def save_octopus_rates(kind: str, rates: list[dict]) -> None:
    """kind: 'import' or 'export'"""
    _OCT_DIR.mkdir(parents=True, exist_ok=True)
    (_OCT_DIR / f"{kind}_rates.json").write_text(json.dumps(rates))


def load_octopus_rates(kind: str) -> list[dict]:
    path = _OCT_DIR / f"{kind}_rates.json"
    if not path.exists():
        return []
    return json.loads(path.read_text())


def octopus_rates_exist(kind: str) -> bool:
    return (_OCT_DIR / f"{kind}_rates.json").exists()
