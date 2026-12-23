"""Watchdog and LED service: generated input files, check mode and the main loops."""

import itertools
import os
import random
import subprocess
import time

from common import read, remove, run, write

NEW = b"sha256:" + b"a" * 64
OLD = b"sha256:" + b"b" * 64
OTHER = b"sha256:" + b"c" * 64
REPO = b"registry.example/agent"
PRINTABLE = set(range(32, 127)) | {9, 10, 13}


def state_bytes(since=1700000000, desired=NEW, proven=OLD, extra=b""):
    lines = [b"desired=" + desired, b"proven=" + proven]
    if since is not None:
        lines.append(b"since=%d" % since)
    return b"\n".join(lines) + b"\n" + extra


FULL_STATE = state_bytes(extra=b"esim_previous_profile=p-1\nesim_deadline=1700000600\n")
FULL_HEALTH = b"timestamp=1700000000\ndigest=" + NEW + b"\nversion=0.4.0\n"
FULL_AGENT = b"timestamp=1700000000\ncloud_contact=lost\nfault=open\ncontrol=stalled\n"

ODD = [
    b"",
    b"\n\n\n",
    b"# only a comment\n",
    b"desired=d\n",
    b"desired=d\nsince=99999999999999999999\n",
    b"desired=d\nsince=-9223372036854775809\n",
    b"desired=d\nsince=9223372036854775807\n",
    b"desired=d\nsince=+\n",
    b"desired=d\nsince= 12 \n",
    b"desired=d\nsince=0x10\n",
    b"desired=d\r\nsince=1\r\n",
    b"\xef\xbb\xbfdesired=d\n",
    b"desired=\xff\xfe\n",
    b"desired=d\x00e\nproven=\x00\n",
    b"\xc2\xa0desired\xc2\xa0=\xe2\x80\x83d\xc2\x85\n",
    b"desired=\xff  \n",
    b"=novalue\ndesired=d\n",
    b"desired\n",
    b"  \x0b\x0cdesired=d\x0c\n",
    b"desired=d\n#" + b"x" * 65534 + b"\n",
    b"desired=d\n#" + b"x" * 65535 + b"\n",
    b"desired=d\n" + b"y" * 65536,
    b"desired=d\n" + b"y" * 65535,
    b"timestamp=4102444800\ndigest=d\n",
    b"timestamp=-5\n",
    b"timestamp=\n",
    b"timestamp=1\ntimestamp=2\n",
]


def mutations(base, count, seed):
    rng = random.Random(seed)  # noqa: S311 -- reproducible test input
    alphabet = b"=#\n\r \t-+0123456789abcxyz_\x00\xff\xc2\xa0"
    for _ in range(count):
        data = bytearray(base)
        for _ in range(rng.randint(1, 4)):
            position = rng.randrange(len(data) + 1)
            action = rng.randrange(3)
            if action == 0 and position < len(data):
                del data[position]
            elif action == 1:
                data.insert(position, rng.choice(alphabet))
            elif position < len(data):
                data[position] = rng.choice(alphabet)
        yield bytes(data)


def variants(base, seed):
    yield from (base[:n] for n in range(len(base) + 1))
    yield from ODD
    yield from mutations(base, 250, seed)


def comparable(stderr, content):
    """Quoting of non-printable input in messages differs; then compare up to the quote."""
    if content is None or set(content) <= PRINTABLE:
        return stderr
    return stderr.split(b'"')[0]


def check_modes(report, go, rust, base):
    work = os.path.join(base, "check")
    state, health = os.path.join(work, "state.env"), os.path.join(work, "health.env")
    agent = os.path.join(work, "agent.env")

    def both(group, name, program, arguments, content):
        results = []
        for directory in (go, rust):
            code, out, err = run([os.path.join(directory, program), *arguments])
            results.append((code, out, comparable(err, content)))
        report.same(group, name, *results)

    watchdog = "thermoctl-watchdog"
    for i, data in enumerate(variants(FULL_STATE, 1)):
        write(state, data)
        both("watchdog check: state", i, watchdog, ["-check-mode", "-file", state], data)
    write(state, state_bytes())
    arguments = ["-check-mode", "-file", state, "-health-file", health]
    for i, data in enumerate(variants(FULL_HEALTH, 2)):
        write(health, data)
        both("watchdog check: health", i, watchdog, arguments, data)
    for i, path in enumerate([os.path.join(work, "missing"), work, state + "/below"]):
        both("watchdog check: state", f"path{i}", watchdog, ["-check-mode", "-file", path], None)
        both(
            "watchdog check: health",
            f"path{i}",
            watchdog,
            ["-check-mode", "-file", state, "-health-file", path],
            None,
        )
    both("watchdog check: state", "no-flag", watchdog, ["-check-mode"], None)
    for i, data in enumerate(variants(FULL_AGENT, 3)):
        write(agent, data)
        arguments = ["-check-mode", "-agent-status-file", agent]
        both("leds check: agent status", i, "thermoctl-leds", arguments, data)
    for path in [os.path.join(work, "missing"), work]:
        arguments = ["-check-mode", "-agent-status-file", path]
        both("leds check: agent status", path[len(base) :], "thermoctl-leds", arguments, None)


