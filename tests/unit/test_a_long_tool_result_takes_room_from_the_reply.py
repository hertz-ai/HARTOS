"""A long tool result is given room the reply was holding.

LIVE (2026-12-22, desktop, build #60, a news agent on an 8,192 window): the
feed tool answered with 3,537 characters, and the checker's report carried the
list on to the next step.  The request for that step held 279 characters of
the feed and 304 of the report's 1,067 tokens, beside 2,048 tokens held for
the reply.  Of 69,614 replies in the desktop's server logs, 101 were longer
than 1,024.

The real trim runs here; only the served window and the server's answer about
a body's size are given.
"""
import json

import pytest

import core.llm_outbound_logger as wire
from core.constants import ACTION_DISPATCH_PREFIX
from core.token_utils import count_tokens_for_messages, count_tokens_for_text

SLOT = 8192
#: What the live server billed past the wire's own count.
MARGIN = 778
FEED = '\n'.join(
    f'{n}. Council number {n} opens a new library branch | 22 Dec 2026 | Paper {n}'
    for n in range(1, 41))
CALL = {'id': 'c1', 'type': 'function',
        'function': {'name': 'fetch_news_feeds', 'arguments': '{"topic": "city"}'}}


@pytest.fixture(autouse=True)
def _served_window(monkeypatch, tmp_path):
    monkeypatch.setattr(wire, '_get_budget_per_slot', lambda: SLOT)
    monkeypatch.setattr(wire, '_measured_margin', lambda body, tokens: MARGIN)
    monkeypatch.setattr(wire, '_save_elided', lambda records: True)


def _body(prompt_tokens, result=FEED, **named):
    line = 'Follow the saved steps in order and report what each one returned. '
    system = line * (prompt_tokens // count_tokens_for_text(line))
    return {'model': 'm', **named, 'messages': [
        {'role': 'system', 'content': system},
        {'role': 'user', 'content': 'Give me the city news for today.'},
        {'role': 'assistant', 'content': '', 'tool_calls': [CALL]},
        {'role': 'tool', 'tool_call_id': 'c1', 'content': result}]}


def _sent(body):
    return wire.ContextFit.trim_to_budget(json.loads(json.dumps(body)))[0]


def _result(sent):
    return next(m['content'] for m in sent['messages'] if m['role'] == 'tool')


def _fits(sent):
    used = count_tokens_for_messages(sent['messages'], 'm')
    return used + sent['max_tokens'] + MARGIN <= SLOT


def test_a_result_the_reply_can_make_room_for_arrives_whole():
    # Cut beside a full reply reserve, whole beside a smaller one.
    sent = _sent(_body(5000))
    assert _result(sent) == FEED
    assert wire.OUTPUT_TOKEN_FLOOR_BESIDE_RESULT <= sent['max_tokens'] < wire.OUTPUT_TOKEN_FLOOR
    assert _fits(sent)


def test_the_reply_keeps_half_its_reserve_however_long_the_result():
    sent = _sent(_body(5200, FEED * 4))
    named = _sent(_body(5200, FEED * 4, max_tokens=wire.OUTPUT_TOKEN_FLOOR))
    assert sent['max_tokens'] == wire.OUTPUT_TOKEN_FLOOR_BESIDE_RESULT
    assert len(_result(sent)) > 2 * len(_result(named))
    assert _fits(sent)


def _reported_body(prompt_tokens, **named):
    """The live shape: the checker's report of the feed, then the next order."""
    body = _body(prompt_tokens, **named)
    report = json.dumps({'status': 'completed', 'action_id': 1, 'message': FEED})
    body['messages'].append({
        'role': 'user', 'name': 'StatusVerifier',
        'content': f'{report}\n\n{ACTION_DISPATCH_PREFIX}2: Tell the person the news.'})
    return body


def test_a_report_of_the_result_is_what_gets_the_room():
    sent = _sent(_reported_body(4800))
    named = _sent(_reported_body(4800, max_tokens=wire.OUTPUT_TOKEN_FLOOR))
    whole = json.dumps(FEED)[1:-1]
    assert whole in sent['messages'][-1]['content']
    assert whole not in named['messages'][-1]['content']
    assert wire.OUTPUT_TOKEN_FLOOR_BESIDE_RESULT <= sent['max_tokens'] < wire.OUTPUT_TOKEN_FLOOR
    assert _fits(sent)


def test_a_result_that_fits_leaves_the_reply_its_full_reserve():
    sent = _sent(_body(3000))
    assert _result(sent) == FEED
    assert sent['max_tokens'] >= wire.OUTPUT_TOKEN_FLOOR


def test_a_reply_length_the_caller_named_is_kept():
    sent = _sent(_body(5000, max_tokens=wire.OUTPUT_TOKEN_FLOOR))
    assert sent['max_tokens'] == wire.OUTPUT_TOKEN_FLOOR
    assert _result(sent) != FEED


def test_a_request_with_no_tool_result_keeps_the_full_reserve():
    # The plan writer: its plan runs past 2,048 tokens (#734).
    body = _body(5000)
    body['messages'] = [body['messages'][0],
                        {'role': 'user', 'content': 'Write the plan. ' + FEED}]
    assert _sent(body)['max_tokens'] >= wire.OUTPUT_TOKEN_FLOOR


@pytest.mark.parametrize('prompt_tokens', (400, 700, 1000))
def test_a_small_window_with_no_count_from_the_server_keeps_the_old_split(
        monkeypatch, prompt_tokens):
    """On 4,096 tokens a shorter reply can leave the messages less room, not
    more (_message_budget's floor gives way to the little that is left): the
    result then came out shorter than beside a full reply."""
    monkeypatch.setattr(wire, '_get_budget_per_slot', lambda: 4096)
    monkeypatch.setattr(wire, '_measured_margin', lambda body, tokens: None)
    sent = _sent(_body(prompt_tokens))
    named = _sent(_body(prompt_tokens, max_tokens=wire.OUTPUT_TOKEN_FLOOR))
    assert len(_result(sent)) >= len(_result(named))
    assert sent['max_tokens'] >= wire.OUTPUT_TOKEN_FLOOR
