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
messages need.  The recipe does know what the step uses: its named tools and
the names the door protects (the send tool, the ask tool, the read-back of
what the wire cut).  The rest is deferred, still runnable, and comes back
through request_tools.

The leg's own set (MAIN_LEG_CORE_TOOLS) is part of "the rest" since 17 Dec
2026.  It was kept whatever the step named, and on the 4B's 8,192 window the
26-tool menu a send step carried was 3,521 tokens: the wire cut the system
prompt on 352 of 394 calls that day and the current order on 148, and a typed
2-character turn took 11 model calls (rv_windowfit_design).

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
from tests.unit.test_create_loop_end_to_end import create_env  # noqa: E402,F401  (fixture)
from tests.unit.test_reel_tools_wired_both_pipelines import (  # noqa: E402,F401  (fixture)
    UP, schema, seats)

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

    def __init__(self, names=None):
        if names is None:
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


def test_a_step_that_names_its_tools_keeps_them_and_defers_the_legs_own_set(wide_slot):
    """Flipped 17 Dec 2026: this pinned the leg's own set as kept."""
    seat = _Seat()
    deferred = fit_schema_to_ctx(seat, protect={'crawl4ai_crawl'},
                                 turn_protect=True, step_names_tools=True)
    assert deferred == set(_OTHERS) | set(_CORE)
    assert _names(seat) == {'request_tools', 'crawl4ai_crawl'}


# ── The main leg's own menu on a step that names its tool ─────────────

_SEND = 'send_message_to_user'
#: What the door protects on every action beside the send tool
#: (reuse_recipe._attach_named_tools_for_action; pinned through the door
#: below).  Written out: the test names what must stay, on its own.
_ALWAYS = {'ask_person', 'get_data_by_key'}
_SILENT = 'stay_silent'


def _main_leg(*more):
    """The main leg's schema as REUSE builds it: its own set, the way back,
    and whatever a turn attached on top."""
    return _Seat(_CORE + ['request_tools'] + list(more))


def test_a_send_step_on_the_main_leg_keeps_the_send_the_way_back_and_what_is_protected(wide_slot):
    seat = _main_leg()
    protect = {_SEND} | _ALWAYS
    deferred = fit_schema_to_ctx(seat, protect=protect, turn_protect=True,
                                 step_names_tools=True)
    assert _names(seat) == protect | {'request_tools'}
    assert deferred == set(_CORE) - protect
    assert {'google_search', 'get_saved_metadata', 'txt2img'} <= deferred


def test_a_main_leg_step_that_names_no_tool_keeps_the_whole_menu(wide_slot):
    seat = _main_leg(_SILENT)
    assert fit_schema_to_ctx(seat, protect={_SEND} | _ALWAYS,
                             turn_protect=True,
                             step_names_tools=False) == set()
    assert _names(seat) == set(_CORE) | {'request_tools', _SILENT}


def test_a_main_leg_tool_the_model_asked_back_survives_the_next_door(wide_slot):
    """The way back for the leg's own set: ask, re-steer, still there.  A
    rule that honours what was handed over for the families only would take
    it again."""
    seat = _main_leg()
    protect = {_SEND} | _ALWAYS
    fit_schema_to_ctx(seat, protect=protect, turn_protect=True,
                      step_names_tools=True)
    assert 'google_search' not in _names(seat)
    # request_tools: the tool is attached again, then its own fit.
    seat.llm_config['tools'].append(_entry('google_search'))
    fit_schema_to_ctx(seat, protect={'google_search'})
    # ...and the door, again, for the same action.
    deferred = fit_schema_to_ctx(seat, protect=protect, turn_protect=True,
                                 step_names_tools=True)
    assert deferred == set()
    assert _names(seat) == protect | {'request_tools', 'google_search'}


def test_silence_is_offered_only_when_the_door_protects_it(wide_slot):
    """The door protects stay_silent on an open-mic turn only."""
    heard = _main_leg(_SILENT)
    fit_schema_to_ctx(heard, protect={_SEND, _SILENT} | _ALWAYS,
                      turn_protect=True, step_names_tools=True)
    assert _SILENT in _names(heard)
    typed = _main_leg(_SILENT)
    fit_schema_to_ctx(typed, protect={_SEND} | _ALWAYS, turn_protect=True,
                      step_names_tools=True)
    assert _SILENT not in _names(typed)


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


