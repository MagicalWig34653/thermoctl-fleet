"""The Python agent's own stream client, executor and result upload, with the
shell socket pointed at a scripted one. Same command line as
`rust_agent_harness.rs`; prints one result per line and ends after COUNT
maintenance requests.

    python_agent_harness.py BASE CA TOKEN APARTMENT PUBLIC_KEY STATE_DIR SHELL_SOCKET COUNT
"""

from __future__ import annotations

import functools
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[5]))

from agent.commands_channel import MaintenanceReceived, receive_commands  # noqa: E402
from agent.maintenance import (  # noqa: E402
    MaintenanceExecutor,
    MaintenanceSources,
    load_maintenance_public_key,
    report_maintenance_result,
    run_shell_via_socket,
)
from agent.transport import build_client  # noqa: E402


def main() -> None:
    base, ca, token, apartment, public_key, state, shell_socket, count = sys.argv[1:]
    state_dir = Path(state)
    executor = MaintenanceExecutor(
        apartment_id=apartment,
        public_key=load_maintenance_public_key(Path(public_key)),
        state_path=state_dir / "maintenance-state.json",
        local_log_path=state_dir / "local.log",
        sources=MaintenanceSources(
            state_dir=state_dir,
            shell_runner=functools.partial(run_shell_via_socket, socket_path=Path(shell_socket)),
        ),
    )
    left = int(count)
    with build_client(base, ca_file=ca, timeout=10.0) as http:
        http.headers["Authorization"] = f"Bearer {token}"
        stream = receive_commands(http, state_dir / "last-event-id")
        for item in stream:
            if not isinstance(item, MaintenanceReceived):
                continue
            result = executor.handle(item.request)
            report_maintenance_result(http, result)
            print(result.model_dump_json(), flush=True)
            left -= 1
            if left == 0:
                stream.close()
                return


if __name__ == "__main__":
    main()
