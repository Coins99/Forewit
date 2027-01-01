"""Parse an intentionally small, locale-independent date language for actionable changes."""

import re
from datetime import date, time, timedelta

from mailbrief.text.matching import appears_in

_MONTHS = (
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
)
_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_DAY = re.compile(
    r"\b(?:(?P<iso>[0-9]{4}-[0-9]{2}-[0-9]{2})"
    r"|(?P<relative>today|tomorrow)"
    r"|(?P<weekday>" + "|".join(_DAYS) + r")"
    r"|(?P<month>" + "|".join(_MONTHS) + r")\s+(?P<dom>[0-9]{1,2})(?:st|nd|rd|th)?"
    r"(?:,\s*|\s+)(?P<year>[0-9]{4}))\b",
    re.I,
)
_CLOCK = re.compile(r"\b([0-9]{1,2})(?::([0-9]{2})(?:\s*(am|pm))?|\s*(am|pm))\b", re.I)
_UNPARSED_CLOCK = re.compile(
    r"\b(?:noon|midnight|midday|eod|end of (?:the )?day|[ap]\.\s*m)\b|(?:\bat\b|@)\s*\d"
    r"|(?:UTC|GMT)\s*[+−-]\s*\d",
    re.I,
)
_QUALIFIED_DAY = re.compile(
    r"\b(?:last|next|previous|following|after|before|around|roughly|from)\s*$", re.I
)
_OTHER_DAY = re.compile(
    r"\b\d{1,2}(?:st|nd|rd|th)\b|"
    r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sept?|oct|nov|dec)[a-z]*\.?\s+\d{1,2}\b|"
    r"\b\d{1,2}[/.-]\d{1,2}\b",
    re.I,
)


def _date_from_match(found: re.Match[str], received: date) -> date:
    if found["iso"]:
        return date.fromisoformat(found["iso"])
    if found["relative"]:
        return received + timedelta(days=int(found["relative"].casefold() == "tomorrow"))
    if found["weekday"]:
        delta = (_DAYS.index(found["weekday"].casefold()) - received.weekday()) % 7
        if delta == 0:
            raise ValueError("ambiguous same-day weekday")
        return received + timedelta(days=delta)
    return date(int(found["year"]), _MONTHS.index(found["month"].casefold()) + 1, int(found["dom"]))


def _stated_clock(found: re.Match[str]) -> str:
    hour = int(found[1])
    meridian = found[3] or found[4]
    if meridian:
        if not 1 <= hour <= 12:
            raise ValueError("invalid twelve-hour clock")
        hour = hour % 12 + 12 * int(meridian.casefold() == "pm")
    return time(hour, int(found[2] or 0)).isoformat(timespec="minutes")


def source_date(clause: str, phrase: str, received: date) -> tuple[str, str | None] | None:
    """A single supported day and optional clock, both inside the quoted phrase."""
    days = list(_DAY.finditer(clause))
    clocks = list(_CLOCK.finditer(clause))
    if len(days) != 1 or len(clocks) > 1 or not appears_in(days[0][0], phrase):
        return None
    # A shorter model quote must not turn "last Friday" into the upcoming Friday.
    if _QUALIFIED_DAY.search(clause[: days[0].start()]):
        return None
    # A qualifier ("Friday the 15th") or a second, less precise day can
    # invalidate an otherwise unambiguous match, even outside the model quote.
    if _OTHER_DAY.search(_DAY.sub(" ", clause)):
        return None
    if clocks and not appears_in(clocks[0][0], phrase):
        return None
    # A bare hour must not become a date-only instruction. An unrecognized
    # meridian after a parsed clock (e.g. 5:30 p.m.) can shift it by 12 hours.
    if _UNPARSED_CLOCK.search(_CLOCK.sub(" ", clause)):
        return None
    try:
        day = _date_from_match(days[0], received)
        clock = _stated_clock(clocks[0]) if clocks else None
    except (ValueError, OverflowError):
        return None
    return day.isoformat(), clock
