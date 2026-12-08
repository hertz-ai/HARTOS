"""A task that needs the camera asks the owner, even after an earlier No.

Owner, 2026-12-08: "when camera is of but a task needs the camera consent shd
be requested isnt".  His chosen answer: "Ask again per task: every new task
that needs the camera sends one card, even after an earlier No. A No only
stops repeat cards within that same task."

And his follow-up the same day: "may be we can show never ask again and always
deny this resource for this agent in consent framework? along with existing".
So the card keeps its answers and gains one more, "Never ask again for this
agent", which writes the per-agent off that already exists (the write the
Admin page's "Turn off for this agent" and the chat's Turn_Off_Permission
make: ConsentService.decline).  A plain "Don't allow" is for the task that
asked; the next task that needs the resource asks again.

What the code does before this change (read 2026-12-08):

  * The card's "Don't allow this agent" (Nunba ConsentPromptOverlay, the main
    window, the chat and the floating companion) posts /consent/decline with
    {consent_type, scope, agent_id}; the phone's "Deny" posts {consent_type,
    request_id}.  Both write ConsentService.decline, the same standing no the
    Admin page writes, so turned_off_for() is True for that agent from then
    on and camera_off_for_this_agent refuses every later task with "Do not
    ask for the camera again" (RETRY_NEVER).
  * hartos.helper._no_camera_frame_reason asks with stop_at_last_no=True, so a
    No to ANY agent's camera card, or a revoke on the privacy page, stops
    every later automatic ask for every agent (feed_said_no).

A task is the person's request the tool runs in: the id with_llm_context
binds (core.agent_tools.camera_turn_id), else the request id /chat set on
the thread.  These tests bind it with request_id_context.

Kept as it is (guards, green before and after): a turn no camera here serves
asks nobody; an agent turned off (the new choice, or Admin under "Allow ALL
agents") is not asked again and is told the way back; a polling gate's card
(computer control, the screen loop) keeps its No, or it would ask every tick.

Real: hartos.helper's camera tool, consent_service.ask_owner, ConsentService,
the consent blueprint (the routes every client answers through), the
database (in memory).  Stubbed as the camera tool's own tests stub them: the
delivery legs (_emit), the feed and copilot switches, and the frame (none).

    python -m pytest tests/unit/test_a_task_that_needs_the_camera_asks_after_an_earlier_no.py -q
"""
import contextlib
import os

os.environ.setdefault('HEVOLVE_DB_PATH', ':memory:')

from types import SimpleNamespace  # noqa: E402
from unittest.mock import patch  # noqa: E402

import pytest  # noqa: E402

flask = pytest.importorskip('flask')

from integrations.social.models import Base, UserConsent, db_session, get_engine  # noqa: E402

OWNER = '10202'
DAEMON = 'c23d388c-07a0-4a79-816d-5b95642683c0'
STRANGER = '20000'
AGENT, OTHER_AGENT = '54', '55'
QUESTION = 'Look at the child and tell me if they are smiling'
FEEDS = ['camera_capture', 'screen_capture']


@pytest.fixture(autouse=True)
def _fresh_db():
    engine = get_engine()
    Base.metadata.create_all(engine)
    yield
    Base.metadata.drop_all(engine)


@pytest.fixture
def sent(monkeypatch):
    """Every consent event, as (topic, data).  What an answer sets going
    beyond the database (the feed, the copilot switch, mailbox goals) is
    held still: no test starts a camera."""
    from integrations.social import consent_service
    out = []
    monkeypatch.setattr(consent_service, '_emit',
                        lambda topic, data, msg_id=None: out.append((topic, dict(data))))
    for effect in ('_embodied_feed_from_consent', '_copilot_switch_from_consent',
                   '_mailbox_goals_from_consent'):
        monkeypatch.setattr(consent_service, effect, lambda *a, **k: None)
    return out


