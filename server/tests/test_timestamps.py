from datetime import datetime, timedelta

import pytest

from echo_server.probe import AudioInfo
from echo_server.timestamps import recording_start

NOW = datetime(2027, 2, 1, 12).astimezone()
MODIFIED = datetime(2027, 1, 4, 10).astimezone()


def start(name="REC001.wav", modified=MODIFIED, duration=3600, **tags):
    info = AudioInfo(duration, None, None, None, None, None, tags=tags)
    moment, source, warnings = recording_start(name, modified, info, NOW)
    return moment.replace(tzinfo=None), source, warnings


@pytest.mark.parametrize("name", [
    "20270104_083015.wav", "REC-2027-01-04 08-30-15.mp3", "R20270104083015.WAV",
])
def test_filename(name):
    assert start(name) == (datetime(2027, 1, 4, 8, 30, 15), "filename", [])


def test_modified_time_is_the_end():
    assert start() == (datetime(2027, 1, 4, 9), "file_modified", [])


def test_counter_is_not_a_time():
    assert start("20270104_0003.wav")[:2] == (datetime(2027, 1, 4, 9), "file_modified")


def test_date_in_name_beats_a_later_copy():
    moment, source, warnings = start("20270104_0003.wav", modified=NOW)
    assert (moment, source) == (datetime(2027, 1, 4), "filename_date") and warnings


def test_metadata():
    moment, source, _ = start(creation_time="2027-01-04T08:30:00.000000Z")
    utc = datetime.fromisoformat("2027-01-04T08:30:00+00:00")
    assert (moment, source) == (utc.astimezone().replace(tzinfo=None), "metadata")
    assert start(date="2027-01-04", creation_time="08:30:00")[0] == datetime(2027, 1, 4, 8, 30)


@pytest.mark.parametrize("bad", [datetime(2000, 1, 1), datetime(2027, 2, 1) + timedelta(days=9)])
def test_unset_clock(bad):
    moment, source, warnings = start(modified=bad.astimezone())
    assert (moment, source) == (NOW.replace(tzinfo=None), "import_time")
    assert len(warnings) == 2
