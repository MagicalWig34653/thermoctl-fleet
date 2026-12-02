"""Card 6ADE9278, step 1: wire shapes of an external thermoctl instance
(`protocol.external`) -- pairing and the status report.

The report is deliberately small (specification section 6: no room names, no
temperatures, no setpoints, no schedules, no tenant data). `extra="forbid"` is
what keeps it that way, so the tests pin both the accepted shape and that
every category from section 6 is refused instead of silently dropped.
"""

from __future__ import annotations

import pydantic
import pytest

from protocol import external
from protocol.external import (
    PAIRING_CODE_ALPHABET,
    ExternalHealth,
    ExternalPairAccepted,
    ExternalPairRequest,
    ExternalPlatform,
    ExternalStatusReport,
    normalize_pairing_code,
)
from protocol.version import PROTOCOL_VERSION


def _report(**override: object) -> dict[str, object]:
    base: dict[str, object] = {
        "thermoctl_version": "2.4.1",
        "platform": "home_assistant",
        "health": "ok",
        "room_count": 5,
    }
    base.update(override)
    return base


def test_status_report_round_trips_and_uses_enums() -> None:
    report = ExternalStatusReport.model_validate(_report())
    assert report.platform is ExternalPlatform.HOME_ASSISTANT
    assert report.health is ExternalHealth.OK
    assert ExternalStatusReport.model_validate_json(report.model_dump_json()) == report


@pytest.mark.parametrize(
    "forbidden",
    [
        {"room_names": ["Bad"]},
        {"rooms": [{"name": "Bad", "temperature": 21.5}]},
        {"setpoint_c": 21.0},
        {"schedules": []},
        {"tenant_name": "Muster"},
        {"private_key": "x"},
    ],
)
def test_status_report_refuses_every_category_from_section_6(
    forbidden: dict[str, object],
) -> None:
    with pytest.raises(pydantic.ValidationError):
        ExternalStatusReport.model_validate(_report(**forbidden))


@pytest.mark.parametrize(
    "bad",
    [
        {"room_count": -1},
        {"room_count": 10_000},
        {"health": "great"},
        {"platform": "cloud"},
        {"thermoctl_version": ""},
        {"thermoctl_version": "x" * 65},
    ],
)
def test_status_report_rejects_out_of_range_values(bad: dict[str, object]) -> None:
    with pytest.raises(pydantic.ValidationError):
        ExternalStatusReport.model_validate(_report(**bad))


def test_normalize_pairing_code_accepts_typing_variants() -> None:
    assert normalize_pairing_code("abcd-efgh-jk23") == "ABCDEFGHJK23"
    assert normalize_pairing_code("  ABCD EFGH JK23 ") == "ABCDEFGHJK23"
    assert normalize_pairing_code("ABCDEFGHJK23") == "ABCDEFGHJK23"


@pytest.mark.parametrize(
    "bad",
    ["", "short", "ABCD-EFGH-JK2", "ABCD-EFGH-JK234", "ABCD-EFGH-JK0O", "ABCD-EFGH-JK2!"],
)
def test_normalize_pairing_code_rejects_wrong_shapes(bad: str) -> None:
    assert normalize_pairing_code(bad) is None


def test_alphabet_has_no_lookalike_characters() -> None:
    assert len(PAIRING_CODE_ALPHABET) == 32
    assert not set("01OI") & set(PAIRING_CODE_ALPHABET)


def test_pair_request_validates_the_code_shape() -> None:
    ok = ExternalPairRequest(
        pairing_code="abcd-efgh-jk23", thermoctl_version="2.4.1", platform="home_assistant"
    )
    assert ok.pairing_code == "ABCDEFGHJK23"
    with pytest.raises(pydantic.ValidationError):
        ExternalPairRequest(
            pairing_code="nope", thermoctl_version="2.4.1", platform="home_assistant"
        )
    with pytest.raises(pydantic.ValidationError):
        ExternalPairRequest.model_validate(
            {
                "pairing_code": "ABCD-EFGH-JK23",
                "thermoctl_version": "1",
                "platform": "standalone",
                "public_key": "x",
            }
        )


def test_pair_accepted_carries_the_token_without_an_example() -> None:
    accepted = ExternalPairAccepted(instance_id=3, token="t" * 40)  # noqa: S106
    assert accepted.instance_id == 3
    schema = ExternalPairAccepted.model_json_schema()
    assert "examples" not in schema["properties"]["token"]


def test_no_external_model_field_mentions_a_private_key() -> None:
    names = [
        name
        for model in (ExternalPairRequest, ExternalPairAccepted, ExternalStatusReport)
        for name in model.model_fields
    ]
    assert not [n for n in names if "private" in n]
    assert external.__doc__


def test_protocol_version_was_bumped_for_the_new_models() -> None:
    assert PROTOCOL_VERSION >= 12


# -- backups (card 6ADE9278, step 2) ---------------------------------------------


def test_backup_request_state_is_one_boolean_and_nothing_else() -> None:
    from protocol.external import ExternalBackupRequestState

    assert ExternalBackupRequestState(requested=True).model_dump() == {"requested": True}
    # No command, no parameter: the fleet can only say "a backup was asked for".
    for extra in ({"command": "restore"}, {"url": "https://x"}, {"requested": True, "key": "k"}):
        with pytest.raises(pydantic.ValidationError):
            ExternalBackupRequestState.model_validate(extra)


def test_backup_accepted_describes_the_upload_and_refuses_key_material() -> None:
    from datetime import UTC, datetime

    from protocol.external import ExternalBackupAccepted

    accepted = ExternalBackupAccepted(
        id="a" * 32,
        received_at=datetime(2026, 12, 2, tzinfo=UTC),
        size_bytes=10,
        content_hash="b" * 64,
    )
    assert ExternalBackupAccepted.model_validate_json(accepted.model_dump_json()) == accepted
    for bad in ({"size_bytes": 0}, {"content_hash": "short"}, {"id": ""}, {"private_key": "x"}):
        with pytest.raises(pydantic.ValidationError):
            ExternalBackupAccepted.model_validate({**accepted.model_dump(), **bad})
