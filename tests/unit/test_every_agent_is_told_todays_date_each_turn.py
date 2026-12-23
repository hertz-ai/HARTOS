"""Every agent of a group is told today's date, on the day of the turn.

The Assistant and the StatusVerifier of a REUSE group had the date (a local
model without it took the year of its training as the present, 5 Sep 2026).
The Helper beside them did not: 0 of 33 logged requests, against 652 of 652
of the Assistant's (22 Dec 2026).  It holds get_chat_history, whose start and
end dates a model can only work out ("14 days ago") from today's.  The timed
group and CREATE's agents had no date either.  And the line was written once,
when the agents were built; they are kept between turns, so a chat used past
midnight was told yesterday's.

Real agents from the real builders; only the clock is pinned.

    python -m pytest tests/unit/test_every_agent_is_told_todays_date_each_turn.py -q
"""
from __future__ import annotations

import datetime as real_datetime

import pytest

from tests.unit.test_a_timed_job_is_sent_tools_that_fit_its_window import (  # noqa: F401
    reuse_built)
from tests.unit.test_create_loop_end_to_end import (  # noqa: F401
    PROMPT_ID, USER_ID, UP, _run, create_env)

MONDAY = real_datetime.datetime(2026, 12, 21, 23, 50)
TUESDAY = real_datetime.datetime(2026, 12, 22, 0, 10)
SAID = {MONDAY: 'Monday, December 21, 2026', TUESDAY: 'Tuesday, December 22, 2026'}
LOCAL = [{'model': 'm', 'api_key': 'none', 'base_url': 'http://127.0.0.1:9/v1'}]


@pytest.fixture
def clock(monkeypatch):
    """Set what "now" is for the turn code: clock(MONDAY)."""
    import hartos.create_recipe as cr
    import hartos.helper as helper
    import hartos.reuse_recipe as rr

    def set_to(moment):
        class Pinned(real_datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(*moment.timetuple()[:6], tzinfo=tz)
        for module in (helper, rr, cr):
            monkeypatch.setattr(module, 'datetime', Pinned)
    return set_to


def _seats(agents):
    """The agents that call a model, by name."""
    from hartos.helper import _session_llm_agents
    return {a.name: a for a in _session_llm_agents(agents)}


def _assert_all_told(agents, moment):
    seats = _seats(agents)
    assert seats
    for name, seat in seats.items():
        first, _, rest = seat.system_message.partition('\n')
        assert first.startswith(f'CURRENT DATE: today is {SAID[moment]}.'), (
            name, seat.system_message[:160])
        assert 'CURRENT DATE: today is' not in rest, f'{name} is told twice'
    return seats


def _turn(group):
    from hartos.helper import group_turn
    with group_turn(group, LOCAL, UP, 'test-group') as runs:
        assert runs


def test_a_reuse_chat_tells_each_agent_and_again_after_midnight(reuse_built, clock):
    env, rr = reuse_built
    clock(MONDAY)
    with env.app.app_context():
        built = rr.create_agents_for_user(USER_ID, PROMPT_ID)
        main = (built[2], built[3])
        _turn(main)
        seats = _assert_all_told(main, MONDAY)
        assert {'Assistant', 'Helper', 'StatusVerifier'} <= set(seats)
        clock(TUESDAY)
        _turn(main)
        _assert_all_told(main, TUESDAY)


def test_a_timed_run_tells_each_agent_the_day_it_runs(reuse_built, clock):
    env, rr = reuse_built
    clock(MONDAY)
    with env.app.app_context():
        built = rr.create_agents_for_user(USER_ID, PROMPT_ID)
        timed = (built[8], built[9])
        clock(TUESDAY)
        _turn(timed)
    assert 'time_agent' in _assert_all_told(timed, TUESDAY)


def test_the_same_day_leaves_the_prompts_as_they_are(reuse_built, clock):
    """The model server keeps the start of a prompt it has already read, so a
    second turn of the day must send the same one."""
    env, rr = reuse_built
    clock(MONDAY)
    with env.app.app_context():
        built = rr.create_agents_for_user(USER_ID, PROMPT_ID)
        main = (built[2], built[3])
        _turn(main)
        before = {n: a.system_message for n, a in _seats(main).items()}
        _turn(main)
    assert {n: a.system_message for n, a in _seats(main).items()} == before


def test_an_agents_own_words_follow_the_date(reuse_built, clock):
    env, rr = reuse_built
    clock(MONDAY)
    with env.app.app_context():
        built = rr.create_agents_for_user(USER_ID, PROMPT_ID)
        own = built[4].system_message
        assert built[4].name == 'Helper'
        _turn((built[2], built[3]))
    assert built[4].system_message.endswith(own)


def test_creates_chat_turn_tells_each_agent_the_first_time_and_after_midnight(
        create_env, clock):
    env = create_env
    clock(MONDAY)
    _run(env, turns=1)
    agents = env.cr.user_agents[UP]
    seats = _assert_all_told(agents, MONDAY)
    assert {'Helper', 'StatusVerifier'} <= set(seats)
    clock(TUESDAY)
    _run(env, turns=1)
    assert env.cr.user_agents[UP] is agents, 'the kept agents are the case here'
    _assert_all_told(agents, TUESDAY)
