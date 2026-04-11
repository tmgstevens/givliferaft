"""
Create all Home Assistant helper entities for energy and cost tracking.

For each of 7 energy flows, creates 3 entities:
  1. Riemann sum integration: power (W) → energy (kWh), continuous cumulative
  2. Template sensor: cost rate (GBP/h) = power_W / 1000 × tariff_rate
  3. Riemann sum integration: cost rate (GBP/h) → cost (GBP), continuous cumulative
     (unit_prefix omitted — field is optional, omitting gives no scaling)

Half-hourly windows are computed in VictoriaMetrics:
  - Energy (kWh):  increase(kWh_value{entity_id="sensor.<flow>_energy"}[30m])
  - Cost (GBP):    increase(GBP_value{entity_id="sensor.<flow>_cost"}[30m])

Note: HA utility_meter has no half-hourly cycle option; windowing done in VM instead.

Energy flows:
  solar_to_house   × import_rate
  solar_to_grid    × export_rate
  solar_to_battery × export_rate  (opportunity cost)
  battery_to_house × import_rate
  battery_to_grid  × export_rate
  grid_to_house    × import_rate
  grid_to_battery  × import_rate

Usage:
  # HA must be reachable without a WAF. Use kubectl port-forward to bypass nginx:
  #   kubectl port-forward svc/home-assistant 18123:8080 -n default
  # Then override HA_URL:
  #   HA_URL=http://localhost:18123 python scripts/setup_ha_helpers.py

  python scripts/setup_ha_helpers.py
  python scripts/setup_ha_helpers.py --dry-run
  python scripts/setup_ha_helpers.py --delete-all  # remove all created entities
"""
from __future__ import annotations

import argparse
import logging
import os
import sys

import httpx
from dotenv import load_dotenv

load_dotenv()

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

HA_URL = os.environ["HA_URL"].rstrip("/")
HA_TOKEN = os.environ["HA_TOKEN"]
INVERTER_SERIAL = os.environ["GIVENERGY_INVERTER_SERIAL"]
METER_SERIAL = os.environ["OCTOPUS_METER_SERIAL"]
IMPORT_MPAN = os.environ["OCTOPUS_IMPORT_MPAN"]
EXPORT_MPAN = os.environ["OCTOPUS_EXPORT_MPAN"]

IMPORT_RATE_ENTITY = (
    f"sensor.octopus_energy_electricity_{METER_SERIAL}_{IMPORT_MPAN}_current_rate"
)
EXPORT_RATE_ENTITY = (
    f"sensor.octopus_energy_electricity_{METER_SERIAL}_{EXPORT_MPAN}_export_current_rate"
)

# Each flow: (slug, givtcp_entity_suffix, rate_type)
# givtcp entity: sensor.givtcp_{serial}_{suffix}
FLOWS = [
    ("solar_to_house",   "solar_to_house",   "import"),
    ("solar_to_grid",    "solar_to_grid",    "export"),
    ("solar_to_battery", "solar_to_battery", "export"),
    ("battery_to_house", "battery_to_house", "import"),
    ("battery_to_grid",  "battery_to_grid",  "export"),
    ("grid_to_house",    "grid_to_house",    "import"),
    ("grid_to_battery",  "grid_to_battery",  "import"),
]


def power_entity(suffix: str) -> str:
    return f"sensor.givtcp_{INVERTER_SERIAL}_{suffix}"


def rate_entity(rate_type: str) -> str:
    return IMPORT_RATE_ENTITY if rate_type == "import" else EXPORT_RATE_ENTITY


# ---------------------------------------------------------------------------
# HA API helpers
# ---------------------------------------------------------------------------

def make_client() -> httpx.Client:
    return httpx.Client(
        base_url=HA_URL,
        headers={"Authorization": f"Bearer {HA_TOKEN}", "Content-Type": "application/json"},
        timeout=30,
    )


def get_existing_entities(client: httpx.Client) -> set[str]:
    """Return set of all entity_ids currently in HA."""
    resp = client.get("/api/states")
    resp.raise_for_status()
    return {s["entity_id"] for s in resp.json()}