FAKE_RUNTIME = """#!/bin/sh
d=${0%/*}
printf '%s\\n' "$*" >> "$d/calls"
case "$1" in
inspect) [ -f "$d/inspect" ] || exit 1; cat "$d/inspect" ;;
image) [ -f "$d/repodigests" ] || exit 1; cat "$d/repodigests" ;;
tag) [ -f "$d/failtag" ] && exit 1 ;;
compose) [ -f "$d/failcompose" ] && exit 1 ;;
esac
exit 0
"""


def digest_line(digest):
    return REPO + b"@" + digest + b"\n"


def watchdog_loop_cases(now):
    """(name, files, files that appear after two seconds, seconds to run)."""

    def health(age, digest=NEW):
        return b"timestamp=%d\ndigest=%s\nversion=1\n" % (now - age, digest)

    states = {
        "swap": state_bytes(now - 5),
        "same": state_bytes(now - 5, proven=NEW),
        "no-proven": state_bytes(now - 700, proven=b""),
        "expired": state_bytes(now - 700),
        "no-since": state_bytes(None),
        "future-since": state_bytes(now + 3600),
        "huge-since": state_bytes(9223372036854775807),
        "bad-digest": state_bytes(now - 700, desired=b"--privileged"),
    }
    containers = {
        "absent": {},
        "stopped": {"inspect": b"false 0 sha256:image\n"},
        "new": {"inspect": b"true 0 sha256:image\n", "repodigests": digest_line(NEW)},
        "old": {"inspect": b"true 0 sha256:image\n", "repodigests": digest_line(OLD)},
        "foreign": {"inspect": b"true 0 i\n", "repodigests": b"other.example/a@" + OTHER},
        "unresolved": {"inspect": b"true 0 i\n"},
        "crashing": {"inspect": b"true 3 i\n", "repodigests": digest_line(NEW)},
    }
    healths = {
        "none": None,
        "fresh": health(1),
        "stale": health(200),
        "future": health(-3600),
        "other": health(1, OTHER),
        "truncated": health(1)[:25],
    }
    for (s, state), (c, container), (h, report) in itertools.product(
        states.items(), containers.items(), healths.items()
    ):
        if h not in ("none", "fresh") and s not in ("swap", "expired"):
            continue
        files = {"state.env": state, **container}
        if report is not None:
            files["health.env"] = report
        yield f"{s}/{c}/{h}", files, {}, 2.5
    for failing in ("failtag", "failcompose"):
        for s in ("swap", "same", "expired"):
            for c in ("absent", "new", "crashing"):
                files = {"state.env": states[s], failing: b"", **containers[c]}
                yield f"{failing}/{s}/{c}", files, {}, 2.5
    for i, data in enumerate(ODD[:12] + [FULL_STATE[:n] for n in range(0, 100, 7)]):
        yield f"corrupt-state-{i}", {"state.env": data}, {}, 2.5
    yield "missing-state", {}, {}, 2.5
    # The report arrives while the watchdog waits; the next poll must see it.
    late = {"health.env": health(-2)}
    yield "late-report", {"state.env": states["swap"], **containers["new"]}, late, 7.0
    yield (
        "late-crash",
        {"state.env": states["swap"], **containers["new"]},
        {"inspect": b"true 3 i\n"},
        7.0,
    )


def led_loop_cases(now):
    def status(age, cloud=b"ok", fault=b"none", control=b"ok"):
        template = b"timestamp=%d\ncloud_contact=%s\nfault=%s\ncontrol=%s\n"
        return template % (now - age, cloud, fault, control)

    states = [None, state_bytes(now - 1000), state_bytes(None), state_bytes(now + 3600), b"junk\n"]
    healths = [
        None,
        b"timestamp=%d\ndigest=%s\n" % (now - 10, NEW),
        b"timestamp=%d\ndigest=%s\n" % (now - 1000, NEW),
        b"timestamp=%d\ndigest=%s\n" % (now + 3600, NEW),
        b"timestamp=%d\ndi" % (now - 10),
    ]
    agents = [
        None,
        status(10),
        status(10, b"lost"),
        status(10, fault=b"open"),
        status(10, control=b"stalled"),
        status(1000),
        status(-3600),
        status(10)[:30],
    ]
    registrations = [None, b"status=waiting_for_assignment\n", b"status=assigned\n", b"x"]
    combos = list(itertools.product(states, healths, agents))
    cases = [(s, h, a, None) for s, h, a in combos]
    cases += [(states[1], healths[1], agents[1], r) for r in registrations]
    for i, (state, health, agent, registration) in enumerate(cases):
        inputs = {
            "state.env": state,
            "health.env": health,
            "agent.env": agent,
            "registration": registration,
        }
        yield str(i), {k: v for k, v in inputs.items() if v is not None}