@pytest.fixture
def world(tmp_path, monkeypatch, sent):
    """The owner's computer: the camera tool (no frame for anyone), and the
    consent door every card answers through, signed in as whoever is named."""
    import hartos.helper as helper
    from integrations.social import auth, consent_api
    from integrations.social.models import get_db
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('HEVOLVE_OWNER_USER_ID', OWNER)
    app = flask.Flask('a_task_that_needs_the_camera')
    app.register_blueprint(consent_api.consent_bp)
    monkeypatch.setattr(auth, '_get_user_from_token', lambda token: (
        (SimpleNamespace(id=token, is_admin=False, is_moderator=False), get_db())
        if token else (None, None)))
    client = app.test_client()

    def answer(path, body, who=OWNER):
        resp = client.post('/api/social/consent' + path, json=body,
                           headers={'Authorization': 'Bearer ' + who})
        assert resp.status_code in (200, 201), (path, body, resp.get_json())
        return resp

    with app.app_context(), patch.object(helper, 'get_frame', return_value=None):
        yield SimpleNamespace(helper=helper, answer=answer, sent=sent)


@contextlib.contextmanager
def _task(request_id, agent=AGENT):
    """Run the block as one task: the person's request ``request_id`` (the
    id the camera tools read, core.agent_tools.camera_turn_id), for agent
    ``agent`` (the turn's prompt id)."""
    from core.llm_outbound_logger import request_id_context
    from hartos.threadlocal import thread_local_data
    with request_id_context(request_id), thread_local_data.turn_of(agent):
        yield


def _camera(world, user=OWNER):
    """The camera tool's refusal (core.tool_refusal.ToolRefused): there is no
    frame, so it always refuses."""
    from core.tool_refusal import ToolRefused
    with pytest.raises(ToolRefused) as err:
        world.helper.get_user_camera_inp(QUESTION, user, 'r-1')
    return err.value


def _asks(sent, consent_type='camera_capture', agent=AGENT):
    return [d for t, d in sent if t == 'consent.request'
            and d.get('consent_type') == consent_type and d.get('agent_id') == agent]


def _all_asks(sent):
    return [d for t, d in sent if t == 'consent.request']


def _ask_id(consent_type='camera_capture', agent=AGENT):
    """The ask's row id: what the card's push carries as request_id."""
    with db_session() as db:
        return db.query(UserConsent).filter(
            UserConsent.user_id == OWNER,
            UserConsent.consent_type == consent_type,
            UserConsent.agent_id == agent,
            UserConsent.granted_at.is_(None)).one().id


def _plain_no(world, form, consent_type='camera_capture', agent=AGENT):
    """The card's plain "Don't allow", as each client sends it today: the
    desktop card (one component in the main window, the chat and the
    floating companion) names the type and the agent; the phone names the
    ask by its request_id."""
    if form == 'desktop':
        world.answer('/decline', {'consent_type': consent_type, 'scope': '*',
                                  'agent_id': agent})
    else:
        world.answer('/decline', {'consent_type': consent_type,
                                  'request_id': _ask_id(consent_type, agent)})


def _turned_off_for(consent_type, agent):
    from integrations.social.consent_service import turned_off_for
    return turned_off_for(consent_type, agent)


# -- the earlier No, every way the owner gives one -------------------------

def _no_on_this_agents_card_on_the_desktop(world):
    with _task('req-t1'):
        _camera(world)
    _plain_no(world, 'desktop')


def _no_on_this_agents_card_on_the_phone(world):
    with _task('req-t1'):
        _camera(world)
    _plain_no(world, 'phone')


def _no_on_another_agents_card(world):
    with _task('req-t1', OTHER_AGENT):
        _camera(world)
    _plain_no(world, 'desktop', agent=OTHER_AGENT)


def _camera_turned_off_on_the_privacy_page(world):
    """"Allow ALL agents", then the privacy page's switch off (revoke)."""
    world.answer('', {'consent_type': 'camera_capture', 'scope': '*'})
    world.answer('/revoke', {'consent_type': 'camera_capture', 'scope': '*'})


