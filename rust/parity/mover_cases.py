"""Restore mover: generated staging and live directories, one run each, then SIGKILL before
every file-changing system call, followed by a second run."""

import hashlib
import json
import os
import re

import systrace
from common import mode_of, read, remove, run, write

PROGRAM = "thermoctl-restore-mover"
DB, Z2M, BACKUP = b"thermoctl-db-bytes", b"z2m-db-bytes", b"z2m-backup-bytes"
DATA = {
    "thermoctl.db": DB,
    "zigbee2mqtt/database.db": Z2M,
    "zigbee2mqtt/coordinator_backup.json": BACKUP,
}
LIVE = {
    "thermoctl.db": "live/thermoctl/thermoctl.db",
    "zigbee2mqtt/database.db": "live/zigbee2mqtt/database.db",
    "zigbee2mqtt/coordinator_backup.json": "live/zigbee2mqtt/coordinator_backup.json",
}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def entry(path, data=None, **changes):
    data = DATA.get(path, b"x") if data is None else data
    return {"path": path, "size_bytes": len(data), "sha256": sha(data), **changes}


def manifest(files=None, backup_id="backup-1"):
    files = [entry(p) for p in DATA] if files is None else files
    document = {"backup_id": backup_id, "staged_at": "2026-01-01T00:00:00Z", "files": files}
    return json.dumps(document).encode()


class World:
    """One case directory: staging/, live/ and status/."""

    def __init__(self, root, document=None, staged=tuple(DATA)):
        self.root = root
        self.flags = {}
        remove(root)
        for directory in ("live/thermoctl", "live/zigbee2mqtt", "status", "staging"):
            os.makedirs(self.path(directory))
        for name in staged:
            write(self.path("staging", name), DATA[name], 0o600)
        if document is not False:
            write(self.path("staging/manifest.json"), document or manifest(), 0o600)

    def path(self, *parts):
        return os.path.join(self.root, *parts)

    def journal(self, files=tuple(DATA), document=None, backup_id="backup-1", raw=None):
        document = read(self.path("staging/manifest.json")) if document is None else document
        records = [{"final_path": self.path(LIVE[f]), "sha256": sha(DATA[f])} for f in files]
        data = {"backup_id": backup_id, "manifest_sha256": sha(document), "files": records}
        write(self.path("status/journal.json"), raw or json.dumps(data).encode(), 0o600)

    def argv(self, binaries):
        flags = {
            "staging-dir": self.path("staging"),
            "thermoctl-db-file": self.path(LIVE["thermoctl.db"]),
            "zigbee2mqtt-dir": self.path("live/zigbee2mqtt"),
            "status-file": self.path("status/status.json"),
            "journal-file": self.path("status/journal.json"),
            **self.flags,
        }
        argv = [os.path.join(binaries, PROGRAM)]
        for name, value in flags.items():
            argv += [f"-{name}", value]
        return argv

    def snapshot(self):
        """Every entry with type, mode and content; random names and times are masked."""
        found = []
        for directory, directories, files in os.walk(self.root):
            for name in directories + files:
                path = os.path.join(directory, name)
                relative = os.path.relpath(path, self.root)
                if name.startswith(".thermoctl-restore-mover-"):
                    relative = os.path.join(os.path.dirname(relative), "temp")
                if os.path.islink(path):
                    target = os.readlink(path).replace(self.root, "<root>")
                    found.append((relative, "link", target))
                    continue
                info = os.lstat(path)
                if os.path.isdir(path):
                    found.append((relative, "dir", mode_of(path)))
                    continue
                if not os.path.isfile(path):
                    found.append((relative, "special", mode_of(path)))
                    continue
                if not info.st_mode & 0o400:
                    found.append((relative, "unreadable", mode_of(path)))
                    continue
                data = read(path)
                if relative.startswith("status/"):
                    # The status file, or the temporary file a killed run left of it.
                    data = re.sub(rb'"timestamp": \d+', b'"timestamp": T', data)
                if relative.startswith("status/journal"):
                    data = data.replace(self.root.encode(), b"<root>")
                found.append((relative, "file", mode_of(path), info.st_nlink, info.st_gid, data))
        return sorted(found, key=repr)


def replace_with_link(world, name, target):
    remove_any(world.path(name))
    os.symlink(target, world.path(name))


def remove_any(path):
    if os.path.isdir(path) and not os.path.islink(path):
        remove(path)
    elif os.path.lexists(path):
        os.remove(path)


