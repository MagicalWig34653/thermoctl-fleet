#!/usr/bin/env bash
# thermoctl-agent-token -- gives the agent its thermoctl token (card 8ACFE50A).
# Installed as /usr/local/bin/thermoctl-agent-token, run by
# thermoctl-agent-token.timer every 10 minutes.
#
# The agent reads `GET /api/v1/health` with a token that holds `health.read`
# and nothing else (specification sections 4 and 10). thermoctl ties every
# token to a user, so there is none before thermoctl's own first setup: until
# then this script does nothing and says so. Afterwards it asks thermoctl, in
# its own container and with its own code, whether the token in the file
# still works (not revoked, not expired, owner still active and still holding
# `health.read`). Only if not, it revokes the previous agent tokens and issues
# a new one for the first active user who holds `health.read`, with an audit
# entry (source "system").
#
# The token never leaves the device: it goes over stdin/stdout between
# thermoctl's container and this script, never as an argument, never into a
# log, and lands in /var/lib/thermoctl-agent/thermoctl-token (0600, owned by
# the agent's uid 10002), the default `--thermoctl-token-file` of
# `python -m agent run`.
set -euo pipefail
umask 077

TOKEN_FILE=/var/lib/thermoctl-agent/thermoctl-token
AGENT_UID=10002

# Read with the agent's rights, not root's: the agent owns the directory and
# could put a symlink to any root file there. Missing or unreadable: empty.
current="$(setpriv --reuid="$AGENT_UID" --regid="$AGENT_UID" --clear-groups \
  head -c 512 -- "$TOKEN_FILE" 2>/dev/null | tr -d '[:space:]' || true)"

answer="$(printf '%s\n' "$current" | docker exec -i -u thermoctl thermoctl python -c '
import sys

from sqlalchemy import select

from thermoctl import audit
from thermoctl.config import Settings
from thermoctl.db.engine import create_engine_from_settings, session_factory, session_scope
from thermoctl.db.models.credential import ApiToken
from thermoctl.db.models.identity import User
from thermoctl.domain.authz import has_permission, principal_for_token, principal_for_user

try:  # thermoctl moved the token functions into its domain (2026-12-04)
    from thermoctl.domain.credentials.tokens import issue_token, resolve_token, revoke_token
except ModuleNotFoundError:  # gateways still on an older thermoctl image
    from thermoctl.auth.tokens import issue_token, resolve_token, revoke_token

NAME = "thermoctl-fleet-agent"
current = sys.stdin.readline().strip()
factory = session_factory(create_engine_from_settings(Settings()))
with session_scope(factory) as session:
    token = resolve_token(session, current) if current else None
    if token is not None and has_permission(principal_for_token(session, token), "health.read"):
        print("KEEP")
        raise SystemExit(0)
    owner = next(
        (
            user
            for user in session.scalars(
                select(User).where(User.is_active.is_(True)).order_by(User.id)
            )
            if has_permission(principal_for_user(session, user), "health.read")
        ),
        None,
    )
    if owner is None:
        print("NOSETUP")
        raise SystemExit(0)
    for old in session.scalars(
        select(ApiToken).where(ApiToken.name == NAME, ApiToken.revoked_at.is_(None))
    ):
        revoke_token(session, old)
    row, plaintext = issue_token(session, owner, NAME, [("health.read", None)], None)
    audit.record(
        session, source="system", action="token.issued", object_type="api_token",
        object_id=str(row.id), summary=f"Token {NAME!r} für den Fleet-Agenten ausgestellt",
        detail="Rechte: health.read; Ablauf: unbefristet",
    )
    print("NEW " + plaintext)
')"

case "$answer" in
  KEEP)
    exit 0
    ;;
  NOSETUP)
    echo "thermoctl-agent-token: thermoctl is not set up yet (no active user with health.read); trying again later." >&2
    exit 0
    ;;
  "NEW "*)
    token="${answer#NEW }"
    ;;
  *)
    echo "thermoctl-agent-token: unexpected answer from thermoctl" >&2
    exit 1
    ;;
esac

if ! [[ "$token" =~ ^tctl_[A-Za-z0-9_-]+$ ]]; then
  echo "thermoctl-agent-token: thermoctl returned no valid token" >&2
  exit 1
fi

# The temp file lies in root's /var/lib, not in the agent's own directory:
# there the agent (uid 10002 owns it) could swap the temp file for a symlink
# between write and chown, and chown/chmod would follow it to any root file.
# The rename into the agent's directory replaces a name, it never follows one.
# Same file system (/var/lib), so `mv` is a plain rename.
tmp="$(mktemp /var/lib/.thermoctl-agent-token.XXXXXX)"
trap 'rm -f "$tmp"' EXIT
printf '%s\n' "$token" >"$tmp"
chown "$AGENT_UID:$AGENT_UID" "$tmp"
chmod 0600 "$tmp"
mv -f "$tmp" "$TOKEN_FILE"
echo "thermoctl-agent-token: new token for the agent written to $TOKEN_FILE" >&2
