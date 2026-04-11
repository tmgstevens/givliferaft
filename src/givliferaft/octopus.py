"""
Octopus Energy API client.

Phase 1 (fetch): downloads all Agile rates for the backfill period and saves to disk.
Phase 2 (process): converts saved rates to VM Samples with correct entity_ids.

Rates are fetched per tariff agreement (bulk, not per day) to minimise API calls.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import NamedTuple

import httpx
from tenacity import retry, stop_after_attempt, wait_exponential

from givliferaft.victoriametrics import Sample

log = logging.getLogger(__name__)

_BASE_URL = "https://api.octopus.energy"


class _Agreement(NamedTuple):
    tariff_code: str
    valid_from: datetime
    valid_to: datetime | None


class OctopusClient:
    def __init__(
        self,
        api_key: str,
        account_number: str,
        import_mpan: str,
        export_mpan: str,
        meter_serial: str,
    ) -> None:
        self._account = account_number
        self._import_mpan = import_mpan
        self._export_mpan = export_mpan
        self._meter_serial = meter_serial.lower()
        self._client = httpx.Client(
            base_url=_BASE_URL,
            auth=(api_key, ""),
            timeout=60,
        )
        self._import_agreements: list[_Agreement] | None = None
        self._export_agreements: list[_Agreement] | None = None

    # ------------------------------------------------------------------
    # Phase 1: bulk fetch for the full date range
    # ------------------------------------------------------------------

    def fetch_all_import_rates(self, start: date, end: date) -> list[dict]:
        """Fetch all import rate windows covering start→end. Save with store.save_octopus_rates()."""
        return self._fetch_all_rates(start, end, self._import_agreements_())

    def fetch_all_export_rates(self, start: date, end: date) -> list[dict]:
        """Fetch all export rate windows covering start→end."""
        return self._fetch_all_rates(start, end, self._export_agreements_())

    def _fetch_all_rates(
        self, start: date, end: date, agreements: list[_Agreement]
    ) -> list[dict]:
        """Fetch rates for each Agile tariff agreement that overlaps the date range.

        Multiple agreements with the same tariff code (e.g. renewed annually) are
        merged into a single fetch covering the full combined period, to avoid the
        deduplication bug that truncates coverage to only the first agreement window.
        """
        range_from = datetime(start.year, start.month, start.day, tzinfo=timezone.utc) - timedelta(hours=1)
        range_to = datetime(end.year, end.month, end.day, tzinfo=timezone.utc) + timedelta(hours=25)

        # Merge all agreements per tariff code into a single (earliest_from, latest_to)
        tariff_ranges: dict[str, tuple[datetime, datetime]] = {}
        for agr in agreements:
            if not _is_agile(agr.tariff_code):
                continue
            agr_end = agr.valid_to or range_to
            if agr.valid_from >= range_to or agr_end <= range_from:
                continue
            if agr.tariff_code not in tariff_ranges:
                tariff_ranges[agr.tariff_code] = (agr.valid_from, agr_end)
            else:
                existing_from, existing_to = tariff_ranges[agr.tariff_code]
                tariff_ranges[agr.tariff_code] = (
                    min(existing_from, agr.valid_from),
                    max(existing_to, agr_end),
                )

        all_rates: list[dict] = []
        for tariff_code, (earliest_from, latest_to) in tariff_ranges.items():
            fetch_from = max(range_from, earliest_from)
            fetch_to = min(range_to, latest_to)
            log.info(
                "Fetching %s rates %s → %s",
                tariff_code,
                fetch_from.date(),
                fetch_to.date(),
            )
            rates = self._fetch_rates_range(tariff_code, fetch_from, fetch_to)
            all_rates.extend(rates)

        return all_rates

    # ------------------------------------------------------------------
    # Phase 2: convert saved rates to VM Samples
    # ------------------------------------------------------------------

    def import_entity_id(self) -> str:
        return (
            f"octopus_energy_electricity_{self._meter_serial}"
            f"_{self._import_mpan}_current_rate"
        )

    def export_entity_id(self) -> str:
        return (
            f"octopus_energy_electricity_{self._meter_serial}"
            f"_{self._export_mpan}_export_current_rate"
        )

    # ------------------------------------------------------------------
    # Agreement loading
    # ------------------------------------------------------------------

    def _import_agreements_(self) -> list[_Agreement]:
        if self._import_agreements is None:
            self._load_agreements()
        return self._import_agreements  # type: ignore[return-value]

    def _export_agreements_(self) -> list[_Agreement]:
        if self._export_agreements is None:
            self._load_agreements()
        return self._export_agreements  # type: ignore[return-value]

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, max=30))
    def _load_agreements(self) -> None:
        resp = self._client.get(f"/v1/accounts/{self._account}/")
        resp.raise_for_status()
        data = resp.json()

        import_agrs: list[_Agreement] = []
        export_agrs: list[_Agreement] = []

        for prop in data.get("properties", []):
            for ep in prop.get("electricity_meter_points", []):
                is_export = ep.get("is_export", False)
                for a in ep.get("agreements", []):
                    agr = _Agreement(
                        tariff_code=a["tariff_code"],
                        valid_from=_parse_dt(a["valid_from"]),
                        valid_to=_parse_dt(a["valid_to"]) if a.get("valid_to") else None,
                    )
                    if is_export:
                        export_agrs.append(agr)
                    else:
                        import_agrs.append(agr)

        self._import_agreements = sorted(import_agrs, key=lambda a: a.valid_from)
        self._export_agreements = sorted(export_agrs, key=lambda a: a.valid_from)
        log.debug(
            "Loaded %d import and %d export agreements",
            len(self._import_agreements),
            len(self._export_agreements),
        )

    # ------------------------------------------------------------------
    # Rate fetching (internal)
    # ------------------------------------------------------------------

    @retry(stop=stop_after_attempt(5), wait=wait_exponential(multiplier=1, max=60))
    def _fetch_rates_range(
        self, tariff_code: str, period_from: datetime, period_to: datetime
    ) -> list[dict]:
        product_code = _tariff_to_product(tariff_code)
        url = (
            f"/v1/products/{product_code}/electricity-tariffs"
            f"/{tariff_code}/standard-unit-rates/"
        )
        params = {
            "period_from": period_from.isoformat(),
            "period_to": period_to.isoformat(),
            "page_size": 1500,
        }
        results: list[dict] = []
        next_url: str | None = url
        first = True
        while next_url:
            # Only pass params on the first request — the 'next' URL from Octopus
            # already contains all query params. Passing params={} to httpx would
            # strip the existing query string from the absolute URL.
            resp = self._client.get(next_url, params=params if first else None)
            first = False
            resp.raise_for_status()
            body = resp.json()
            results.extend(body.get("results", []))
            next_url = body.get("next")
        log.debug("Octopus: fetched %d rate windows for %s", len(results), tariff_code)
        return results

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> OctopusClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


# ------------------------------------------------------------------
# Phase 2 helpers — called by process step with saved rate dicts
# ------------------------------------------------------------------

def rates_to_samples(rates: list[dict], entity_id: str) -> list[Sample]:
    """
    Convert saved rate dicts to VM Samples at 5-min resolution.
    Rates are pence/kWh in the API; stored as GBP/kWh in VM (÷100).
    """
    samples: list[Sample] = []
    for r in rates:
        valid_from = _parse_dt(r["valid_from"])
        valid_to = _parse_dt(r["valid_to"])
        gbp_per_kwh = float(r["value_inc_vat"]) / 100.0
        t = valid_from
        while t < valid_to:
            samples.append(
                Sample("GBP/kWh_value", entity_id, gbp_per_kwh, int(t.timestamp() * 1000))
            )
            t += timedelta(minutes=5)
    return samples


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------

def _is_agile(tariff_code: str) -> bool:
    return "AGILE" in tariff_code.upper()


def _tariff_to_product(tariff_code: str) -> str:
    parts = tariff_code.split("-")
    return "-".join(parts[2:-1])


def _parse_dt(s: str) -> datetime:
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)
