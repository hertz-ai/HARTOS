"""A cut keeps what the finished steps reported.

Live 2026-11-29 01:59 IST, News Channel on the desktop's 4B model, request
1795897741 (llm_outbound.jsonl, 17 rows).  The recipe: action 1 reads one
feed, action 2 reads another, action 3 "Combine results, sort by importance,
select top 3 stories".  Action 1's request held the whole feed (3,588
characters, 26 items) and its verdict was right: three real headlines with
their links.  Row 9, the combine step's request, after the cut ([TRIM]
"trimmed 0 msg(s) + 6423 char(s), 7432 -> 5744, budget 5773"):

  * User's merged turn kept action 1's order and action 2's order, and
    "[elided:fb369ab648a9 4352 chars of a user turn]" stood where action 1's
    verdict had been;
  * action 2's raw feed kept 902 of 3,452 characters;
  * action 2's verdict was whole.

With no text of the first feed in view the model sent "Major climate summit
reaches historic agreement ... bbc.com/news/world-67934521": invented.

The verdict an order is sent after is where a finished action's result
lives on.  Pinned here:
  1. a tool result that such a verdict covers is cut before the turn that
     carries the earlier verdicts;
  2. a cut turn that carries such a verdict keeps its head (the marker and
     the person's words) and gives the rest of its room to its end, where
     the verdicts and the newest order are; the oldest steps go first;
  3. a bare verdict covers nothing, and a turn with no verdict is cut
     exactly as before.

    python -m pytest tests/unit/test_wire_trim_keeps_what_finished_steps_reported.py -q
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..'))

import core.llm_outbound_logger as lol  # noqa: E402
from core.constants import (  # noqa: E402
    ACTION_DISPATCH_PREFIX, ACTION_STEPS_SEPARATOR, WIRE_TRIM_MARKER,
    WIRE_TRIM_SAFETY_MARGIN_TOKENS)

_MAX_TOKENS = 64
_WORDS = ("What's the news today? Read BBC World and The Verge, pick the 3 "
          'most important stories, one short line each with its link, and '
          'send them to me.')


def _order(n, what, words=None, steps="[{'crawl4ai_crawl(url)': "
           "{'tool_name': 'crawl4ai_crawl', 'code': ''}}]"):
    head = '%s%d:%s' % (ACTION_DISPATCH_PREFIX, n, what)
    if words:
        head += '\n\n' + words
    return head + ACTION_STEPS_SEPARATOR, head + ACTION_STEPS_SEPARATOR + steps


A1_HEAD, A1 = _order(1, 'crawl4ai: Fetch RSS feed '
                        'http://feeds.bbci.co.uk/news/world/rss.xml and parse '
                        'top headlines', _WORDS)
A2_HEAD, A2 = _order(2, 'crawl4ai: Fetch RSS feed '
                        'https://www.theverge.com/rss/index.xml and parse top '
                        'headlines')
A3_HEAD, A3 = _order(3, 'Logic: Combine results, sort by importance, select '
                        'top 3 stories', steps='[]')


def _report(n, what, items):
    return json.dumps({
        'status': 'completed', 'action': 'Action #%d: %s' % (n, what),
        'action_id': n,
        'message': 'Successfully fetched. Top 3 headlines: ' + '; '.join(
            '%d. %s | %s' % (i + 1, t, u) for i, (t, u) in enumerate(items))})


BBC = [("Argentina's bid to stop Falklands oil drilling rejected",
        'https://www.bbc.co.uk/news/articles/c84gnq3qq9rno'),
       ('Dozens killed in Myanmar military strikes on wedding venue and school',
        'https://www.bbc.co.uk/news/articles/cm752q30q5leo'),
       ('Two staff killed in Israeli strike on Gaza medical clinic, MSF says',
        'https://www.bbc.co.uk/news/articles/cm5y10yydln3o')]
VERGE = [("A tech girlie's Black Friday guide to fabulous nails",
          'https://www.theverge.com/gadgets/1045324/press-on-nail-sets'),
         ("People are pissed about Shrek 5's new look",
          'https://www.theverge.com/entertainment/1045450/shrek-5s-new-look'),
         ("Birdbuddy's latest smart feeders are still at their low prices",
          'https://www.theverge.com/gadgets/1042303/birdbuddy-nook-home')]
R1 = _report(1, 'Fetch RSS feed and parse top headlines', BBC)
R2 = _report(2, 'Fetch RSS feed and parse top headlines', VERGE)
BARE = ('{"status": "completed", "action": "action 2", "action_id": 2, '
        '"message": "done"}')


def _feed(n_items=10):
    return 'URL: https://www.theverge.com/rss/index.xml\nContent:\n' + '\n'.join(
        '%d. Item %d of the feed, with a summary line long enough to weigh '
        'what a real entry weighs | 2026-11-28 15:%02d | '
        'https://www.theverge.com/item/%d\n   The first sentences of the '
        'story follow here, as the crawl returns them for every entry ...'
        % (i, i, i, i) for i in range(1, n_items + 1))


def _system():
    return {'role': 'system', 'content': 'You are News Channel. ' * 40}


def _call(cid):
    return {'role': 'assistant', 'content': None,
            'tool_calls': [{'id': cid, 'type': 'function', 'function': {
                'name': 'crawl4ai_crawl',
                'arguments': '{"url": "https://www.theverge.com/rss/index.xml"}'}}]}


# What stood between action 1's order and its verdict in User's merged turn
# on the night: the saved steps and the first exchange, about 3,900
# characters.  It made that turn the largest message in the request.
PAD = ', ' + ', '.join("{'step': %d}" % i for i in range(300))


def _row9(second_verdict=R2, feed=None, a1_steps_pad=PAD):
    """Row 9's shape: [system, User's turn merged from action 1's order, its
    verdict and action 2's order; the call; the raw feed; action 2's verdict
    with action 3's order].  User's turn is the largest message, as it was."""
    return [
        _system(),
        {'role': 'user', 'name': 'User',
         'content': '\n\n'.join((A1 + a1_steps_pad, R1, A2))},
        _call('c2'),
        {'role': 'tool', 'tool_call_id': 'c2', 'content': feed or _feed()},
        {'role': 'user', 'name': 'StatusVerifier',
         'content': second_verdict + '\n\n' + A3},
    ]


def _trim(msgs, budget, monkeypatch):
    per_slot = budget + _MAX_TOKENS + WIRE_TRIM_SAFETY_MARGIN_TOKENS
    monkeypatch.setattr(lol, '_get_budget_per_slot', lambda: per_slot)
    # No question to a running model server: with the app up, the trim asks
    # it how it counts the body (_measured_margin) and the budget moves.
    monkeypatch.setattr(lol, '_server_prompt_tokens', lambda body: None)
    out, _, n_cut, _, est_after, got = lol.ContextFit.trim_to_budget(
        {'model': 'llama', 'messages': msgs, 'max_tokens': _MAX_TOKENS})
    assert n_cut > 0, 'fixture failed to force a cut'
    return out['messages'], est_after, got


def _text(msg):
    return str(msg.get('content') or '')


def _need(msgs):
    from core.token_utils import count_tokens_for_messages
    return count_tokens_for_messages(msgs, 'llama')


def _tight(msgs):
    """A budget with room for everything but the raw feed and the padding:
    both reports, every order and the feed's floor fit, with a little over."""
    whole = _row9(a1_steps_pad='')
    return _need(whole) - _need([whole[3]]) + 64 + 200