EARLIER_NOS = [_no_on_this_agents_card_on_the_desktop,
               _no_on_this_agents_card_on_the_phone,
               _no_on_another_agents_card,
               _camera_turned_off_on_the_privacy_page]


# ---------------------------------------------------------------------------
# (a) THE RULING: a new task that needs the camera sends one card
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('earlier_no', EARLIER_NOS, ids=lambda f: f.__name__.strip('_'))
def test_a_new_task_asks_once_after_an_earlier_no(world, earlier_no):
    """Before: every one of these left the next task refused with "Do not
    ask for the camera again" and no card (RETRY_NEVER)."""
    from core.tool_refusal import RETRY_LATER
    earlier_no(world)
    world.sent.clear()
    with _task('req-t2'):
        refused = _camera(world)
    asks = _asks(world.sent)
    assert len(asks) == 1 and asks[0]['user_id'] == OWNER, world.sent
    text = str(refused).lower()
    assert refused.retry == RETRY_LATER, str(refused)
    assert 'asked' in text and 'said no' not in text, str(refused)


# ---------------------------------------------------------------------------
# (b) Within the task that got the No: no second card, and an honest reply
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('form', ['desktop', 'phone'])
def test_within_the_task_a_no_sends_no_second_card(world, form):
    """The No stops repeat cards in the task that asked.  The reply says the
    owner said no and does not tell the agent never to ask again: the next
    task may.  RETRY_LATER is core.tool_refusal's "this will not change
    during this turn"; before, the reply was RETRY_NEVER."""
    from core.tool_refusal import RETRY_LATER
    with _task('req-t1'):
        _camera(world)
        assert len(_asks(world.sent)) == 1, world.sent
        _plain_no(world, form)
        world.sent.clear()
        refused = _camera(world)
        _camera(world)
    assert _all_asks(world.sent) == [], world.sent
    text = str(refused).lower()
    assert 'said no' in text, str(refused)
    assert 'do not ask for the camera again' not in text, str(refused)
    assert refused.retry == RETRY_LATER, str(refused)


def test_a_repeat_call_after_the_no_refuses_before_any_wait(world, monkeypatch):
    """rv_cam F1: the No closed the feed, so no frame can come.  A repeat
    call in the request that got it is refused before the frame wait
    (CAMERA_FRAME_WAIT_S) and before anything wakes the camera: the refusal
    every camera reader asks first (camera_off_for_this_agent, which the
    chat's Visual_Context_Camera asks before it starts the camera service)
    carries the No for this request.  Here the store never has a new
    frame, so a call that reached the wait looks at it."""
    import sys
    import core.safe_hartos_attr as safe_attr
    from core.tool_refusal import RETRY_LATER
    looks = []

    class _NoNewFrame:
        def latest(self, uid):
            looks.append(uid)

        def phone_camera_live(self, uid):
            return False

    store = _NoNewFrame()
    monkeypatch.setattr(safe_attr, 'safe_hartos_attr',
                        lambda name: (lambda: store) if name == 'get_frame_store' else None)
    monkeypatch.setattr(world.helper, 'CAMERA_FRAME_WAIT_S', 0.3)
    monkeypatch.setitem(sys.modules, 'hartos.reuse_recipe', None)
    with _task('req-t1'):
        _camera(world)
        assert looks, 'the first call never reached the frame wait'
        _plain_no(world, 'desktop')
        del looks[:]
        refused = _camera(world)
        chat_tool = world.helper.camera_off_for_this_agent('Visual_Context_Camera')
    assert looks == [], 'the repeat call waited for a frame after the No'
    assert 'said no to the camera for this request' in str(refused), str(refused)
    assert chat_tool is not None and chat_tool.retry == RETRY_LATER, chat_tool
    assert 'Visual_Context_Camera' in str(chat_tool), str(chat_tool)


