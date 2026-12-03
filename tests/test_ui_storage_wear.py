"""Display of the eMMC wear telemetry (card 027AE586): the "Speicher" panel
of the technical tab (traffic light, levels, projection, write volume) and
the inbox entry from yellow on. Written before the implementation."""

from __future__ import annotations

import secrets
from datetime import UTC, date, datetime, timedelta

import pytest

from fleet.storage import Storage, create_storage, upgrade
from fleet.storage_wear import WearDay
from fleet.ui_apartment import build_apartment_detail
from fleet.ui_overview import build_overview
from fleet.ui_storage_wear import build_storage_wear_display, format_bytes
from protocol import Heartbeat
from protocol.heartbeat import StorageMedium, StorageReport
from tests.test_ui_apartment import _make_heartbeat

APARTMENT = "house7-a03"
NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
TODAY = NOW.date()


def _emmc(a: int | None = 1, b: int | None = 1, pre_eol: int | None = 1) -> StorageReport:
    return StorageReport(
        medium=StorageMedium.EMMC,
        life_time_a=a,
        life_time_b=b,
        pre_eol=pre_eol,
        written_bytes_since_boot=0,
        fs_errors=0,
    )


def _flat_days(count: int, level: int = 1, written: int = 1_200_000_000) -> list[WearDay]:
    return [
        WearDay(
            day=TODAY - timedelta(days=count - offset),
            life_time_a=level,
            life_time_b=level,
            pre_eol=1,
            written_bytes=written,
        )
        for offset in range(count + 1)
    ]


# -- display ------------------------------------------------------------------------


def test_green_emmc_with_projection() -> None:
    display = build_storage_wear_display(_emmc(), _flat_days(100), TODAY)
    assert display.light == "green"
    assert display.badge == ""
    assert display.state_label == "In Ordnung"
    assert display.medium_text == "eMMC"
    assert display.life_a_text == "unter 10 %"
    assert display.pre_eol_text == "normal"
    assert display.projection_text is not None
    assert display.projection_text.startswith("frühestens ")
    assert display.average_written_text == "1,2 GB pro Tag"
    assert display.fs_errors_text == "keine"
    assert len(display.history) == 14


@pytest.mark.parametrize(
    ("report", "light", "badge", "label"),
    [
        (_emmc(8, 1, 1), "yellow", "warn", "Austausch vormerken"),
        (_emmc(1, 1, 2), "yellow", "warn", "Austausch vormerken"),
        (_emmc(10, 1, 1), "red", "error", "Austausch planen"),
        (_emmc(1, 1, 3), "red", "error", "Austausch planen"),
        (_emmc(None, None, None), "no_values", "gray", "Keine Verschleißwerte"),
        (StorageReport(medium=StorageMedium.SD), "not_emmc", "gray", "Kein eMMC-Speicher"),
        (None, "no_report", "gray", "Nicht gemeldet"),
    ],
)
def test_light_labels(report: StorageReport | None, light: str, badge: str, label: str) -> None:
    display = build_storage_wear_display(report, [], TODAY)
    assert (display.light, display.badge, display.state_label) == (light, badge, label)
    assert display.explanation


def test_level_texts() -> None:
    display = build_storage_wear_display(_emmc(2, 11, 3), [], TODAY)
    assert display.life_a_text == "10–20 %"
    assert display.life_b_text == "über 100 %"
    assert display.pre_eol_text == "dringend (90 % der Reserve verbraucht)"


def test_module_without_any_wear_value_shows_no_level_rows() -> None:
    # Badge and sentence already say "Keine Verschleißwerte"; four rows of
    # "nicht gemeldet" would repeat it (Brain image review 3.12.).
    display = build_storage_wear_display(_emmc(None, None, None), [], TODAY)
    assert display.show_levels is False
    assert display.life_a_text is None
    assert display.pre_eol_text is None
    assert display.projection_text is None
    assert "Schreibvolumen und Füllstand" in display.explanation


def test_module_with_only_some_values_keeps_the_rows() -> None:
    display = build_storage_wear_display(_emmc(None, None, 2), [], TODAY)
    assert display.show_levels is True
    assert display.life_a_text == "nicht gemeldet"
    assert display.pre_eol_text == "Warnung (80 % der Reserve verbraucht)"
    assert display.projection_text == "nicht möglich, das Modul meldet keine Stufen"


