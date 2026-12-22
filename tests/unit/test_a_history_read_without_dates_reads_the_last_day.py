"""#342: a chat-history read that names no dates reads the last 24 hours.

Owner, 21 Dec 2026 ~10:20 IST: "IF NOT SENT DEFAULT IS LAST 24 HOURS?" and
"IF NO DATES AND NO TEXT THEN WHAT IS THE DEFAULT".

Measured on installed #60 (llm_outbound.jsonl + .old): 176 get_chat_history
calls on the person's turns, 174 with text only.  With no dates,
resolve_recall_window returned None, the dated ConversationEntry read was
skipped, and only the SimpleMem search ran -- a package the app does not ship
-- so all 174 came back '{"res_in_filter": []}' in 1-3 ms and the agent kept
re-reading, up to 8 times a turn.  The 2 calls that sent dates got the real
history.  Since df6402e4f (1 Sep) the reply leg registers the factory closure,
whose start/end are optional.

So: no dates (absent, empty or unparseable) = the last 24 hours, in UTC like
ConversationEntry.created_at (func.now()); the dated read runs; the semantic
search still runs when that day held nothing and there is text to search, so
an install that has SimpleMem keeps it; and a strict read never reports "not
read" for a day it did read.

Behavioural: the DB and SimpleMem boundaries are faked, the REAL
helper.get_time_based_history / resolve_recall_window run.
"""
import json
import os
import sys
import types
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from hartos import helper  # noqa: E402

DAY = timedelta(hours=24)


def _utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class _Col:
    """A Column stand-in whose comparisons come back as (op, value)."""
    def __ge__(self, o): return ('ge', o)
    def __le__(self, o): return ('le', o)
    def __eq__(self, o): return ('eq', o)
    def desc(self): return self


class _Query:
    def __init__(self, rows, seen):
        self._rows, self._seen = rows, seen

    def filter(self, *args, **kw):
        self._seen.extend(args)
        return self

    def order_by(self, *a, **k): return self
    def limit(self, n): return self
    def all(self): return self._rows


class _DB:
    def __init__(self, rows, seen): self._rows, self._seen = rows, seen
    def query(self, model): return _Query(self._rows, self._seen)
    def close(self): pass


class _Row:
    def __init__(self, content, created_at):
        self.content, self.role = content, 'user'
        self.created_at, self.channel_type = created_at, 'chat'


def _models(rows, seen):
    from sqlalchemy import column
    m = types.ModuleType('integrations.social.models')
    m.get_db = lambda: _DB(rows, seen)
    m.ConversationEntry = type('CE', (), {
        'user_id': _Col(), 'created_at': _Col(),
        'role': column('role'), 'channel_type': column('channel_type')})
    return m


def _simplemem(found=None, has_store=True, calls=None):
    """A SimpleMemChatMemory stand-in.  has_store=False is this install: no
    package, so semantic_search answers [] and the strict form raises."""
    calls = calls if calls is not None else []

    class _Mem:
        def semantic_search(self, prompt, max_results=10):
            calls.append(('semantic_search', prompt))
            return list(found or []) if has_store else []

        def semantic_search_or_raise(self, prompt, max_results=10):
            calls.append(('semantic_search_or_raise', prompt))
            if not has_store:
                raise LookupError('no SimpleMem store is loaded for this history')
            return list(found or [])

    class _SMC:
        @staticmethod
        def load_or_create(uid):
            return _Mem()

    mod = types.ModuleType('integrations.channels.memory.simplemem_langchain')
    mod.SimpleMemChatMemory = _SMC
    return mod, calls


@pytest.fixture
def boundaries(monkeypatch):
    def install(rows=(), found=None, has_store=True):
        seen = []
        monkeypatch.setitem(sys.modules, 'integrations.social.models',
                            _models(list(rows), seen))
        sm, calls = _simplemem(found, has_store)
        monkeypatch.setitem(
            sys.modules, 'integrations.channels.memory.simplemem_langchain', sm)
        return seen, calls
    return install


def _bounds(seen):
    lo = [v for op, v in (a for a in seen if isinstance(a, tuple)) if op == 'ge']
    hi = [v for op, v in (a for a in seen if isinstance(a, tuple)) if op == 'le']
    assert lo and hi, f'the dated read was not filtered by a window: {seen!r}'
    return lo[0], hi[0]


# ── the window ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize('start,end', [
    (None, None), ('', ''), ('none', 'null'), ('garbage', 'nonsense')])
def test_no_dates_is_the_last_24_hours(start, end):
    now = datetime(2026, 12, 21, 4, 30, 0)
    assert helper.resolve_recall_window(start, end, now=now) == (now - DAY, now)


