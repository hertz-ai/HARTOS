"""A reel tool whose setup is missing says so as a refusal, and names the ask.

The owner, 16 Dec 2026 (#369), on agent 342's build turn: "the trending
song, failed because no Instagram accounts are set for the trends job to
watch. The agent then asked 'Tell me more about how this step should work'
instead of telling you that.- agent shd ask the account info via the consent
or password or liquidui framework".

What happened (build #52, 15 Dec): reel_trending_songs answered an OK reply
with no songs and a note, so the step's finish-without rule never saw it;
the StatusVerifier said error three times and the person got the generic
"Tell me more" line.  Per the owner's D1 rule a call that cannot be done
RAISES core.tool_refusal.ToolRefused.  With no song the tool now refuses
with RETRY_FINISH_WITHOUT: the reel is still made, the person is told why,
and when no Instagram accounts are chosen the fix names the ask tool and
reel_watchlist, the tool that saves her answer (owner ruling A17b).  The
research account's username and password stay on the consent card
(daily_job.ask_for_account), never in the chat.

Real here: the reel tools as her Reel Studio agent gets them, the trending
read, the daily job's readiness, the credential card's path, the executor's
one catch and CREATE's verdict reader.  Faked: the data dir, the node tier,
the network, the consent table and its push (the fixtures named below).

Design and review: D:/HART/lanes/reviews/hartos-c9/design_369/ (rev 2,
rv_d369 GO-WITH-CHANGES).

    python -m pytest tests/unit/test_a_tool_missing_its_setup_asks.py -q -p no:cacheprovider
"""
import json
import os
from types import SimpleNamespace

import pytest

from core.tool_refusal import (RETRY_FINISH_WITHOUT, TELL_THE_PERSON, ToolRefused,
                               refusal_lets_step_finish)
from tests.unit.test_reel_tools import (PID, REAL_TRENDING, UID, _ok, _tools,  # noqa: F401
                                        env)
from tests.unit.test_trends_daily_job import _asks, cards, job  # noqa: F401  (fixtures)

TOOL = 'reel_trending_songs'
#: Agent 342's own step 2, the step the owner saw fail.
STEP_342 = 'reel_trending_songs: find a fitting trending song.'


@pytest.fixture
def fresh(env, monkeypatch):
    """Her desktop on a default install: env's empty data dir with the REAL
    trending read (no list, no watchlist: nothing writes one), a fresh
    vault, and nobody named to ask."""
    from hartos import ai_key_vault
    from integrations.trends import trending_songs_client as tsc
    monkeypatch.setattr(tsc, 'get_trending_songs', REAL_TRENDING)
    vault = ai_key_vault.AIKeyVault()
    monkeypatch.setattr(ai_key_vault, 'get_ai_key_vault', lambda: vault)
    for name in ('HEVOLVE_OWNER_USER_ID', 'IG_RESEARCH_USERNAME', 'IG_RESEARCH_PASSWORD'):
        monkeypatch.delenv(name, raising=False)
    return env


def _her_tools():
    """The family on her Reel Studio agent's seats (test_reel_tools._tools)
    for a fixture that has no turn of its own."""
    return _tools(SimpleNamespace(request={'id': None}))


def _refused(call, **kw):
    """The refusal ``call`` raises, as the JSON reply the model reads."""
    with pytest.raises(ToolRefused) as refused:
        call(**kw)
    return refused.value, json.loads(str(refused.value))


def _executor_reply(run, name, **kw):
    """What the group chat's executor answers for one call: the tool's own
    reply, or for a refusal the one catch's text (hartos.helper.
    executor_refusal), as autogen's executor answers it."""
    from hartos.helper import executor_refusal
    try:
        return run[name](**kw)
    except ToolRefused as exc:
        return executor_refusal(name, run, raised=exc)


# ── no Instagram accounts chosen: the default install ────────────────────

def test_with_no_accounts_chosen_it_refuses_and_names_how_to_ask_for_them(fresh):
    from integrations.agent_engine.person_ask import ask_person_tool
    from integrations.trends import trending_songs_client as tsc
    t = _tools(fresh)
    exc, reply = _refused(t.run[TOOL])
    assert reply['status'] == 'refused' and reply['retry'] == RETRY_FINISH_WITHOUT
    assert reply['reason'] == 'no_watchlist' and reply['songs'] == []
    note = reply['note']
    assert tsc.note_for('no_watchlist') in note           # the person-facing why
    assert TELL_THE_PERSON in note
    # Every tool the fix names is one her agent reaches: the ask tool by its
    # registered name, and reel_watchlist (on her seats, attached by
    # request_tools when it is not shown).
    assert ask_person_tool(UID, PID)[0] in note
    assert 'reel_watchlist' in note and 'reel_watchlist' in t.run
    assert 'request_tools' in note
    assert 'password' in note                             # kept off the chat
    assert refusal_lets_step_finish(str(exc), TOOL)