# ── the live shape ──────────────────────────────────────────────────────

def test_the_combine_step_sees_both_reports(monkeypatch):
    msgs = _row9()
    out, est_after, got = _trim(msgs, _tight(msgs), monkeypatch)
    sent = '\n'.join(_text(m) for m in out)
    for title, link in BBC + VERGE:
        assert title in sent and link in sent, (
            'a finished step\'s report was cut: %r is not in the request'
            % title)
    user = _text(next(m for m in out if m.get('name') == 'User'))
    assert user.startswith(A1_HEAD) and A2_HEAD in user
    assert A3_HEAD in sent
    assert est_after <= got, 'the request is still over its budget'


def test_the_raw_result_is_what_gives_way(monkeypatch):
    msgs = _row9()
    out, _, _ = _trim(msgs, _tight(msgs), monkeypatch)
    feed = _text(next(m for m in out if m.get('role') == 'tool'))
    assert len(feed) < len(_feed()), 'the reported raw feed was not cut'
    assert feed.startswith('URL: https://www.theverge.com'), (
        'a result keeps its head, where its status sits')


# ── nothing kept before is given up ─────────────────────────────────────

def test_a_bare_verdict_covers_nothing(monkeypatch):
    """"done" says nothing the next step can use: the raw result is then
    the only place its facts are, and it is not cut ahead of the rest."""
    pad = ', ' + ', '.join("{'step': %d}" % i for i in range(400))
    msgs = _row9(second_verdict=BARE, a1_steps_pad=pad)
    feed_tokens = _need([msgs[3]])
    budget = _need(msgs) - _need([msgs[1]]) + 260
    out, _, _ = _trim(msgs, budget, monkeypatch)
    feed = next(m for m in out if m.get('role') == 'tool')
    assert _need([feed]) == feed_tokens, (
        'with only a bare verdict after it, the result must stay whole while '
        'the larger turn can make the room')


