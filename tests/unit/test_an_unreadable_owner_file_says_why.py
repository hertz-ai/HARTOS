"""An owner file the shell cannot read says why, and the guest id stands in.

LiquidUIService._desktop_owner_id read Nunba's user_data.json inside
`except Exception: pass`, so a file that was absent, cut off mid-write or not
UTF-8 left no trace (CI 2026-12-04, run 47418097849, shard 4/8: the
degraded-mode inventory's swallow ceiling for liquid_ui_service.py is 0).
The handler names what the read raises, measured on Python 3.12 / Windows:
OSError for an absent file or a directory at the path, ValueError for a file
that is not JSON or not UTF-8.  A JSON value that is not an object names
nobody, like an id-less record, and raises nothing.

The level says which (review of 86777a43a, F1): an absent file means nobody
has signed in yet, which is expected, so DEBUG; a file that is there but
cannot be read would serve a signed-in owner as the guest, so WARNING.  HART
OS keeps INFO and above, so a DEBUG line alone left that case unseen.
"""
import json
import logging

import pytest

from integrations.agent_engine.liquid_ui_service import LiquidUIService


@pytest.fixture
def svc(monkeypatch, tmp_path):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    s = LiquidUIService(a2ui_enabled=False)
    s._nunba_guest_id = 'hw-guest-7'   # Nunba's guest id, already fetched
    return s


def _owner_file(tmp_path, content):
    if content is None:
        return
    folder = tmp_path / 'Documents' / 'HevolveAi Agent Companion' / 'storage'
    folder.mkdir(parents=True)
    (folder / 'user_data.json').write_bytes(content)


@pytest.mark.parametrize('content, raised, level', [
    (None, FileNotFoundError, logging.DEBUG),                 # absent
    (b'{"user_id": ', json.JSONDecodeError, logging.WARNING),  # cut off mid-write
    (b'\xff\xfe\x00{', UnicodeDecodeError, logging.WARNING),   # not UTF-8
    (b'["owner-42"]', None, None),                            # JSON, but not an object
])
def test_an_unreadable_owner_file_falls_back_to_the_guest_and_says_why(
        svc, tmp_path, caplog, content, raised, level):
    _owner_file(tmp_path, content)
    with caplog.at_level(logging.DEBUG, logger='hevolve.liquid_ui'):
        assert svc._desktop_owner_id() == 'hw-guest-7'
    why = [(r.exc_info[0], r.levelno) for r in caplog.records
           if r.name == 'hevolve.liquid_ui' and r.exc_info]
    assert why == ([(raised, level)] if raised else [])