def test_sd_card_shows_no_levels_and_no_projection() -> None:
    display = build_storage_wear_display(
        StorageReport(medium=StorageMedium.SD, written_bytes_since_boot=1), _flat_days(3), TODAY
    )
    assert display.medium_text == "SD-Karte"
    assert display.show_levels is False
    assert display.projection_text is None


def test_no_report_shows_nothing_but_the_hint() -> None:
    display = build_storage_wear_display(None, [], TODAY)
    assert display.show_levels is False
    assert display.average_written_text is None
    assert "älter" in display.explanation


def test_short_history_says_how_long_it_still_takes() -> None:
    display = build_storage_wear_display(_emmc(), _flat_days(3), TODAY)
    assert display.projection_text == "noch zu wenig Verlauf (3 von 14 Tagen)"


def test_projection_with_both_bounds() -> None:
    days = [
        WearDay(day=TODAY - timedelta(days=200), life_time_a=2, life_time_b=1),
        WearDay(day=TODAY, life_time_a=4, life_time_b=1),
    ]
    text = build_storage_wear_display(_emmc(4, 1, 1), days, TODAY).projection_text
    assert text is not None
    assert text.startswith("zwischen ")
    assert " und " in text


def test_projection_reached() -> None:
    display = build_storage_wear_display(_emmc(9, 1, 1), _flat_days(1, level=9), TODAY)
    assert display.projection_text == "erreicht"


def test_without_complete_day_no_average() -> None:
    display = build_storage_wear_display(_emmc(), [], TODAY)
    assert display.average_written_text == "noch kein vollständiger Tag"


def test_history_bars_are_relative_to_the_busiest_day() -> None:
    days = _flat_days(3, written=100)
    days[1] = WearDay(day=days[1].day, written_bytes=400)
    display = build_storage_wear_display(_emmc(), days, TODAY)
    assert max(bar.percent for bar in display.history) == 100
    assert [bar.percent for bar in display.history if bar.percent][:2] == [25, 100]


@pytest.mark.parametrize(
    ("value", "text"),
    [(0, "0 MB"), (512_000, "0,5 MB"), (1_500_000, "1,5 MB"), (2_340_000_000, "2,3 GB")],
)
def test_format_bytes(value: int, text: str) -> None:
    assert format_bytes(value) == text


# -- technical tab and inbox ------------------------------------------------------------


@pytest.fixture
def storage(tmp_path: object) -> Storage:
    url = f"sqlite:///{tmp_path}/wear-ui.db"
    upgrade(url)
    created = create_storage(url)
    created.set_apartment_token(APARTMENT, secrets.token_urlsafe(32))
    return created


def _with_storage(report: StorageReport | None, sent_at: datetime = NOW) -> Heartbeat:
    return _make_heartbeat(APARTMENT, sent_at).model_copy(update={"storage": report})


def test_detail_carries_the_panel_from_stored_days(storage: Storage) -> None:
    storage.save_heartbeat(APARTMENT, _with_storage(_emmc(), NOW - timedelta(days=20)), NOW)
    storage.save_heartbeat(APARTMENT, _with_storage(_emmc()), NOW)
    detail = build_apartment_detail(storage, APARTMENT, NOW + timedelta(minutes=1), None)
    assert detail is not None
    assert detail.storage_wear is not None
    assert detail.storage_wear.light == "green"
    assert detail.storage_wear.projection_text is not None
    assert detail.storage_wear.projection_text.startswith("frühestens ")


def test_detail_of_an_older_agent_still_has_the_panel(storage: Storage) -> None:
    storage.save_heartbeat(APARTMENT, _with_storage(None), NOW)
    detail = build_apartment_detail(storage, APARTMENT, NOW + timedelta(minutes=1), None)
    assert detail is not None
    assert detail.storage_wear is not None
    assert detail.storage_wear.light == "no_report"


@pytest.mark.parametrize(
    ("report", "expected"),
    [
        (_emmc(8, 2, 1), ("Speicher verschleißt", "warn")),
        (_emmc(1, 1, 3), ("Speicher fast verbraucht", "error")),
        (_emmc(), None),
        (StorageReport(medium=StorageMedium.SD), None),
        (None, None),
    ],
)
def test_inbox_entry_from_yellow_on(
    storage: Storage, report: StorageReport | None, expected: tuple[str, str] | None
) -> None:
    storage.save_heartbeat(APARTMENT, _with_storage(report), NOW)
    items = [item for item in build_overview(storage, NOW).inbox if item.kind == "storage_wear"]
    if expected is None:
        assert items == []
        return
    [item] = items
    title, tone = expected
    assert item.title == title
    assert item.warn is (tone == "warn")
    assert item.action_href.endswith("ansicht=technik")
    assert "Austausch" in item.subtitle