def cancel_flow(client: httpx.Client, flow_id: str) -> None:
    """Cancel a specific in-progress config flow by ID."""
    client.delete(f"/api/config/config_entries/flow/{flow_id}")
    log.debug("Cancelled flow %s", flow_id)


# ---------------------------------------------------------------------------
# Config flow creators
# ---------------------------------------------------------------------------

def create_riemann_sum(
    client: httpx.Client,
    source_entity: str,
    name: str,
    unit_prefix: str,
    unit_time: str,
    dry_run: bool,
) -> str | None:
    """
    Create an integration (Riemann sum) helper.
    Returns the entity_id of the created sensor, or None on dry-run.

    unit_prefix: "" for none, "k" for kilo, etc.
    unit_time: "h" for hours
    """
    log.info("  Creating Riemann sum: %s", name)
    if dry_run:
        return None

    # Step 1: init flow
    r = client.post("/api/config/config_entries/flow", json={"handler": "integration"})
    r.raise_for_status()
    flow = r.json()
    flow_id = flow["flow_id"]

    # Step 2: submit config (unit_prefix omitted if None → no scaling)
    payload: dict = {
        "name": name,
        "source": source_entity,
        "unit_time": unit_time,
        "method": "trapezoidal",
        "round": 6,
        "max_sub_interval": {"seconds": 30},
    }
    if unit_prefix is not None:
        payload["unit_prefix"] = unit_prefix
    r = client.post(f"/api/config/config_entries/flow/{flow_id}", json=payload)
    r.raise_for_status()
    result = r.json()
    if result.get("type") == "abort":
        log.warning("    Aborted: %s", result.get("reason"))
        return None
    entry_id = result.get("result", {}).get("entry_id")
    log.info("    Created entry %s", entry_id)
    return entry_id



def create_template_sensor(
    client: httpx.Client,
    name: str,
    state_template: str,
    unit: str,
    device_class: str,
    state_class: str,
    dry_run: bool,
) -> str | None:
    """
    Create a template sensor helper (3-step flow).
    """
    log.info("  Creating template sensor: %s", name)
    if dry_run:
        return None

    # Step 1: choose template type
    r = client.post("/api/config/config_entries/flow", json={"handler": "template"})
    r.raise_for_status()
    flow = r.json()
    flow_id = flow["flow_id"]

    # Step 2: choose sensor subtype
    r = client.post(
        f"/api/config/config_entries/flow/{flow_id}",
        json={"next_step_id": "sensor"},
    )
    r.raise_for_status()

    # Step 3: submit sensor config
    r = client.post(
        f"/api/config/config_entries/flow/{flow_id}",
        json={k: v for k, v in {
            "name": name,
            "state": state_template,
            "unit_of_measurement": unit,
            "device_class": device_class,
            "state_class": state_class,
        }.items() if v is not None},
    )
    r.raise_for_status()
    result = r.json()
    if result.get("type") == "abort":
        log.warning("    Aborted: %s", result.get("reason"))
        return None
    entry_id = result.get("result", {}).get("entry_id")
    log.info("    Created entry %s", entry_id)
    return entry_id


# ---------------------------------------------------------------------------
# Entity existence check
# ---------------------------------------------------------------------------

def entity_exists(existing: set[str], entity_id: str) -> bool:
    """Check if an entity with the exact entity_id exists."""
    return entity_id in existing


def slug_to_entity_prefix(slug: str) -> str:
    """Convert flow slug to expected HA entity prefix."""
    return slug.replace("-", "_")


# ---------------------------------------------------------------------------
# Main setup logic
# ---------------------------------------------------------------------------

