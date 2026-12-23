"""Records what the Python agent does, for the Rust tests to compare against.

Run from the repository root: `python rust/crates/agent/fixtures/generate.py`.
The outputs are produced by the real modules and are never edited by hand.
"""

from __future__ import annotations

import inspect
import itertools
import json
import random
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
OUT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from agent import (  # noqa: E402
    gateway_config,
    log_filter,
    loop,
    reauth_backoff,
    registration,
    sources,
)
from protocol.desired_state import Z2mExternalConfig  # noqa: E402


def write(name: str, cases: list) -> None:
    text = json.dumps(cases, ensure_ascii=True, indent=None, separators=(",", ":"))
    (OUT / name).write_text(text.replace("},{", "},\n{") + "\n", encoding="ascii")
    print(f"{name}: {len(cases)} cases")


def recorded_log_inputs() -> list[list[str]]:
    """Every input the Python filter tests use, captured while they run."""
    import tests.test_log_filter as module

    seen: list[list[str]] = []
    real = log_filter.filter_log_lines

    def record(lines):
        seen.append(list(lines))
        return real(lines)

    module.filter_log_lines = record
    for name, test in vars(module).items():
        if not name.startswith("test_") or not callable(test):
            continue
        marks = [m for m in getattr(test, "pytestmark", []) if m.name == "parametrize"]
        if not marks:
            if not inspect.signature(test).parameters:
                test()
            continue
        names = marks[0].args[0]
        names = [n.strip() for n in names.split(",")] if isinstance(names, str) else list(names)
        for values in marks[0].args[1]:
            values = getattr(values, "values", values)
            if len(names) == 1 and not isinstance(values, tuple):
                values = (values,)
            test(**dict(zip(names, values, strict=True)))
    return seen


def log_cases() -> list:
    rng = random.Random(7)
    base = [line for group in recorded_log_inputs() for line in group]
    pieces = [
        " | ", "=", " ", "topic=", "zone_id=", "schluessel=", "host=", "port=", "bind=", "name=",
        "extra=", "\u00e4", "\u0663", "\u00b2", "\u0301", "\u203f", "\u200d", "\x1c", "\x85",
        "\u2028", "\t", "\n", ":", "/", "<", "\u00b0C", "18", "-", "_", ".", "\u00df", "Mia",
        "a/zones/1/command/mode/3", "a/zones/1/command/parameter/pi_enabled",
        "a/zones/1/command/boost", "heizung/thermostate/3/preset_mode/get", "stoerung",
    ]
    mutated = []
    for _ in range(2000):
        line = rng.choice(base)
        for _ in range(rng.randint(1, 3)):
            at = rng.randrange(len(line) + 1)
            kind = rng.randrange(4)
            if kind == 0:
                line = line[:at] + rng.choice(pieces) + line[at:]
            elif kind == 1:
                line = line[:at] + line[at + rng.randint(1, 5) :]
            elif kind == 2:
                other = rng.choice(base)
                line = line[:at] + other[rng.randrange(len(other) + 1) :]
            else:
                line = line + " | " + rng.choice(pieces) + rng.choice(pieces) + rng.choice(pieces)
        mutated.append(line)
    cases = []
    for line in base + mutated:
        result = log_filter.filter_log_lines([line])
        cases.append({"line": line, "kept": result.lines, "dropped": result.dropped})
    return cases


def source_cases() -> list:
    rng = random.Random(11)
    heads = ["", "ghcr.io/", "docker.io/", "index.docker.io/", "localhost/", "GHCR.IO/", "a.b/",
             "-a.b/", "a..b/", "a-.b/", "koenkk/", "library/", "/", "//", " "]
    middles = ["magicalwig34653/", "koenkk/", "library/", "", "a__b/", "a___b/", "a.-b/", "x--y/"]
    tails = ["thermoctl", "thermoctl-agent", "zigbee2mqtt", "eclipse-mosquitto", "foo", "",
             "thermoctl/", "thermoctl:1", "thermoctl@sha256:00", "thermoctl ", "thermoctl\n",
             "\u00e4", "thermoctl\x1c", "Thermoctl", "\u0410", "a..b"]
    images = sorted({a + b + c for a, b, c in itertools.product(heads, middles, tails)})
    images += ["".join(rng.choice("ab.-_/:@ A\u00e40") for _ in range(rng.randrange(12)))
               for _ in range(1000)]
    return [
        {
            "image": image,
            "normalized": sources.normalize_repository(image),
            "services": [s for s in sources.ALLOWED_SOURCES
                         if sources.image_repo_matches_source(s, image)],
        }
        for image in images
    ]


