#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Validate the deploy export from a source checkout using only the standard library."""

import ast
import re
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = Path(".github/workflows/deploy-branch.yml")
TEMPLATE = Path(".env.example")
RENAMED = {"deploy/branch/README.md": "README.md", "deploy/branch/.gitignore": ".gitignore"}
BASE_FILES = {
    "LICENSE",
    "docs/BETRIEB.md",
    "docs/SWARM.md",
    "docs/EINRICHTUNG.md",
    "docs/PROXY.md",
    str(TEMPLATE),
    "deploy/compose/compose.yaml",
    "deploy/compose/setup.sh",
    "deploy/compose/settings.sh",
    "deploy/compose/update.sh",
    "scripts/backup-db.sh",
    "scripts/restore-db.sh",
    "scripts/db-common.sh",
    "deploy/swarm/changes.sh",
    "scripts/check-deploy.py",
    *RENAMED,
}
CONFIG_SUFFIXES = {
    ".conf",
    ".example",
    ".ini",
    ".json",
    ".md",
    ".sh",
    ".toml",
    ".tsv",
    ".yaml",
    ".yml",
}
FORBIDDEN_COMPONENTS = {"backup", "backups", "secrets", "__pycache__"}
ENV_NAME = re.compile(r"^\s*#?\s*([A-Z_][A-Z0-9_]*)\s*=", re.M)
SECRET_ASSIGNMENT = re.compile(
    r"""(?im)^[ \t]*#?[ \t]*["']?(?:[A-Z0-9_]*_)?"""
    r"""(?:TOTP_KEY(?:_NEW)?|PASSWORD|SECRET|API_KEY|PRIVATE_KEY|TOKEN|WEBHOOK_URLS?)"""
    r"""["']?[ \t]*[=:][ \t]*([^\r\n]+)"""
)
# A stack's secret entry names an existing Swarm secret by a variable, it holds no value.
SECRET_REFERENCE = re.compile(
    r'''\{ external: true, name: "\$\{[A-Z_]+(:-[a-z_]+)?\}" \}( # mariadb)?'''
)
SECRET_PATTERNS = re.compile(
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"
    r"|\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{40,})\b"
    r"|\bagent_[A-Za-z0-9_-]+_[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])"
    r"|\bBearer [A-Za-z0-9._~+/-]{25,}"
    r"|\b[a-z][a-z0-9+.-]*://[^\s/@:]+:[^\s/@]+@",
    re.I,
)


def export_mapping(root: Path) -> dict[str, str]:
    workflow = (root / WORKFLOW).read_text()
    body = re.search(r"^([ ]+)python3 - <<'PY'\n(.*?)^\1PY$", workflow, re.M | re.S)
    if body is None:
        raise ValueError("Cannot locate the export Python in the workflow.")
    program = ast.parse(textwrap.dedent(body[2]))
    for node in program.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(name, ast.Name) and name.id == "files" for name in node.targets
        ):
            mapping: object = ast.literal_eval(node.value)
            if (
                not isinstance(node.value, ast.Dict)
                or not isinstance(mapping, dict)
                or len(mapping) != len(node.value.keys)
                or not all(
                    isinstance(key, str) and isinstance(value, str)
                    for key, value in mapping.items()
                )
            ):
                raise ValueError("The export needs a literal mapping of unique source paths.")
            return mapping
    raise ValueError("Cannot locate the export allowlist.")


def push_paths(root: Path) -> list[str]:
    block = re.search(r"^    paths:\n((?:      - .*\n)+)", (root / WORKFLOW).read_text(), re.M)
    if block is None:
        raise ValueError("Cannot locate the push paths in the workflow.")
    paths = [line.strip()[2:].strip("\"'") for line in block[1].splitlines()]
    if any(path.startswith("!") for path in paths):
        raise ValueError("Exclusions in the push paths are not supported.")
    return paths