def test_a_tool_the_model_asked_for_survives_a_re_steer_of_the_action(wide_slot):
    """rv_menu1 on c5017344f: the door runs again on every re-steer of one
    action, and took back what request_tools had just restored.  A local
    model could loop: ask, re-steer, gone."""
    seat = _Seat()
    fit_schema_to_ctx(seat, protect={'crawl4ai_crawl'}, turn_protect=True,
                      step_names_tools=True)
    assert 'family_tool_00' not in _names(seat)
    # request_tools: the tool is attached again, then its own fit.
    seat.llm_config['tools'].append(_entry('family_tool_00'))
    fit_schema_to_ctx(seat, protect={'family_tool_00'})
    # ...and the door, again, for the same action.
    deferred = fit_schema_to_ctx(seat, protect={'crawl4ai_crawl'},
                                 turn_protect=True, step_names_tools=True)
    assert deferred == set()
    assert {'family_tool_00', 'crawl4ai_crawl'} <= _names(seat)


def test_a_family_the_turns_words_attached_survives_the_door(wide_slot):
    """attach_for_turn fits what it attached (no turn_protect), and the door
    runs right after it at turn entry."""
    seat = _Seat()
    fit_schema_to_ctx(seat, protect={'family_tool_03', 'family_tool_04'})
    fit_schema_to_ctx(seat, protect={'crawl4ai_crawl'}, turn_protect=True,
                      step_names_tools=True)
    kept = _names(seat)
    assert {'family_tool_03', 'family_tool_04'} <= kept
    assert 'family_tool_05' not in kept


def test_what_was_handed_over_still_yields_to_the_room(monkeypatch):
    """Handed-over tools are kept from the step rule, not from the window."""
    monkeypatch.setattr(wire, '_get_budget_per_slot', lambda: 4096)
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    seat = _Seat()
    handed = set(_OTHERS[:20])
    fit_schema_to_ctx(seat, protect=handed)
    # The step's attach puts its own tool on before the door runs.
    if 'crawl4ai_crawl' not in _names(seat):
        seat.llm_config['tools'].append(_entry('crawl4ai_crawl'))
    fit_schema_to_ctx(seat, protect={'crawl4ai_crawl'}, turn_protect=True,
                      step_names_tools=True)
    kept = _names(seat)
    assert {'request_tools', 'crawl4ai_crawl'} <= kept
    assert not handed <= kept, 'the window still bounds what was handed over'
    assert wire._schema_tokens({'tools': seat.llm_config['tools']}) \
        <= wire.schema_token_room()


# ── The door: when a step counts as naming a tool ─────────────────────

def _door(named, held):
    """reuse_recipe's own per-action door, lifted from its source, run with
    a spy for the fit: what it passes for each seat, the names it protects
    among it."""
    import ast
    import io
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch
    from hartos.lifecycle_hooks import SEND_TOOL

    path = os.path.join(_HARTOS, 'hartos', 'reuse_recipe.py')
    src = io.open(path, encoding='utf-8', errors='replace').read()
    node = next(n for n in ast.parse(src).body
                if isinstance(n, ast.FunctionDef)
                and n.name == '_attach_named_tools_for_action')
    calls = []

    def fit(agent, protect=(), room=None, **kw):
        calls.append((agent.name, dict(kw, protect=set(protect))))
        return set()

    def seat(name):
        s = SimpleNamespace(name=name)
        s.llm_config = {'tools': [_entry(n) for n in held]}
        s._function_map = {}
        return s

    helper, assistant = seat('helper'), seat('assistant')
    assistant._hart_attached_tools = set()
    ns = {
        'user_agents': {'sess': [assistant, None, None, None, helper]},
        'user_tasks': {'sess': SimpleNamespace(
            current_action=1, get_action=lambda i: {})},
        'recipes': {},
        '_ctx_safe_log': MagicMock(),
        '_reuse_action_tool_names': lambda up, aid: list(named),
        'action_named_tools': lambda seats, text: ([], []),
        'action_own_text': lambda action: '',
        'SEND_TOOL': SEND_TOOL,
    }
    with patch('core.agent_tools.fit_schema_to_ctx', fit), \
            patch('core.agent_tools.attach_for_names',
                  MagicMock(return_value=len(named))):
        exec(ast.get_source_segment(src, node), ns)
        ns['_attach_named_tools_for_action']('sess')
    return calls


