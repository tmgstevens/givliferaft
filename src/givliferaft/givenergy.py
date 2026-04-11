"""
GivEnergy Cloud API client.

Phase 1 (fetch): downloads raw data-point dicts and saves to disk.
Phase 2 (process): converts saved dicts to VM Samples.

API docs: https://givenergy.cloud/docs/api/v1
Auth:     Authorization: Bearer {api_key}
Endpoint: GET /v1/inverter/{serial}/data-points/{YYYY-MM-DD}?pageSize=1000
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timezone

import httpx
from tenacity import retry, stop_after_attempt, wait_exponential

from givliferaft.victoriametrics import Sample

log = logging.getLogger(__name__)

_BASE_URL = "https://api.givenergy.cloud/v1"
_BATTERY_CAPACITY_KWH = 9.16


class GivEnergyClient:
    def __init__(self, api_key: str, inverter_serial: str) -> None:
        self._serial = inverter_serial
        self._client = httpx.Client(
            base_url=_BASE_URL,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            timeout=30,
        )

    def fetch_raw(self, day: date) -> list[dict]:
        """Fetch raw data-point dicts for a day. Save these with store.save_givenergy()."""
        return self._fetch_data_points(day)

    @retry(stop=stop_after_attempt(5), wait=wait_exponential(multiplier=1, max=60))
    def _fetch_data_points(self, day: date) -> list[dict]:
        url = f"/inverter/{self._serial}/data-points/{day.isoformat()}"
        results: list[dict] = []
        page = 1
        while True:
            resp = self._client.get(url, params={"page": page, "pageSize": 1000})
            resp.raise_for_status()
            body = resp.json()
            results.extend(body.get("data", []))
            if not body.get("links", {}).get("next"):
                break
            page += 1
        log.debug("GivEnergy: fetched %d points for %s", len(results), day)
        return results

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> GivEnergyClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def points_to_samples(points: list[dict], serial: str) -> list[Sample]:
    """Convert raw GivEnergy data-point dicts to VM Samples. Used in process phase."""
    samples: list[Sample] = []
    for point in points:
        samples.extend(_to_samples(point, serial))
    return samples


def _to_samples(point: dict, serial: str) -> list[Sample]:
    """
    Convert one GivEnergy data-point to VM Samples.

    Writes instantaneous power (W) and cumulative daily energy (kWh).
    Entity_ids match GivTCP naming for seamless continuity with live data.

    Grid power sign: positive = importing, negative = exporting.
    """
    ts_str: str = point.get("time", "")
    if not ts_str:
        return []

    ts_ms = _parse_ts_ms(ts_str)
    p: dict = point.get("power", point)
    t: dict = point.get("today", {})

    # --- Instantaneous power (W) ---
    solar_w:       float = float(p.get("solar", {}).get("power", 0) or 0)
    grid_w:        float = float(p.get("grid", {}).get("power", 0) or 0)
    battery_w:     float = float(p.get("battery", {}).get("power", 0) or 0)
    battery_pct:   float = float(p.get("battery", {}).get("percent", 0) or 0)
    consumption_w: float = float(p.get("consumption", {}).get("power", 0) or 0)

    import_w         = max(0.0, -grid_w)
    export_w         = max(0.0, grid_w)
    batt_charge_w    = max(0.0, -battery_w)
    batt_discharge_w = max(0.0, battery_w)

    grid_to_battery_w  = min(batt_charge_w, import_w) if batt_charge_w > 0 else 0.0
    grid_to_house_w    = max(0.0, import_w - grid_to_battery_w)
    solar_to_battery_w = max(0.0, batt_charge_w - grid_to_battery_w)
    battery_to_house_w = min(batt_discharge_w, consumption_w) if batt_discharge_w > 0 else 0.0
    battery_to_grid_w  = max(0.0, batt_discharge_w - consumption_w)
    solar_to_grid_w    = max(0.0, export_w - battery_to_grid_w)
    solar_to_house_w   = max(0.0, solar_w - solar_to_battery_w - solar_to_grid_w)
    soc_kwh            = battery_pct / 100.0 * _BATTERY_CAPACITY_KWH

    # --- Cumulative daily totals (kWh, reset at local midnight) ---
    today_solar_kwh       = float(t.get("solar", 0) or 0)
    today_import_kwh      = float(t.get("grid", {}).get("import", 0) or 0)
    today_export_kwh      = float(t.get("grid", {}).get("export", 0) or 0)
    today_batt_charge_kwh = float(t.get("battery", {}).get("charge", 0) or 0)
    today_batt_dis_kwh    = float(t.get("battery", {}).get("discharge", 0) or 0)
    today_consumption_kwh = float(t.get("consumption", 0) or 0)
    today_ac_charge_kwh         = float(t.get("ac_charge", 0) or 0)
    today_throughput_kwh        = today_batt_charge_kwh + today_batt_dis_kwh
    today_self_consumption_kwh  = max(0.0, today_solar_kwh - today_export_kwh)

    pfx = f"givtcp_{serial}"

    return [
        # Instantaneous power — entity_ids match GivTCP exactly
        Sample("W_value",   f"{pfx}_pv_power",                 solar_w,             ts_ms),
        Sample("W_value",   f"{pfx}_solar_to_house",           solar_to_house_w,    ts_ms),
        Sample("W_value",   f"{pfx}_solar_to_battery",         solar_to_battery_w,  ts_ms),
        Sample("W_value",   f"{pfx}_solar_to_grid",            solar_to_grid_w,     ts_ms),
        Sample("W_value",   f"{pfx}_grid_to_house",            grid_to_house_w,     ts_ms),
        Sample("W_value",   f"{pfx}_grid_to_battery",          grid_to_battery_w,   ts_ms),
        Sample("W_value",   f"{pfx}_battery_to_house",         battery_to_house_w,  ts_ms),
        Sample("W_value",   f"{pfx}_battery_to_grid",          battery_to_grid_w,   ts_ms),
        Sample("W_value",   f"{pfx}_import_power",             import_w,            ts_ms),
        Sample("W_value",   f"{pfx}_export_power",             export_w,            ts_ms),
        Sample("W_value",   f"{pfx}_grid_power",               grid_w,              ts_ms),
        Sample("W_value",   f"{pfx}_battery_power",            battery_w,           ts_ms),
        Sample("W_value",   f"{pfx}_load_power",               consumption_w,       ts_ms),
        Sample("W_value",   f"{pfx}_self_consumption_power",   solar_to_house_w,    ts_ms),
        Sample("W_value",   f"{pfx}_charge_power",             batt_charge_w,       ts_ms),
        Sample("W_value",   f"{pfx}_discharge_power",          batt_discharge_w,    ts_ms),
        Sample("%_value",   f"{pfx}_soc",                      battery_pct,         ts_ms),
        Sample("kWh_value", f"{pfx}_soc_kwh",                  soc_kwh,             ts_ms),
        # Cumulative daily totals
        Sample("kWh_value", f"{pfx}_day_energy_kwh",                     today_solar_kwh,       ts_ms),
        Sample("kWh_value", f"{pfx}_import_energy_today_kwh",            today_import_kwh,      ts_ms),
        Sample("kWh_value", f"{pfx}_export_energy_today_kwh",            today_export_kwh,      ts_ms),
        Sample("kWh_value", f"{pfx}_battery_charge_energy_today_kwh",    today_batt_charge_kwh, ts_ms),
        Sample("kWh_value", f"{pfx}_battery_discharge_energy_today_kwh", today_batt_dis_kwh,    ts_ms),
        Sample("kWh_value", f"{pfx}_battery_throughput_today_kwh",       today_throughput_kwh,  ts_ms),
        Sample("kWh_value", f"{pfx}_load_energy_today_kwh",              today_consumption_kwh, ts_ms),
        Sample("kWh_value", f"{pfx}_ac_charge_energy_today_kwh",          today_ac_charge_kwh,          ts_ms),
        Sample("kWh_value", f"{pfx}_self_consumption_energy_today_kwh",  today_self_consumption_kwh,   ts_ms),
    ]


def _parse_ts_ms(ts: str) -> int:
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)
