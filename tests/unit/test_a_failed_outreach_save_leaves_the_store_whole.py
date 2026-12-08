"""A failed save of an outreach store leaves the store as it was.

#384a.  The two outreach stores each had a writer of their own:

- outreach_crm_tools._save_prospects wrote the prospect store in place
  (open for writing, then json.dump).  A full disk, a crash or a kill part
  way through left a cut-off file.  _load_prospects reads that as empty, so
  the next save wrote the empty store, plus whatever its caller added,
  over every prospect, sequence and sent-log entry.
- outreach_crm_tools._held_drafts wrote the held drafts through a temp
  file of its own and os.replace, and left that temp file behind when the
  move failed.

Both now save through core.file_cache.atomic_json_write, the one atomic
JSON writer: a unique temp file, fsync, then the move; on any failure the
temp file is removed and the store is left as it was.

Real: the outreach functions and the writer.  Faked: the stores' folder
(the test's own) and the step that fails (json.dump part way through, or
the final move), each raising OSError ENOSPC (no space left on the
device).

    python -m pytest tests/unit/test_a_failed_outreach_save_leaves_the_store_whole.py -q
"""
from __future__ import annotations

import errno
import json
import os
import sys

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _no_space():
    return OSError(errno.ENOSPC, 'No space left on device')


def _store(*companies):
    """A prospect store with one new prospect per company."""
    return {'prospects': {f'p{i}': {'company': name, 'status': 'new'}
                          for i, name in enumerate(companies, 1)},
            'sequences': {}, 'sent_log': []}


def _draft(draft_id, prospect_id):
    return {'draft_id': draft_id, 'goal_id': 'g1',
            'prospect_id': prospect_id, 'subject': 'Hello',
            'body_html': '<p>Hello</p>', 'status': 'held'}


@pytest.fixture
def crm(monkeypatch, tmp_path):
    """The outreach module, with both stores in the test's own folder and
    no failure being paced when the test starts."""
    from core import failure_log_pace
    from integrations.agent_engine import outreach_crm_tools
    monkeypatch.setattr(outreach_crm_tools, '_PROSPECT_FILE',
                        str(tmp_path / 'outreach_prospects.json'))
    monkeypatch.setattr(failure_log_pace, '_failing', {})
    return outreach_crm_tools


def test_a_prospect_save_cut_off_by_a_full_disk_keeps_the_earlier_store(
        crm, tmp_path, monkeypatch):
    """The disk fills while the store is being written: the save raises,
    and the store still holds every prospect it held before, with no temp
    file left beside it.  Before #384a the in-place write had already cut
    the file, and it read as an empty store."""
    earlier = _store('Clinic', 'School')
    crm._save_prospects(earlier)

    def dump_until_the_disk_fills(obj, fp, *args, **kwargs):
        fp.write('{"prospects": {"p1": {"comp')       # part of the store
        raise _no_space()

    with monkeypatch.context() as m:
        m.setattr(json, 'dump', dump_until_the_disk_fills)
        with pytest.raises(OSError) as raised:
            crm._save_prospects(_store('Clinic', 'School', 'Studio'))
    assert raised.value.errno == errno.ENOSPC

    assert crm._load_prospects() == earlier
    assert sorted(os.listdir(tmp_path)) == ['outreach_prospects.json']


def test_a_held_drafts_save_whose_move_fails_leaves_no_temp_file(
        crm, tmp_path, monkeypatch):
    """The final move of a held-drafts save fails: the save raises, the
    held drafts are as they were, and the folder holds no temp file.
    Before #384a its own `<name>.<hex8>.tmp` stayed behind.  The folder
    is listed with os.listdir, which shows the writer's hidden temp name
    (a '*.tmp' glob does not)."""
    with crm._held_drafts() as drafts:
        drafts['d1'] = _draft('d1', 'p1')
    held = crm._held_file()
    real_replace = os.replace

    def replace_on_a_full_disk(src, dst, *args, **kwargs):
        if os.path.basename(dst) == os.path.basename(held):
            raise _no_space()
        return real_replace(src, dst, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(os, 'replace', replace_on_a_full_disk)
        with pytest.raises(OSError) as raised:
            with crm._held_drafts() as drafts:
                drafts['d2'] = _draft('d2', 'p2')
    assert raised.value.errno == errno.ENOSPC

    assert sorted(os.listdir(tmp_path)) == [os.path.basename(held)]
    assert crm._read_held(held)['drafts'] == {'d1': _draft('d1', 'p1')}