def test_the_door_tells_both_seats_when_the_step_names_a_tool_they_hold():
    calls = _door(['crawl4ai_crawl'], ['crawl4ai_crawl', 'family_tool_00'])
    assert {name for name, _ in calls} == {'helper', 'assistant'}
    for _name, kw in calls:
        assert kw.get('step_names_tools') is True
        assert kw.get('turn_protect') is True


@pytest.mark.parametrize('named', [[_SEND], ['None']])
def test_the_door_protects_the_ask_and_the_read_back_on_both_seats(named):
    """A step that needs the person, and one whose order the wire cut (its
    note tells the model to call get_data_by_key), must not have to ask for
    the tool first.  The names live in the door's one protect set, beside
    the send tool."""
    calls = _door(named, [_SEND, 'ask_person', 'get_data_by_key',
                          'google_search'])
    assert {name for name, _ in calls} == {'helper', 'assistant'}
    for name, kw in calls:
        assert _ALWAYS | {_SEND} <= kw['protect'], (name, kw['protect'])
        assert 'google_search' not in kw['protect']


def test_a_step_whose_words_name_a_leg_tool_is_given_it_on_both_seats(
        seats, monkeypatch):
    """The completion check holds a step to every tool its WORDS name
    (lifecycle_hooks.action_named_tools), and the door protects those names.
    Protecting is not enough once an earlier naming step narrowed the cached
    seats: the fit only removes, so the tool has to be attached again.  The
    real REUSE seats and the real door (rv_windowfit_code, must fix 1): on
    the owner's desktop 21 of 1,666 saved actions have this shape, such as
    "get_chat_history to retrieve Arjun's latest attempt text" over a banked
    step that names another tool."""
    monkeypatch.setattr(wire, 'schema_token_room', lambda: 6000)
    built = seats('reuse')
    rr = built.module
    rr.user_agents[UP] = built.built
    both = (built.helper, built.assistant)

    def door():
        with seats.env.app.app_context():
            return rr._attach_named_tools_for_action(UP)

    # Action 1 names google_search: both seats drop the leg's own set.
    door()
    for seat in both:
        assert 'google_search' in schema(seat), seat.name
        assert not {'get_chat_history', 'get_saved_metadata'} & schema(seat), (
            'the premise: the first naming step narrows the seat', seat.name)

    # Action 2: its words name one leg tool, its banked step names another.
    words = ('Use get_chat_history to read the last five messages, then '
             'tell the person what was decided')
    banked = [{'steps': 's', 'tool_name': _SEND}]
    task = rr.user_tasks[UP]
    task.actions[1] = dict(task.actions[1], action=words, recipe=banked)
    task.current_action = 2
    saved = rr.recipes[UP]
    saved['actions'][1] = dict(saved['actions'][1], action=words,
                               recipe=banked)
    assert rr._reuse_action_tool_names(UP, 2) == [_SEND], (
        'the premise: the banked step and the title do not name it')
    from hartos.lifecycle_hooks import action_named_tools, action_own_text
    assert action_named_tools(
        list(both), action_own_text(task.get_action(1)))[1] \
        == ['get_chat_history'], 'the premise: the check demands it'

    door()
    for seat in both:
        on = schema(seat)
        assert 'get_chat_history' in on, (
            f'the {seat.name} is held to get_chat_history and does not '
            f'offer it: {sorted(on)}')
        # Only what this step names comes back, not the leg's own set.
        assert 'get_saved_metadata' not in on, (seat.name, sorted(on))
        assert 'google_search' not in on, (seat.name, sorted(on))


