"""Card 8B15C424: the agent applies the external-Zigbee2MQTT gateway configuration
of the desired state (`agent/gateway_config.py`, `agent.loop.reconcile_desired_state`).

The agent is the security boundary (CLAUDE.md principle 5): everything below is
enforced here even though the fleet's model already checks the syntax. Docker
paths run against the real Docker Engine API double over a Unix socket
(`tests/docker_api_support.py`), the end-to-end test additionally over the real
fleet app under TLS.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from agent import gateway_config
from agent.gateway_config import (
    GatewayConfigRejected,
    check_config,
    managed_env,
    managed_env_of,
    merge_env,
)
from agent.loop import ReconcileOutcome, reconcile_desired_state
from agent.sources import ALLOWED_SOURCES
from protocol.desired_state import DesiredState, Z2mExternalConfig
from tests.docker_api_support import run_fake_docker_api_with_app
from tests.test_agent_reconcile import (
    NOW,
    OLD_THERMOCTL,
    _backup_config,
    _baseline_images,
    _baseline_inspect,
    _container,
    _desired_state,
    _paths,
)

PREFIX = "THERMOCTL_Z2M_EXTERNAL_"
REPO = ALLOWED_SOURCES["thermoctl"]
IMAGE_REF = f"{REPO}@{OLD_THERMOCTL}"
FOREIGN_ENV = ["TZ=Europe/Berlin", f"{PREFIX}PASSWORD=local-only", "THERMOCTL_MQTT_PREFIX=t"]


def _config(**changes: object) -> Z2mExternalConfig:
    base: dict[str, object] = {
        "host": "192.168.1.20",
        "port": 8883,
        "tls": True,
        "ca_cert": "/run/secrets/z2m_ca.pem",
        "username": "thermoctl",
        "password_file": "/run/secrets/z2m_mqtt_password",
        "client_id": "thermoctl-z2m",
        "base_topic": "wohnung/zigbee",
        "devices": ["Fühler Wohnzimmer", "Ventil Wohnzimmer"],
        "allow_switching": True,
    }
    base.update(changes)
    return Z2mExternalConfig.model_validate(base)


def _state(z2m: Z2mExternalConfig | None) -> DesiredState:
    return _desired_state().model_copy(update={"z2m_external": z2m})


def _release(tmp_path: Path, text: str = "# released by the technician\n192.168.1.20\n") -> Path:
    path = tmp_path / "z2m-external-hosts"
    path.write_text(text, encoding="utf-8")
    return path


def _thermoctl(env: list[str], *, health: str | None = None) -> dict[str, Any]:
    container = _container(IMAGE_REF, health=health)
    container["Config"] = {"Image": IMAGE_REF, "Env": list(env)}
    container["Mounts"] = [
        {"Type": "bind", "Source": "/etc/z2m", "Destination": "/run/secrets", "RW": False}
    ]
    return container


def _inspect(env: list[str] | None = None) -> dict[str, dict[str, object]]:
    inspect = _baseline_inspect()
    inspect["thermoctl"] = _thermoctl(FOREIGN_ENV if env is None else env)
    return inspect


class _Clock:
    def __init__(self) -> None:
        self.t = NOW.timestamp()

    def now(self) -> datetime:
        return datetime.fromtimestamp(self.t, tz=UTC)

    def sleep(self, seconds: float) -> None:
        self.t += seconds


_BACKUP_CONFIGS: dict[Path, Any] = {}


def _backup_config_once(tmp_path: Path) -> Any:
    if tmp_path not in _BACKUP_CONFIGS:
        _BACKUP_CONFIGS[tmp_path] = _backup_config(tmp_path)
    return _BACKUP_CONFIGS[tmp_path]


def _reconcile(
    tmp_path: Path,
    desired: DesiredState,
    socket_path: Path,
    *,
    release: Path | None,
    pilot_mode: bool = True,
    clock: _Clock | None = None,
) -> ReconcileOutcome:
    paths = _paths(tmp_path)
    clock = clock or _Clock()
    return reconcile_desired_state(
        desired,
        pilot_mode=pilot_mode,
        backup_config=_backup_config_once(tmp_path),
        watchdog_state_path=paths["watchdog"],
        pending_swap_path=paths["pending"],
        local_log_path=paths["log"],
        now=clock.now,
        health_reader=lambda: "ok",
        outdoor_temp_reader=lambda: 10.0,
        disk_usage_reader=lambda: {"total_bytes": 100, "free_bytes": 50},
        socket_path=socket_path,
        health_deadline_s=30.0,
        poll_interval_s=5.0,
        sleep=clock.sleep,
        z2m_hosts_release_path=release if release is not None else tmp_path / "missing-release",
    )


def _env_of(app: Any) -> list[str]:
    return list(app.inspect["thermoctl"]["Config"]["Env"])


def _mutations(app: Any) -> list[str]:
    return [c for c in app.calls if c.startswith(("POST containers", "DELETE"))]


# -- pure: the mapping to the thermoctl start parameters ------------------------


def test_managed_env_is_exactly_the_thermoctl_contract() -> None:
    assert managed_env(_config()) == {
        f"{PREFIX}HOST": "192.168.1.20",
        f"{PREFIX}PORT": "8883",
        f"{PREFIX}TLS": "true",
        f"{PREFIX}CA_CERT": "/run/secrets/z2m_ca.pem",
        f"{PREFIX}USERNAME": "thermoctl",
        f"{PREFIX}PASSWORD_FILE": "/run/secrets/z2m_mqtt_password",
        f"{PREFIX}CLIENT_ID": "thermoctl-z2m",
        f"{PREFIX}BASE_TOPIC": "wohnung/zigbee",
        f"{PREFIX}DEVICES": '["Fühler Wohnzimmer", "Ventil Wohnzimmer"]',
        f"{PREFIX}ALLOW_SWITCHING": "true",
    }


def test_managed_env_leaves_optional_values_out_and_never_a_password() -> None:
    env = managed_env(Z2mExternalConfig(host="mqtt.local"))
    assert env == {
        f"{PREFIX}HOST": "mqtt.local",
        f"{PREFIX}PORT": "1883",
        f"{PREFIX}TLS": "false",
        f"{PREFIX}BASE_TOPIC": "zigbee2mqtt",
        f"{PREFIX}DEVICES": "[]",
        f"{PREFIX}ALLOW_SWITCHING": "false",
    }
    assert f"{PREFIX}PASSWORD" not in env


def test_managed_env_of_an_off_config_is_empty() -> None:
    assert managed_env(Z2mExternalConfig(host="")) == {}


def test_merge_env_replaces_managed_keys_and_keeps_everything_else() -> None:
    current = [*FOREIGN_ENV, f"{PREFIX}HOST=old", f"{PREFIX}CA_CERT=/run/secrets/old.pem"]
    merged = merge_env(current, managed_env(Z2mExternalConfig(host="mqtt.local")))
    assert "TZ=Europe/Berlin" in merged
    assert "THERMOCTL_MQTT_PREFIX=t" in merged
    # A locally set direct password is never touched (it wins over PASSWORD_FILE in thermoctl).
    assert f"{PREFIX}PASSWORD=local-only" in merged
    assert f"{PREFIX}HOST=mqtt.local" in merged
    assert not [e for e in merged if e.startswith(f"{PREFIX}CA_CERT")]
    assert len([e for e in merged if e.startswith(f"{PREFIX}HOST=")]) == 1


def test_merge_env_with_nothing_managed_removes_every_managed_key_only() -> None:
    current = [*FOREIGN_ENV, *(f"{k}=x" for k in managed_env(_config()))]
    assert sorted(merge_env(current, {})) == sorted(FOREIGN_ENV)


def test_managed_env_of_reads_only_the_ten_managed_keys() -> None:
    read = managed_env_of([*FOREIGN_ENV, f"{PREFIX}HOST=h", f"{PREFIX}PORT=1"])
    assert read == {f"{PREFIX}HOST": "h", f"{PREFIX}PORT": "1"}


# -- pure: what the agent allows -------------------------------------------------


def test_check_accepts_a_released_host_with_mounted_secrets(tmp_path: Path) -> None:
    check_config(_config(), mounts=["/run/secrets"], hosts_release_path=_release(tmp_path))


def test_check_is_case_insensitive_and_ignores_comments(tmp_path: Path) -> None:
    release = _release(tmp_path, "# nope.example\n\nMQTT.Local  \n")
    check_config(Z2mExternalConfig(host="mqtt.local"), mounts=[], hosts_release_path=release)


@pytest.mark.parametrize("text", ["", "# only a comment\n", "10.9.9.9\n", "192.168.1.200\n"])
def test_check_rejects_a_host_the_apartment_did_not_release(tmp_path: Path, text: str) -> None:
    with pytest.raises(GatewayConfigRejected, match="not released"):
        check_config(
            _config(),
            mounts=["/run/secrets"],
            hosts_release_path=_release(tmp_path, text),
        )


def test_check_rejects_everything_without_a_release_file(tmp_path: Path) -> None:
    with pytest.raises(GatewayConfigRejected, match="not released"):
        check_config(_config(), mounts=["/run/secrets"], hosts_release_path=tmp_path / "none")


def test_check_rejects_a_symlinked_release_file(tmp_path: Path) -> None:
    real = _release(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(GatewayConfigRejected, match="not released"):
        check_config(_config(), mounts=["/run/secrets"], hosts_release_path=link)


def test_the_release_file_must_name_the_exact_host_not_a_prefix(tmp_path: Path) -> None:
    with pytest.raises(GatewayConfigRejected, match="not released"):
        check_config(
            Z2mExternalConfig(host="mqtt"),
            mounts=[],
            hosts_release_path=_release(tmp_path, "mqtt.example.com\n"),
        )


@pytest.mark.parametrize("field", ["password_file", "ca_cert"])
@pytest.mark.parametrize("path", ["/etc/passwd", "/var/run/docker.sock", "/run/secretsx/file"])
def test_check_rejects_files_outside_the_secret_directory(
    tmp_path: Path, field: str, path: str
) -> None:
    with pytest.raises(GatewayConfigRejected, match="/run/secrets/"):
        check_config(
            _config(**{field: path}),
            mounts=["/", "/etc", "/var/run", "/run/secretsx"],
            hosts_release_path=_release(tmp_path),
        )


def test_check_rejects_a_secret_that_is_not_mounted_into_the_container(tmp_path: Path) -> None:
    with pytest.raises(GatewayConfigRejected, match="not mounted"):
        check_config(_config(), mounts=["/data"], hosts_release_path=_release(tmp_path))


def test_check_accepts_a_single_file_mount(tmp_path: Path) -> None:
    check_config(
        _config(ca_cert=None),
        mounts=["/run/secrets/z2m_mqtt_password"],
        hosts_release_path=_release(tmp_path),
    )


def test_the_secret_directory_is_a_hard_coded_constant() -> None:
    assert gateway_config.SECRETS_DIR == "/run/secrets/"


# -- reconcile: applying, rolling back, staying out of the way --------------------


def test_reconcile_applies_the_configuration_by_recreating_thermoctl(tmp_path: Path) -> None:
    desired = _state(_config())
    with run_fake_docker_api_with_app(inspect=_inspect(), images=_baseline_images()) as (
        socket_path,
        app,
    ):
        outcome = _reconcile(tmp_path, desired, socket_path, release=_release(tmp_path))

        assert outcome.successful is True
        assert outcome.service == "thermoctl"
        env = _env_of(app)
        assert env.count(f"{PREFIX}HOST=192.168.1.20") == 1
        assert f"{PREFIX}DEVICES=" + json.dumps(_config().devices, ensure_ascii=False) in env
        assert "TZ=Europe/Berlin" in env
        assert f"{PREFIX}PASSWORD=local-only" in env
        assert env.count(f"{PREFIX}PASSWORD_FILE=/run/secrets/z2m_mqtt_password") == 1
        # Same image as before -- only the environment changed.
        assert app.inspect["thermoctl"]["Image"] == IMAGE_REF
        assert any(c == "POST containers/thermoctl/stop" for c in app.calls)

        # Idempotent: the second pass finds nothing to do and touches nothing.
        before = len(_mutations(app))
        again = _reconcile(tmp_path, desired, socket_path, release=_release(tmp_path))
        assert again == ReconcileOutcome(successful=True, reason="already at the desired revision.")
        assert len(_mutations(app)) == before


def test_reconcile_with_nothing_stated_by_fleet_changes_nothing(tmp_path: Path) -> None:
    with run_fake_docker_api_with_app(inspect=_inspect(), images=_baseline_images()) as (
        socket_path,
        app,
    ):
        outcome = _reconcile(tmp_path, _state(None), socket_path, release=_release(tmp_path))
        assert outcome == ReconcileOutcome(
            successful=True, reason="already at the desired revision."
        )
        assert _mutations(app) == []


def test_reconcile_refuses_a_host_that_is_not_released_and_changes_nothing(
    tmp_path: Path,
) -> None:
    with run_fake_docker_api_with_app(inspect=_inspect(), images=_baseline_images()) as (
        socket_path,
        app,
    ):
        outcome = _reconcile(tmp_path, _state(_config()), socket_path, release=None)
        assert outcome.successful is False
        assert "not released" in outcome.reason
        assert outcome.service == "thermoctl"
        assert _mutations(app) == []
        assert _env_of(app) == FOREIGN_ENV


def test_reconcile_refuses_a_secret_that_is_not_mounted(tmp_path: Path) -> None:
    inspect = _inspect()
    inspect["thermoctl"]["Mounts"] = []  # type: ignore[index]
    with run_fake_docker_api_with_app(inspect=inspect, images=_baseline_images()) as (
        socket_path,
        app,
    ):
        outcome = _reconcile(tmp_path, _state(_config()), socket_path, release=_release(tmp_path))
        assert outcome.successful is False
        assert "not mounted" in outcome.reason
        assert _mutations(app) == []


def test_reconcile_refuses_a_secret_outside_the_secret_directory(tmp_path: Path) -> None:
    desired = _state(_config(password_file="/etc/shadow"))
    with run_fake_docker_api_with_app(inspect=_inspect(), images=_baseline_images()) as (
        socket_path,
        app,
    ):
        outcome = _reconcile(tmp_path, desired, socket_path, release=_release(tmp_path))
        assert outcome.successful is False
        assert "/run/secrets/" in outcome.reason
        assert _mutations(app) == []


def test_reconcile_waits_for_pilot_mode_before_touching_the_heating_controller(
    tmp_path: Path,
) -> None:
    with run_fake_docker_api_with_app(inspect=_inspect(), images=_baseline_images()) as (
        socket_path,
        app,
    ):
        outcome = _reconcile(
            tmp_path, _state(_config()), socket_path, release=_release(tmp_path), pilot_mode=False
        )
        assert outcome.successful is False
        assert "pilot_mode" in outcome.reason
        assert app.calls == []


def test_reconcile_rolls_back_to_the_previous_environment_when_unhealthy(
    tmp_path: Path,
) -> None:
    with run_fake_docker_api_with_app(inspect=_inspect(), images=_baseline_images()) as (
        socket_path,
        app,
    ):
        app.default_health_on_create = "unhealthy"
        outcome = _reconcile(tmp_path, _state(_config()), socket_path, release=_release(tmp_path))
        assert outcome.successful is False
        assert outcome.rolled_back_unhealthy is True
        assert outcome.service == "thermoctl"
        assert "rolling back" in outcome.reason
        assert _env_of(app) == FOREIGN_ENV
        assert app.inspect["thermoctl"]["Image"] == IMAGE_REF


def test_reconcile_reports_when_the_container_cannot_be_recreated(tmp_path: Path) -> None:
    with run_fake_docker_api_with_app(inspect=_inspect(), images=_baseline_images()) as (
        socket_path,
        app,
    ):
        app.force_status["start"] = 500
        outcome = _reconcile(tmp_path, _state(_config()), socket_path, release=_release(tmp_path))
        assert outcome.successful is False
        assert outcome.service == "thermoctl"
        assert "manual intervention" in outcome.reason  # rollback needs `start` too


def test_reconcile_turns_the_setting_off_without_needing_a_release(tmp_path: Path) -> None:
    on = managed_env(_config())
    env = [*FOREIGN_ENV, *(f"{k}={v}" for k, v in on.items())]
    with run_fake_docker_api_with_app(inspect=_inspect(env), images=_baseline_images()) as (
        socket_path,
        app,
    ):
        outcome = _reconcile(
            tmp_path, _state(Z2mExternalConfig(host="")), socket_path, release=None
        )
        assert outcome.successful is True
        assert sorted(_env_of(app)) == sorted(FOREIGN_ENV)


def test_an_image_update_goes_first_and_the_environment_waits_for_the_next_pass(
    tmp_path: Path,
) -> None:
    new_digest = "sha256:" + "b" * 64
    desired = _desired_state(thermoctl_digest=new_digest).model_copy(
        update={"z2m_external": _config()}
    )
    images = _baseline_images()
    images[f"{REPO}@{new_digest}"] = {"RepoDigests": [f"{REPO}@{new_digest}"]}
    with run_fake_docker_api_with_app(inspect=_inspect(), images=images) as (socket_path, app):
        first = _reconcile(tmp_path, desired, socket_path, release=_release(tmp_path))
        assert first.successful is True
        assert app.inspect["thermoctl"]["Image"] == f"{REPO}@{new_digest}"
        assert _env_of(app) == FOREIGN_ENV  # image swap only, environment untouched
        # The real daemon derives `Mounts` from the kept `HostConfig`; the double does not.
        app.inspect["thermoctl"]["Mounts"] = _thermoctl([])["Mounts"]

        second = _reconcile(tmp_path, desired, socket_path, release=_release(tmp_path))
        assert second.successful is True
        assert f"{PREFIX}HOST=192.168.1.20" in _env_of(app)
        assert app.inspect["thermoctl"]["Image"] == f"{REPO}@{new_digest}"


def test_drift_check_sees_a_changed_environment_without_mutating(tmp_path: Path) -> None:
    from agent.loop import _gateway_config_drifted

    desired = _state(_config())
    in_sync = [*FOREIGN_ENV, *(f"{k}={v}" for k, v in managed_env(_config()).items())]
    with run_fake_docker_api_with_app(inspect=_inspect(in_sync), images=_baseline_images()) as (
        socket_path,
        app,
    ):
        assert _gateway_config_drifted(desired, socket_path=socket_path) is False
        assert _gateway_config_drifted(_state(None), socket_path=socket_path) is False
        assert _gateway_config_drifted(_state(_config(port=1883)), socket_path=socket_path) is True
        assert _mutations(app) == []

    with run_fake_docker_api_with_app(inspect=_inspect(), images=_baseline_images()) as (
        socket_path,
        _app,
    ):
        assert _gateway_config_drifted(desired, socket_path=socket_path) is True


def test_drift_check_treats_an_unreadable_container_as_no_drift(tmp_path: Path) -> None:
    from agent.loop import _gateway_config_drifted
    from tests.docker_api_support import unreachable_socket_path

    assert (
        _gateway_config_drifted(_state(_config()), socket_path=unreachable_socket_path()) is False
    )
