"""Works out when a recording started.

Recorders disagree about where they put this, so each candidate is tried in
order of reliability and the manifest records which one was used. Times without
a time zone are taken to be in this computer's zone.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

from echo_server.probe import AudioInfo

# A clock that was never set usually reports a date before this.
EARLIEST_PLAUSIBLE_YEAR = 2015

_DATE = r"(?<!\d)(20\d\d)([-_.]?)(\d\d)\2(\d\d)"
# A time needs its seconds. "20270104_0003" could be 00:03 or the third file of the day.
_DATE_TIME = re.compile(_DATE + r"[-_ .T]*(\d\d)[-_.:]?(\d\d)[-_.:]?(\d\d)(?!\d)")
_DATE_ONLY = re.compile(_DATE + r"(?!\d)")


def recording_start(
    filename: str, modified: datetime, info: AudioInfo | None, now: datetime
) -> tuple[datetime, str, list[str]]:
    """Return the start time, where it came from, and any warnings."""
    warnings = []

    def plausible(value: datetime | None, label: str) -> bool:
        if value is None:
            return False
        if value.year >= EARLIEST_PLAUSIBLE_YEAR and value <= now + timedelta(days=1):
            return True
        warnings.append(f"Ignored implausible {label} date {value.isoformat()}")
        return False

    tagged = _from_tags(info.tags) if info else None
    if plausible(tagged, "metadata"):
        return tagged, "metadata", warnings

    named = _parse(_DATE_TIME.search(filename))
    if plausible(named, "filename"):
        return named, "filename", warnings

    # Recorders set the modification time when they close the file, at the end.
    started = modified
    if info and info.duration_seconds:
        started = modified - timedelta(seconds=info.duration_seconds)
    started_plausible = plausible(started, "file modification")

    day = _parse(_DATE_ONLY.search(filename))
    if plausible(day, "filename") and not (
        started_plausible and day.date() in (started.date(), modified.date())
    ):
        warnings.append("Only the date is known, from the filename")
        return day, "filename_date", warnings

    if started_plausible:
        return started, "file_modified", warnings

    warnings.append("Recording date is unknown, so the import time was used")
    return now, "import_time", warnings


def _parse(match: re.Match | None) -> datetime | None:
    if match is None:
        return None
    year, _, *rest = match.groups()
    try:
        return datetime(int(year), *(int(part) for part in rest)).astimezone()
    except ValueError:
        return None


def _from_tags(tags: dict[str, str]) -> datetime | None:
    created = tags.get("creation_time", "").strip()
    # Broadcast WAV splits this in two: "date" and a time-only "creation_time".
    if re.fullmatch(r"\d\d[:-]\d\d[:-]\d\d", created):
        created = f"{tags.get('date', '').strip()}T{created.replace('-', ':')}"
    # Python 3.10 accepts neither "Z" nor every length of fraction.
    created = re.sub(r"\.\d+", "", created).replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(created).astimezone()
    except (ValueError, OverflowError, OSError):
        return None