def test_the_executor_answers_the_refusal_as_the_steps_finish_without_receipt(fresh):
    """The one catch (hartos.helper.executor_refusal) hands the model the
    refusal word for word, a failed call that the completion gates still
    take as the step's receipt."""
    from core.constants import tool_reply_failed, tool_reply_is_step_work
    t = _tools(fresh)
    exc, _reply = _refused(t.run[TOOL])
    answered = _executor_reply(t.run, TOOL)
    assert answered == str(exc)
    assert tool_reply_failed(answered)
    assert refusal_lets_step_finish(answered, TOOL)
    assert tool_reply_is_step_work(answered, TOOL)


# ── every other reason a list is missing ─────────────────────────────────

def test_a_list_not_made_yet_refuses_without_asking_her_anything(job, monkeypatch):
    """A watchlist and the research account are there, the first list is not
    made yet: nothing the agent can ask her fixes that, so the fix names no
    ask and no reel_watchlist, and the step may still finish."""
    from core.agent_tool_menu import ASK_PERSON_TOOL
    from integrations.reel_studio import jobs
    from integrations.trends import trending_songs_client as tsc
    monkeypatch.setattr(jobs, '_SWEPT', True)
    exc, reply = _refused(_her_tools().run[TOOL], language='ta')
    assert reply['reason'] == 'not_run_yet' and reply['retry'] == RETRY_FINISH_WITHOUT
    note = reply['note']
    assert tsc.note_for('not_run_yet') in note and TELL_THE_PERSON in note
    for named in ('reel_watchlist', 'request_tools', ASK_PERSON_TOOL):
        assert named not in note, named
    assert refusal_lets_step_finish(str(exc), TOOL)


def test_a_current_list_with_no_song_in_her_language_still_refuses_with_a_reason(
        fresh, monkeypatch):
    """rv_d369 F1: a current list whose songs are all in another language
    has no note of its own (trending_songs_client._standing), and a refusal
    with no problem cannot be built (core.tool_refusal._clause).  The
    reel's own NO_SONG_NOTE says why instead."""
    from datetime import datetime, timezone
    from integrations.reel_studio.tools import NO_SONG_NOTE
    from integrations.trends import trending_songs as ts
    now = datetime.now(timezone.utc)
    current = {'generated_at': now.strftime('%Y-%m-%dT%H:%M:%SZ'),
               'date': now.strftime('%Y-%m-%d'), 'stale': False,
               'songs': [{'song_key': 'k1', 'title': 'x', 'language_hint': 'hi',
                          'suggested_start_ms': 0}]}
    monkeypatch.setattr(ts, 'read_latest', lambda: current)
    exc, reply = _refused(_tools(fresh).run[TOOL], language='ta')
    assert reply['songs'] == [] and reply['reason'] is None
    assert NO_SONG_NOTE in reply['note']
    assert refusal_lets_step_finish(str(exc), TOOL)


def test_a_list_with_songs_still_answers_them(env, monkeypatch):
    """A stale list keeps its songs: it is an answer, not a refusal."""
    from integrations.reel_studio import contracts as C
    from integrations.trends import trending_songs_client as tsc
    doc = {'schema': C.TRENDING_CLIENT_SCHEMA, 'stale': True, 'reason': 'old_list',
           'note': tsc.note_for('old_list'),
           'songs': [{'song_key': 'cluster:1', 'title': 'Top', 'artist': 'X', 'lang': 'ta',
                      'suggested_start_ms': 0, 'start_label': '0:00', 'score': 1.0}]}
    monkeypatch.setattr(tsc, 'get_trending_songs', lambda langs=None, limit=10: doc)
    body = _ok(_tools(env).run[TOOL](language='ta'))
    assert body['songs'] == doc['songs'] and body['reason'] == 'old_list'


# ── her answer, the card, and the next read ──────────────────────────────

def test_her_answer_saved_with_reel_watchlist_moves_the_ask_to_the_consent_card(job, cards):
    """The chain the owner asked for, on existing paths: the refusal names
    reel_watchlist; her accounts saved with it bring the owner the research
    account's consent card (the password framework); the next read refuses
    with where that card stands, and asks her nothing more."""
    from core.agent_tool_menu import ASK_PERSON_TOOL
    from integrations.reel_studio import jobs
    from integrations.trends import trending_songs_client as tsc
    cards.mp.setattr(jobs, '_SWEPT', True)
    os.remove(job.tmp / 'trends' / 'watchlist.json')
    run = _her_tools().run
    _exc, first = _refused(run[TOOL], language='ta')
    assert first['reason'] == 'no_watchlist' and 'reel_watchlist' in first['note']
    assert _asks(cards) == []                         # nothing asked of the owner yet
    saved = _ok(run['reel_watchlist'](track='mua_c'))
    assert saved['tracked'] == ['mua_c'] and saved['trending']['reason'] == 'account_asked'
    assert sorted(a['scope'] for a, _ in _asks(cards)) == sorted(
        ['secret:' + job.dj.USERNAME_CREDENTIAL, 'secret:' + job.dj.PASSWORD_CREDENTIAL])
    _exc, again = _refused(run[TOOL], language='ta')
    assert again['reason'] == 'account_asked' and again['retry'] == RETRY_FINISH_WITHOUT
    assert tsc.note_for('account_asked') in again['note']
    for named in ('reel_watchlist', ASK_PERSON_TOOL):
        assert named not in again['note'], named
    assert len({msg_id for _, msg_id in _asks(cards)}) == 2      # still the two cards