def test_a_long_title_with_no_facts_covers_nothing(monkeypatch):
    """Review of 060215388: the verdict's length was judged whole, title
    included.  What counts is what its message says."""
    wordy = json.dumps({
        'status': 'completed',
        'action': 'Action #2: Fetch the RSS feed of the technology site named '
                  'in the plan and parse its top headlines for the summary '
                  'that the next action will combine with the first feed',
        'action_id': 2,
        'message': 'Fetched the feed successfully; it has many stories.'})
    assert lol.ContextFit.report_message_chars(wordy) < 60 < len(wordy)
    pad = ', ' + ', '.join("{'step': %d}" % i for i in range(400))
    msgs = _row9(second_verdict=wordy, a1_steps_pad=pad)
    feed_tokens = _need([msgs[3]])
    budget = _need(msgs) - _need([msgs[1]]) + 260
    out, _, _ = _trim(msgs, budget, monkeypatch)
    feed = next(m for m in out if m.get('role') == 'tool')
    assert _need([feed]) == feed_tokens


def test_a_report_that_cannot_be_read_carries_nothing():
    assert lol.ContextFit.report_message_chars('{"status": "completed", oops}') == 0
    assert lol.ContextFit.report_message_chars(R1) > 300


def test_a_result_not_yet_reported_is_not_cut_first(monkeypatch):
    """The verifier's own request: the result is the newest message and no
    verdict follows it yet (review of bac8f91c4: the thing the verifier must
    check went to 224 characters)."""
    pad = ', ' + ', '.join("{'step': %d}" % i for i in range(400))
    msgs = _row9(a1_steps_pad=pad)[:4]
    feed_tokens = _need([msgs[3]])
    budget = _need(msgs) - _need([msgs[1]]) + 260
    out, _, _ = _trim(msgs, budget, monkeypatch)
    assert _need([out[-1]]) == feed_tokens


def test_a_report_after_the_next_call_belongs_to_a_later_result(monkeypatch):
    pad = ', ' + ', '.join("{'step': %d}" % i for i in range(400))
    base = _row9(a1_steps_pad=pad)
    msgs = base[:4] + [_call('c3'),
                       {'role': 'tool', 'tool_call_id': 'c3', 'content': 'ok'},
                       base[4]]
    first_feed_tokens = _need([msgs[3]])
    budget = _need(msgs) - _need([msgs[1]]) + 260
    out, _, _ = _trim(msgs, budget, monkeypatch)
    kept = [m for m in out if m.get('tool_call_id') == 'c2']
    assert not kept or _need(kept) == first_feed_tokens, (
        'the report was sent after c3; c2\'s result is cut only as any '
        'other message is')


