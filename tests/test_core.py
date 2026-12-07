"""Tests der Kernlogik: Zeitplan, Speicherung, Anruf-Wiederholungen."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta

import pytest

from autopikett import autostart, core, dialer

MONDAY = datetime(2026, 11, 9, 8, 0)
SATURDAY = datetime(2026, 11, 14, 12, 0)


def test_weekdays_are_mapped_as_expected() -> None:
    assert MONDAY.weekday() == 0
    assert SATURDAY.weekday() == 5


def test_defaults_follow_the_requested_week() -> None:
    settings = core.default_settings()

    enabled = [settings.days[day].enabled for day in core.WEEKDAYS]
    assert enabled == [True, True, True, True, True, False, False]

    monday = settings.days["Montag"]
    assert [slot.time for slot in monday.slots] == ["08:00", "12:00", "13:30", "17:00"]
    assert [slot.action for slot in monday.slots] == [
        core.ACTION_OFF,
        core.ACTION_ON,
        core.ACTION_OFF,
        core.ACTION_ON,
    ]
    assert len(monday.slots) == core.SLOTS_PER_DAY

    assert settings.on_number == core.DEFAULT_ON_NUMBER
    assert settings.off_number == core.DEFAULT_OFF_NUMBER
    assert settings.on_number != settings.off_number
    assert settings.autostart is True


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("8:00", "08:00"), ("08.00", "08:00"), (" 17:5 ", "17:05"), ("23:59", "23:59")],
)
def test_normalize_time_accepts_common_notation(raw: str, expected: str) -> None:
    assert core.normalize_time(raw) == expected


@pytest.mark.parametrize("raw", ["", "24:00", "12:60", "abc", "12", "12:345"])
def test_normalize_time_rejects_invalid_values(raw: str) -> None:
    with pytest.raises(ValueError):
        core.normalize_time(raw)


def test_settings_roundtrip(tmp_path) -> None:
    target = tmp_path / "settings.json"
    settings = core.default_settings()
    settings.on_number = "0800 111 22 33"
    settings.auto_update = False
    settings.autostart = False
    settings.days["Montag"].slots[1] = core.Slot("11:45", core.ACTION_ON)
    settings.days["Sonntag"].enabled = True

    core.save_settings(settings, target)
    loaded = core.load_settings(target)

    assert loaded.on_number == "0800 111 22 33"
    assert loaded.off_number == core.DEFAULT_OFF_NUMBER
    assert loaded.auto_update is False
    assert loaded.autostart is False
    assert loaded.days["Montag"].slots[1].time == "11:45"
    assert loaded.days["Sonntag"].enabled is True
    assert loaded.days["Samstag"].enabled is False


def test_telephony_path_is_remembered(tmp_path) -> None:
    target = tmp_path / "settings.json"
    exe = r"C:\Program Files (x86)\Swisscom\Enterprise Telephony\enterprise_telephony.exe"

    settings = core.default_settings()
    assert settings.telephony_path == ""

    settings.telephony_path = exe
    core.save_settings(settings, target)

    assert core.load_settings(target).telephony_path == exe


def test_missing_file_falls_back_to_defaults(tmp_path) -> None:
    loaded = core.load_settings(tmp_path / "nicht_da.json")
    assert loaded.to_dict() == core.default_settings().to_dict()


def test_broken_file_falls_back_to_defaults(tmp_path) -> None:
    target = tmp_path / "settings.json"
    target.write_text("{ kaputt", encoding="utf-8")
    assert core.load_settings(target).days["Montag"].enabled is True


def test_partial_file_keeps_defaults_for_missing_parts(tmp_path) -> None:
    target = tmp_path / "settings.json"
    target.write_text(
        json.dumps({"on_number": "079 123 45 67", "days": {"Montag": {"enabled": False}}}),
        encoding="utf-8",
    )
    loaded = core.load_settings(target)

    assert loaded.on_number == "079 123 45 67"
    assert loaded.days["Montag"].enabled is False
    assert loaded.days["Montag"].slots[0].time == "08:00"
    assert loaded.days["Dienstag"].enabled is True


def test_due_slots_match_the_current_minute() -> None:
    settings = core.default_settings()

    due = core.due_slots(settings, MONDAY)
    assert [(slot.time, slot.action) for slot in due] == [("08:00", core.ACTION_OFF)]

    assert core.due_slots(settings, MONDAY.replace(hour=8, minute=1)) == []
    assert core.due_slots(settings, MONDAY.replace(hour=12, minute=0))[0].action == core.ACTION_ON


def test_disabled_day_has_no_jobs() -> None:
    settings = core.default_settings()
    assert core.due_slots(settings, SATURDAY) == []
    assert core.pending_jobs(settings, SATURDAY) == []


def test_pending_jobs_run_only_once() -> None:
    settings = core.default_settings()

    jobs = core.pending_jobs(settings, MONDAY)
    assert len(jobs) == 1
    key, action = jobs[0]
    assert action == core.ACTION_OFF

    # Noch nicht ausgeführt -> erneut fällig, aber nicht doppelt.
    assert [pending_key for pending_key, _ in core.pending_jobs(settings, MONDAY)] == [key]

    settings.last_runs[key] = MONDAY.isoformat()
    assert core.pending_jobs(settings, MONDAY) == []


def test_pending_jobs_skip_holidays() -> None:
    settings = core.default_settings()

    assert core.pending_jobs(settings, MONDAY, skip_days=(MONDAY.date(),)) == []
    # Ein Feiertag an einem anderen Tag ändert nichts.
    other_day = MONDAY.date() + timedelta(days=1)
    assert core.pending_jobs(settings, MONDAY, skip_days=(other_day,)) != []


def test_pending_jobs_forget_previous_days() -> None:
    settings = core.default_settings()
    settings.last_runs = {"2026-11-08|08:00|off": "alt", "kaputt": "alt"}

    core.pending_jobs(settings, MONDAY)
    assert settings.last_runs == {}


def test_all_four_times_of_a_day_fire() -> None:
    settings = core.default_settings()
    found = []
    for hour, minute in [(8, 0), (12, 0), (13, 30), (17, 0)]:
        found.extend(
            action
            for _, action in core.pending_jobs(
                settings, MONDAY.replace(hour=hour, minute=minute)
            )
        )
    assert found == [
        core.ACTION_OFF,
        core.ACTION_ON,
        core.ACTION_OFF,
        core.ACTION_ON,
    ]


def test_next_event_skips_disabled_days_and_past_times() -> None:
    settings = core.default_settings()

    moment, action, day = core.next_event(settings, MONDAY.replace(hour=9, minute=0))
    assert (moment.strftime("%Y-%m-%d %H:%M"), action, day) == ("2026-11-09 12:00", "on", "Montag")

    # Freitag nach dem letzten Wechsel -> Montag der Folgewoche.
    friday_evening = datetime(2026, 11, 13, 18, 0)
    moment, action, day = core.next_event(settings, friday_evening)
    assert (moment.strftime("%Y-%m-%d %H:%M"), action, day) == ("2026-11-16 08:00", "off", "Montag")


def test_next_event_skips_holidays() -> None:
    settings = core.default_settings()

    moment, action, day = core.next_event(
        settings, MONDAY.replace(hour=9, minute=0), skip_days=(MONDAY.date(),)
    )
    assert (moment.strftime("%Y-%m-%d %H:%M"), action, day) == (
        "2026-11-10 08:00",
        "off",
        "Dienstag",
    )

    # Sonntag ist ohnehin aus, Montag als Feiertag -> Dienstag der Folgewoche.
    moment, _, day = core.next_event(
        settings,
        datetime(2026, 11, 13, 18, 0),
        skip_days=(datetime(2026, 11, 16).date(),),
    )
    assert (moment.strftime("%Y-%m-%d %H:%M"), day) == ("2026-11-17 08:00", "Dienstag")


def test_next_event_without_active_days() -> None:
    settings = core.default_settings()
    for plan in settings.days.values():
        plan.enabled = False
    assert core.next_event(settings, MONDAY) is None


def test_state_label() -> None:
    assert core.state_label(True) == "Pikett EIN"
    assert core.state_label(False) == "Pikett AUS"
    assert core.TRAY_COLOR_ON != core.TRAY_COLOR_OFF


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("079 000 00 01", "0790000001"),
        ("+41 79 000 00 01", "0790000001"),
        ("0041 79 000 00 01", "0790000001"),
        ("41790000001", "0790000001"),
        ("", ""),
        # Steuercodes bleiben vollständig erhalten.
        ("*21+41860812851990", "*21+41860812851990"),
        ("#21", "#21"),
        (" *21+41 860 812 851 990 ", "*21+41860812851990"),
    ],
)
def test_to_dial_number(raw: str, expected: str) -> None:
    assert dialer.to_dial_number(raw) == expected


def test_default_numbers_are_dialed_unchanged() -> None:
    settings = core.default_settings()
    assert settings.on_number == "*21+41860812851990"
    assert settings.off_number == "#21"
    assert dialer.to_dial_number(settings.on_number) == "*21+41860812851990"
    assert dialer.to_dial_number(settings.off_number) == "#21"


def test_old_placeholder_numbers_fall_back_to_real_numbers(tmp_path) -> None:
    target = tmp_path / "settings.json"
    target.write_text(
        json.dumps({"on_number": "079 000 00 01", "off_number": "079 000 00 02"}),
        encoding="utf-8",
    )
    loaded = core.load_settings(target)

    assert loaded.on_number == core.DEFAULT_ON_NUMBER
    assert loaded.off_number == core.DEFAULT_OFF_NUMBER


def test_type_keys_keeps_control_characters_literal() -> None:
    assert dialer._for_type_keys("*21+41860812851990") == "*21{+}41860812851990"
    assert dialer._for_type_keys("#21") == "#21"


class _FakeInfo:
    def __init__(self, automation_id: str = "", name: str = "") -> None:
        self.automation_id = automation_id
        self.name = name


class _FakeElement:
    def __init__(self, automation_id: str = "", name: str = "") -> None:
        self.element_info = _FakeInfo(automation_id, name)


class _FakeWindow:
    def __init__(self, elements: list[_FakeElement]) -> None:
        self.elements = list(elements)

    def descendants(self) -> list[_FakeElement]:
        return list(self.elements)


def test_find_active_call_detects_a_running_call() -> None:
    window = _FakeWindow(
        [
            _FakeElement("DialNumberTextBox"),
            _FakeElement("HangUpButton", "Auflegen"),
        ]
    )

    assert dialer.find_active_call(window) == "hangupbutton"


def test_find_active_call_ignores_the_idle_window() -> None:
    window = _FakeWindow(
        [_FakeElement("DialNumberTextBox"), _FakeElement("CallButton", "Call")]
    )

    assert dialer.find_active_call(window) is None


def test_find_active_call_recognises_the_elements_of_a_real_call() -> None:
    # Aus dem Fenster-Dump während eines Telefonats, ohne das Auflegen-Element:
    # Die Gesprächs-Bedienelemente allein müssen das Gespräch anzeigen.
    idle = [_FakeElement("DialNumberTextBox"), _FakeElement("CallButton")]

    for element in (
        "ConvoStatusTB",
        "CallQualityIndicator",
        "HoldButton",
        "BeginTransferButton",
        "UIMoreOptions",
        "DTMFDrawerBtn",
        "InputSpeakerLevel",
        "AddrToDisplay",
        "PttCallPanel",
        "EndPttButton",
    ):
        window = _FakeWindow([*idle, _FakeElement(element)])
        assert dialer.find_active_call(window) is not None, element


def test_find_active_call_ignores_an_idle_window_with_its_own_controls() -> None:
    window = _FakeWindow(
        [
            _FakeElement("DialNumberTextBox"),
            _FakeElement("CallButton"),
            _FakeElement("Main.TextBox.DialField"),
            _FakeElement("SpeakerEnabled"),
            _FakeElement("SpeakerVolume"),
            _FakeElement("OutputSpeakerLevel"),
            _FakeElement("RedialListOpen"),
            _FakeElement("HistoryItemsList"),
            _FakeElement("SelfBox", "0788515052"),
            _FakeElement("FooterModule"),
        ]
    )

    assert dialer.find_active_call(window) is None


def test_wait_for_free_line_waits_until_the_call_ends() -> None:
    hangup = _FakeElement("HangUpButton")
    window = _FakeWindow([_FakeElement("DialNumberTextBox"), hangup])
    pauses: list[float] = []

    def sleep(seconds: float) -> None:
        pauses.append(seconds)
        window.elements = [element for element in window.elements if element is not hangup]

    assert dialer.wait_for_free_line(window, sleep=sleep) is True
    assert pauses == [5.0]


def test_wait_for_free_line_gives_up_after_the_timeout() -> None:
    window = _FakeWindow([_FakeElement("HangUpButton")])

    assert (
        dialer.wait_for_free_line(
            window, timeout_s=12.0, poll_s=5.0, sleep=lambda _: None
        )
        is False
    )


class _BrokenWindow:
    def descendants(self) -> list[_FakeElement]:
        raise RuntimeError("Fenster weg")


def test_inspect_call_state_reports_unreadable_window() -> None:
    state = dialer.inspect_call_state(_BrokenWindow())

    assert state.active is False
    assert "Fenster weg" in state.error


def test_wait_for_free_line_dials_normally_when_inspection_fails() -> None:
    pauses: list[float] = []

    assert dialer.wait_for_free_line(_BrokenWindow(), sleep=pauses.append) is True
    assert pauses == []


def test_element_summary_lists_ids_and_names() -> None:
    lines = dialer.element_summary(
        _FakeWindow(
            [_FakeElement("DialNumberTextBox"), _FakeElement("CallButton", "Call")]
        )
    )

    assert lines[0] == "AutomationId='DialNumberTextBox' Name=''"
    assert lines[1] == "AutomationId='CallButton' Name='Call'"


def test_element_summary_limits_the_output() -> None:
    window = _FakeWindow([_FakeElement(f"Element{i}") for i in range(5)])

    lines = dialer.element_summary(window, limit=2)

    assert len(lines) == 3
    assert lines[-1] == "… 3 weitere Elemente"


def test_first_idle_dial_logs_the_window_elements(caplog, monkeypatch) -> None:
    monkeypatch.setattr(dialer, "_element_dump_done", False)
    window = _FakeWindow(
        [_FakeElement("DialNumberTextBox"), _FakeElement("CallButton", "Call")]
    )

    with caplog.at_level(logging.INFO, logger="autopikett.dialer"):
        assert dialer.wait_for_free_line(window, sleep=lambda _: None) is True

    assert "kein laufendes Telefonat erkannt" in caplog.text
    assert "CALL_ACTIVE_PATTERNS" in caplog.text
    assert "DialNumberTextBox" in caplog.text
    assert "CallButton" in caplog.text

    # Beim zweiten Wählen wird nicht nochmals die ganze Liste geschrieben.
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="autopikett.dialer"):
        dialer.wait_for_free_line(window, sleep=lambda _: None)
    assert "AutomationId=" not in caplog.text


def test_describe_window_logs_the_elements_during_a_call(caplog, monkeypatch) -> None:
    # Auch wenn der Dump beim ersten Wählen schon gelaufen ist.
    monkeypatch.setattr(dialer, "_element_dump_done", True)
    window = _FakeWindow(
        [
            _FakeElement("DialNumberTextBox"),
            _FakeElement("HangUpButton", "Auflegen"),
        ]
    )

    with caplog.at_level(logging.INFO, logger="autopikett.dialer"):
        lines = dialer.describe_window(window)

    assert lines == [
        "AutomationId='DialNumberTextBox' Name=''",
        "AutomationId='HangUpButton' Name='Auflegen'",
    ]
    assert "Laufendes Telefonat erkannt" in caplog.text
    assert "HangUpButton" in caplog.text


def test_describe_window_keeps_the_full_list(caplog, monkeypatch) -> None:
    monkeypatch.setattr(dialer, "ELEMENT_DUMP_LIMIT", 1)
    window = _FakeWindow([_FakeElement(f"Element{i}") for i in range(3)])

    with caplog.at_level(logging.INFO, logger="autopikett.dialer"):
        lines = dialer.describe_window(window)

    assert len(lines) == 3
    assert lines[-1] == "AutomationId='Element2' Name=''"


def test_dump_window_elements_reports_a_missing_window(caplog, monkeypatch) -> None:
    def find(window_title: str = ""):
        raise dialer.DialError("Fenster nicht gefunden")

    monkeypatch.setattr(dialer, "_find_window", find)

    with caplog.at_level(logging.INFO, logger="autopikett.dialer"):
        lines = dialer.dump_window_elements()

    assert lines == []
    assert "Fenster-Elemente nicht lesbar" in caplog.text


def test_wait_for_free_line_returns_at_once_when_idle() -> None:
    pauses: list[float] = []

    assert (
        dialer.wait_for_free_line(
            _FakeWindow([_FakeElement("DialNumberTextBox")]), sleep=pauses.append
        )
        is True
    )
    assert pauses == []


def test_switch_pikett_dials_three_times_with_ten_second_pauses() -> None:
    numbers: list[str] = []
    pauses: list[float] = []

    ok = dialer.switch_pikett(
        core.ACTION_ON,
        "079 000 00 01",
        "079 000 00 02",
        dial=numbers.append,
        sleep=pauses.append,
    )

    assert ok is True
    assert numbers == ["079 000 00 01"] * 3
    assert pauses == [10, 10]


def test_switch_pikett_uses_off_number() -> None:
    numbers: list[str] = []
    dialer.switch_pikett(
        core.ACTION_OFF,
        "079 000 00 01",
        "079 000 00 02",
        dial=numbers.append,
        sleep=lambda _: None,
    )
    assert numbers == ["079 000 00 02"] * 3


def test_switch_pikett_reports_failure() -> None:
    pauses: list[float] = []

    def broken(_: str) -> None:
        raise dialer.DialError("kein Fenster")

    ok = dialer.switch_pikett(
        core.ACTION_ON,
        "079 000 00 01",
        "079 000 00 02",
        dial=broken,
        sleep=pauses.append,
    )

    assert ok is False
    assert pauses == [10, 10]


def test_switch_pikett_rejects_unknown_action() -> None:
    with pytest.raises(ValueError):
        dialer.switch_pikett("vielleicht", "1", "2", dial=lambda _: None, sleep=lambda _: None)


def test_history_keeps_one_entry_per_job_newest_first(tmp_path) -> None:
    target = tmp_path / "history.json"
    first = core.HistoryEntry(
        "2026-11-09T08:00:00", core.ACTION_OFF, "0790000002", "Zeitplan", True
    )
    second = core.HistoryEntry(
        "2026-11-09T12:00:00",
        core.ACTION_ON,
        "0790000001",
        "Zeitplan",
        False,
        "kein Anruf gestartet",
    )

    now = datetime(2026, 11, 9, 13, 0)
    core.record_history(first, target, now=now)
    entries = core.record_history(second, target, now=now)

    assert [entry.timestamp for entry in entries] == [
        "2026-11-09T12:00:00",
        "2026-11-09T08:00:00",
    ]

    loaded = core.load_history(target, now=now)
    assert len(loaded) == 2
    assert loaded[0].result_label() == "fehlgeschlagen"
    assert loaded[1].result_label() == "erfolgreich"
    assert loaded[1].action_label() == "Pikett Aus"
    assert loaded[0].detail == "kein Anruf gestartet"


def test_history_is_limited(tmp_path) -> None:
    target = tmp_path / "history.json"
    now = datetime(2026, 11, 9, 13, 0)
    for index in range(5):
        core.record_history(
            core.HistoryEntry(
                f"2026-11-09T08:0{index}:00", core.ACTION_ON, "1", "Zeitplan", True
            ),
            target,
            limit=3,
            now=now,
        )
    assert len(core.load_history(target, now=now)) == 3


def test_history_tolerates_broken_file(tmp_path) -> None:
    target = tmp_path / "history.json"
    target.write_text("nicht json", encoding="utf-8")
    assert core.load_history(target) == []


def test_history_skips_invalid_entries(tmp_path) -> None:
    target = tmp_path / "history.json"
    target.write_text(
        json.dumps(
            {
                "entries": [
                    {"timestamp": "2026-11-09T08:00:00", "action": "on", "ok": True},
                    {"action": "on"},
                    "kaputt",
                ]
            }
        ),
        encoding="utf-8",
    )
    # Bezugszeit fixieren, damit die 14-Tage-Regel den Test nicht kippt.
    entries = core.load_history(target, now=datetime(2026, 11, 9, 13, 0))
    assert len(entries) == 1
    assert entries[0].ok is True


def test_clear_history_removes_entries(tmp_path) -> None:
    target = tmp_path / "history.json"
    now = datetime(2026, 11, 9, 13, 0)
    core.record_history(
        core.HistoryEntry("2026-11-09T08:00:00", core.ACTION_ON, "1", "Zeitplan", True),
        target,
        now=now,
    )
    assert core.load_history(target, now=now) != []

    core.clear_history(target)
    assert core.load_history(target, now=now) == []

    # Mehrfaches Leeren darf nicht scheitern.
    core.clear_history(target)
    assert core.load_history(target, now=now) == []


def _history_entry(number: str, timestamp: str) -> dict[str, object]:
    return {
        "timestamp": timestamp,
        "action": "on",
        "number": number,
        "ok": True,
    }


def test_history_drops_entries_older_than_two_weeks(tmp_path) -> None:
    target = tmp_path / "history.json"
    now = datetime(2026, 11, 12, 12, 0)
    target.write_text(
        json.dumps(
            {
                "entries": [
                    _history_entry("frisch", "2026-11-11T08:00:00"),
                    # genau 14 Tage alt -> bleibt
                    _history_entry("grenze", "2026-10-29T12:00:00"),
                    # 15 Tage alt -> weg
                    _history_entry("alt", "2026-10-28T08:00:00"),
                ]
            }
        ),
        encoding="utf-8",
    )

    loaded = core.load_history(target, now=now)
    assert [entry.number for entry in loaded] == ["frisch", "grenze"]


def test_history_drops_unreadable_timestamps(tmp_path) -> None:
    target = tmp_path / "history.json"
    target.write_text(
        json.dumps({"entries": [_history_entry("kaputt", "gestern")]}),
        encoding="utf-8",
    )
    assert core.load_history(target) == []


def test_prune_history_removes_old_entries_from_file(tmp_path) -> None:
    target = tmp_path / "history.json"
    now = datetime(2026, 11, 12, 12, 0)
    target.write_text(
        json.dumps(
            {
                "entries": [
                    _history_entry("frisch", "2026-11-12T08:00:00"),
                    _history_entry("alt", "2026-09-01T08:00:00"),
                ]
            }
        ),
        encoding="utf-8",
    )

    kept = core.prune_history(target, now=now)
    assert [entry.number for entry in kept] == ["frisch"]

    raw = json.loads(target.read_text(encoding="utf-8"))
    assert [item["number"] for item in raw["entries"]] == ["frisch"]


def test_prune_history_without_file(tmp_path) -> None:
    target = tmp_path / "history.json"
    assert core.prune_history(target) == []
    assert not target.exists()


def test_history_cutoff_is_two_weeks() -> None:
    now = datetime(2026, 11, 12, 12, 0)
    assert core.history_cutoff(now).isoformat() == "2026-10-29T12:00:00"
    assert core.HISTORY_MAX_AGE_DAYS == 14


def test_format_timestamp() -> None:
    assert core.format_timestamp("2026-11-09T08:00:00") == "09.11.2026 08:00:00"
    assert core.format_timestamp("kaputt") == "kaputt"


def test_autostart_is_ignored_on_other_platforms(monkeypatch) -> None:
    monkeypatch.setattr(autostart.sys, "platform", "linux")

    assert autostart.is_supported() is False
    assert autostart.is_enabled() is False
    assert autostart.apply(True) is False
    assert autostart.apply(False) is False


def test_autostart_command_needs_installed_exe(monkeypatch) -> None:
    monkeypatch.delattr(autostart.sys, "frozen", raising=False)
    assert autostart.autostart_command() is None


def test_autostart_command_starts_in_tray(monkeypatch, tmp_path) -> None:
    exe = tmp_path / "AutoPikett.exe"
    monkeypatch.setattr(autostart.sys, "frozen", True, raising=False)
    monkeypatch.setattr(autostart.sys, "executable", str(exe))

    assert autostart.autostart_command() == f'"{exe}" --tray'


def test_parse_version() -> None:
    assert core.parse_version("v1.2.3") == (1, 2, 3)
    assert core.parse_version("2.0") == (2, 0, 0)
    assert core.parse_version("") == (0, 0, 0)
    assert core.parse_version("1.10.0") > core.parse_version("1.9.9")


def test_installer_asset_lookup() -> None:
    release = {
        "assets": [
            {"name": "AutoPikett-Setup-1.0.1.exe", "browser_download_url": "https://x/1.0.1"},
            {"name": "irgendwas.zip", "browser_download_url": "https://x/z"},
        ]
    }
    assert core.installer_asset_url(release, "1.0.1") == "https://x/1.0.1"
    assert core.installer_asset_url({"assets": []}, "1.0.1") is None
    assert core.installer_asset_url(None, "1.0.1") is None


def test_available_update_detects_newer_release(monkeypatch) -> None:
    release = {
        "tag_name": "v1.2.0",
        "assets": [
            {
                "name": "AutoPikett-Setup-1.2.0.exe",
                "browser_download_url": "https://example/setup.exe",
            }
        ],
    }
    monkeypatch.setattr(core, "fetch_latest_release", lambda *_, **__: release)

    assert core.available_update("1.1.9") == ("1.2.0", "https://example/setup.exe")
    assert core.available_update("1.2.0") is None
    assert core.available_update("2.0.0") is None


def test_available_update_without_network(monkeypatch) -> None:
    monkeypatch.setattr(core, "fetch_latest_release", lambda *_, **__: None)
    assert core.available_update() is None


def test_holiday_weekdays_marks_the_coming_week() -> None:
    days = [datetime(2026, 11, 16).date(), datetime(2026, 11, 23).date()]

    # Freitag bis Donnerstag: der Montag 16.11. liegt in der Woche.
    assert core.holiday_weekdays(days, today=datetime(2026, 11, 13).date()) == {
        "Montag"
    }
    # Ab Dienstag rückt der Montag 23.11. in die nächsten sieben Tage.
    assert core.holiday_weekdays(days, today=datetime(2026, 11, 17).date()) == {
        "Montag"
    }
    # Danach ist wieder alles normal.
    assert core.holiday_weekdays(days, today=datetime(2026, 11, 24).date()) == set()
    assert core.holiday_weekdays([], today=datetime(2026, 11, 13).date()) == set()