def cases():
    """(name, function that builds the world in a given directory)."""

    def plain(name, document=None, staged=tuple(DATA), then=None):
        def build(root):
            world = World(root, document, staged)
            if then:
                then(world)
            return world

        return name, build

    yield plain("success")
    yield plain("database-only", manifest([entry("thermoctl.db")]), ["thermoctl.db"])
    yield plain("no-manifest", False)
    yield plain("no-staging", then=lambda w: remove(w.path("staging")))
    yield plain("empty-db", then=lambda w: write(w.path(LIVE["thermoctl.db"]), b""))
    whole = manifest()
    for length in range(len(whole)):
        yield plain(f"manifest-truncated-{length}", whole[:length] or b"")
    for position in range(0, len(whole), 3):
        for byte in (b"\xff", b'"', b"0"):
            yield plain(
                f"manifest-corrupt-{position}-{byte.hex()}",
                whole[:position] + byte + whole[position + 1 :],
            )
    for name, identifier in [
        ("html", "a<b>&c"),
        ("control", "a\x00\x01\x08\x0c\n\r\t\x1f\x7f"),
        ("unicode", "Wohnung-\u00e4\u2028\u2029\U0001f600"),
        ("quote", 'a"b\\c'),
    ]:
        yield plain(f"backup-id-{name}", manifest(backup_id=identifier))
    yield plain("backup-id-invalid-utf8", whole.replace(b"backup-1", b"b\xff\xfe\xc3"))
    files = [entry(p) for p in DATA]
    keys = whole.replace(b'"backup_id"', b'"Backup_ID"').replace(b'"files"', b'"FILES"')
    yield plain("keys-case", keys)
    yield plain("keys-fold", whole.replace(b'"sha256"', '"\u017fha256"'.encode()))
    again = whole[:-1] + b', "files": [{}, {}, {}], "backup_id": null}'
    yield plain("files-twice", again)
    yield plain("files-shrunk-and-grown", whole[:-1] + b', "files": [{}], "files": [{},{},{}]}')
    yield plain("files-emptied", whole[:-1] + b', "files": [], "files": [{},{},{}]}')
    yield plain("files-null", whole[:-1] + b', "files": null}')
    for name, document in [
        ("null", b"null"),
        ("array", b"[]"),
        ("too-large", b" " * 65537),
        ("largest", whole + b" " * (65536 - len(whole))),
        ("float-size", manifest([entry("thermoctl.db", size_bytes=18.0)])),
        ("big-size", manifest([entry("thermoctl.db", size_bytes=2**63)])),
        ("string-size", manifest([entry("thermoctl.db", size_bytes="18")])),
        ("negative-size", manifest([entry("thermoctl.db", size_bytes=-1)])),
        ("duplicate", manifest([files[0], files[0]])),
        ("no-files", manifest([])),
        ("no-id", manifest(backup_id="")),
        ("hash-upper", manifest([entry("thermoctl.db", sha256=sha(DB).upper())])),
        ("hash-empty", manifest([entry("thermoctl.db", sha256="")])),
    ]:
        staged = ["thermoctl.db"] if name.startswith(("float", "big", "string", "hash")) else DATA
        yield plain(f"manifest-{name}", document, staged)
    for path in ["", ".", "..", "/etc/passwd", "../x", "a//b", "other.db", "zigbee2mqtt/x", "a/b"]:
        yield plain(f"manifest-path {path!r}", manifest([entry(path)]))
    for name in DATA:
        for label, data in [
            ("short", DATA[name][:-1]),
            ("changed", b"X" + DATA[name][1:]),
            ("empty", b""),
            ("longer", DATA[name] + b"!"),
        ]:
            yield plain(
                f"staged-{label}-{name}",
                then=lambda w, n=name, d=data: write(w.path("staging", n), d),
            )
        yield plain(f"staged-missing-{name}", staged=[n for n in DATA if n != name])
        yield plain(
            f"staged-link-{name}",
            then=lambda w, n=name: replace_with_link(w, f"staging/{n}", "/etc/hostname"),
        )
        yield plain(
            f"staged-hardlink-{name}",
            then=lambda w, n=name: os.link(w.path("staging", n), w.path("elsewhere")),
        )
        yield plain(
            f"staged-directory-{name}",
            then=lambda w, n=name: (
                os.remove(w.path("staging", n)),
                os.mkdir(w.path("staging", n)),
            ),
        )
        yield plain(
            f"staged-fifo-{name}",
            then=lambda w, n=name: (
                os.remove(w.path("staging", n)),
                os.mkfifo(w.path("staging", n)),
            ),
        )
        yield plain(
            f"staged-unreadable-{name}",
            then=lambda w, n=name: os.chmod(w.path("staging", n), 0),
        )
        yield plain(
            f"live-present-{name}",
            then=lambda w, n=name: write(w.path(LIVE[n]), b"tenant-data"),
        )
        yield plain(
            f"live-dangling-link-{name}",
            then=lambda w, n=name: os.symlink(w.path("nowhere"), w.path(LIVE[n])),
        )
        yield plain(
            f"live-directory-{name}",
            then=lambda w, n=name: os.mkdir(w.path(LIVE[n])),
        )
    for extra in ["x", "zigbee2mqtt/x", "zigbee2mqtt/thermoctl.db"]:
        yield plain(f"extra-{extra}", then=lambda w, e=extra: write(w.path("staging", e), b"x"))
    yield plain("zigbee-unlisted", manifest([entry("thermoctl.db")]))
    yield plain(
        "zigbee-is-file",
        then=lambda w: (
            remove(w.path("staging/zigbee2mqtt")),
            write(w.path("staging/zigbee2mqtt"), b"x"),
        ),
    )
    for name in [
        "staging",
        "staging/zigbee2mqtt",
        "staging/manifest.json",
        "live/zigbee2mqtt",
        "live/thermoctl",
    ]:

        def move_and_link(w, n=name):
            os.rename(w.path(n), w.path("moved"))
            os.symlink(w.path("moved"), w.path(n))

        yield plain(f"linked-{name}", then=move_and_link)
    yield plain("destination-missing", then=lambda w: os.rmdir(w.path("live/zigbee2mqtt")))
    yield plain("destination-read-only", then=lambda w: os.chmod(w.path("live/zigbee2mqtt"), 0o500))
    yield plain("status-dir-missing", then=lambda w: os.rmdir(w.path("status")))
    yield plain("status-is-directory", then=lambda w: os.mkdir(w.path("status/status.json")))
    yield plain("journal-is-directory", then=lambda w: os.mkdir(w.path("status/journal.json")))

    def partial(world, renamed=("thermoctl.db", "zigbee2mqtt/database.db")):
        world.journal()
        for name in renamed:
            write(world.path(LIVE[name]), DATA[name], 0o644)

    def with_partial(name, then=None, renamed=("thermoctl.db", "zigbee2mqtt/database.db")):
        def build(world):
            partial(world, renamed)
            if then:
                then(world)

        return plain(name, then=build)

    for count in range(4):
        yield with_partial(f"resume-{count}", renamed=tuple(DATA)[:count])
    yield with_partial(
        "resume-tampered", lambda w: write(w.path(LIVE["thermoctl.db"]), b"tampered")
    )
    yield with_partial(
        "resume-other-id",
        lambda w: write(w.path("staging/manifest.json"), manifest(backup_id="b2")),
    )
    yield with_partial(
        "resume-other-manifest", lambda w: write(w.path("staging/manifest.json"), manifest() + b" ")
    )
    yield with_partial("resume-unrecorded", lambda w: w.journal(["thermoctl.db"]))
    yield with_partial("resume-no-journal", lambda w: os.remove(w.path("status/journal.json")))
    yield with_partial(
        "resume-linked-live",
        lambda w: (
            write(w.path("copy"), DB),
            replace_with_link(w, LIVE["thermoctl.db"], w.path("copy")),
        ),
    )
    yield with_partial(
        "resume-hardlinked-live", lambda w: os.link(w.path(LIVE["thermoctl.db"]), w.path("second"))
    )
    yield with_partial(
        "resume-leftover-temp",
        lambda w: write(w.path("live/thermoctl/.thermoctl-restore-mover-0f.tmp"), b"half"),
    )
    yield with_partial("resume-staged-gone", lambda w: os.remove(w.path("staging/thermoctl.db")))
    # A cleanup that was cut off: everything is in place, staged entries are already gone.
    in_place = tuple(DATA)
    for label, gone in [
        ("files", ["staging/thermoctl.db"]),
        ("directory", ["staging/thermoctl.db", "staging/zigbee2mqtt"]),
        ("manifest", ["staging/thermoctl.db", "staging/zigbee2mqtt", "staging/manifest.json"]),
    ]:

        def drop(w, names=gone):
            for name in names:
                remove_any(w.path(name))

        def drop_and_change(w, names=gone):
            drop(w, names)
            write(w.path(LIVE["thermoctl.db"]), b"written since")

        yield with_partial(f"cleanup-cut-off-{label}", drop, in_place)
        yield with_partial(f"cleanup-cut-off-{label}-changed", drop_and_change, in_place)
    # The flag with a trailing slash.
    yield plain(
        "slash-success",
        then=lambda w: w.flags.update({"zigbee2mqtt-dir": w.path("live/zigbee2mqtt") + "/"}),
    )
    yield with_partial(
        "slash-resume",
        lambda w: w.flags.update({"zigbee2mqtt-dir": w.path("live/zigbee2mqtt") + "/"}),
    )

    def journal_bytes(name, change):
        def build(world):
            partial(world)
            data = read(world.path("status/journal.json"))
            write(world.path("status/journal.json"), change(data))

        return plain(name, then=build)

    # The journal holds absolute paths, so its length is the same on both sides.
    for length in range(0, 640, 7):
        yield journal_bytes(f"resume-journal-truncated-{length}", lambda d, n=length: d[:n])
    for position in range(0, 640, 11):
        yield journal_bytes(
            f"resume-journal-corrupt-{position}", lambda d, n=position: d[:n] + b"~" + d[n + 1 :]
        )
    yield journal_bytes("resume-journal-too-large", lambda d: d + b" " * 65536)
    yield journal_bytes("resume-journal-twice", lambda d: d[:-1] + b',"files":[{},{},{}]}')


