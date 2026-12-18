"""A person's half-built agent survives a restart of their desktop (F1).

Live, 10 Dec 2026 (the owner's Reel Studio build, installed Nunba #40): the
build had been talked through with the plan writer the day before.  The
desktop was reinstalled overnight, and at 18:34:44 IST the writer's first
turn asked for the agent's name again (gather_info turn 1/12).  The writer's
conversation (hartos.gather_agentdetails.user_agents) lived only in memory,
so a restart started the build over.

Every builder turn is already a chat row: /chat's one reply exit
(hart_intelligence_entry._chat_reply) saves the person's words and the reply
they read under the agent's prompt_id (integrations.social.chat_messages).
Now a person's writer, built when none is in memory, reads its conversation
back from those rows (owner 17 Dec 2026: "Chat rows").  An autonomous writer
reads nothing back: the daemon replans from its task.

These drive the real gather_info with the real autogen writer and the real
chat-row reader on a scratch table; only the model call is replaced
(OpenAIWrapper.create, scripted per call).  The rows are written by the one
chat-row writer (chat_messages.persist) in the shape _chat_reply writes them:
the agent's prompt_id, no agent_id, channel 'chat'.

    python -m pytest tests/unit/test_a_half_built_agent_survives_a_restart.py -q
"""
import json
import os
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault('HEVOLVE_DB_PATH', ':memory:')

import pytest  # noqa: E402

pytest.importorskip('autogen', reason='autogen not installed')

PERSON, OTHER_PERSON = 'person_f1', 'person_f1_other'
#: The /chat body may carry the agent as a number; the row column is text.
AGENT, OTHER_AGENT = 7001, 7002
REQUEST = 'Make me an agent that edits my clips into a 20 second reel'
ASKED = 'What should we call your agent?'
QUESTION = json.dumps({'status': 'pending', 'question': ASKED})
NAME = 'Call it Reel Maker'
SHOWN = 'Reel Maker: 1 get_user_uploaded_file, 2 reel_make. Shall I build it?'
REVIEW = json.dumps({'status': 'pending', 'review_details': SHOWN})
NEXT = json.dumps({'status': 'pending', 'question': 'Anything to change?'})


@pytest.fixture
def table(monkeypatch):
    """The chat-row table on a scratch database, read and written through
    the one chat-row module."""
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
    return chat_messages


@pytest.fixture
def writer(table, monkeypatch):
    """gather_info for one person and agent, with a scripted model.
    ``state.calls`` holds the messages of each model call; ``state.turn``
    takes a turn and saves its two chat rows as /chat's reply exit does;
    ``state.restart()`` drops the writer from memory, as a restart of the
    desktop does."""
    import autogen
    from flask import Flask
    from hartos import create_recipe, gather_agentdetails
    # The writer's "thinking" lines go to the UI bus; none listens here.
    monkeypatch.setattr(create_recipe, '_push_thinking', lambda *a, **k: None)
    key = f'{PERSON}_{AGENT}'
    gather_agentdetails.user_agents.pop(key, None)
    state = SimpleNamespace(calls=[], script=[], key=key, rows=table)

    def create(self, **config):
        state.calls.append([dict(m) for m in config['messages']])
        if not state.script:
            raise RuntimeError('the scripted model has no more replies')
        return state.script.pop(0)
    monkeypatch.setattr(autogen.OpenAIWrapper, 'create', create)
    monkeypatch.setattr(autogen.OpenAIWrapper, 'extract_text_or_completion_object',
                        classmethod(lambda cls, response: [response]))
    app = Flask('half_built_agent')

    def gather(message, reply, autonomous=False):
        state.script.append(reply)
        with app.app_context():
            return gather_agentdetails.gather_info(PERSON, message, AGENT,
                                                   autonomous=autonomous)

    def turn(message, reply, shown, reply_first=False):
        """One builder turn, then its two rows as _chat_reply saves them:
        the person's words and the text the person read, under one
        request_id.  _chat_reply hands them to the chat-row pool as two jobs,
        so either can be saved first: ``reply_first`` saves the reply first."""
        answer = gather(message, reply)
        rid = f'req_{len(state.calls)}'
        rows = [('user', message), ('assistant', shown)]
        for role, text in (rows[::-1] if reply_first else rows):
            table.persist(PERSON, role, text, prompt_id=AGENT, request_id=rid,
                          channel_type='chat')
        return answer

    state.gather, state.turn = gather, turn
    state.restart = lambda: gather_agentdetails.user_agents.pop(key, None)
    yield state
    gather_agentdetails.user_agents.pop(key, None)


