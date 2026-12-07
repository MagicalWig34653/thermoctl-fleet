"""The control probe's way to thermoctl (card E5305D78, owner decision 10): the
agent's half of the maintenance tools `control_probe` and `control_probe_status`.

thermoctl keeps every rule of the probe itself (`POST /api/v1/control-probe`,
permission `control.probe`): one ordinary on/off output, at most five minutes,
back to control by itself, refused in the dry run, in emergency operation, during
another probe and in the pause after it. The agent only decides *whether* the call
goes out (signed grant with class `fix`, `agent.maintenance`), and passes nothing
but the output number and, from the signed grant, person and grant id.

Same rules as `agent.thermoctl_reader`: address and token file are local
configuration, the cloud sets neither; the token goes to that one address, no
redirects, no proxy from the environment, never logged. Any answer other than the
documented one raises -- the executor turns that into the fixed `tool_failed`, and
an answer with a field more than documented (a reading, say) is refused, not
passed through.
"""

from __future__ import annotations

from pathlib import Path

import httpx

from protocol.maintenance import ControlProbeOutput, ControlProbeStatusOutput

_PATH = "/api/v1/control-probe"
_TIMEOUT_S = 5.0


class ThermoctlProbeClient:
    def __init__(
        self,
        base_url: str,
        token_file: Path,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url
        self.token_file = token_file
        self._transport = transport

    def _request(self, method: str, body: dict[str, object] | None = None) -> object:
        token = self.token_file.read_text(encoding="ascii").strip()
        if not token or any(character.isspace() for character in token):
            raise ValueError("token file does not hold one token")
        with httpx.Client(
            base_url=self.base_url,
            timeout=_TIMEOUT_S,
            trust_env=False,
            follow_redirects=False,
            transport=self._transport,
        ) as client:
            response = client.request(
                method, _PATH, json=body, headers={"Authorization": f"Bearer {token}"}
            )
        if response.status_code != 200:
            # 401/403: token without `control.probe`; 404: thermoctl too old.
            raise ValueError(f"{method} {_PATH} answered {response.status_code}")
        return response.json()

    def start(self, output: int, person: str, grant_id: str) -> ControlProbeOutput:
        body = self._request("POST", {"output": output, "person": person, "grant_id": grant_id})
        if not isinstance(body, dict):
            raise ValueError("unexpected answer")
        return ControlProbeOutput.model_validate({**body, "kind": "control_probe"})

    def status(self) -> ControlProbeStatusOutput:
        body = self._request("GET")
        if not isinstance(body, dict):
            raise ValueError("unexpected answer")
        return ControlProbeStatusOutput.model_validate({**body, "kind": "control_probe_status"})


__all__ = ["ThermoctlProbeClient"]
