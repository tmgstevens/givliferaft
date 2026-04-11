"""
Write time-series samples to VictoriaMetrics using the Prometheus text format.

Endpoint: POST {vm_url}/api/v1/import/prometheus
Format:   metric_name{label="value",...} float_value unix_timestamp_ms
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Sequence

import httpx
from tenacity import retry, stop_after_attempt, wait_exponential

log = logging.getLogger(__name__)

# Matches the labels HA writes for all sensor entities.
_BASE_LABELS = 'db="home_assistant",domain="sensor"'

# Batch size: how many samples to send per POST.
_BATCH_SIZE = 2000


@dataclass(frozen=True)
class Sample:
    """A single metric data point."""

    metric: str          # e.g. "W_value"
    entity_id: str       # e.g. "givtcp_sd2221g316_pv_power"
    value: float
    timestamp_ms: int    # Unix milliseconds


class VMWriter:
    def __init__(self, vm_url: str) -> None:
        self._url = vm_url.rstrip("/") + "/api/v1/import/prometheus"
        self._client = httpx.Client(timeout=30)

    def write(self, samples: Sequence[Sample]) -> None:
        """Write samples in batches."""
        batch: list[Sample] = []
        for sample in samples:
            batch.append(sample)
            if len(batch) >= _BATCH_SIZE:
                self._post(batch)
                batch.clear()
        if batch:
            self._post(batch)

    @retry(stop=stop_after_attempt(5), wait=wait_exponential(multiplier=1, max=30))
    def _post(self, samples: list[Sample]) -> None:
        lines = "\n".join(_format(s) for s in samples)
        resp = self._client.post(
            self._url,
            content=lines.encode(),
            headers={"Content-Type": "text/plain"},
        )
        resp.raise_for_status()
        log.debug("Wrote %d samples to VM", len(samples))

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> VMWriter:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def _format(s: Sample) -> str:
    # Escape metric name characters that aren't valid in Prometheus — specifically
    # '/' in unit names like "GBP/kWh" must be written as the metric label form.
    # VM accepts arbitrary metric names so we keep them as-is; only the label
    # values need quoting.
    entity = s.entity_id.replace('"', '\\"').replace("\\", "\\\\")
    return (
        f'{s.metric}{{{_BASE_LABELS},entity_id="{entity}"}}'
        f" {s.value} {s.timestamp_ms}"
    )