def test_no_dates_counts_the_day_back_from_utc_now():
    before = _utc_now()
    lo, hi = helper.resolve_recall_window(None, None)
    after = _utc_now()
    assert before <= hi <= after, (before, hi, after)
    assert hi - lo == DAY


def test_dates_given_are_read_as_before():
    now = datetime(2026, 12, 21, 4, 30, 0)
    lo, hi = helper.resolve_recall_window('2026-12-20', '2026-12-20', now=now)
    assert (lo, hi) == (datetime(2026, 12, 18), datetime(2026, 12, 22, 23, 59, 59, 999999))


# ── the read ────────────────────────────────────────────────────────────────

def test_no_dates_and_no_text_returns_the_last_day(boundaries):
    seen, calls = boundaries(rows=[_Row('we practised the r sound', _utc_now())],
                             has_store=False)
    before = _utc_now()
    out = json.loads(helper.get_time_based_history('', 'user_5', None, None))
    assert [r['message']['content'] for r in out['res_in_filter']] == [
        'we practised the r sound']
    lo, hi = _bounds(seen)
    assert hi - lo == DAY and hi >= before, (lo, hi)
    assert calls == [], 'the day held rows: nothing else needs searching'


def test_text_without_dates_reads_the_last_day_first(boundaries):
    seen, calls = boundaries(rows=[_Row('the word list was cat, cap, cup', _utc_now())],
                             has_store=False)
    out = json.loads(helper.get_time_based_history('word list', 'user_5', None, None))
    assert out['res_in_filter'][0]['message']['content'].startswith('the word list')
    assert calls == []


def test_an_empty_day_still_tries_the_semantic_search(boundaries):
    seen, calls = boundaries(rows=[], found=[{'content': 'older note: the migration plan'}])
    out = json.loads(helper.get_time_based_history('migration', 'user_5', '', ''))
    assert out['res_in_filter'][0]['message']['content'] == 'older note: the migration plan'
    assert calls and calls[0][0] == 'semantic_search'


def test_an_empty_day_and_no_semantic_store_is_an_empty_read(boundaries):
    seen, calls = boundaries(rows=[], has_store=False)
    out = json.loads(helper.get_time_based_history('migration', 'user_5', None, None))
    assert out == {'res_in_filter': []}


def test_strict_read_of_an_empty_day_does_not_say_not_read(boundaries):
    """A goal turn reads strictly; the day WAS read, so an empty day is
    "nothing matched" (nothing_recalled), never "not read" (recall_failed)."""
    seen, calls = boundaries(rows=[], has_store=False)
    out = json.loads(helper.get_time_based_history(
        'importer replies', 'user_5', None, None, strict=True))
    assert out == {'res_in_filter': []}


def test_dates_given_never_fall_to_the_semantic_search(boundaries):
    seen, calls = boundaries(rows=[], found=[{'content': 'should not be used'}])
    out = json.loads(helper.get_time_based_history(
        'roadmap', 'user_5', '2026-05-22', '2026-05-23'))
    assert out == {'res_in_filter': []}
    assert calls == []


def test_the_window_is_named_for_a_reply_that_found_nothing():
    """searched_recall_window names the window read, so nothing_recalled says
    "the last 24 hours", not "the semantic search ran"."""
    window, open_side = helper.searched_recall_window(None, None)
    assert window is not None and window[1] - window[0] == DAY
    assert open_side is None


# ── a date that was sent but cannot be read (rv_342c N1) ────────────────────

@pytest.mark.parametrize('rows', [1, 0])
def test_a_date_that_cannot_be_read_is_said(boundaries, rows):
    """The last 24 hours is the default for a date NOT sent.  '14 days ago'
    was sent: the answer still holds the last day, and says so."""
    boundaries(rows=[_Row('hello', _utc_now())] * rows, has_store=False)
    out = json.loads(helper.get_time_based_history('', 'user_5', '14 days ago', None))
    assert len(out['res_in_filter']) == rows
    assert '14 days ago' in out['note'] and '24 hours' in out['note'], out


@pytest.mark.parametrize('start,end', [
    (None, None), ('', ''), ('none', 'null'), ('2026-12-20', None)])
def test_no_date_or_a_readable_one_needs_no_note(boundaries, start, end):
    boundaries(rows=[_Row('hello', _utc_now())], has_store=False)
    out = json.loads(helper.get_time_based_history('', 'user_5', start, end))
    assert 'note' not in out, out


def test_an_older_memory_found_for_an_unreadable_date_says_so_too(boundaries):
    boundaries(rows=[], found=[{'content': 'older note'}])
    out = json.loads(helper.get_time_based_history('note', 'user_5', '14 days ago', None))
    assert out['res_in_filter'][0]['message']['content'] == 'older note'
    assert '14 days ago' in out['note'], out