def fleet_env_names(root: Path) -> set[str]:
    names: set[str] = set()
    fleet = root / "fleet"
    if not fleet.is_dir():
        raise ValueError("Run this checker from a source checkout with fleet/ and the workflow.")
    for path in fleet.rglob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            # Fleet names are constants, including those passed through notifier,
            # throttling and CLI helper functions. Check literal, unprefixed
            # environment lookups as well.
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if re.fullmatch(r"FLEET_[A-Z0-9_]+", node.value):
                    names.add(node.value)
            if (
                isinstance(node, ast.Call)
                and node.args
                and ast.unparse(node.func)
                in {
                    "os.getenv",
                    "getenv",
                    "os.environ.get",
                    "environ.get",
                }
            ):
                name = node.args[0]
            elif isinstance(node, ast.Subscript) and ast.unparse(node.value) in {
                "os.environ",
                "environ",
            }:
                name = node.slice
            else:
                continue
            if isinstance(name, ast.Constant) and isinstance(name.value, str):
                names.add(name.value)
    return names


def secret_line(contents: str) -> int | None:
    match = SECRET_PATTERNS.search(contents)
    if match is not None:
        return contents.count("\n", 0, match.start()) + 1
    for match in SECRET_ASSIGNMENT.finditer(contents):
        value = match[1].strip().strip("\"'")
        placeholder = re.fullmatch(r"<[A-Z_]+>", value) or SECRET_REFERENCE.fullmatch(value)
        if value and not placeholder:
            return contents.count("\n", 0, match.start(1)) + 1
    return None


def check(root: Path) -> list[str]:
    files = export_mapping(root)
    expected = BASE_FILES | {
        path.relative_to(root).as_posix()
        for directory in ("deploy", "scripts")
        for path in (root / directory).rglob("*")
        if path.is_file() or path.is_symlink()
    }
    errors = [f"Missing from allowlist: {path}" for path in sorted(expected - files.keys())]
    # A shipped file outside `paths` would change on main without ever reaching `deploy`.
    # Only literal paths and `directory/**` count, anything else is reported as uncovered.
    paths = push_paths(root)
    errors += [
        f"Missing from workflow paths: {name}"
        for name in files
        if not any(
            name == pattern or (pattern.endswith("/**") and name.startswith(pattern[:-2]))
            for pattern in paths
        )
    ]
    for name, target in files.items():
        relative = Path(name)
        path = root / relative
        if (
            target != RENAMED.get(name, name)
            or name not in expected
            or relative.as_posix() != name
            or ".." in relative.parts
            or relative.is_absolute()
            or (
                relative.parts[0] == "deploy"
                and name not in BASE_FILES
                and relative.suffix not in CONFIG_SUFFIXES
            )
            or (
                relative.parts[0] == "scripts"
                and name not in BASE_FILES
                and relative.suffix != ".sh"
            )
            or FORBIDDEN_COMPONENTS.intersection(relative.parts)
            or (
                name not in BASE_FILES
                and any(part.startswith(".") or ".env" in part for part in relative.parts)
            )
        ):
            errors.append(f"Disallowed export path: {name} -> {target}")
            continue
        if not path.is_file() or path.resolve() != path:
            errors.append(f"Missing file or symlink in allowlist: {name}")
            continue
        try:
            contents = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            errors.append(f"Export must be UTF-8 text: {name}")
            continue
        line = secret_line(contents)
        if line is not None:
            errors.append(f"Possible secret in {name}, line {line}")
    template = root / TEMPLATE
    if template.is_file() and template.resolve() == template:
        names = set(ENV_NAME.findall(template.read_text()))
        errors.extend(
            f"Missing environment variable: {name}"
            for name in sorted(fleet_env_names(root) - names)
        )
    return errors


def main() -> int:
    try:
        errors = check(ROOT)
    except (OSError, ValueError, SyntaxError, TypeError) as exc:
        # Parse errors can contain source text. Report only the error category.
        errors = [f"Cannot validate deploy files ({type(exc).__name__})."]
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print("Deploy allowlist and environment template passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