def _said(messages, text):
    return [m for m in messages if text in str(m.get('content'))]


def test_after_a_restart_the_next_turn_carries_the_whole_build_conversation(writer):
    """THE CASE: the build is picked up where the person left it."""
    assert writer.turn(REQUEST, QUESTION, ASKED) == QUESTION
    assert writer.turn(NAME, REVIEW, SHOWN) == REVIEW
    writer.restart()

    writer.gather('yes', NEXT)

    sent = writer.calls[-1]
    assert _said(sent, REQUEST), 'the request the build began with is gone after the restart'
    assert _said(sent, ASKED)
    assert _said(sent, NAME)
    assert _said(sent, SHOWN), 'the plan the person was shown is gone'
    # The person's words are the person's, the builder's its own replies.
    assert [m['role'] for m in _said(sent, REQUEST) + _said(sent, NAME)] == ['user', 'user']
    assert [m['role'] for m in _said(sent, ASKED) + _said(sent, SHOWN)] == [
        'assistant', 'assistant']
    # Once each, in the order they were said, with the yes last.
    contents = [str(m.get('content')) for m in sent]
    order = [next(i for i, c in enumerate(contents) if text in c)
             for text in (REQUEST, ASKED, NAME, SHOWN)]
    assert order == sorted(order)
    assert all(len(_said(sent, text)) == 1 for text in (REQUEST, ASKED, NAME, SHOWN))
    assert contents[-1] == 'yes'


def test_a_turn_saved_reply_first_is_read_back_in_the_order_it_was_said(writer):
    """/chat saves a turn's two rows as two jobs on the chat-row pool, so the
    reply can take the lower id: 54 of 200 turns on the real writer (review
    rv_e109, 17 Dec 2026).  Read back, each answer still follows the question
    it answered, and the request the build began with is still the writer's
    first message, the one its trim keeps as the task."""
    writer.turn(REQUEST, QUESTION, ASKED, reply_first=True)
    writer.turn(NAME, REVIEW, SHOWN, reply_first=True)
    writer.restart()

    writer.gather('yes', NEXT)

    contents = [str(m.get('content')) for m in writer.calls[-1]]
    order = [next(i for i, c in enumerate(contents) if text in c)
             for text in (REQUEST, ASKED, NAME, SHOWN)]
    assert order == sorted(order), 'a reply was read back before the words it answered'
    from hartos import gather_agentdetails
    assistant, proxy = gather_agentdetails.user_agents[writer.key]
    assert assistant.chat_messages[proxy][0]['content'] == REQUEST, (
        "the writer's first message is not the request the build began with")


def test_the_builder_reads_back_its_own_turns_in_its_reply_shape(writer):
    """Its rules ask for JSON replies only, so a turn read back is one: the
    text the person read, as the question it asked."""
    writer.turn(REQUEST, QUESTION, ASKED)
    writer.restart()

    writer.gather(NAME, REVIEW)

    (asked,) = _said(writer.calls[-1], ASKED)
    assert json.loads(asked['content']) == {'status': 'pending', 'question': ASKED}


def test_only_this_persons_rows_of_this_agent_are_read_back(writer):
    writer.rows.persist(PERSON, 'user', 'a turn with another agent',
                        prompt_id=OTHER_AGENT, request_id='o1', channel_type='chat')
    writer.rows.persist(OTHER_PERSON, 'user', 'another person, the same agent',
                        prompt_id=AGENT, request_id='o2', channel_type='chat')
    writer.turn(REQUEST, QUESTION, ASKED)
    writer.restart()

    writer.gather(NAME, REVIEW)

    sent = writer.calls[-1]
    assert _said(sent, REQUEST)
    assert not _said(sent, 'a turn with another agent')
    assert not _said(sent, 'another person, the same agent')


