"""
givliferaft CLI — two-phase backfill pipeline.

Phase 1:  givliferaft fetch   --start 2023-12-13 --end 2025-09-17
          Downloads raw GivEnergy data (one JSON file per day) and Octopus
          rates (one file per meter type) to the data/ directory.
          Re-running skips already-fetched days; safe to resume after failures.

Phase 2:  givliferaft process --start 2023-12-13 --end 2025-09-17
          Reads data/ files, converts to VM samples, writes to VictoriaMetrics.
          Can be re-run freely as entity_ids or logic changes — no API calls.
"""
from __future__ import annotations

import logging
import sys
from datetime import date, timedelta

import click

from givliferaft.config import Config
from givliferaft.givenergy import GivEnergyClient, points_to_samples
from givliferaft.octopus import OctopusClient, rates_to_samples
from givliferaft.victoriametrics import VMWriter
from givliferaft import store

log = logging.getLogger(__name__)

_DATE_FMT = ["%Y-%m-%d"]


def _date_range(start: date, end: date):
    day = start
    while day <= end:
        yield day
        day += timedelta(days=1)


@click.group()
@click.option("--debug", is_flag=True)
def main(debug: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )


# ------------------------------------------------------------------
# Phase 1: fetch
# ------------------------------------------------------------------

@main.command()
@click.option("--start", required=True, type=click.DateTime(_DATE_FMT))
@click.option("--end",   required=True, type=click.DateTime(_DATE_FMT))
def fetch(start: object, end: object) -> None:
    """Phase 1: download raw API data to disk."""
    start_date: date = start.date()  # type: ignore[union-attr]
    end_date: date   = end.date()    # type: ignore[union-attr]
    cfg = Config.from_env()

    days = list(_date_range(start_date, end_date))
    missing = [d for d in days if not store.givenergy_exists(d)]
    already  = len(days) - len(missing)

    click.echo(
        f"GivEnergy: {len(days)} days total, "
        f"{already} already fetched, {len(missing)} to fetch."
    )

    with GivEnergyClient(cfg.givenergy_api_key, cfg.givenergy_inverter_serial) as ge:
        for i, day in enumerate(missing, 1):
            click.echo(f"  [{i}/{len(missing)}] GivEnergy {day} ...", nl=False)
            try:
                points = ge.fetch_raw(day)
                store.save_givenergy(day, points)
                click.echo(f" {len(points)} points")
            except Exception as exc:
                click.echo(f" ERROR: {exc}", err=True)
                log.exception("Failed for %s", day)
                sys.exit(1)

    # Octopus rates — fetch the full range in bulk (one request per tariff)
    with OctopusClient(
        cfg.octopus_api_key,
        cfg.octopus_account_number,
        cfg.octopus_import_mpan,
        cfg.octopus_export_mpan,
        cfg.octopus_meter_serial,
    ) as oct:
        for kind, fetcher in [
            ("import", oct.fetch_all_import_rates),
            ("export", oct.fetch_all_export_rates),
        ]:
            if store.octopus_rates_exist(kind):
                click.echo(f"Octopus {kind} rates: already fetched, skipping.")
                continue
            click.echo(f"Octopus {kind} rates: fetching ...", nl=False)
            try:
                rates = fetcher(start_date, end_date)
                store.save_octopus_rates(kind, rates)
                click.echo(f" {len(rates)} windows saved.")
            except Exception as exc:
                click.echo(f" ERROR: {exc}", err=True)
                log.exception("Failed fetching %s rates", kind)
                sys.exit(1)

    click.echo("Fetch complete. Run 'givliferaft process' to write to VictoriaMetrics.")


# ------------------------------------------------------------------
# Phase 2: process
# ------------------------------------------------------------------

@main.command()
@click.option("--start", required=True, type=click.DateTime(_DATE_FMT))
@click.option("--end",   required=True, type=click.DateTime(_DATE_FMT))
@click.option("--dry-run", is_flag=True)
def process(start: object, end: object, dry_run: bool) -> None:
    """Phase 2: convert data/ files to VM samples and write to VictoriaMetrics."""
    start_date: date = start.date()  # type: ignore[union-attr]
    end_date: date   = end.date()    # type: ignore[union-attr]
    cfg = Config.from_env()

    days = list(_date_range(start_date, end_date))
    click.echo(
        f"Processing {start_date} → {end_date} ({len(days)} days)"
        + (" [DRY RUN]" if dry_run else "")
    )

    # Load Octopus rates once upfront — filter to date range during processing
    import_rates = store.load_octopus_rates("import")
    export_rates = store.load_octopus_rates("export")

    with OctopusClient(
        cfg.octopus_api_key,
        cfg.octopus_account_number,
        cfg.octopus_import_mpan,
        cfg.octopus_export_mpan,
        cfg.octopus_meter_serial,
    ) as oct:
        import_entity = oct.import_entity_id()
        export_entity = oct.export_entity_id()

    # Convert all Octopus rates to samples once (they cover the full range)
    import_samples = rates_to_samples(import_rates, import_entity)
    export_samples = rates_to_samples(export_rates, export_entity)

    # Build a lookup: timestamp_ms → [samples] for O(1) filtering per day
    import_by_day = _group_samples_by_day(import_samples)
    export_by_day = _group_samples_by_day(export_samples)

    total_written = 0

    with VMWriter(cfg.vm_url) as vm:
        for i, day in enumerate(days, 1):
            click.echo(f"  [{i}/{len(days)}] {day} ...", nl=False)
            if not store.givenergy_exists(day):
                click.echo(" no data file — skipping")
                continue
            try:
                points = store.load_givenergy(day)
                samples = points_to_samples(points, cfg.givenergy_inverter_serial)
                samples.extend(import_by_day.get(day, []))
                samples.extend(export_by_day.get(day, []))

                if not dry_run:
                    vm.write(samples)
                total_written += len(samples)
                click.echo(
                    f" {len(samples)} samples"
                    + ("  (dry run)" if dry_run else "")
                )
            except Exception as exc:
                click.echo(f" ERROR: {exc}", err=True)
                log.exception("Failed for %s", day)
                sys.exit(1)

    if dry_run:
        click.echo(f"Done. {total_written} samples (dry run — nothing written).")
    else:
        click.echo(f"Done. {total_written} samples written to {cfg.vm_url}")


def _group_samples_by_day(samples: list) -> dict[date, list]:
    """Group samples by UTC date for efficient per-day lookup."""
    from collections import defaultdict
    from datetime import datetime, timezone
    grouped: dict[date, list] = defaultdict(list)
    for s in samples:
        day = datetime.fromtimestamp(s.timestamp_ms / 1000, tz=timezone.utc).date()
        grouped[day].append(s)
    return grouped
