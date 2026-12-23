"""The landlord's side: a throwaway Fleet in docker, then the agent with the flashed file.

The agent runs in docker on the Mac, not on the emulated gateway (which has no network
and no containers, see README.md). This proves registration file, Fleet and agent image,
not the gateway image.
"""

from __future__ import annotations

import json
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tools.test_tls import generate_ca_and_leaf

FLEET_IMAGE = "ghcr.io/magicalwig34653/thermoctl-fleet:latest"
AGENT_IMAGE = "ghcr.io/magicalwig34653/thermoctl-agent"
NETWORK = "cm5-e2e"
FLEET = "cm5-e2e-fleet"
AGENT = "cm5-e2e-agent"
DEVICE, APARTMENT = "cm5-e2e-gateway", "cm5-e2e-apartment"

SEED = f"""
from datetime import UTC, date, datetime
from fleet.storage import create_storage, upgrade
upgrade("sqlite:////data/fleet.db")
storage = create_storage("sqlite:////data/fleet.db")
storage.register_device("{DEVICE}", model="CM5", acquisition_date=date(2026, 1, 1),
                        image_version="e2e", watchdog_version="e2e")
home = storage.create_property("E2E House", "Test Street 1")
storage.create_apartment("{APARTMENT}", property_id=home.id, label="A", floor=None,
                         orientation=None, state="occupied", heating_circuits=1, pilot_mode=False)
print(storage.prepare_device("{DEVICE}", ui_username="e2e", confirmed_reset=True,
                             now=datetime.now(UTC)))
"""

CONFIRM = f"""
from datetime import UTC, datetime
from fleet.storage import create_storage
from protocol.registration import verification_code_for
storage = create_storage("sqlite:////data/fleet.db")
registration = storage.get_active_registration_for_device("{DEVICE}")
if registration is None or registration.public_key is None:
    raise SystemExit(3)
storage.confirm_device("{DEVICE}", "{APARTMENT}", verification_code_for(registration.public_key),
                       ui_user="e2e", reason="cm5 e2e", replace_previous=True,
                       previous_device_target_state=None, now=datetime.now(UTC))
"""

LAST_HEARTBEAT = f"""
from fleet.storage import create_storage
print(create_storage("sqlite:////data/fleet.db").get_latest_heartbeat_received_at("{APARTMENT}"))
"""


@dataclass
class Fleet:
    address: str
    fingerprint: str
    code: str


def docker(*args: str, stdin: str | None = None, check: bool = True) -> str:
    done = subprocess.run(  # noqa: S603
        ["docker", *args],  # noqa: S607
        input=stdin, capture_output=True, text=True, check=False,
    )  # fmt: skip
    if check and done.returncode:
        raise RuntimeError(f"docker {args[0]} failed: {done.stderr[-1500:]}")
    return done.stdout + ("" if check else done.stderr)


def start(work: Path) -> Fleet:
    stop(None)
    tls = work / "tls"
    tls.mkdir(parents=True, exist_ok=True)
    bundle = generate_ca_and_leaf([FLEET])
    docker("network", "create", NETWORK)
    docker("create", "--name", FLEET, "--network", NETWORK, "--tmpfs", "/data:uid=10001",
           "-e", "FLEET_DATABASE_URL=sqlite:////data/fleet.db", FLEET_IMAGE,
           "uvicorn", "fleet.app:app", "--host", "0.0.0.0", "--port", "8443",  # noqa: S104
           "--ssl-certfile", "/tmp/leaf-cert.pem",  # noqa: S108 -- inside the container
           "--ssl-keyfile", "/tmp/leaf-key.pem")  # noqa: S108  # fmt: skip
    for name, content in (
        ("ca.pem", bundle.ca_pem),
        ("leaf-cert.pem", bundle.cert_pem),
        ("leaf-key.pem", bundle.key_pem),
    ):
        (tls / name).write_bytes(content)
        (tls / name).chmod(0o644)  # throwaway key, read by the container's own user
        docker("cp", str(tls / name), f"{FLEET}:/tmp/{name}")
    docker("start", FLEET)
    code = docker("exec", "-i", FLEET, "python", "-", stdin=SEED).strip().splitlines()[-1]
    return Fleet(f"https://{FLEET}:8443", bundle.fingerprint, code)


def stop(fleet: Fleet | None) -> None:
    del fleet
    for name in (AGENT, FLEET):
        docker("rm", "-fv", name, check=False)
    docker("network", "rm", NETWORK, check=False)


def register_and_report(
    fleet: Fleet, work: Path, registration: str, digest: str
) -> list[dict[str, Any]]:
    """Run the agent image the gateway image names, with the file the flash tool wrote."""
    written = work / "agent-registration.json"
    written.write_text(registration)
    written.chmod(0o644)
    values = json.loads(registration)
    rows = [
        {
            "check": "registration_file",
            "ok": values["fleet_address"] == fleet.address
            and values["certificate_fingerprint"] == fleet.fingerprint,
            "detail": f"written for {values['fleet_address']}",
        }
    ]
    command = (
        "python -m agent register --registration-file /tmp/agent-registration.json "
        "--data-dir /tmp/data && exec python -m agent run "
        "--registration-file /tmp/agent-registration.json --data-dir /tmp/data"
    )
    docker("create", "--name", AGENT, "--network", NETWORK, "-e", "SSL_CERT_FILE=/tmp/ca.pem",
           f"{AGENT_IMAGE}@{digest}", "sh", "-c", command)  # fmt: skip
    docker("cp", str(written), f"{AGENT}:/tmp/agent-registration.json")
    docker("cp", str(work / "tls" / "ca.pem"), f"{AGENT}:/tmp/ca.pem")
    docker("start", AGENT)
    confirmed = False
    received = "None"
    deadline = time.monotonic() + 420
    while time.monotonic() < deadline and received == "None":
        time.sleep(10)
        if not confirmed:
            done = subprocess.run(  # noqa: S603
                ["docker", "exec", "-i", FLEET, "python", "-"],  # noqa: S607
                input=CONFIRM, capture_output=True, text=True, check=False,
            )  # fmt: skip
            confirmed = done.returncode == 0
        else:
            received = docker("exec", "-i", FLEET, "python", "-", stdin=LAST_HEARTBEAT).strip()
    logs = docker("logs", AGENT, check=False)
    (work / "agent.log").write_text(logs)
    rows.append(
        {
            "check": "fleet_device_online",
            "ok": received != "None",
            "detail": f"agent image {digest[:15]} in docker (not on the gateway): "
            + (f"heartbeat received {received}" if received != "None" else logs[-400:]),
        }
    )
    return rows
