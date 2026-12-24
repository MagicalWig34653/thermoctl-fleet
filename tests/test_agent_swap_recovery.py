"""A failed or interrupted container swap must never leave thermoctl stopped (card 903DF6BF)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from agent.loop import ReconcileOutcome, reconcile_desired_state
from tests.docker_api_support import FakeDockerAPI, run_fake_docker_api_with_app
from tests.test_agent_gateway_config import (
    _backup_config_once,
    _config,
    _inspect,
    _release,
    _state,
)
from tests.test_agent_gateway_config import _reconcile as _apply
from tests.test_agent_reconcile import (
    NEW_THERMOCTL,
    NOW,
    OLD_THERMOCTL,
    REPO_THERMOCTL,
    _baseline_images,
    _baseline_inspect,
    _desired_state,
    _paths,
)

OLD_IMAGE = f"{REPO_THERMOCTL}@{OLD_THERMOCTL}"
NEW_IMAGE = f"{REPO_THERMOCTL}@{NEW_THERMOCTL}"


class PowerLoss(BaseException):
    """Not an `Exception`: nothing in the agent may catch it, as with a real power cut."""


@contextmanager
def _engine() -> Iterator[tuple[Path, FakeDockerAPI]]:
    images = _baseline_images()
    images[NEW_IMAGE] = {"RepoDigests": [NEW_IMAGE]}
    with run_fake_docker_api_with_app(inspect=_baseline_inspect(), images=images) as found:
        yield found


def _reconcile(tmp_path: Path, socket_path: Path) -> ReconcileOutcome:
    paths = _paths(tmp_path)
    return reconcile_desired_state(
        _desired_state(thermoctl_digest=NEW_THERMOCTL),
        pilot_mode=True,
        backup_config=_backup_config_once(tmp_path),
        watchdog_state_path=paths["watchdog"],
        pending_swap_path=paths["pending"],
        local_log_path=paths["log"],
        now=lambda: NOW,
        health_reader=lambda: "ok",
        outdoor_temp_reader=lambda: 10.0,
        disk_usage_reader=lambda: {"total_bytes": 100, "free_bytes": 50},
        socket_path=socket_path,
        health_deadline_s=0.0,
        sleep=lambda _s: None,
    )


def _assert_old_thermoctl_runs(app: FakeDockerAPI) -> None:
    assert app.inspect["thermoctl"]["Image"] == OLD_IMAGE
    assert app.inspect["thermoctl"]["State"]["Running"] is True
    assert "thermoctl-previous" not in app.inspect


@pytest.mark.parametrize("step", ["create", "rename"])
def test_a_swap_that_fails_keeps_the_old_container_running(tmp_path: Path, step: str) -> None:
    with _engine() as (socket_path, app):
        app.force_status[step] = 500
        outcome = _reconcile(tmp_path, socket_path)

        assert outcome.successful is False
        _assert_old_thermoctl_runs(app)
    assert not _paths(tmp_path)["pending"].exists()


def _cut_power_at(monkeypatch: pytest.MonkeyPatch, suffix: str) -> None:
    original = httpx.Client.post

    def post(self: httpx.Client, url: str, *args: Any, **kwargs: Any) -> httpx.Response:
        if url.endswith(suffix):
            raise PowerLoss
        return original(self, url, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "post", post)


@pytest.mark.parametrize(
    "step",
    ["/thermoctl/stop", "/thermoctl/rename", "/containers/create", "/thermoctl/start"],
)
def test_a_power_cut_mid_swap_is_noticed_after_the_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    with _engine() as (socket_path, app):
        with monkeypatch.context() as cut:
            _cut_power_at(cut, step)
            with pytest.raises(PowerLoss):
                _reconcile(tmp_path, socket_path)
        assert _paths(tmp_path)["pending"].exists(), "the started update is on disk"

        outcome = _reconcile(tmp_path, socket_path)

        assert app.inspect["thermoctl"]["State"]["Running"] is True
        assert "thermoctl-previous" not in app.inspect
        # A new container that already existed is started and judged by its health;
        # otherwise the old one is back.
        expected = NEW_IMAGE if step == "/thermoctl/start" else OLD_IMAGE
        assert app.inspect["thermoctl"]["Image"] == expected
        assert outcome.successful is (step == "/thermoctl/start")
    assert not _paths(tmp_path)["pending"].exists()


def test_a_failed_rollback_is_retried(tmp_path: Path) -> None:
    with _engine() as (socket_path, app):
        app.default_health_on_create = "unhealthy"
        class FailsRemovingNew(dict[str, dict[str, Any]]):
            broken = True

            def __delitem__(self, key: str) -> None:
                if self.broken and self[key]["Image"] == NEW_IMAGE:
                    raise RuntimeError("engine cannot remove the container")
                super().__delitem__(key)

        app.inspect = FailsRemovingNew(app.inspect)
        first = _reconcile(tmp_path, socket_path)
        assert first.successful is False
        assert "manual intervention required" in first.reason
        assert _paths(tmp_path)["pending"].exists()

        app.inspect.broken = False
        second = _reconcile(tmp_path, socket_path)

        assert second.rolled_back_unhealthy is True
        _assert_old_thermoctl_runs(app)
    assert not _paths(tmp_path)["pending"].exists()


def test_a_power_cut_while_applying_the_gateway_configuration_is_recovered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = _release(tmp_path)
    with run_fake_docker_api_with_app(inspect=_inspect(), images=_baseline_images()) as (
        socket_path,
        app,
    ):
        before = list(app.inspect["thermoctl"]["Config"]["Env"])
        with monkeypatch.context() as cut:
            _cut_power_at(cut, "/containers/create")
            with pytest.raises(PowerLoss):
                _apply(tmp_path, _state(_config()), socket_path, release=release)

        _apply(tmp_path, _state(_config()), socket_path, release=release, pilot_mode=False)

        assert app.inspect["thermoctl"]["Config"]["Env"] == before
        assert app.inspect["thermoctl"]["State"]["Running"] is True
        assert "thermoctl-previous" not in app.inspect


def test_a_previous_container_that_cannot_be_removed_yet_is_removed_later(tmp_path: Path) -> None:
    with _engine() as (socket_path, app):

        class KeepsPrevious(dict[str, dict[str, Any]]):
            broken = True

            def __delitem__(self, key: str) -> None:
                if self.broken and key == "thermoctl-previous":
                    raise RuntimeError("engine cannot remove the container")
                super().__delitem__(key)

        app.inspect = KeepsPrevious(app.inspect)
        assert _reconcile(tmp_path, socket_path).successful is True
        assert _paths(tmp_path)["pending"].exists()

        app.inspect.broken = False
        assert _reconcile(tmp_path, socket_path).successful is True

        assert "thermoctl-previous" not in app.inspect
        assert app.inspect["thermoctl"]["Image"] == NEW_IMAGE
    assert not _paths(tmp_path)["pending"].exists()


class Unreadable(dict[str, dict[str, Any]]):
    """The engine answers 500 when asked about `thermoctl-previous`."""

    broken = True

    def get(self, key: str, default: Any = None) -> Any:
        if self.broken and key == "thermoctl-previous":
            raise RuntimeError("engine busy")
        return super().get(key, default)


def test_an_unanswered_question_never_costs_the_only_container(tmp_path: Path) -> None:
    with _engine() as (socket_path, app):
        app.force_status["rename"] = 500
        app.inspect = Unreadable(app.inspect)

        assert _reconcile(tmp_path, socket_path).successful is False

        assert app.inspect["thermoctl"]["Image"] == OLD_IMAGE


def test_an_unreadable_kept_container_is_not_a_successful_rollback(tmp_path: Path) -> None:
    release = _release(tmp_path)
    with run_fake_docker_api_with_app(inspect=_inspect(), images=_baseline_images()) as (
        socket_path,
        app,
    ):
        before = list(app.inspect["thermoctl"]["Config"]["Env"])
        app.default_health_on_create = "unhealthy"
        app.inspect = Unreadable(app.inspect)

        first = _apply(tmp_path, _state(_config()), socket_path, release=release)

        assert "manual intervention required" in first.reason
        assert _paths(tmp_path)["pending"].exists()

        app.inspect.broken = False
        _apply(tmp_path, _state(_config()), socket_path, release=release)

        assert app.inspect["thermoctl"]["Config"]["Env"] == before
        assert "thermoctl-previous" not in app.inspect
