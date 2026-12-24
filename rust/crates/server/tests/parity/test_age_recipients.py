"""Which age recipients are accepted: random ones from pyrage, written in
other ways and damaged, sent to both servers."""

from __future__ import annotations

import random
from pathlib import Path

import httpx
import pyrage

import harness
from test_http import TOKEN, seed

CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"


def checksummed(prefix: str, data: list[int], constant: int = 1) -> str:
    """Bech32 with a correct checksum over any data, so that the rules behind
    the checksum are reached."""

    def polymod(values: list[int]) -> int:
        chk = 1
        for value in values:
            top = chk >> 25
            chk = (chk & 0x1FFFFFF) << 5 ^ value
            for i, gen in enumerate((0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)):
                chk ^= gen if (top >> i) & 1 else 0
        return chk

    expanded = [ord(c) >> 5 for c in prefix] + [0] + [ord(c) & 31 for c in prefix]
    mod = polymod(expanded + data + [0] * 6) ^ constant
    check = [(mod >> 5 * (5 - i)) & 31 for i in range(6)]
    return prefix + "1" + "".join(CHARSET[v] for v in data + check)


def recipients() -> list[str]:
    pick = random.Random(20261223)  # noqa: S311 -- reproducible inputs
    values: list[str] = []
    for _ in range(40):
        good = str(pyrage.x25519.Identity.generate().to_public())
        place = pick.randrange(len(good))
        other = pick.choice(CHARSET + "1bio!")
        values += [
            good,
            good.upper(),
            f"  {good}\n",
            f"\x1c{good}",
            good[:place] + other + good[place + 1:],
            good[:place] + good[place + 1:],
            good[:place] + other + good[place:],
            good[:place] + good[place].upper() + good[place + 1:],
        ]
        data = [CHARSET.index(c) for c in good[4:-6]]
        values += [
            checksummed("age", data),
            checksummed("age", data[:-1] + [data[-1] | pick.randrange(1, 16)]),
            checksummed("age", data[:-1]),
            checksummed("age", data + [0]),
            checksummed("agf", data),
            checksummed("age1", data),
            checksummed("age", data, 0x2BC830A3),
        ]
    return values


def test_both_accept_the_same_recipients(tmp_path: Path) -> None:
    harness.rust_binary()
    source = tmp_path / "python.db"
    url = harness.new_database(source)
    seed(url)
    other = harness.clone(source, tmp_path / "rust.db")
    servers = [
        harness.Server("python", url, tmp_path / "python-files", {}),
        harness.Server("rust", other, tmp_path / "rust-files", {}),
    ]
    differences = []
    accepted = 0
    values = recipients()
    try:
        for server in servers:
            server.start()
        for value in values:
            python, rust = (
                httpx.post(
                    f"{server.base}/v1/device/age-recipient",
                    json={"recipient": value},
                    headers={"Authorization": f"Bearer {TOKEN}"},
                ).status_code
                for server in servers
            )
            # The first is stored; another valid one then conflicts with it.
            accepted += python in (200, 409)
            if python != rust:
                differences.append((value, python, rust))
    finally:
        for server in servers:
            server.stop()
    print(f"age recipients compared: {len(values)}, accepted by Python: {accepted}")
    assert accepted >= 40
    assert not differences, f"{len(differences)} differ, first: {differences[:6]!r}"