def batches(items, size):
    items = list(items)
    for start in range(0, len(items), size):
        yield items[start : start + size]


def run_loops(cases, prepare, size):
    """Starts both programs for a batch of cases, lets them run, stops them."""
    for batch in batches(cases, size):
        running, later = [], []
        for case in batch:
            for side in ("go", "rust"):
                directory, argv, appearing = prepare(case, side)
                errors = open(os.path.join(directory, "stderr"), "wb")  # noqa: SIM115
                process = subprocess.Popen(argv, cwd=directory, stderr=errors, stdout=errors)  # noqa: S603 -- own programs
                running.append((process, errors))
                later.extend((os.path.join(directory, k), v) for k, v in appearing.items())
        seconds = max(case[-1] for case in batch)
        if later:
            time.sleep(2)
            for path, data in later:
                write(path, data)
            seconds -= 2
        time.sleep(seconds)
        for process, errors in running:
            process.kill()
            process.wait()
            errors.close()
        yield batch


def watchdog_loops(report, go, rust, base):
    cases = list(watchdog_loop_cases(int(time.time())))
    binaries = {"go": go, "rust": rust}

    def prepare(case, side):
        name, files, appearing, _ = case
        directory = os.path.join(base, "loop", side, name.replace("/", "_"))
        remove(directory)
        for file, data in files.items():
            write(os.path.join(directory, file), data)
        write(os.path.join(directory, "docker"), FAKE_RUNTIME.encode(), 0o755)
        argv = [
            os.path.join(binaries[side], "thermoctl-watchdog"),
            "-file",
            "state.env",
            "-health-file",
            "health.env",
            "-runtime-bin",
            "./docker",
            "-runtime-compose",
            "compose.yml",
            "-runtime-repo",
            REPO.decode(),
        ]
        return directory, argv, appearing

    for long_running in (False, True):
        group = [c for c in cases if (c[-1] > 5) == long_running]
        for batch in run_loops(group, prepare, 40):
            for name, files, _, _ in batch:
                results = []
                for side in ("go", "rust"):
                    directory = os.path.join(base, "loop", side, name.replace("/", "_"))
                    kept = {f: read(os.path.join(directory, f)) for f in files}
                    calls = read(os.path.join(directory, "calls"))
                    errors = comparable(
                        read(os.path.join(directory, "stderr")), files.get("state.env")
                    )
                    results.append((calls, errors, kept, sorted(os.listdir(directory))))
                report.same("watchdog loop: runtime calls, log, files", name, *results)


def led_loops(report, go, rust, base):
    cases = [(name, files, 1.0) for name, files in led_loop_cases(int(time.time()))]
    binaries = {"go": go, "rust": rust}
    attributes = ("brightness", "trigger", "delay_on", "delay_off")

    def prepare(case, side):
        name, files, _ = case
        directory = os.path.join(base, "leds", side, name)
        remove(directory)
        for file, data in files.items():
            write(os.path.join(directory, file), data)
        for led in ("device", "system"):
            write(os.path.join(directory, led, "brightness"), b"")
        argv = [os.path.join(binaries[side], "thermoctl-leds")]
        for flag, value in [
            ("state-file", "state.env"),
            ("health-file", "health.env"),
            ("registration-status-file", "registration"),
            ("agent-status-file", "agent.env"),
            ("led-device", "device/brightness"),
            ("led-system", "system/brightness"),
            ("stale-after", "6m0s"),
        ]:
            argv += [f"-{flag}", value]
        return directory, argv, {}

    for batch in run_loops(cases, prepare, 60):
        for name, files, _ in batch:
            results = []
            for side in ("go", "rust"):
                directory = os.path.join(base, "leds", side, name)
                leds = [
                    read(os.path.join(directory, led, a))
                    for led in ("device", "system")
                    for a in attributes
                ]
                errors = comparable(
                    read(os.path.join(directory, "stderr")), b"".join(files.values())
                )
                results.append((leds, errors))
            report.same("leds loop: sysfs files, log", name, *results)

    arguments = ["-led-device", "no/brightness", "-led-system", "none/brightness"]
    results = [run([os.path.join(d, "thermoctl-leds"), *arguments], cwd=base) for d in (go, rust)]
    report.same("leds loop: sysfs files, log", "no-led-driver", *results)