def gateway_cases() -> list:
    rng = random.Random(13)
    cases = []
    with tempfile.TemporaryDirectory() as directory:
        release = Path(directory) / "hosts"
        hosts_files = ["", "broker.example\n", "# x\n  Broker.Example  # y\n", "10.0.0.5\x1c",
                       "a\u2028broker.example", "broker.example extra\n", "#broker.example"]
        paths = [None, "/run/secrets/pw", "/run/secrets/sub/ca", "/etc/passwd", "/run/secretsx"]
        mounts_list = [[], ["/run/secrets/pw"], ["/run/secrets"], ["/run/secrets/"], ["/"],
                       ["/run/secrets/sub"]]
        for _ in range(400):
            host = rng.choice(["broker.example", "BROKER.example", "10.0.0.5", "other", ""])
            data: dict = {"host": host}
            if host:
                data.update(
                    port=rng.choice([1, 1883, 8883]), tls=rng.random() < 0.5,
                    allow_switching=rng.random() < 0.5,
                    devices=rng.choice([[], ["a", "B \u00e4\"\\"], ["\U0001f600\u2028"]]),
                )
                for key in ("ca_cert", "password_file"):
                    value = rng.choice(paths)
                    if value:
                        data[key] = value
                for key in ("username", "client_id"):
                    if rng.random() < 0.3:
                        data[key] = "u=1"
            config = Z2mExternalConfig.model_validate(data)
            hosts = rng.choice(hosts_files)
            mounts = rng.choice(mounts_list)
            current = rng.sample(
                ["A=1", "THERMOCTL_Z2M_EXTERNAL_HOST=old", "THERMOCTL_Z2M_EXTERNAL_PASSWORD=p",
                 "THERMOCTL_Z2M_EXTERNAL_PORT=1", "NOEQUALS", "THERMOCTL_Z2M_EXTERNAL_TLS",
                 "B=x=y"],
                rng.randrange(6),
            )
            release.write_bytes(hosts.encode())
            try:
                gateway_config.check_config(config, mounts=mounts, hosts_release_path=release)
                allowed = True
            except gateway_config.GatewayConfigRejected:
                allowed = False
            env = gateway_config.managed_env(config)
            cases.append({
                "config": data, "hosts": hosts, "mounts": mounts, "current": current,
                "allowed": allowed, "env": env,
                "of": gateway_config.managed_env_of(current),
                "merged": gateway_config.merge_env(current, env),
            })
    return cases


def text_cases() -> list:
    rng = random.Random(17)
    alphabet = "a \t\n\r\x0b\x0c\x1c\x1d\x1e\x1f\x85\xa0\u2028\u2029\u200b="
    samples = ["".join(rng.choice(alphabet) for _ in range(rng.randrange(8))) for _ in range(500)]
    return [{"text": s, "lines": s.splitlines(), "stripped": s.strip()} for s in samples]


def demux_cases() -> list:
    rng = random.Random(19)
    cases = []
    for _ in range(300):
        raw = b""
        for _ in range(rng.randrange(5)):
            payload = bytes(rng.choice(b"ab\n\r \xc3\xa4\xff\x00") for _ in range(rng.randrange(12)))
            raw += bytes([rng.randrange(3), 0, 0, 0]) + len(payload).to_bytes(4, "big") + payload
        if rng.random() < 0.4:
            raw = raw[: rng.randrange(len(raw) + 1)]
        cases.append({"raw": raw.hex(), "lines": loop._demultiplex_docker_log_stream(raw)})
    return cases


def retry_after_cases() -> list:
    values = [None, "", "0", "1", "5", "60", "300", "301", "-5", "nan", "inf", "-inf", "abc",
              " 7 ", "1_0", "_1", "1__0", "1e2", "0x10", "+3", "3.5", ".5", "5.", "Infinity",
              "9999999999999999999999", "\u0663", "7\n", "1_0.5_5", "1e1_0"]
    return [
        {"raw": v, "default": d, "value": registration._parse_and_clamp_retry_after(v, d)}
        for v in values
        for d in (60.0, 0.1, 1000.0)
    ]


def token_cases() -> list:
    r = "A" * 43
    tokens = ["", "agent_", f"agent_a_{r}", f"agent_{r}", f"agent__{r}", f"agent_a_b_{r}",
              f"agent_a{r}", f"agent_a_{r[:-1]}", f"agent_a_{r}B", f"x_a_{r}", f"agent_a_{r}\n",
              f"agent_\u00e4_{r}", f"agent_a_{'_' * 43}", f"agent_a_{r[:-1]}=", f"agent_a/b_{r}",
              f"agent_a b_{r}"]
    return [{"token": t, "apartment": registration.apartment_id_from_token(t)} for t in tokens]


def backoff_cases() -> list:
    now = datetime(2026, 12, 23, 10, 0, 0, 250000, tzinfo=UTC)
    ahead = ["2026-12-23T10:00:00.250000+00:00", "2026-12-23T10:30:00+00:00",
             "2026-12-23T11:00:00.250000+00:00", "2026-12-23T11:00:00.250001+00:00",
             "9999-12-31T23:59:59+00:00", "2020-01-01T00:00:00+00:00",
             "2026-12-23T12:30:00+02:00", "2026-12-23 10:01:00Z", "nonsense", ""]
    intervals = ["60.0", "0", "-1", "90.5", "1800", "3600.0", "3600.1", "nan", "inf", " 120 ", "x"]
    contents = [f"next_attempt_at={a}\ninterval_s={i}\n" for a in ahead for i in intervals]
    contents += ["", "interval_s=60\n", "next_attempt_at=2026-12-23T10:00:00+00:00\n",
                 "junk\nnext_attempt_at=2026-12-23T10:01:00+00:00\ninterval_s=60\nx=1\n"]
    cases = []
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reauth_backoff"
        for content in contents:
            path.write_text(content, encoding="utf-8")
            slept: list[float] = []
            reauth_backoff.wait_if_needed(path, now, slept.append)
            reauth_backoff.record_failure(path, now)
            cases.append({"content": content, "slept": slept,
                          "written": path.read_text(encoding="utf-8")})
        path.unlink()
        reauth_backoff.record_failure(path, now.replace(microsecond=0))
        cases.append({"content": None, "slept": [],
                      "written": path.read_text(encoding="utf-8")})
    return cases


if __name__ == "__main__":
    write("log_filter.json", log_cases())
    write("sources.json", source_cases())
    write("gateway_config.json", gateway_cases())
    write("text.json", text_cases())
    write("demux.json", demux_cases())
    write("retry_after.json", retry_after_cases())
    write("tokens.json", token_cases())
    write("backoff.json", backoff_cases())
