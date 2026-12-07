"""Anrufe über das Swisscom-Fenster "Enterprise Telephony" auslösen.

Der Ablauf ist von soendi/telefonerkennung übernommen: Nummer ins Wählfeld
(AutomationId ``DialNumberTextBox``) schreiben und die Anruf-Taste
(AutomationId ``CallButton``) betätigen. Jede Umschaltung wird dreimal
gewählt, damit das Pikett sicher umgeschaltet ist.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass

from autopikett.core import (
    ACTION_LABELS,
    ACTION_OFF,
    ACTION_ON,
    HITS_PER_TRIGGER,
    WAIT_BETWEEN_TRIES_S,
)

__all__ = [
    "CallState",
    "DialError",
    "describe_window",
    "dial_number",
    "dump_window_elements",
    "element_summary",
    "find_active_call",
    "inspect_call_state",
    "switch_pikett",
    "to_dial_number",
    "wait_for_free_line",
]

WINDOW_TITLE = "Enterprise Telephony"
DIAL_FIELD_ID = "DialNumberTextBox"
CALL_BUTTON_ID = "CallButton"

# Elemente (AutomationId oder Name), die ein laufendes Gespräch anzeigen.
#
# Die erste Gruppe sind allgemeine Auflegen-Merkmale. Die zweite Gruppe stammt
# aus einem Fenster-Dump mitten in einem Telefonat (Enterprise Telephony,
# 7.12.2026): Es sind die Bedienelemente, die nur im Gespräch erscheinen -
# Auflegen (``EndCall``) hiess dort zwar so, die übrigen halten die Erkennung
# aber auch dann am Laufen, wenn sich diese eine ID mit einem Update ändert.
CALL_ACTIVE_PATTERNS = (
    "hangup",
    "hang_up",
    "hang-up",
    "endcall",
    "end_call",
    "end-call",
    "disconnect",
    "auflegen",
    "callinprogress",
    "call_in_progress",
    "call in progress",
    "im gespräch",
    "gespräch beenden",
    # Nur im Gespräch vorhanden (aus dem Dump während eines Telefonats):
    # Gesprächsstatus, Gesprächsqualität, Halten, Weiterleiten, DTMF-Tasten,
    # Mikrofonpegel, angezeigte Gegenstelle und die Push-to-talk-Leiste.
    "convostatustb",
    "callqualityindicator",
    "holdbutton",
    "begintransferbutton",
    "uimoreoptions",
    "dtmfdrawerbtn",
    "inputspeakerlevel",
    "addrtodisplay",
    "pttcallpanel",
    "endpttbutton",
)

# So lange wird höchstens auf das Ende eines laufenden Telefonats gewartet.
MAX_WAIT_FOR_CALL_S = 30 * 60
CALL_POLL_INTERVAL_S = 5.0

# So viele Elemente landen im Diagnose-Log (einmal pro Programmlauf).
ELEMENT_DUMP_LIMIT = 60

# Beim Dump auf Wunsch (Systray) soll nichts fehlen - auch mitten im Gespräch.
MANUAL_DUMP_LIMIT = 400

# Die Elementliste wird einmal pro Programmlauf protokolliert, damit das Log
# nicht bei jedem Anruf wächst - aber beim ersten Mal vollständig da ist.
_element_dump_done = False

logger = logging.getLogger("autopikett.dialer")


class DialError(RuntimeError):
    """Der Anruf konnte nicht gestartet werden."""


# Zeichen, die im Wählfeld als Steuercode zählen und deshalb erhalten bleiben.
KEEP_CHARS_RE = re.compile(r"[^\d*#+]")

# pywinauto deutet diese Zeichen in type_keys als Sondertasten.
TYPE_KEYS_SPECIAL = {
    "+": "{+}",
    "^": "{^}",
    "%": "{%}",
    "~": "{~}",
    "(": "{(}",
    ")": "{)}",
    "[": "{[}",
    "]": "{]}",
}


def _for_type_keys(text: str) -> str:
    """Text so maskieren, dass ``type_keys`` jedes Zeichen wörtlich tippt."""
    return "".join(TYPE_KEYS_SPECIAL.get(char, char) for char in text)


def to_dial_number(number: str) -> str:
    """Nummer in der Form für das Wählfeld.

    Steuerzeichen wie ``*``, ``#`` und ``+`` bleiben erhalten, damit
    ``*21+41860812851990`` genau so gewählt wird. Nur reine
    Telefonnummern werden auf die nationale Form gebracht (0790000001).
    """
    cleaned = KEEP_CHARS_RE.sub("", number or "")
    if not cleaned:
        return ""
    # Steuercodes: alles so wählen, wie es dasteht.
    if any(char in cleaned for char in "*#"):
        return cleaned

    digits = cleaned.replace("+", "")
    if digits.startswith("0041"):
        digits = "0" + digits[4:]
    elif digits.startswith("41") and len(digits) == 11:
        digits = "0" + digits[2:]
    return digits


@dataclass(frozen=True)
class CallState:
    """Ergebnis der Gesprächsprüfung - nie eine Ausnahme nach aussen."""

    active: bool = False
    indicator: str = ""
    elements: int = 0
    error: str = ""


def element_summary(window, limit: int = ELEMENT_DUMP_LIMIT) -> list[str]:
    """AutomationId und Name der Fenster-Elemente als Logzeilen."""
    try:
        elements = list(window.descendants())
    except Exception as error:  # noqa: BLE001 - Diagnose darf nie stören
        return [f"(Elemente nicht lesbar: {error})"]

    lines: list[str] = []
    for element in elements[:limit]:
        try:
            info = element.element_info
            lines.append(
                f"AutomationId={info.automation_id!r} Name={info.name!r}"
            )
        except Exception:  # noqa: BLE001 - einzelne Elemente dürfen fehlen
            lines.append("(Element ohne lesbare Info)")

    if len(elements) > limit:
        lines.append(f"… {len(elements) - limit} weitere Elemente")
    return lines


def inspect_call_state(window) -> CallState:
    """Prüft das Fenster auf ein laufendes Gespräch.

    Kennt die Erkennung kein Merkmal, gilt die Leitung als frei: die App
    wählt dann ganz normal, statt zu blockieren.
    """
    try:
        elements = list(window.descendants())
    except Exception as error:  # noqa: BLE001 - Fenster kann sich jederzeit ändern
        return CallState(error=str(error))

    for element in elements:
        try:
            info = element.element_info
            automation_id = str(info.automation_id or "").casefold()
            name = str(info.name or "").casefold()
        except Exception:  # noqa: BLE001 - einzelne Elemente dürfen fehlen
            continue

        for pattern in CALL_ACTIVE_PATTERNS:
            if pattern in automation_id or pattern in name:
                return CallState(
                    active=True,
                    indicator=automation_id or name,
                    elements=len(elements),
                )
    return CallState(elements=len(elements))


def find_active_call(window) -> str | None:
    """Kennung des Elements, das ein laufendes Gespräch anzeigt (sonst None)."""
    state = inspect_call_state(window)
    return state.indicator if state.active else None


def _find_window(window_title: str = WINDOW_TITLE):
    """Das Swisscom-Fenster holen (pywinauto wird erst hier importiert)."""
    from pywinauto import Desktop

    window = Desktop(backend="uia").window(title_re=f".*{re.escape(window_title)}.*")
    if not window.exists(timeout=2):
        raise DialError(f'Fenster "{window_title}" nicht gefunden.')
    return window


def describe_window(
    window,
    *,
    title: str = WINDOW_TITLE,
    limit: int = MANUAL_DUMP_LIMIT,
    log: logging.Logger = logger,
) -> list[str]:
    """Gesprächszustand und alle Fenster-Elemente ins Log schreiben.

    Anders als beim ersten Wählen wird hier nichts ausgelassen und nichts
    gedrosselt: Der Dump lässt sich jederzeit auslösen, auch während ein
    Telefonat läuft, damit sich ``CALL_ACTIVE_PATTERNS`` nachtragen lässt.

    Returns:
        Die protokollierten Zeilen (leer, wenn das Fenster nicht lesbar war).
    """
    state = inspect_call_state(window)
    log.info("Diagnose auf Wunsch: Fenster-Elemente von %r", title)
    if state.error:
        log.info("  Gesprächsprüfung nicht möglich: %s", state.error)
    elif state.active:
        log.info(
            "  Laufendes Telefonat erkannt (%s) - diese Elemente zeigen es an:",
            state.indicator,
        )
    else:
        log.info(
            "  Kein laufendes Telefonat erkannt (%d Elemente geprüft):",
            state.elements,
        )

    lines = element_summary(window, limit=limit)
    for line in lines:
        log.info("  %s", line)
    return lines


def dump_window_elements(
    window_title: str = WINDOW_TITLE,
    *,
    log: logging.Logger = logger,
) -> list[str]:
    """Fenster-Elemente jetzt ins Log schreiben (z.B. aus dem Systray).

    Returns:
        Die protokollierten Zeilen; leer, wenn das Fenster nicht gefunden wurde.
    """
    try:
        window = _find_window(window_title)
    except Exception as error:  # noqa: BLE001 - Diagnose darf nie stören
        log.error("Fenster-Elemente nicht lesbar: %s", error)
        return []
    return describe_window(window, title=window_title, log=log)


def _log_idle(window, state: CallState, log: logging.Logger) -> None:
    """Beim ersten ruhigen Wählen die Fenster-Elemente ins Log schreiben."""
    global _element_dump_done

    if _element_dump_done:
        log.debug(
            "Gesprächserkennung: kein laufendes Telefonat (%d Elemente geprüft).",
            state.elements,
        )
        return

    _element_dump_done = True
    log.info(
        "Gesprächserkennung: kein laufendes Telefonat erkannt (%d Elemente "
        "geprüft) - es wird normal gewählt.",
        state.elements,
    )
    log.info(
        "Elemente im Fenster (unbekannte Gesprächsanzeige in "
        "CALL_ACTIVE_PATTERNS nachtragen):"
    )
    for line in element_summary(window):
        log.info("  %s", line)


def wait_for_free_line(
    window,
    *,
    timeout_s: float = MAX_WAIT_FOR_CALL_S,
    poll_s: float = CALL_POLL_INTERVAL_S,
    sleep=time.sleep,
    log: logging.Logger = logger,
) -> bool:
    """Wartet, bis ein laufendes Telefonat beendet ist.

    Die Funktion bricht nie ab: Ist die Prüfung nicht möglich, gilt die Leitung
    als frei und es wird gewählt.

    Returns:
        True, wenn gewählt werden darf; False, wenn das Zeitlimit erreicht wurde
        (auch dann wird gewählt, aber mit Warnung im Log).
    """
    state = inspect_call_state(window)
    if state.error:
        log.warning(
            "Gesprächsprüfung nicht möglich (%s) - es wird normal gewählt.",
            state.error,
        )
        return True
    if not state.active:
        _log_idle(window, state, log)
        return True

    log.info("Laufendes Telefonat erkannt (%s) - warte auf das Ende …", state.indicator)
    waited = 0.0
    while waited < timeout_s:
        sleep(poll_s)
        waited += poll_s

        state = inspect_call_state(window)
        if state.error:
            log.warning(
                "Gesprächsprüfung nicht mehr möglich (%s) - es wird normal gewählt.",
                state.error,
            )
            return True
        if not state.active:
            log.info("Telefonat beendet - wähle jetzt.")
            return True

    log.warning(
        "Telefonat läuft nach %.0f Minuten noch - wähle trotzdem.", timeout_s / 60
    )
    return False


def dial_number(number: str, window_title: str = WINDOW_TITLE) -> str:
    """Wählt ``number`` im Swisscom-Fenster und drückt die Anruf-Taste.

    Läuft bereits ein Telefonat, wird zuerst dessen Ende abgewartet.
    """
    dialed_number = to_dial_number(number)
    if not dialed_number:
        raise DialError(f"Keine gültige Nummer: {number!r}")

    # pywinauto gibt es nur unter Windows; Import erst beim Wählen.
    window = _find_window(window_title)

    # Ein laufendes Gespräch nicht unterbrechen. Die Prüfung darf das Wählen
    # auf keinen Fall verhindern.
    try:
        wait_for_free_line(window)
    except Exception:  # noqa: BLE001 - im Zweifel wird gewählt
        logger.exception("Warten auf ein freies Telefon fehlgeschlagen - wähle normal.")

    dial_field = None
    call_button = None
    for element in window.descendants():
        try:
            automation_id = element.element_info.automation_id
        except Exception:
            continue
        if automation_id == DIAL_FIELD_ID:
            dial_field = element
        elif automation_id == CALL_BUTTON_ID:
            call_button = element

    if dial_field is None:
        raise DialError("Wählfeld (DialNumberTextBox) nicht gefunden.")
    if call_button is None:
        raise DialError("Anruf-Taste (CallButton) nicht gefunden.")

    try:
        # ValuePattern braucht keinen Fokus und geht auch minimiert.
        dial_field.iface_value.SetValue(dialed_number)
    except Exception:
        try:
            dial_field.click_input()
            dial_field.type_keys(_for_type_keys(dialed_number), with_spaces=False)
        except Exception as error:
            raise DialError(f"Nummer konnte nicht eingetragen werden: {error}") from error

    try:
        call_button.invoke()
    except Exception:
        call_button.click_input()

    logger.info("Anruf gestartet: %s", dialed_number)
    return dialed_number


def switch_pikett(
    action: str,
    on_number: str,
    off_number: str,
    *,
    tries: int = HITS_PER_TRIGGER,
    wait_s: float = WAIT_BETWEEN_TRIES_S,
    dial=dial_number,
    sleep=time.sleep,
    log: logging.Logger = logger,
) -> bool:
    """Wählt die Pikett-Nummer ``tries`` Mal (dazwischen ``wait_s`` Pause).

    Returns:
        True, wenn mindestens ein Anruf gestartet werden konnte.
    """
    if action not in (ACTION_ON, ACTION_OFF):
        raise ValueError(f"Unbekannte Aktion: {action!r}")

    number = on_number if action == ACTION_ON else off_number
    label = ACTION_LABELS[action]
    placed = 0

    for attempt in range(1, tries + 1):
        try:
            dial(number)
            placed += 1
            log.info("Pikett %s: Anruf %d/%d gewählt.", label, attempt, tries)
        except Exception as error:  # noqa: BLE001 - Anruf darf den Lauf nicht abbrechen
            log.error("Pikett %s: Anruf %d/%d fehlgeschlagen: %s", label, attempt, tries, error)

        if attempt < tries:
            sleep(wait_s)

    return placed > 0