def setup_flow(
    client: httpx.Client,
    existing: set[str],
    slug: str,
    givtcp_suffix: str,
    rate_type: str,
    dry_run: bool,
) -> int:
    """Set up all 3 helpers for a single energy flow. Returns count created."""
    src_power = power_entity(givtcp_suffix)
    rate_ent = rate_entity(rate_type)
    created = 0

    print(f"\n{'[DRY RUN] ' if dry_run else ''}Flow: {slug}")

    # ----------------------------------------------------------------
    # 1. Riemann sum: W → kWh (continuous cumulative)
    # ----------------------------------------------------------------
    energy_entity = f"sensor.{slug_to_entity_prefix(slug)}_energy"
    if entity_exists(existing, energy_entity):
        print(f"  SKIP (exists): {energy_entity}")
    else:
        create_riemann_sum(
            client,
            source_entity=src_power,
            name=f"{slug} energy",
            unit_prefix="k",
            unit_time="h",
            dry_run=dry_run,
        )
        created += 1

    # ----------------------------------------------------------------
    # 2. Template sensor: cost rate GBP/h
    # ----------------------------------------------------------------
    cost_rate_entity = f"sensor.{slug_to_entity_prefix(slug)}_cost_rate"
    # Template: power_W / 1000 × tariff_GBP_per_kWh → GBP/h
    state_template = (
        f"{{% set power = states('{src_power}') | float(0) %}}"
        f"{{% set rate = states('{rate_ent}') | float(0) %}}"
        f"{{{{ (power / 1000 * rate) | round(6) }}}}"
    )
    if entity_exists(existing, cost_rate_entity):
        print(f"  SKIP (exists): {cost_rate_entity}")
    else:
        create_template_sensor(
            client,
            name=f"{slug} cost rate",
            state_template=state_template,
            unit="GBP/h",
            device_class=None,  # monetary device_class rejects non-currency units
            state_class="measurement",
            dry_run=dry_run,
        )
        created += 1

    # ----------------------------------------------------------------
    # 3. Riemann sum: GBP/h → GBP (continuous cumulative)
    #    unit_prefix omitted (optional field) → no scaling, result in GBP
    # ----------------------------------------------------------------
    cost_entity = f"sensor.{slug_to_entity_prefix(slug)}_cost"
    if entity_exists(existing, cost_entity):
        print(f"  SKIP (exists): {cost_entity}")
    else:
        create_riemann_sum(
            client,
            source_entity=cost_rate_entity,
            name=f"{slug} cost",
            unit_prefix=None,  # omit → no prefix, result unit = GBP
            unit_time="h",
            dry_run=dry_run,
        )
        created += 1

    return created


def delete_all_helpers(client: httpx.Client) -> None:
    """Remove all config entries created by this script."""
    print("Fetching all config entries...")
    resp = client.get("/api/config/config_entries/entry")
    resp.raise_for_status()
    entries = resp.json()

    slugs = {slug for slug, _, _ in FLOWS}
    to_delete = []
    for entry in entries:
        title = entry.get("title", "").lower().replace(" ", "_")
        if any(title.startswith(s.replace("-", "_")) for s in slugs):
            to_delete.append(entry)

    if not to_delete:
        print("No matching entries found.")
        return

    for entry in to_delete:
        print(f"  Deleting: {entry['title']} ({entry['entry_id']})")
        r = client.delete(f"/api/config/config_entries/entry/{entry['entry_id']}")
        r.raise_for_status()
    print(f"Deleted {len(to_delete)} entries.")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="Set up HA helper entities for cost tracking")
    parser.add_argument("--dry-run", action="store_true", help="Print what would be created, don't create")
    parser.add_argument("--delete-all", action="store_true", help="Delete all helpers created by this script")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )

    with make_client() as client:
        if args.delete_all:
            delete_all_helpers(client)
            return

        print(f"Home Assistant: {HA_URL}")
        print(f"Inverter serial: {INVERTER_SERIAL}")
        print(f"Import rate entity: {IMPORT_RATE_ENTITY}")
        print(f"Export rate entity: {EXPORT_RATE_ENTITY}")
        if args.dry_run:
            print("\n*** DRY RUN — no entities will be created ***\n")

        # Load existing entities once for idempotency checks
        existing = get_existing_entities(client)
        log.debug("Found %d existing entities", len(existing))

        total = 0
        for slug, givtcp_suffix, rate_type in FLOWS:
            total += setup_flow(client, existing, slug, givtcp_suffix, rate_type, args.dry_run)

        print(f"\n{'Would create' if args.dry_run else 'Created'} {total} helper(s) across {len(FLOWS)} flows (3 per flow: energy integration, cost rate sensor, cost integration).")


if __name__ == "__main__":
    main()