@pytest.mark.parametrize('consent_type', FEEDS)
def test_a_tasks_no_is_that_tasks_for_every_feed_an_agent_asks_for(world, consent_type):
    """The same rule for the screen: Request_Screen_Access asks through the
    same ask_owner.  A plain No is not the agent's per-agent off, so the
    tools do not refuse the agent and the next task is asked."""
    from integrations.social import consent_service as cs
    with _task('req-t1'):
        assert cs.ask_owner(consent_type, 'to look', AGENT) == cs.OWNER_ASKED
        _plain_no(world, 'desktop', consent_type)
        world.sent.clear()
        assert cs.ask_owner(consent_type, 'to look', AGENT) != cs.OWNER_ASKED
        assert _asks(world.sent, consent_type) == [], world.sent
    assert _turned_off_for(consent_type, AGENT) is False, (
        'a plain No on the card was written as "never ask this agent again"')
    with _task('req-t2'):
        assert cs.ask_owner(consent_type, 'to look', AGENT) == cs.OWNER_ASKED
    assert len(_asks(world.sent, consent_type)) == 1, world.sent


# ---------------------------------------------------------------------------
# (c) Turns no camera here serves still ask nobody
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('who', [DAEMON, STRANGER, None])
def test_a_turn_no_camera_here_serves_asks_nobody_after_a_no(world, who):
    """Guard, green before and after: the daemon's account, another person
    and a turn of nobody ask nobody, in a new task too."""
    _no_on_this_agents_card_on_the_desktop(world)
    world.sent.clear()
    with _task('req-t2'):
        refused = _camera(world, user=who)
    assert _all_asks(world.sent) == [], world.sent
    assert 'camera' in str(refused).lower()
    with db_session() as db:
        assert db.query(UserConsent).filter(
            UserConsent.user_id != OWNER).count() == 0


# ---------------------------------------------------------------------------
# (d) "Never ask again for this agent": the per-agent off, respected
# ---------------------------------------------------------------------------

def _never_ask_again_on_the_card(world):
    """The card's new choice: the ask named by request_id, never_ask_again."""
    with _task('req-t1'):
        _camera(world)
    world.answer('/decline', {'consent_type': 'camera_capture',
                              'request_id': _ask_id(), 'never_ask_again': True})


def _turned_off_in_admin_under_allow_all(world):
    """Admin, Agents, this agent, Permissions, "Turn off for this agent"
    (AgentOperationsDrawer): the decline by type and agent, with no card
    open, while "Allow ALL agents" stands."""
    world.answer('', {'consent_type': 'camera_capture', 'scope': '*'})
    world.answer('/decline', {'consent_type': 'camera_capture', 'scope': '*',
                              'agent_id': AGENT})


@pytest.mark.parametrize('turn_off', [_never_ask_again_on_the_card,
                                      _turned_off_in_admin_under_allow_all],
                         ids=lambda f: f.__name__.strip('_'))
def test_an_agent_turned_off_is_not_asked_in_a_new_task(world, turn_off):
    """Guard, green before and after: the per-agent off is respected.  No
    card from that agent in a new task, and the reply names the way back
    that exists (consent_service.way_back_on)."""
    from core.tool_refusal import RETRY_NEVER
    from integrations.social.consent_service import way_back_on
    turn_off(world)
    world.sent.clear()
    with _task('req-t2'):
        refused = _camera(world)
    assert _all_asks(world.sent) == [], world.sent
    assert refused.retry == RETRY_NEVER, str(refused)
    assert way_back_on('camera_capture', 'the camera') in str(refused), str(refused)


@pytest.mark.parametrize('consent_type', FEEDS)
def test_never_ask_again_on_the_card_is_the_agents_per_agent_off(world, consent_type):
    """Guard: the new choice writes the per-agent off that exists, for that
    agent only, for every feed an agent's task asks for."""
    from integrations.social import consent_service as cs
    with _task('req-t1'):
        assert cs.ask_owner(consent_type, 'to look', AGENT) == cs.OWNER_ASKED
    world.answer('/decline', {'consent_type': consent_type,
                              'request_id': _ask_id(consent_type),
                              'never_ask_again': True})
    assert _turned_off_for(consent_type, AGENT) is True
    assert _turned_off_for(consent_type, OTHER_AGENT) is False
    world.sent.clear()
    with _task('req-t2'):
        assert cs.ask_owner(consent_type, 'to look', AGENT) != cs.OWNER_ASKED
    assert _asks(world.sent, consent_type) == [], world.sent