# -- apartments list column ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("report", "label", "tone"),
    [
        (_emmc(), "In Ordnung", ""),
        (_emmc(8, 1, 1), "Austausch vormerken", "warn"),
        (_emmc(1, 1, 3), "Austausch planen", "error"),
        (_emmc(None, None, None), "Keine Verschleißwerte", "gray"),
        (StorageReport(medium=StorageMedium.OTHER), "Kein eMMC-Speicher", "gray"),
        (None, "Nicht gemeldet", "gray"),
    ],
)
def test_list_row_carries_the_storage_light(
    storage: Storage, report: StorageReport | None, label: str, tone: str
) -> None:
    from fleet.ui_apartments_list import build_apartments_list_view
    from fleet.ui_house import build_house_overview

    storage.save_heartbeat(APARTMENT, _with_storage(report), NOW)
    view = build_apartments_list_view(
        build_house_overview(storage, NOW), query="", property_filter="", state_filter=""
    )
    [row] = view.rows
    assert (row.storage_label, row.storage_tone) == (label, tone)


def test_list_row_of_a_never_reporting_apartment(storage: Storage) -> None:
    from fleet.ui_apartments_list import build_apartments_list_view
    from fleet.ui_house import build_house_overview

    view = build_apartments_list_view(
        build_house_overview(storage, NOW), query="", property_filter="", state_filter=""
    )
    [row] = view.rows
    assert (row.storage_label, row.storage_tone) == ("Nicht gemeldet", "gray")


@pytest.mark.parametrize(
    ("earliest", "latest", "expected"),
    [
        (date(2027, 3, 2), date(2027, 3, 28), "voraussichtlich März 2027"),
        (date(2027, 3, 2), date(2027, 4, 1), "zwischen März 2027 und April 2027"),
        (date(2027, 3, 2), date(2028, 3, 2), "zwischen März 2027 und März 2028"),
    ],
)
def test_projection_with_both_bounds_in_the_same_month_names_it_once(
    monkeypatch: pytest.MonkeyPatch, earliest: date, latest: date, expected: str
) -> None:
    import fleet.ui_storage_wear as module
    from fleet.storage_wear import WearProjection

    monkeypatch.setattr(
        module,
        "project_level_80",
        lambda _days: WearProjection(earliest=earliest, latest=latest, days_observed=60),
    )
    display = build_storage_wear_display(_emmc(2, 8, 1), [], TODAY)
    assert display.projection_text == expected


def test_history_without_a_complete_day_explains_instead_of_drawing_empty_bars() -> None:
    only_today = [WearDay(day=TODAY, life_time_a=1, life_time_b=1, written_bytes=5_000_000)]
    display = build_storage_wear_display(_emmc(), only_today, TODAY)
    assert display.history_complete is False

    yesterday = [*only_today, WearDay(day=TODAY - timedelta(days=1), written_bytes=9_000_000)]
    assert build_storage_wear_display(_emmc(), yesterday, TODAY).history_complete is True


@pytest.mark.parametrize(
    ("free", "staging", "free_text", "staging_text"),
    [
        (63, 1_200_000_000, "63 % frei", "1,2 GB belegt"),
        (4, 0, "4 % frei", "leer"),
        (None, None, "nicht gemeldet", "nicht gemeldet"),
    ],
)
def test_fill_level_of_data_and_staging(
    free: int | None, staging: int | None, free_text: str, staging_text: str
) -> None:
    for report in (_emmc(), StorageReport(medium=StorageMedium.SD)):
        display = build_storage_wear_display(
            report.model_copy(update={"data_free_percent": free, "staging_used_bytes": staging}),
            [],
            TODAY,
        )
        assert (display.data_free_text, display.staging_text) == (free_text, staging_text)


def test_today_is_marked_as_still_running() -> None:
    display = build_storage_wear_display(_emmc(), _flat_days(20), TODAY)
    *earlier, today = display.history
    assert today.today is True
    assert today.label == "heute, bisher"
    assert not any(bar.today for bar in earlier)


def test_reached_level_is_a_reading_not_an_estimate() -> None:
    reached = build_storage_wear_display(_emmc(1, 9, 1), _flat_days(20, level=9), TODAY)
    assert reached.projection_text == "erreicht"
    assert reached.projection_is_estimate is False
    estimate = build_storage_wear_display(_emmc(), _flat_days(20), TODAY)
    assert estimate.projection_is_estimate is True
