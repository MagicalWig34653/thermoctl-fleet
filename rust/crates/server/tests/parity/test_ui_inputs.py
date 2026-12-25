"""Text a person types, read by both servers: e-mail addresses, display names
and user names, over many random and all assigned characters."""

from __future__ import annotations

import random
import sys
import unicodedata
from pathlib import Path

import httpx
import pytest
from fleet.permissions import Permission

import harness
import ui_support as ui

PIECES = [
    "a", "b", "Z", "0", "9", ".", "..", "@", " ", "\t", '"', "\\", "(", ")", "<", ">", "[",
    "]", ",", ";", ":", "-", "_", "+", "!", "#", "%", "'", "=", "?", "=?utf-8?q?x?=",
    "ä", "é", "名", "\u00a0", "\u200b", "example", ".org", "\r\n", "\u0001",
]


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory):
    root: Path = tmp_path_factory.mktemp("inputs")
    sides = {}
    try:
        for kind in ("python", "rust"):
            url = harness.new_database(root / f"{kind}.db")
            database = ui.Database(url)
            role = database.role("admin", set(Permission))
            account = database.account("admin", role)
            server = ui.new_server(kind, url, root / kind, {})
            browser = ui.Browser(server)
            browser.use(database.session(account))
            sides[kind] = (server, database, browser, account, role)
        yield sides
    finally:
        for side in sides.values():
            side[0].stop()


def post_profile(side, field: str, value: str) -> tuple[int, str | None]:
    _, database, browser, account, _ = side
    database.execute(f"UPDATE ui_users SET {field} = NULL WHERE id = :i", i=account.id)
    response = browser.act("/ui/account/profile", {field: value})
    stored = database.scalar(f"SELECT {field} FROM ui_users WHERE id = :i", i=account.id)
    return response.status_code, stored


def differences(world, field: str, values: list[str]) -> list[tuple[str, object, object]]:
    found = []
    for value in values:
        answers = []
        for kind in ("python", "rust"):
            try:
                answers.append(post_profile(world[kind], field, value))
            except httpx.ReadTimeout:
                raise AssertionError(f"{kind} does not answer {value!r}") from None
        python, rust = answers
        # The one known difference: where the Python parser crashes, the
        # input is refused like any other bad address.
        if python[0] == 500 and rust == (400, None):
            continue
        if python != rust:
            found.append((value, python, rust))
    return found


def test_both_read_e_mail_addresses_alike(world) -> None:
    pick = random.Random(20261223)  # noqa: S311 -- reproducible inputs
    values = [
        "".join(pick.choice(PIECES) for _ in range(pick.randint(1, 7))) for _ in range(900)
    ]
    # Shapes around a real address, so that enough of them are accepted.
    values += [
        f"{pick.choice(PIECES)}a{pick.choice(PIECES)}@b{pick.choice(PIECES)}c"
        for _ in range(600)
    ]
    found = differences(world, "email", values)
    print(f"e-mail inputs compared: {len(values)}")
    assert not found, f"{len(found)} differ, first: {found[:10]!r}"


def assigned() -> list[str]:
    return [
        chr(c) for c in range(1, sys.maxunicode + 1)
        if unicodedata.category(chr(c)) not in ("Cn", "Cs")
    ]


def test_both_call_the_same_characters_printable(world) -> None:
    pick = random.Random(20261223)  # noqa: S311 -- reproducible inputs
    by_category: dict[str, list[str]] = {}
    for char in assigned():
        by_category.setdefault(unicodedata.category(char), []).append(char)
    values = [
        f"a{char}b"
        for chars in by_category.values()
        for char in pick.sample(chars, min(len(chars), 20))
    ]
    values += [f"a{chr(c)}b" for c in (0x378, 0xE000, 0x2FFFF, 0xE0000, 0x10FFFF)]
    found = differences(world, "display_name", values)
    print(f"display names compared: {len(values)}")
    assert not found, f"{len(found)} differ, first: {found[:10]!r}"


def name_chunks(characters: list[str]) -> list[str]:
    """User names that together hold all characters. MariaDB and PostgreSQL
    keep 255 characters of the folded name, SQLite any number."""

    longest = 1500 if harness.server_database.backend() == "sqlite" else 250
    chunks, chunk, length = [], "u", 1
    for char in characters:
        folded = len(unicodedata.normalize("NFKC", char).casefold())
        if length + folded > longest:
            chunks.append(chunk)
            chunk, length = "u", 1
        chunk += char
        length += folded
    return [*chunks, chunk]


def test_both_fold_user_names_alike(world) -> None:
    characters = assigned()
    if harness.server_database.backend() != "sqlite":
        # The private-use characters fold to themselves; SQLite covers them.
        characters = [c for c in characters if unicodedata.category(c) != "Co"]
    chunks = name_chunks(characters)
    stored: dict[str, list[tuple[int, str | None]]] = {}
    for kind, (_, database, browser, _, role) in world.items():
        stored[kind] = []
        for chunk in chunks:
            database.execute("DELETE FROM ui_invitations")
            response = browser.act("/ui/users/invite", {"username": chunk, "role_id": role})
            stored[kind].append(
                (response.status_code, database.scalar("SELECT username FROM ui_invitations"))
            )
    print(f"characters in user names compared: {len(characters)}")
    for chunk, python, rust in zip(chunks, stored["python"], stored["rust"], strict=True):
        assert python[0] == 200, python
        assert rust == python, f"chunk starting at U+{ord(chunk[1]):04X}"
