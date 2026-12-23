"""#342 step 3: a turn's history read holds only its own agent's conversation.

Owner, 21 Dec 2026: "WHY WOULD THE HISTORY OF VISION AGENT (VISION SERVICE)
SKIP THIS".  The screen captions are the vision service's own history and
stay there.  The fix is that each turn reads its own agent's history (the
owner's #336 rule: "each agent conversation shd go to the respective
agents").

Measured 21 Dec 2026 on the desktop's conversation table, last 24 h, one
person: 1,349 rows.  460 were screen captions (prompt_id 'vision_screen',
written by vision_service through world_model_bridge.record_interaction).
292 were the bridge's prompt_id 'None' copies of the default assistant's
turns.  300 were the default assistant's own turns (canonical persist, no
prompt_id) and 281 were agent 361's.  get_time_based_history read them all,
newest first, 50 at most, so 361's read was mostly captions and other
agents' turns.  Over 7 days no request id was saved under two agents and
no row's agent_id differed from its prompt_id, so scoping by agent loses no
hand-off (hartos-d8 reran the counts: 1,986 rows, the same).

So:
  * a person's turn reads only its agent's rows (prompt_id == the agent);
  * the default assistant (no prompt_id: None, 0 or '') reads only rows
    saved with no prompt_id, and not the bridge's 'None' copies of them;
  * a read that names no agent reads every agent, as before
    (hart_intelligence_entry's same-named wrapper);
  * get_chat_history passes its turn's agent on a person's turn, and a goal
    or peer turn still reads every agent: its steps look for replies that
    came in on any of the person's channels.

Every read runs the REAL helper.get_time_based_history on a real
conversation table (in-memory SQLite), written by the real canonical writer
(chat_messages.persist) and in the shape the bridge writes.
"""
import json
from types import SimpleNamespace
from unittest import mock

import pytest

USER = 'u-scope-1'
AGENT = '361'
OTHER_AGENT = '362'

SAID_TO_361 = 'I said rabbit three times today'
REPLY_361 = 'Great, rabbit again with a long r'
SAID_TO_DEFAULT = 'What is the weather tomorrow?'
REPLY_DEFAULT = 'I cannot see a forecast from here'
SAID_TO_362 = 'Tell me a story about a fox'
CAPTION = 'A code editor fills the screen; a terminal is open below it'
CAPTION_ASK = '[screen] describe what you see'

EVERY_DAY = ('2000-01-01T00:00:00', '2100-01-01T00:00:00')


@pytest.fixture
def table(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from integrations.social import chat_messages, models

    engine = create_engine('sqlite://', poolclass=StaticPool,
                           connect_args={'check_same_thread': False})
    models.ConversationEntry.__table__.create(engine)
    Session = sessionmaker(bind=engine)
    monkeypatch.setattr(chat_messages, '_models',
                        lambda: (Session, models.ConversationEntry))
    monkeypatch.setattr(models, 'get_db', Session)
    # The table's insert listener puts every row on the audit trail; the
    # lines it would queue are kept here, nothing is written.
    monkeypatch.setattr('security.audit_trail.record', mock.Mock())

    persist = chat_messages.persist
    persist(USER, 'user', SAID_TO_361, prompt_id=AGENT, agent_id=AGENT,
            request_id='r1')
    persist(USER, 'assistant', REPLY_361, prompt_id=AGENT, agent_id=AGENT,
            request_id='r1')
    persist(USER, 'user', SAID_TO_DEFAULT, request_id='r2')
    persist(USER, 'assistant', REPLY_DEFAULT, request_id='r2')
    persist(USER, 'user', SAID_TO_362, prompt_id=OTHER_AGENT,
            agent_id=OTHER_AGENT, request_id='r3')

    db = Session()
    try:
        # As world_model_bridge._persist_to_conversation_entry writes them:
        # the vision service's caption pair, and the speculative path's copy
        # of the default assistant's turn under prompt_id 'None'.
        for prompt_id, said, reply in (
                ('vision_screen', CAPTION_ASK, CAPTION),
                ('None', SAID_TO_DEFAULT, REPLY_DEFAULT)):
            for role, content in (('user', said), ('assistant', reply)):
                db.add(models.ConversationEntry(
                    user_id=USER, channel_type='chat', role=role,
                    content=content, agent_id=None, prompt_id=prompt_id))
        db.commit()
    finally:
        db.close()
    return SimpleNamespace(Session=Session)


def _read(**kw):
    from hartos.helper import get_time_based_history
    out = json.loads(get_time_based_history('', f'user_{USER}', *EVERY_DAY, **kw))
    return [r['message']['content'] for r in out['res_in_filter']]


def test_an_agents_read_holds_only_its_own_turns(table):
    assert sorted(_read(agent=AGENT)) == sorted([SAID_TO_361, REPLY_361])


@pytest.mark.parametrize('default', [None, 0, ''])
def test_the_default_assistants_read_holds_only_its_own_turns(table, default):
    """Once each: the bridge's 'None' copies are not its turns."""
    assert sorted(_read(agent=default)) == sorted([SAID_TO_DEFAULT, REPLY_DEFAULT])


def test_no_agents_read_holds_the_screen_captions(table):
    for agent in (AGENT, OTHER_AGENT, None):
        said = _read(agent=agent)
        assert CAPTION not in said and CAPTION_ASK not in said, (agent, said)


def test_a_read_that_names_no_agent_reads_every_agent_as_before(table):
    said = _read()
    for line in (SAID_TO_361, REPLY_361, SAID_TO_362, CAPTION):
        assert line in said, line
    assert said.count(SAID_TO_DEFAULT) == 2, 'the canonical row and its copy'


# -- the tool -----------------------------------------------------------------

GOAL_TURN = 'daemon_74416785-aaaa'
PERSONS_TURN = 'nunba_req_42'


def _chat_history_tool(prompt_id):
    from core.agent_tools import build_core_tool_closures
    from hartos import helper
    ctx = {k: None for k in (
        'user_id', 'prompt_id', 'agent_data', 'helper_fun', 'user_prompt',
        'request_id_list', 'recent_file_id', 'scheduler',
        'send_message_to_user1', 'retrieve_json', 'strip_json_values',
        'save_conversation_db')}
    ctx.update(user_id=USER, prompt_id=prompt_id, agent_data={},
               user_prompt=f'{USER}_{prompt_id}',
               request_id_list={}, recent_file_id={}, memory_graph=None,
               simplemem_store=None, helper_fun=helper,
               send_message_to_user1=mock.Mock(), retrieve_json=lambda v: v)
    return {n: f for n, _, f in build_core_tool_closures(ctx)}['get_chat_history']


def _tool_read(prompt_id, turn):
    from core.llm_outbound_logger import request_id_context
    with request_id_context(turn):
        out = _chat_history_tool(prompt_id)('', *EVERY_DAY)
    return [r['message']['content'] for r in json.loads(out)['res_in_filter']]


def test_get_chat_history_reads_its_turns_agent_on_a_persons_turn(table):
    assert sorted(_tool_read(AGENT, PERSONS_TURN)) == sorted([SAID_TO_361, REPLY_361])


def test_a_goal_turn_still_reads_every_agent(table):
    said = _tool_read(AGENT, GOAL_TURN)
    for line in (SAID_TO_361, SAID_TO_DEFAULT, SAID_TO_362):
        assert line in said, line