# ── the owner's symptom, on CREATE's verdict path ────────────────────────

_ASKING_SEND = json.dumps({'text': 'Which Instagram accounts should your trending songs '
                                   'come from?', 'expects_reply': True})
_SENT = 'Message sent successfully to user with request_id: r1'


@pytest.fixture
def song_step(fresh, monkeypatch):
    """Agent 342's step 2 as CREATE runs it on a default install (the shape
    of test_reel_tools.create_action): the session's group log and ledger
    registered, the step in progress, its Assistant serving the real reel
    tools.  ``log(ask)`` puts the dispatch, the Assistant's call and the
    executor's answer in the log, and with ``ask`` the agent's asking send
    after it."""
    lh = pytest.importorskip('hartos.lifecycle_hooks')
    up = 'reelsongstepsession'      # no '_': the ledger registry makes nothing on disk
    t = _tools(fresh)
    serving = SimpleNamespace(name='Assistant', llm_config={'tools': []},
                              _function_map=dict(t.run, send_message_to_user=lambda **k: _SENT))
    group = SimpleNamespace(messages=[], agents=[serving])
    ledger = SimpleNamespace(
        tasks={'action_2': SimpleNamespace(description=STEP_342, context={})},
        save=lambda: True)
    monkeypatch.setattr(lh, 'get_registered_groupchat', lambda _up: group)
    monkeypatch.setattr(lh, 'get_registered_ledger', lambda _up: ledger)
    lh.action_states.pop(up, None)
    lh.retry_tracker.reset_count(up, 2)
    lh.set_action_state(up, 2, lh.ActionState.IN_PROGRESS, 'test')

    def log(ask=False):
        reply = _executor_reply(t.run, TOOL)
        msgs = [{'role': 'user', 'name': 'ChatInstructor',
                 'content': 'Execute Action 2: %s ,Latest User message: Make a 20 second '
                            'reel.' % STEP_342},
                {'role': 'assistant', 'name': 'Assistant', 'content': None,
                 'tool_calls': [{'id': 'c1', 'type': 'function',
                                 'function': {'name': TOOL, 'arguments': '{}'}}]},
                {'role': 'tool', 'name': 'Assistant', 'content': reply,
                 'tool_responses': [{'tool_call_id': 'c1', 'role': 'tool', 'content': reply}]}]
        if ask:
            msgs += [{'role': 'assistant', 'name': 'Assistant', 'content': None,
                      'tool_calls': [{'id': 'c2', 'type': 'function',
                                      'function': {'name': 'send_message_to_user',
                                                   'arguments': _ASKING_SEND}}]},
                     {'role': 'tool', 'name': 'Assistant', 'content': _SENT,
                      'tool_responses': [{'tool_call_id': 'c2', 'role': 'tool',
                                          'content': _SENT}]}]
        group.messages[:] = msgs
        return reply
    yield SimpleNamespace(lh=lh, up=up, log=log)
    lh.action_states.pop(up, None)
    lh.retry_tracker.reset_count(up, 2)


def test_the_song_step_finishes_without_a_song_instead_of_tell_me_more(song_step):
    """The StatusVerifier's 'error' (said three times on 15 Dec, then the
    generic line) settles to 'completed' on the tool's own refusal."""
    lh = song_step.lh
    reply = song_step.log()
    settled = lh.verdict_the_tool_settles(
        song_step.up, 2, {'status': 'error', 'action_id': 2, 'message': 'no song found'})
    assert settled['status'] == 'completed', (settled, reply[:200])
    assert settled['evidence']['message_index'] == 2
    assert settled['evidence']['kind'] == 'tool_receipt'


def test_when_her_agent_asks_her_for_the_accounts_the_step_waits_for_her_answer(song_step):
    """The ask framework's settled hold (lifecycle_hooks._verdict_the_question
    _holds, owner 12-04): an asking send after the refusal keeps the step
    open for her answer, whatever the verifier says."""
    lh = song_step.lh
    song_step.log(ask=True)
    assert lh.step_open_question(song_step.up, 2) is not None
    stays = lh.verdict_the_tool_settles(song_step.up, 2, {'status': 'error', 'action_id': 2})
    assert stays['status'] == 'error'
    held = lh.verdict_the_tool_settles(
        song_step.up, 2, {'status': 'completed', 'action_id': 2,
                          'evidence': {'message_index': 2, 'kind': 'tool_receipt'}})
    assert held['status'] == 'pending'
