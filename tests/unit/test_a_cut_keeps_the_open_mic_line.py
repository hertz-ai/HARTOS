"""A cut keeps the line that says how an open-mic turn's words arrived (#407b).

The seed of a turn the always-on microphone heard ends with
reuse_recipe._REUSE_OPEN_MIC_LINE: it tells the agent when stay_silent fits.
Live 19-21 Dec 2026, installed build #60: 1,084 requests offered stay_silent,
the line was in 107 of them, and stay_silent was called once.  Two one-word
room sounds (21 Dec 02:26:53 and 03:04:42 IST) were taken as the answer to the
agent's open question.  The line rides in the turn's tail, and a turn whose
kept head (the order and the person's words) filled its share got a tail of
one character.

Pinned here, in the one cut the wire trim and the seats' limiter share
(core.llm_outbound_logger.ContextFit):
  1. the line is whole after every branch of the cut: the plain one, a newer
     order merged in, a report ahead of the order, the seats' limiter
  2. the person's words stay whole beside it, whatever the room
  3. room sound joined after the line (the ROLE-ORDER-GUARD's join) is kept
     with it: 119 cut requests of build #60 carried that shape
  4. any other turn is cut byte for byte as before: no line, a newer order
     after the line (28 requests), or more text after it than the line is long

    python -m pytest tests/unit/test_a_cut_keeps_the_open_mic_line.py -q
"""
import pytest

pytest.importorskip('autogen', reason='autogen not installed')

import core.llm_outbound_logger as lol  # noqa: E402
from core.constants import ACTION_STEPS_SEPARATOR, WIRE_TRIM_MARKER  # noqa: E402
from tests.unit.source_constants import module_constant  # noqa: E402
from tests.unit.test_context_limiters_keep_the_task_turn import (  # noqa: E402
    _TOKENS, token_limiter)
from tests.unit.test_wire_trim_keeps_the_newest_order import (  # noqa: E402,F401
    A1, A1_HEAD, A3, A3_HEAD, _call, _merged, _no_server_to_ask, _order, _result,
    _STEER, _system, _text, _trim, _verdict)

Fit = lol.ContextFit


LINE = module_constant('_REUSE_OPEN_MIC_LINE', 'hartos/reuse_recipe.py')


def _heard(turn):
    # _build_reuse_action_message: the app's text follows the steps.
    return turn + '\n\n' + LINE


def _user_turn(out):
    return _text(next(m for m in out if m.get('name') == 'User'))


def _cut(text, target):
    out, _ = Fit.truncate_msg_content({'role': 'user', 'content': text}, target,
                                      WIRE_TRIM_MARKER, str)
    return out['content']


# ── 1. every branch of the cut ──────────────────────────────────────────

@pytest.mark.parametrize('seat', ['Assistant', 'Helper'])
def test_the_seats_request_keeps_the_line(seat, monkeypatch):
    """The live shape: the seed, a tool call and its result, the steer."""
    msgs = [_system(), {'role': 'user', 'name': 'User', 'content': _heard(A1)},
            dict(_call('c1', 'get_user_id'), name=seat), _result('c1', '42'),
            {'role': 'user', 'name': 'ChatInstructor', 'content': _STEER}]
    out, _, _ = _trim(msgs, 700, monkeypatch)
    kept = _user_turn(out)
    assert kept.startswith(A1_HEAD), kept[:200]
    assert kept.endswith(LINE), kept[-200:]


def test_long_words_leave_the_line_whole():
    """The live miss: the kept head is over the head's share."""
    head, turn = _order(1, 'Ask the learner.', 'spoken words ' * 60)
    kept = _cut(_heard(turn), len(head) + 1)
    assert kept.startswith(head) and kept.endswith(LINE), kept[-200:]


def test_a_newer_order_merged_in_leaves_the_line_whole():
    for target in (len(A1_HEAD) + 10, 900, 1500):
        kept = _cut(_heard(_merged(A1, _verdict(1), A3)), target)
        assert kept.startswith(A1_HEAD) and A3_HEAD in kept, kept
        assert kept.endswith(LINE), (target, kept[-200:])