# ── where a cut turn's room goes ────────────────────────────────────────

def _turn(report=R1):
    return {'role': 'user', 'name': 'User', 'content': '\n\n'.join(
        (A1 + ', ' + 'x' * 2000, report, A2)) + ' tail'}


def test_a_turn_with_a_report_gives_its_spare_room_to_its_end():
    msg = _turn()
    text = msg['content']
    keep = lol.ContextFit.must_keep_head(text, 'user')
    target = keep + len(text) - text.index(R1)          # head + report + order
    cut, _ = lol.ContextFit.truncate_msg_content(
        msg, target, WIRE_TRIM_MARKER, lambda c: str(c or ''))
    assert cut['content'] == text[:keep] + WIRE_TRIM_MARKER + text[text.index(R1):]
    assert 'x' * 50 not in cut['content'], "action 1's steps are what goes"


def test_a_turn_with_no_report_is_cut_as_before():
    """Half the room to the head, half to the tail."""
    msg = _turn(report='Some note about the feed.')
    text = msg['content']
    target = 900
    cut, _ = lol.ContextFit.truncate_msg_content(
        msg, target, WIRE_TRIM_MARKER, lambda c: str(c or ''))
    assert cut['content'] == lol.ContextFit.keep_head_cut(
        text, target - target // 2, target // 2, WIRE_TRIM_MARKER)
    assert 'x' * 50 in cut['content']


def test_a_message_that_is_not_a_dispatch_turn_is_cut_as_before():
    text = 'A note. ' + 'y' * 2000 + ' ' + R1 + '\n\n' + A2
    msg = {'role': 'assistant', 'content': text}
    cut, _ = lol.ContextFit.truncate_msg_content(
        msg, 900, WIRE_TRIM_MARKER, lambda c: str(c or ''))
    assert cut['content'] == lol.ContextFit.middle_cut(text, 450, 450, WIRE_TRIM_MARKER)


# ── what counts as a report ─────────────────────────────────────────────

def test_a_verdict_right_before_an_order_is_a_report():
    text = R1 + '\n\n' + A2
    assert [text[s:e] for s, e in lol.ContextFit.reports_in(text)] == [R1]


def test_a_verdict_followed_by_other_text_is_not():
    assert lol.ContextFit.reports_in(R1 + '\n\nAction 1 is NOT complete: try again.') == []
    assert lol.ContextFit.reports_in(R1 + '\n\nNote.\n\n' + A2) == []


def test_a_report_never_spans_an_order():
    text = R1 + '\n\n' + A2 + '\n\n' + R2 + '\n\n' + A3
    assert [text[s:e] for s, e in lol.ContextFit.reports_in(text)] == [R1, R2]
    assert lol.ContextFit.reports_in(None) == [] and lol.ContextFit.reports_in('') == []


# ── room the cut pass left over ─────────────────────────────────────────

def test_a_result_cut_to_its_floor_gets_the_spare_room_back(monkeypatch):
    """Review of e443920e8 (rv_br5): the reported feed was cut first,
    against a User turn still whole, so it went to its 64-token floor (236
    characters); the User turn then lost its padding and about 200 tokens
    of the budget went unused."""
    msgs = _row9()
    out, est_after, got = _trim(msgs, _tight(msgs), monkeypatch)
    feed = _text(next(m for m in out if m.get('role') == 'tool'))
    floor = lol.ContextFit.chars_for_tokens(_feed(), 64, 'llama')
    assert len(feed) > 2 * floor, (
        'the feed stayed at its floor (%d chars) with room to spare: %d '
        'of %d tokens used' % (len(feed), est_after, got))
    sent = '\n'.join(_text(m) for m in out)
    for title, link in BBC + VERGE:
        assert title in sent and link in sent
    assert est_after <= got


def test_room_given_back_never_takes_a_request_over(monkeypatch):
    for extra in (0, 40, 90, 150, 400):
        msgs = _row9()
        out, est_after, got = _trim(msgs, _tight(msgs) + extra, monkeypatch)
        assert est_after <= got, (extra, est_after, got)


def test_a_report_with_an_unescaped_quote_is_read_as_the_pipeline_reads_it():
    """Review of 77728045f (rv_br5): a verdict that carries headlines often
    holds a quote the model did not escape.  Strict JSON refused it and the
    report counted for nothing, so its raw result was not cut first."""
    said = ('{"status": "completed", "action": "a1", "action_id": 1, '
            '"message": "Top 3: 1. Minister says "no deal" on trade | '
            'https://www.bbc.com/news/world-1 2. Storm hits coast | '
            'https://www.bbc.com/news/world-2"}')
    import json as _json
    try:
        _json.loads(said)
        raise AssertionError('the fixture must be invalid strict JSON')
    except ValueError:
        pass
    assert lol.ContextFit.report_message_chars(said) > 100


# ── a report in a turn of its own ───────────────────────────────────────

def _own_turns():
    """Build #12's shape: action 1's verdict and action 2's order are a
    user turn of their own, after the task turn, not merged into it."""
    return [
        _system(),
        {'role': 'user', 'name': 'User', 'content': A1 + PAD},
        _call('c1'),
        {'role': 'tool', 'tool_call_id': 'c1', 'content': _feed()},
        {'role': 'user', 'name': 'StatusVerifier', 'content': R1 + '\n\n' + A2},
        _call('c2'),
        {'role': 'tool', 'tool_call_id': 'c2', 'content': _feed()},
        {'role': 'user', 'name': 'StatusVerifier', 'content': R2 + '\n\n' + A3},
    ]


def test_a_report_in_a_turn_of_its_own_is_not_dropped(monkeypatch):
    """Live 2026-11-29 07:36 IST, request 1795917913: action 1's verdict
    carried the BBC headlines and the drop pass removed its turn whole."""
    msgs = _own_turns()
    whole = [msgs[0], {**msgs[1], 'content': A1}, msgs[4], msgs[7]]
    budget = _need(whole) + 64 + 200
    out, est_after, got = _trim(msgs, budget, monkeypatch)
    sent = '\n'.join(_text(m) for m in out)
    assert BBC[0][0] in sent and BBC[0][1] in sent, (
        "action 1's report left the request")
    assert VERGE[0][0] in sent
    assert A3_HEAD in sent
    assert est_after <= got


# ── review of e1af4b8f0 (rv_br5, probe_trim4): the request still has to fit ──

_BBC26 = [(f'BBC story {i:02d} about events in the world today',
           f'https://www.bbc.co.uk/news/articles/c{i:02d}xq3qq9rno')
          for i in range(1, 27)]
_R1_LONG = _report(1, 'Fetch BBC RSS feed and parse headlines', _BBC26)


def _build12():
    """Build #12's shape with the verdict it really had: 26 items, about
    2.7 kB, in a turn of its own ahead of action 2's order."""
    msgs = _own_turns()
    msgs[1] = {**msgs[1], 'content': A1}
    msgs[4] = {**msgs[4], 'content': _R1_LONG + '\n\n' + A2}
    return msgs


def _room(msgs, tokens):
    return _need(msgs[:1]) + tokens


@pytest.mark.parametrize('room', [700, 1000])
def test_a_long_report_in_its_own_turn_still_fits_the_window(room, monkeypatch):
    """At 700 and 1,000 tokens of room the request ended at 1,551 tokens:
    the whole verdict sat inside the part of its turn no cut may take."""
    msgs = _build12()
    system_before = msgs[0]['content']
    out, est_after, got = _trim(msgs, _room(msgs, room), monkeypatch)
    assert est_after <= got, f'{est_after} tokens sent against {got}'
    sent = '\n'.join(_text(m) for m in out)
    assert A2_HEAD in sent and A3_HEAD in sent, 'an order was cut'
    assert _text(out[0]) == system_before, 'the system prompt paid for a report'


def test_a_long_report_keeps_its_first_items_when_it_is_cut(monkeypatch):
    msgs = _build12()
    out, est_after, got = _trim(msgs, _room(msgs, 1000), monkeypatch)
    sent = '\n'.join(_text(m) for m in out)
    assert _BBC26[0][0] in sent and _BBC26[0][1] in sent, (
        "action 1's report left the request whole")
    assert VERGE[0][0] in sent
    assert est_after <= got


def test_a_report_ahead_of_an_order_is_not_part_of_the_protected_head():
    turn = _R1_LONG + '\n\n' + A2
    assert lol.ContextFit.report_lead(turn) == turn.index(A2_HEAD)
    # Where the order leads the turn there is no report ahead of it.
    assert lol.ContextFit.report_lead(A1 + '\n\n' + R1 + '\n\n' + A2) == 0
    assert lol.ContextFit.report_lead('some words\n\n' + turn) == 0
    assert lol.ContextFit.report_lead(turn, role='system') == 0


def test_cutting_a_report_led_turn_keeps_the_order_and_the_words_whole():
    turn = {'role': 'user', 'name': 'StatusVerifier',
            'content': _R1_LONG + '\n\n' + A2}
    cut, n = lol.ContextFit.truncate_msg_content(turn, 600, '[cut]',
                                       lambda c: str(c or ''))
    assert n > 0
    assert A2_HEAD in cut['content']
    assert cut['content'].startswith(_R1_LONG[:100])
    assert len(cut['content']) < len(turn['content'])


def _long_run(n, verdict_chars):
    """A REUSE run of ``n`` actions: each a report turn with the next
    order, a call and a raw result."""
    msgs = [_system(), {'role': 'user', 'name': 'User', 'content': A1}]
    for i in range(1, n + 1):
        msgs += [_call(f'c{i}'),
                 {'role': 'tool', 'tool_call_id': f'c{i}', 'content': _feed()}]
        verdict = json.dumps({'status': 'completed', 'action_id': i,
                              'message': (f'item {i}; ' * verdict_chars)[:verdict_chars]})
        head, order = _order(i + 1, f'step {i + 1} of the run')
        msgs.append({'role': 'user', 'name': 'StatusVerifier',
                     'content': verdict + '\n\n' + order})
    return msgs, head


@pytest.mark.parametrize('n,chars,room', [(6, 600, 600), (6, 600, 1200),
                                          (12, 600, 600), (20, 600, 600),
                                          (20, 40, 600), (20, 600, 1200)])
def test_a_long_run_still_fits_the_window(n, chars, room, monkeypatch):
    """Every old report turn was kept whole: 6 actions with 600-character
    verdicts ended at 2,310 tokens against 805, 20 actions at 7,209."""
    msgs, newest_head = _long_run(n, chars)
    out, est_after, got = _trim(msgs, _room(msgs, room), monkeypatch)
    assert est_after <= got, f'{est_after} tokens sent against {got}'
    assert newest_head in '\n'.join(_text(m) for m in out)


def test_the_newest_reports_are_the_ones_kept(monkeypatch):
    msgs, _ = _long_run(12, 600)
    out, _, _ = _trim(msgs, _room(msgs, 1200), monkeypatch)
    sent = '\n'.join(_text(m) for m in out)
    assert 'item 12; ' in sent
    assert 'item 1; ' not in sent


def test_a_report_that_says_nothing_does_not_hold_its_turn(monkeypatch):
    msgs = _own_turns()
    msgs[4] = {**msgs[4], 'content': BARE.replace('"action_id": 2', '"action_id": 1')
               + '\n\n' + A2}
    whole = [msgs[0], {**msgs[1], 'content': A1}, msgs[7]]
    out, est_after, got = _trim(msgs, _need(whole) + 64 + 100, monkeypatch)
    assert not any(A2_HEAD in _text(m) for m in out), (
        'a turn whose verdict said only "done" was kept')
    assert est_after <= got