@pytest.mark.parametrize('words', [['None'], ['Summarize'], ['window_focus']])
def test_a_word_that_is_no_tool_of_these_seats_narrows_nothing(words):
    """rv_menu1: a recipe's tool_name field also carries words that are no
    tool; the flag was on for about 274 such saved actions."""
    calls = _door(words, ['crawl4ai_crawl', 'family_tool_00'])
    assert len(calls) == 2
    for _name, kw in calls:
        assert kw.get('step_names_tools') is False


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


# ── The camera, while the person's camera is live (vision F1) ─────────

#: The camera tool (core.agent_tools: "Look through the user's live camera").
_CAMERA = 'get_user_camera_inp'
_PERSON_RID = 'rq-camera-live-person-1'   # a person's turn (no daemon_ prefix)
_GOAL_RID = 'daemon_goal-camera-f1'       # a goal's background turn


@pytest.fixture
def camera_door(seats, monkeypatch):
    """The real REUSE seats of UP and the real per-action door, on action 1
    (its saved step names google_search, so the door narrows the seats).
    The app's frame store (hart_intelligence_entry.get_frame_store, read
    through safe_hartos_attr) is a real FrameStore, and the turn is bound as
    chat_agent binds it (with_llm_context sets request_id_context)."""
    from types import SimpleNamespace
    import core.safe_hartos_attr as safe_attr
    from integrations.vision.frame_store import FrameStore
    monkeypatch.setattr(wire, 'schema_token_room', lambda: 6000)
    built = seats('reuse')
    rr = built.module
    rr.user_agents[UP] = built.built
    both = (built.helper, built.assistant)
    held = {'store': FrameStore()}
    monkeypatch.setattr(
        safe_attr, 'safe_hartos_attr',
        lambda name: (lambda: held['store']) if name == 'get_frame_store' else None)
    assert _CAMERA in (getattr(built.assistant, '_function_map', None) or {}), (
        'the premise: the main leg runs the camera tool')

    def door(request_id, session=UP):
        with wire.request_id_context(request_id), \
                seats.env.app.app_context():
            rr._attach_named_tools_for_action(session)
        return {seat.name: schema(seat) for seat in both}

    def camera_live(user=UP.rsplit('_', 1)[0]):
        held['store'].put_frame(user, b'\xff\xd8frame', source='page:camera')

    def session_of(user):
        """The same seats, task and recipe under the session key
        '<user>_<prompt id>' (the door reads all three by that key)."""
        key = f"{user}_{UP.rsplit('_', 1)[1]}"
        for name in ('user_agents', 'user_tasks', 'recipes'):
            cache = getattr(rr, name)
            if cache.get(UP) is not None:
                cache[key] = cache.get(UP)
        return key

    return SimpleNamespace(door=door, camera_live=camera_live, held=held,
                           session_of=session_of)


def test_a_named_step_offers_the_camera_while_the_persons_camera_is_live(
        camera_door):
    """THE CASE (avatar-lowvram's RCA of 18 Dec, finding 1).  Since 17 Dec a
    step that names its tools drops the leg's own set, the camera tool with
    it: it was on the schema in 28 of 806 tool-carrying requests, and the
    model called it 0 times in 1,325.  So a main agent on a live video call
    could never look and ask the frame what its goal needed.  While this
    person's camera is live, on their own turn, both seats keep it; only
    the camera joins what the step names."""
    camera_door.camera_live()
    for name, on in camera_door.door(_PERSON_RID).items():
        assert _CAMERA in on, (
            f'the {name} cannot look through the live camera: {sorted(on)}')
        assert 'google_search' in on, (name, sorted(on))
        assert 'get_saved_metadata' not in on, (
            f'the {name} got the leg\'s whole set back, not the camera alone',
            sorted(on))


def test_the_camera_comes_back_when_it_goes_live_after_a_step_dropped_it(
        camera_door):
    """The seats are cached across turns and the fit only removes: a step
    walked before the camera went live has already dropped the tool, so
    keeping it is not enough; it has to be put back on."""
    for name, on in camera_door.door(_PERSON_RID).items():
        assert _CAMERA not in on, (
            'the premise: with no live camera the named step drops it',
            name, sorted(on))
    camera_door.camera_live()
    for name, on in camera_door.door(_PERSON_RID).items():
        assert _CAMERA in on, (
            f'the {name} still lacks the camera once it is live: {sorted(on)}')