def test_a_report_ahead_of_the_order_leaves_the_line_whole():
    turn = _heard(_merged(_verdict(1).replace('done', 'headline ' * 200), A3))
    assert Fit.report_lead(turn, 'user') > 0, 'fixture is not report-led'
    for target in (len(A3_HEAD) + 10, 900, 1500):
        kept = _cut(turn, target)
        assert A3_HEAD in kept and kept.endswith(LINE), (target, kept[-200:])


def test_the_seats_limiter_leaves_the_line_whole():
    head, turn = _order(1, 'Ask the learner.', 'word ' * 1500, n_steps=200)
    out = token_limiter(**_TOKENS).apply_transform(
        [{'role': 'user', 'name': 'User', 'content': _heard(turn)}])
    kept = out[0]['content']
    assert len(kept) < len(_heard(turn)), 'fixture failed to force a cut'
    assert kept.startswith(head) and kept.endswith(LINE), kept[-200:]


def test_the_size_estimate_counts_the_line():
    """trim_to_budget sizes a turn by the least the cut can leave of it."""
    with_line = Fit._smallest_tokens({'role': 'user', 'content': _heard(A1)}, 'llama', 0)
    without = Fit._smallest_tokens({'role': 'user', 'content': A1}, 'llama', 0)
    from core.token_utils import count_tokens_for_text
    assert with_line - without >= count_tokens_for_text(LINE, 'llama') - 2


# ── 2. the words win ────────────────────────────────────────────────────

def test_the_line_never_costs_the_persons_words():
    head, turn = _order(1, 'Ask the learner.', 'spoken words ' * 60)
    for target in (0, 100, len(head), len(head) + len(LINE), len(head) + 1200):
        kept = _cut(_heard(turn), target)
        assert kept.startswith(head), (target, kept[:200])


def test_a_cut_that_has_room_for_both_stays_inside_its_room():
    target = 1600
    kept = _cut(_heard(A1), target)
    assert kept.endswith(LINE)
    assert len(kept) <= target + len(WIRE_TRIM_MARKER)


# ── 3. room sound joined after the line ─────────────────────────────────

@pytest.mark.parametrize('heard', ['You', '(audience laughing) (chanting)'])
def test_room_sound_joined_after_the_line_leaves_both_whole(heard):
    turn = _heard(A1) + '\n\n' + heard
    for target in (len(A1_HEAD) + 10, 900, 1500):
        kept = _cut(turn, target)
        assert kept.startswith(A1_HEAD), (target, kept[:200])
        assert kept.endswith(LINE + '\n\n' + heard), (target, kept[-200:])


def test_a_second_cut_keeps_the_line():
    """The seats' limiter cuts first and the wire trim cuts what is left: the
    line then follows a marker, not a blank line."""
    head, turn = _order(1, 'Ask the learner.', 'spoken words ' * 60)
    once = _cut(_heard(turn), len(head) + len(LINE) + 40)
    twice = _cut(once, len(head) + len(LINE))
    assert once.endswith(LINE) and twice.endswith(LINE), twice[-200:]


# ── 4. any other turn is cut as before ──────────────────────────────────

def test_a_turn_without_the_line_has_no_kept_tail():
    for text in (A1, _merged(A1, _verdict(1), A3), LINE,
                 _merged(_heard(A1), _verdict(1), A3),
                 _heard(A1) + '\n\n' + 'x' * (len(LINE) + 1)):
        assert Fit.must_keep_tail(text, 'user') == 0, text[-80:]
    assert Fit.must_keep_tail(_heard(A1), 'system') == 0
    assert Fit.must_keep_tail(_heard(A1), 'user') == len(LINE)
    assert Fit.must_keep_tail(_heard(A1) + '\n\nYou', 'user') == len(LINE) + 5


def test_a_typed_turn_is_cut_byte_for_byte_as_before():
    turn = A1 + 'LAST'
    keep = len(A1_HEAD)
    for target in (900, 1500):
        tail = target - keep if keep > target - target // 2 else target // 2
        assert _cut(turn, target) == (
            turn[:target - tail] + WIRE_TRIM_MARKER + turn[-tail:])


def test_the_lead_is_the_one_the_producer_writes():
    """reuse_recipe keeps its line literal (its extract-and-exec tests need
    it, as with ACTION_DISPATCH_PREFIX); core never imports it."""
    from core.constants import OPEN_MIC_LINE_LEAD
    assert LINE.startswith(OPEN_MIC_LINE_LEAD)
    assert '\n\n' not in LINE