@pytest.mark.parametrize('consent_type', FEEDS)
def test_the_two_answers_on_the_card_write_different_things(world, consent_type):
    """The pair the owner asked for, on one card each: a plain No leaves the
    agent askable, "Never ask again" turns it off for that agent."""
    from integrations.social import consent_service as cs
    with _task('req-t1'):
        assert cs.ask_owner(consent_type, 'to look', AGENT) == cs.OWNER_ASKED
        assert cs.ask_owner(consent_type, 'to look', OTHER_AGENT) == cs.OWNER_ASKED
    _plain_no(world, 'phone', consent_type, AGENT)
    world.answer('/decline', {'consent_type': consent_type,
                              'request_id': _ask_id(consent_type, OTHER_AGENT),
                              'never_ask_again': True})
    assert (_turned_off_for(consent_type, AGENT),
            _turned_off_for(consent_type, OTHER_AGENT)) == (False, True)


# ---------------------------------------------------------------------------
# A polling gate's card keeps its No (it has no task; per task would nag)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('consent_type, agent', [('computer_control', AGENT),
                                                 ('screen_capture', None)])
def test_a_no_to_a_polling_gates_card_still_stands(world, consent_type, agent):
    """Guard, green before and after: computer control asks every few
    seconds while it waits, and the screen loop asks every tick with no
    agent.  Their plain No stays a standing no, or each tick would send the
    card again."""
    from integrations.social.consent_service import ConsentService
    with db_session(commit=True) as db:
        assert ConsentService.check_or_request(db, OWNER, consent_type,
                                               agent_id=agent) is False
    world.answer('/decline', {'consent_type': consent_type, 'scope': '*',
                              'agent_id': agent})
    world.sent.clear()
    with db_session(commit=True) as db:
        assert ConsentService.check_or_request(db, OWNER, consent_type,
                                               agent_id=agent) is False
        assert ConsentService.declined(db, OWNER, consent_type, agent_id=agent)
    assert _all_asks(world.sent) == [], world.sent


# ---------------------------------------------------------------------------
# rv_cam2 N1: the card says whether its plain No is for this request
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('consent_type', FEEDS)
def test_the_card_says_its_plain_no_is_for_this_request(world, consent_type):
    """HARTOS answers "is a plain No on this card for one request?" once
    (decline), so the card carries that answer (no_is_for_this_request) and
    no client keeps a copy of the rule (rv_cam2 N1)."""
    from integrations.social import consent_service as cs
    with _task('req-t1'):
        assert cs.ask_owner(consent_type, 'to look', AGENT) == cs.OWNER_ASKED
    asks = _asks(world.sent, consent_type)
    assert len(asks) == 1 and asks[0].get('no_is_for_this_request') is True, world.sent


@pytest.mark.parametrize('consent_type, agent', [('computer_control', AGENT),
                                                 ('screen_capture', None)])
def test_a_card_whose_no_stands_does_not_say_so(world, consent_type, agent):
    """A polling gate's card keeps its standing No, so it carries no such
    field (rv_cam2 N1)."""
    from integrations.social.consent_service import ConsentService
    with db_session(commit=True) as db:
        ConsentService.check_or_request(db, OWNER, consent_type, agent_id=agent)
    asks = _all_asks(world.sent)
    assert len(asks) == 1 and 'no_is_for_this_request' not in asks[0], world.sent