def outcome(world, binaries):
    code, out, _ = run(world.argv(binaries))
    return code, out, world.snapshot()


def single_runs(report, go, rust, base):
    # Both sides use the same path, one after the other: paths end up inside the journal.
    root = os.path.join(base, "mover")
    for name, build in cases():
        results = [outcome(build(root), binaries) for binaries in (go, rust)]
        report.same("restore mover: exit code and files", name, *results)


def kill_scenarios():
    wanted = [
        "success",
        "database-only",
        "resume-2",
        "resume-0",
        "staged-changed-thermoctl.db",
        "staged-short-zigbee2mqtt/database.db",
        "destination-read-only",
        "backup-id-html",
        "manifest-no-files",
        "live-present-thermoctl.db",
    ]
    found = dict(cases())
    return [(name, found[name]) for name in wanted]


def normalised(operations):
    """Go syncs the destination directories in map order; sort such neighbours."""
    result, block = [], []
    for operation in operations:
        if operation.startswith("fsync /") and operation.split("/")[-1] in (
            "thermoctl",
            "zigbee2mqtt",
        ):
            block.append(operation)
            continue
        result += sorted(block) + [operation]
        block = []
    return result + sorted(block)


def kills(report, go, rust, base):
    root = os.path.join(base, "mover")
    sides = {"go": go, "rust": rust}
    for name, build in kill_scenarios():
        traces = {}
        for side, binaries in sides.items():
            world = build(root)
            operations, code = systrace.run(world.argv(binaries), root)
            traces[side] = (normalised(operations), code, world.snapshot())
        report.same("restore mover: order of file operations", name, traces["go"], traces["rust"])
        for step in range(1, len(traces["go"][0]) + 1):
            killed, resumed = {}, {}
            for side, binaries in sides.items():
                world = build(root)
                _, code = systrace.run(world.argv(binaries), root, kill_before=step)
                # A program that is already done at this step shows as a difference.
                killed[side] = (code is None, world.snapshot())
                # The next run, by the same program and by the other one.
                resumed[side] = outcome(world, binaries)
                other = sides["rust" if side == "go" else "go"]
                world = build(root)
                systrace.run(world.argv(binaries), root, kill_before=step)
                resumed[f"{side}, then other"] = outcome(world, other)
            label = f"{name} before step {step}"
            report.same("restore mover: SIGKILL, state left", label, killed["go"], killed["rust"])
            report.same("restore mover: SIGKILL, next run", label, resumed["go"], resumed["rust"])
            report.same(
                "restore mover: SIGKILL, next run by the other program",
                label,
                resumed["go, then other"],
                resumed["rust, then other"],
            )
