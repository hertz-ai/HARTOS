"""A tool result is not cut when the cut makes no room.

LIVE (desktop, 21 to 23 Dec 2026): 94 of 132 answers people gave to ask_person
reached the agent with their middle gone.  The median answer was 90 tokens and
its cut saved 3; the note that explains a cut costs 93.

The real trim runs here; only the served window and the server's answer about
a body's size are given.
"""
import json

import pytest

import core.llm_outbound_logger as wire
from core.token_utils import count_tokens_for_messages, count_tokens_for_text

SLOT = 8192
MARGIN = 778
LINE = 'Follow the saved steps in order and report what each one returned. '
ANSWER = json.dumps({'status': 'answered', 'answers': {
    'Which city should the morning report cover?': 'Coimbatore, and Ooty on weekends',
    'What time should it reach you?': 'Half past six, before the school bus',
    'Which topics matter most?': 'Rain, road closures and the vegetable market prices',
    'Who else reads it?': 'My mother, so please keep the sentences short'}})


@pytest.fixture(autouse=True)
def _served_window(monkeypatch):
    monkeypatch.setattr(wire, '_get_budget_per_slot', lambda: SLOT)
    monkeypatch.setattr(wire, '_measured_margin', lambda body, tokens: MARGIN)
    monkeypatch.setattr(wire, '_save_elided', lambda records: True)


def _lines(tokens):
    return LINE * (tokens // count_tokens_for_text(LINE))


def _call(n):
    return {'id': f'c{n}', 'type': 'function',
            'function': {'name': 'ask_person', 'arguments': '{}'}}


def _body(system_tokens, results, words='Set up my morning report.'):
    messages = [{'role': 'user', 'content': words},
                {'role': 'assistant', 'content': '',
                 'tool_calls': [_call(n) for n in range(len(results))]}]
    messages += [{'role': 'tool', 'tool_call_id': f'c{n}', 'content': r}
                 for n, r in enumerate(results)]
    if system_tokens:
        messages.insert(0, {'role': 'system', 'content': _lines(system_tokens)})
    return {'model': 'm', 'messages': messages}


def _sent(body):
    return wire.ContextFit.trim_to_budget(json.loads(json.dumps(body)))[0]


def _results(sent):
    return [m['content'] for m in sent['messages'] if m['role'] == 'tool']


def _fits(sent, slot=SLOT):
    used = count_tokens_for_messages(sent['messages'], 'm')
    return used + sent['max_tokens'] + MARGIN <= slot


def test_a_persons_answer_arrives_whole_and_the_instructions_give_the_room():
    body = _body(6500, [ANSWER])
    sent = _sent(body)
    assert _results(sent) == [ANSWER]
    assert len(sent['messages'][0]['content']) < len(body['messages'][0]['content'])
    assert _fits(sent)


@pytest.mark.parametrize('slot', [4096, 12288, 32768, 131072])
def test_the_answer_is_whole_whatever_window_the_server_runs(monkeypatch, slot):
    """The window depends on the PC and the model (owner, 23 Dec 2026: 8K to
    1M).  The instructions here overfill it, so something has to be cut."""
    monkeypatch.setattr(wire, '_get_budget_per_slot', lambda: slot)
    body = _body(slot * 5 // 4, [ANSWER])
    sent = _sent(body)
    assert _results(sent) == [ANSWER]
    assert len(sent['messages'][0]['content']) < len(body['messages'][0]['content'])
    assert _fits(sent, slot)


def test_answers_asked_for_together_all_arrive_whole():
    sent = _sent(_body(6500, [ANSWER, ANSWER.replace('Ooty', 'Kotagiri')]))
    assert _results(sent) == [ANSWER, ANSWER.replace('Ooty', 'Kotagiri')]
    assert _fits(sent)


@pytest.mark.parametrize('words', ['Set up my morning report.',
                                   'Set up my morning report. ' * 25],
                         ids=['short words', 'long words'])
def test_a_request_a_little_over_loses_nothing(words):
    """The reply gives the few tokens (7d3daae9): not the instructions, and
    never the person's words (review rv_worth F1, F2)."""
    rest = count_tokens_for_messages(_body(0, [ANSWER], words)['messages'], 'm')
    room = SLOT - MARGIN - wire.OUTPUT_TOKEN_FLOOR - rest
    system = LINE
    while count_tokens_for_messages([{'role': 'system', 'content': system}], 'm') <= room:
        system += 'more '
    body = _body(0, [ANSWER], words)
    body['messages'].insert(0, {'role': 'system', 'content': system})
    sent = _sent(body)
    assert [m['content'] for m in sent['messages']] == [m['content'] for m in body['messages']]
    assert _fits(sent)


def test_a_long_result_is_still_cut():
    long_result = _lines(3000)
    sent = _sent(_body(6500, [long_result]))
    assert len(_results(sent)[0]) < len(long_result)
    assert _fits(sent)


@pytest.mark.parametrize('system_tokens', [0, 60])
def test_an_answer_is_cut_when_no_instructions_can_give_the_room(system_tokens):
    # Nothing else can pay, so the request must still end inside the window.
    # Each cut here saves less than the note costs; together they are needed.
    results = [f'{n}. ' + _lines(150) for n in range(40)]
    sent = _sent(_body(system_tokens, results))
    assert any(got != whole for got, whole in zip(_results(sent), results))
    assert _fits(sent)