def test_the_desktop_card_is_given_the_field(monkeypatch):
    """The desktop card, the chat card and the floating companion are drawn
    from the notification _emit sends, which copies only the card keys it
    names (rv_cam2 N1)."""
    import core.platform.events as events
    from integrations.social import consent_service as cs
    from integrations.social import fleet_command, realtime
    notes = []
    monkeypatch.setattr(realtime, 'on_notification',
                        lambda user_id, note, push=None: notes.append(note))
    monkeypatch.setattr(fleet_command, 'self_node_keys', lambda: {})
    monkeypatch.setattr(events, 'emit_event', lambda *a, **k: None)
    cs._emit('consent.request', {
        'user_id': OWNER, 'consent_type': 'camera_capture', 'scope': '*',
        'agent_id': AGENT, 'no_is_for_this_request': True},
        msg_id='consent.request:row-1')
    assert len(notes) == 1 and notes[0].get('no_is_for_this_request') is True, notes


# ---------------------------------------------------------------------------
# rv_cam2 N2: the request reader lets every failure but the store's through
# ---------------------------------------------------------------------------

class _ProgrammingErrorSession:
    """A session whose every read is a fault of the build, not of the store."""

    def query(self, *a, **k):
        raise AttributeError('a name this build lost')


def test_a_fault_in_the_request_reader_is_not_swallowed_with_a_session(world):
    """With the caller's session (ask_owner's), nothing is caught: ask_owner's
    own handler reports it (ASK_FAILED, with the traceback)."""
    from integrations.social import consent_service as cs
    with _task('req-n2'):
        assert cs.ask_owner('camera_capture', 'to look', AGENT) == cs.OWNER_ASKED
        with pytest.raises(AttributeError):
            cs.no_for_this_task('camera_capture', AGENT, db=_ProgrammingErrorSession())


def test_without_a_session_only_the_stores_failure_reads_as_no_no(world, monkeypatch):
    from sqlalchemy.exc import OperationalError
    from integrations.social import consent_service as cs
    from integrations.social import models
    with _task('req-n2'):
        assert cs.ask_owner('camera_capture', 'to look', AGENT) == cs.OWNER_ASKED

        def locked(*a, **k):
            raise OperationalError('SELECT 1', {}, Exception('database is locked'))
        monkeypatch.setattr(models, 'db_session', locked)
        assert cs.no_for_this_task('camera_capture', AGENT) is False

        def faulty(*a, **k):
            raise AttributeError('a name this build lost')
        monkeypatch.setattr(models, 'db_session', faulty)
        with pytest.raises(AttributeError):
            cs.no_for_this_task('camera_capture', AGENT)


def test_a_fault_in_the_request_reader_fails_closed(world, monkeypatch):
    """Once a fault that is not the store's is no longer swallowed, the
    camera still fails closed: it is raised before the frame wait (no look
    at the store, nothing wakes the camera), and the one catch every tool
    path answers with (core.tool_logging.refusal_for: the autogen
    executor's and LangChain's wrapper's) makes it an error reply naming
    the tool, never a crashed turn."""
    import sys
    import core.safe_hartos_attr as safe_attr
    from core.tool_logging import refusal_for
    from integrations.social import models
    looks = []

    class _NoNewFrame:
        def latest(self, uid):
            looks.append(uid)

        def phone_camera_live(self, uid):
            return False

    store = _NoNewFrame()
    monkeypatch.setattr(safe_attr, 'safe_hartos_attr',
                        lambda name: (lambda: store) if name == 'get_frame_store' else None)
    monkeypatch.setattr(world.helper, 'CAMERA_FRAME_WAIT_S', 0.3)
    monkeypatch.setitem(sys.modules, 'hartos.reuse_recipe', None)
    with _task('req-n2-closed'):
        _camera(world)
        del looks[:]

        def faulty(*a, **k):
            raise RuntimeError('a fault that is not the store')
        monkeypatch.setattr(models, 'db_session', faulty)
        with pytest.raises(RuntimeError) as raised:
            world.helper.get_user_camera_inp(QUESTION, OWNER, 'r-1')
    assert looks == [], 'the camera was looked at after the fault'
    reply = refusal_for('get_user_camera_inp', raised.value)
    assert reply.startswith('Error: the get_user_camera_inp call could not be done'), reply
    assert 'RuntimeError' in reply, reply
