"""Forward the latest anonymous thermoctl snapshot through the gateway client."""

import logging
from pathlib import Path
from threading import Event

import httpx

from agent.safe_io import read_bytes_safe
from protocol.zigbee_topology import MAX_REPORT_BYTES, ZigbeeTopology

log = logging.getLogger(__name__)

DEFAULT_SNAPSHOT_PATH = Path("/var/lib/thermoctl/zigbee-topology.json")
REPORT_INTERVAL_S = 120


def read_snapshot(path: Path) -> ZigbeeTopology | None:
    # thermoctl (another user) writes this file: read it like the agent's other state
    # files -- no symlink, no FIFO, bounded size.
    try:
        body = read_bytes_safe(path, MAX_REPORT_BYTES)
        if body is None:
            return None
        if len(body) > MAX_REPORT_BYTES:
            raise ValueError("Zigbee snapshot exceeds the size limit")
        return ZigbeeTopology.model_validate_json(body)
    except (OSError, ValueError):
        log.warning("The local anonymous Zigbee snapshot could not be read.")
        return None


def send_snapshot(client: httpx.Client, snapshot: ZigbeeTopology) -> None:
    client.post(
        "/v1/zigbee-topology",
        content=snapshot.model_dump_json(),
        headers={"Content-Type": "application/json"},
    ).raise_for_status()


def report_loop(client: httpx.Client, path: Path, stop: Event) -> None:
    last_sent = None
    while not stop.is_set():
        snapshot = read_snapshot(path)
        if snapshot is not None and snapshot.taken_at != last_sent:
            try:
                send_snapshot(client, snapshot)
            except httpx.HTTPError:
                log.warning("Fleet did not accept the Zigbee snapshot; will retry.")
            else:
                last_sent = snapshot.taken_at
        stop.wait(REPORT_INTERVAL_S)
