"""Shared helpers for the differential test."""

import os
import shutil
import stat
import subprocess


class Report:
    def __init__(self):
        self.counts, self.failures = {}, []

    def same(self, group, name, go, rust):
        self.counts[group] = self.counts.get(group, 0) + 1
        if go != rust:
            self.failures.append(f"{group}/{name}:\n  go:   {go!r}\n  rust: {rust!r}"[:1500])


def write(path, data, mode=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(data)
    if mode is not None:
        os.chmod(path, mode)


def read(path):
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except OSError:
        return None


def remove(path):
    if not os.path.lexists(path):
        return
    for directory, names, _ in os.walk(path):
        for name in names:
            child = os.path.join(directory, name)
            if not os.path.islink(child):
                os.chmod(child, 0o700)
    shutil.rmtree(path)


def run(argv, cwd=None):
    done = subprocess.run(argv, capture_output=True, cwd=cwd, timeout=30, check=False)  # noqa: S603 -- programs built by the test itself
    return done.returncode, done.stdout, done.stderr


def mode_of(path):
    return stat.S_IMODE(os.lstat(path).st_mode)
