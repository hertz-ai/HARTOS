"""A step whose recipe names its tools carries those, not the whole menu.

MEASURED LIVE 28 Nov 2026 on build #8 (hartos-3b's RCA #319): News Channel
agent 1795883185646, request 1795887518, local model with a 12,288 window.
The crawl step named one tool::

    Tier-1 named attach: action 1 names ['crawl4ai_crawl'] -> 1 tools

and its request still carried 54 tools, 25,215 chars (about 6.3k tokens),
because fit_schema_to_ctx defers only past the schema's room (8,704) and 54
fit under it.  With a 9,850-char system prompt and max_tokens 2048 there was
nothing left for the messages: the wire trim cut the step's own crawl result
to its 64-token floor, the model never saw the feed's items, and its reply
named three stories with links that do not exist.

The room says what the schema MAY take.  It does not know what the step's
messages need.  The recipe does know what the step uses: its named tools, the
send tool, and the leg's own set.  The rest is deferred, still runnable, and
comes back through request_tools.

    python -m pytest tests/unit/test_a_step_that_names_its_tools_carries_those.py -q
"""
import os
import sys

import pytest

_HARTOS = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
if _HARTOS not in sys.path:
    sys.path.insert(0, _HARTOS)

import core.llm_outbound_logger as wire  # noqa: E402
from core.agent_tool_menu import MAIN_LEG_CORE_TOOLS, fit_schema_to_ctx  # noqa: E402

_ENV_KEYS = ('HEVOLVE_NODE_TIER', 'HEVOLVE_ACTIVE_CLOUD_PROVIDER',
             'HEVOLVE_LLM_ENDPOINT_URL', 'HEVOLVE_LLM_MODEL_NAME',
             'HEVOLVE_LLM_API_KEY', 'HEVOLVE_EXPERT_LLM_ENDPOINT_URL',
             'HEVOLVE_EXPERT_LLM_MODEL_NAME', 'HEVOLVE_EXPERT_LLM_API_KEY')

_CORE = sorted(MAIN_LEG_CORE_TOOLS)
_OTHERS = [f'family_tool_{i:02d}' for i in range(54 - len(_CORE) - 2)]


def _entry(name):
    props = {f'arg{i}': {'type': 'string',
                         'description': f'the {i}th argument of {name}, which '
                                        f'the model must supply as plain text'}
             for i in range(2)}
    return {'type': 'function',
            'function': {'name': name,
                         'description': f'{name} performs the {name} operation '
                                        f'on behalf of the calling agent',
                         'parameters': {'type': 'object', 'properties': props,
                                        'required': ['arg0']}}}


class _Seat:
    """An autogen-shaped seat holding the 54 tools of the live request: the
    leg's own set, request_tools, the crawl tool the step names, and the
    families a helper accumulates."""

    def __init__(self):
        names = _OTHERS + _CORE + ['request_tools', 'crawl4ai_crawl']
        self.llm_config = {'config_list': None, 'cache_seed': None,
                           'tools': [_entry(n) for n in names]}

    def update_tool_signature(self, name, is_remove=False):
        assert is_remove, 'the fit may only ever remove'
        self.llm_config['tools'] = [
            e for e in self.llm_config['tools']
            if (e.get('function') or {}).get('name') != name]


def _names(seat):
    return {(e.get('function') or {}).get('name')
            for e in seat.llm_config['tools']}


@pytest.fixture
def wide_slot(monkeypatch):
    """A window all 54 tools fit under, as on the live turn."""
    monkeypatch.setattr(wire, '_get_budget_per_slot', lambda: 32768)
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def test_the_live_shape_fits_the_room_and_was_sent_whole(wide_slot):
    """The parent behaviour, pinned: nothing is deferred while it fits."""
    seat = _Seat()
    assert len(_names(seat)) == 54
    assert fit_schema_to_ctx(seat, protect={'crawl4ai_crawl'},
                             turn_protect=True) == set()
    assert len(_names(seat)) == 54


def test_a_step_that_names_its_tools_keeps_them_and_the_legs_own_set(wide_slot):
    seat = _Seat()
    deferred = fit_schema_to_ctx(seat, protect={'crawl4ai_crawl'},
                                 turn_protect=True, step_names_tools=True)
    assert deferred == set(_OTHERS)
    kept = _names(seat)
    assert kept == set(_CORE) | {'request_tools', 'crawl4ai_crawl'}
    assert len(kept) < 54 / 2


def test_the_way_back_is_never_deferred(wide_slot):
    seat = _Seat()
    fit_schema_to_ctx(seat, protect=(), turn_protect=True,
                      step_names_tools=True)
    assert 'request_tools' in _names(seat)


def test_a_tool_protected_earlier_in_the_turn_survives_a_later_fit(wide_slot):
    """request_tools attaches a tool mid-turn and fits again, protecting only
    what it attached: the step's own tool stays (the ee79a6fcb failure)."""
    seat = _Seat()
    fit_schema_to_ctx(seat, protect={'crawl4ai_crawl'}, turn_protect=True,
                      step_names_tools=True)
    seat.llm_config['tools'].append(_entry('family_tool_00'))
    fit_schema_to_ctx(seat, protect={'family_tool_00'})
    assert {'crawl4ai_crawl', 'family_tool_00'} <= _names(seat)


def test_a_step_that_names_no_tool_is_fitted_as_before(wide_slot):
    seat = _Seat()
    assert fit_schema_to_ctx(seat, protect={'send_message_to_user'},
                             turn_protect=True,
                             step_names_tools=False) == set()
    assert len(_names(seat)) == 54


def test_the_room_still_bounds_what_a_named_step_keeps(monkeypatch):
    """A window too small for even the leg's own set: the named tool and the
    way back are kept first, as before."""
    monkeypatch.setattr(wire, '_get_budget_per_slot', lambda: 4096)
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    seat = _Seat()
    fit_schema_to_ctx(seat, protect={'crawl4ai_crawl'}, turn_protect=True,
                      step_names_tools=True)
    kept = _names(seat)
    assert {'request_tools', 'crawl4ai_crawl'} <= kept
    assert not (kept & set(_OTHERS))
    assert wire._schema_tokens({'tools': seat.llm_config['tools']}) \
        <= wire.schema_token_room()
