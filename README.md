# GivLifeRaft

A backfill pipeline that pulls your historical solar and battery data from the
[GivEnergy cloud API](https://givenergy.cloud/docs/api/v1) and your Agile
electricity rates from [Octopus Energy](https://developer.octopus.energy/), and
writes them to [VictoriaMetrics](https://victoriametrics.com/) using the same
metric schema that [GivTCP](https://github.com/britkat1980/giv_tcp) uses for
live data. The result is a seamless time series that spans from your inverter
install date right up to the present.

Grafana dashboards for energy flow and Agile rate visualisation are included.

---

## Why does this exist?

GivTCP is great for live monitoring, but it only starts recording from whenever
you set it up. If you have a GivEnergy battery and want to analyse your solar
self-consumption, battery arbitrage, or Agile import costs over a longer
period, you need to backfill the gap from the GivEnergy cloud API.

This tool does that backfill in two phases — fetch once, process as many times
as you like — and writes everything in a format that joins seamlessly with your
live GivTCP data in VictoriaMetrics.

---

## Prerequisites

- Python 3.11+
- A running VictoriaMetrics instance (with the
  [VictoriaMetrics datasource plugin](https://grafana.com/grafana/plugins/victoriametrics-metrics-datasource/)
  if you want to use the Grafana dashboards)
- A [GivEnergy cloud API key](https://givenergy.cloud/account-settings/personal-access-tokens)
- An Octopus Energy API key and account details (Agile tariff required for rate data)

---

## Installation

```bash
git clone https://github.com/your-username/givliferaft.git
cd givliferaft
python -m venv .venv
source .venv/bin/activate
pip install -e .
```

---

## Configuration

Copy `.env.example` to `.env` and fill in your details:

```bash
cp .env.example .env
```

```env
# GivEnergy cloud API
GIVENERGY_API_KEY=your_api_key_here
GIVENERGY_INVERTER_SERIAL=your_inverter_serial   # lowercase, e.g. sd1234g567

# Octopus Energy API
OCTOPUS_API_KEY=your_api_key_here
OCTOPUS_ACCOUNT_NUMBER=A-XXXXXXXX
OCTOPUS_IMPORT_MPAN=your_import_mpan
OCTOPUS_EXPORT_MPAN=your_export_mpan
OCTOPUS_METER_SERIAL=your_meter_serial

# VictoriaMetrics
VM_URL=http://localhost:8428
```

Your inverter serial is the lowercase identifier shown in the GivEnergy app
(e.g. `sd1234g567`). GivTCP uses this as a prefix for all metric entity_ids —
getting it right is what makes the backfill join cleanly with live data.

---

## Usage

The pipeline runs in two phases. This separation means you only ever hit the
APIs once, and you can re-run the processing step freely as you refine things.

### Phase 1 — Fetch

Downloads raw data from the GivEnergy and Octopus APIs and saves it to `data/`.
Already-fetched days are skipped, so it's safe to re-run or resume after a
failure.

```bash
givliferaft fetch --start 2023-01-01 --end 2024-12-31
```

Set `--start` to your inverter install date and `--end` to the day before your
live GivTCP data begins (check VictoriaMetrics if unsure).

### Phase 2 — Process

Reads the saved files, converts them to VictoriaMetrics samples, and writes
them. Use `--dry-run` first to verify sample counts without writing anything.

```bash
givliferaft process --start 2023-01-01 --end 2024-12-31 --dry-run
givliferaft process --start 2023-01-01 --end 2024-12-31
```

> **Important:** if you need to re-run `process`, delete the affected series
> from VictoriaMetrics first. The pipeline writes raw samples and
> `avg_over_time` queries will silently average duplicates rather than
> error — so re-processing without deleting produces incorrect totals.

---

## Metrics written

All power metrics are written to the `W_value` measurement with entity_ids
matching GivTCP's naming convention (`givtcp_{serial}_{metric}`).

**Instantaneous power (W)**

| Entity ID suffix | Description |
|---|---|
| `pv_power` | Solar generation |
| `load_power` | House consumption |
| `import_power` | Grid import |
| `export_power` | Grid export |
| `charge_power` | Battery charging |
| `discharge_power` | Battery discharging |
| `solar_to_house` | Solar → directly to house |
| `solar_to_battery` | Solar → battery |
| `solar_to_grid` | Solar → grid export |
| `grid_to_house` | Grid → house |
| `grid_to_battery` | Grid → battery (AC charge) |
| `battery_to_house` | Battery → house |
| `battery_to_grid` | Battery → grid |
| `soc` | Battery state of charge (%) |

Octopus Agile rates are written to `GBP/kWh_value` at 30-minute resolution.

---

## A note on timestamps

GivEnergy API timestamps are **true UTC**. The GivEnergy app has a known
display bug during BST where it shows data shifted by one hour — don't use the
app as a reference when verifying backfill accuracy. Use the API directly or
compare against Octopus billing data instead.

---

## Grafana dashboards

Import the JSON files from the `grafana/` directory into Grafana.

- `givenergy_dashboard.json` — energy flow bar charts (30-min bars, stackable
  by source/destination) with daily KPI totals for generation, consumption,
  import, export, charge, and discharge
- `sankey_panel.json` — Sankey diagram panel showing energy flow between solar,
  battery, grid, and home for any selected time range (requires the
  [Sankey panel plugin](https://grafana.com/grafana/plugins/marcusolsson-sankey-panel/))

Both dashboards have an **Inverter Serial** variable. Set this to your inverter
serial (lowercase) after import and all queries will update automatically.

The dashboards require the VictoriaMetrics datasource plugin. After import,
update the datasource UID in the JSON or reassign it through the Grafana UI if
yours differs.

---

## Running on Kubernetes

`k8s/backfill-job.yaml` is a one-shot Kubernetes Job that runs the full fetch +
process pipeline. It expects a Secret named `givliferaft-secrets` in the same
namespace with the following keys:

```
givenergy-api-key
givenergy-inverter-serial
octopus-api-key
octopus-import-mpan
octopus-export-mpan
octopus-meter-serial
```

Adjust the `--start` / `--end` args and the `VM_URL` value in the Job spec
before applying.

---

## Licence

MIT