def test_a_failed_turn_reads_back_as_memory_keeps_it(writer):
    """A failed send is taken back from the writer's memory and the person's
    words stay (get_agent_response); the failure sentence the person read is
    not read back as the builder's own words."""
    from core.agent_tools import user_facing_error
    failed = user_facing_error(RuntimeError('the model answered 429'))
    writer.rows.persist(PERSON, 'user', REQUEST, prompt_id=AGENT, request_id='f1',
                        channel_type='chat')
    writer.rows.persist(PERSON, 'assistant', failed, prompt_id=AGENT, request_id='f1',
                        channel_type='chat')

    writer.gather(NAME, QUESTION)

    sent = writer.calls[-1]
    assert [m['role'] for m in _said(sent, REQUEST)] == ['user']
    assert not _said(sent, failed)


def test_without_a_restart_nothing_is_read_back_twice(writer):
    writer.turn(REQUEST, QUESTION, ASKED)
    from hartos import gather_agentdetails
    first = gather_agentdetails.user_agents[writer.key]

    writer.turn(NAME, REVIEW, SHOWN)

    assert gather_agentdetails.user_agents[writer.key] is first
    assert len(_said(writer.calls[-1], REQUEST)) == 1
    assert len(_said(writer.calls[-1], ASKED)) == 1


def test_an_autonomous_writer_reads_nothing_back(writer):
    writer.rows.persist(PERSON, 'user', REQUEST, prompt_id=AGENT, request_id='a1',
                        channel_type='chat')
    writer.rows.persist(PERSON, 'assistant', ASKED, prompt_id=AGENT, request_id='a1',
                        channel_type='chat')

    writer.gather('Plan a reel of my clips',
                  '{"status": "completed", "flows": []} TERMINATE', autonomous=True)

    assert not _said(writer.calls[0], ASKED)


def test_the_chat_row_reader_takes_one_agents_rows(table):
    table.persist(PERSON, 'user', REQUEST, prompt_id=AGENT, request_id='r1')
    table.persist(PERSON, 'user', 'a turn with another agent', prompt_id=OTHER_AGENT,
                  request_id='r2')

    rows = table.pull_since(PERSON, prompt_id=AGENT)

    assert [r['content'] for r in rows] == [REQUEST]
    assert [r['content'] for r in table.pull_since(PERSON)] == [
        REQUEST, 'a turn with another agent']


def test_a_conversation_reads_each_turns_words_before_its_reply(table):
    """The store saves a turn's two rows as two jobs on its pool
    (persist_and_publish_async), so the reply can take the lower id.  Its
    conversation reader gives each turn's words before its reply; the cursor
    reader keeps the id order the devices sync by."""
    table.persist(PERSON, 'assistant', ASKED, prompt_id=AGENT, request_id='t1')
    table.persist(PERSON, 'user', REQUEST, prompt_id=AGENT, request_id='t1')
    table.persist(PERSON, 'user', NAME, prompt_id=AGENT, request_id='t2')
    table.persist(PERSON, 'assistant', SHOWN, prompt_id=AGENT, request_id='t2')

    said = [r['content'] for r in table.pull_conversation(PERSON, AGENT)]

    assert said == [REQUEST, ASKED, NAME, SHOWN]
    assert [r['content'] for r in table.pull_since(PERSON, prompt_id=AGENT)] == [
        ASKED, REQUEST, NAME, SHOWN]


def test_a_conversation_never_moves_a_row_out_of_its_turn(table):
    """Only a reply saved just before its own turn's words moves, by one
    place.  A reply never passes another turn's words or a row with no
    request_id, and a message the page sent twice under one request_id
    (measured 19 Oct: one request_id arrived 11 times) keeps its order."""
    rows = [('assistant', 'a reply whose words were never saved', 'r0'),
            ('user', 'words 1', 'r1'), ('assistant', 'reply 1', 'r1'),
            ('assistant', 'a reply with no request_id', None),
            ('user', 'words with no request_id', None),
            ('user', 'sent twice', 'r4'), ('assistant', 'first answer', 'r4'),
            ('user', 'sent twice', 'r4'), ('assistant', 'second answer', 'r4')]
    for role, text, rid in rows:
        table.persist(PERSON, role, text, prompt_id=AGENT, request_id=rid)

    said = [r['content'] for r in table.pull_conversation(PERSON, AGENT)]

    assert said == [text for _role, text, _rid in rows]