def test_a_goal_turn_is_not_given_the_persons_live_camera(camera_door):
    """Only the person's own turn may look (core.agent_tools
    .turn_may_see_the_camera, the rule every camera reader keeps): a goal's
    background turn running while the person is on camera gets nothing."""
    camera_door.camera_live()
    for name, on in camera_door.door(_GOAL_RID).items():
        assert _CAMERA not in on, (name, sorted(on))


def test_a_camera_that_stopped_is_not_offered(camera_door):
    """Live means a frame within the store's frame age limit
    (FrameStore.latest); the last frame of a camera that stopped is not."""
    import time
    from integrations.vision.frame_store import FrameStore
    camera_door.held['store'] = FrameStore(frame_ttl=0.05)
    camera_door.camera_live()
    time.sleep(0.15)
    for name, on in camera_door.door(_PERSON_RID).items():
        assert _CAMERA not in on, (name, sorted(on))


def test_a_user_id_that_holds_an_underscore_is_read_whole(camera_door):
    """The session key is '<user id>_<prompt id>', and a user id may hold
    '_' itself.  Every writer stores the frame under the whole user id, so
    the door must cut only the prompt id off the end: cut at the first '_'
    it would look for 'person' and never see this person's camera."""
    user = 'person_with_underscores'
    session = camera_door.session_of(user)
    camera_door.camera_live(user)
    for name, on in camera_door.door(_PERSON_RID, session).items():
        assert _CAMERA in on, (
            f'the {name} lost the camera of a user id holding "_": '
            f'{sorted(on)}')


def test_a_paused_page_on_the_vision_socket_keeps_the_camera_offered(
        camera_door):
    """#402 (rv_f1 F1).  A desktop page on the vision socket that no agent
    needs is told to pause, and its frames never reach the store; the store
    notes the paused page instead (FrameStore.note_paused_page).  The camera
    tool is the designed way to wake that page, so a step that names its
    tools keeps it while the note is fresh, with no frame stored."""
    store = camera_door.held['store']
    user = UP.rsplit('_', 1)[0]
    store.note_paused_page(user)
    assert store.get_frame(user) is None, 'the premise: no frame stored'
    for name, on in camera_door.door(_PERSON_RID).items():
        assert _CAMERA in on, (
            f'the {name} cannot wake the paused page: {sorted(on)}')


def test_a_paused_page_that_went_quiet_is_not_offered(camera_door):
    """The page closed: its last note ages out like a stopped phone."""
    store = camera_door.held['store']
    user = UP.rsplit('_', 1)[0]
    store.note_paused_page(user)
    store._feed_seen_at[(user, 'paused')] -= store.CAMERA_FEED_WINDOW_S + 1
    for name, on in camera_door.door(_PERSON_RID).items():
        assert _CAMERA not in on, (name, sorted(on))


def test_the_camera_tool_is_registered_under_the_name_the_door_keeps(
        monkeypatch):
    """One name.  The door keeps CAMERA_TOOL on a named step, so the tool
    must be registered under that same constant: renamed at its
    registration alone, the door would keep a name no seat holds and the
    camera would leave every named step again."""
    from types import SimpleNamespace
    import core.agent_tool_menu as menu
    from core.agent_tools import build_core_tool_closures
    monkeypatch.setattr(menu, 'CAMERA_TOOL', 'camera_tool_renamed_probe')
    ctx = {
        'user_id': 'person-1', 'prompt_id': 424201, 'agent_data': {},
        'helper_fun': SimpleNamespace(), 'user_prompt': 'person-1_424201',
        'request_id_list': {}, 'recent_file_id': None, 'scheduler': None,
        'send_message_to_user1': lambda *a, **k: None,
        'retrieve_json': lambda s: s, 'strip_json_values': lambda d: d,
        'save_conversation_db': lambda *a, **k: None,
    }
    names = [name for name, _desc, _fn in build_core_tool_closures(ctx)]
    assert 'camera_tool_renamed_probe' in names, (
        'the camera tool is registered under its own literal, not the '
        'name the door keeps')
    assert 'get_user_camera_inp' not in names
