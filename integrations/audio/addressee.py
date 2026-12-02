"""Readers of a turn's conversation context: the question its agent still
waits on from the person, the name the agent says it has, the last lines of
its chat with the person (and apart from them the lines its mic overheard
before), and the voice window.

Their consumer is the speaker-turns hint (D:\\claude_scratch\\66e67cad\\
design_1201\\speaker_turns_live.md, S5: "the hint comes from the
conversation's context, never a word list"), which builds its hint from what
these already gather, through these same readers.  The last line the agent
said, and how long ago, is the newest 'assistant' row of _recent_turns.

They used to feed the open mic's "is this for me?" judge (decide_open_mic_
turn, its patient second look, and record_heard, which wrote a final the
judge called room talk as a "heard" row).  The judge is gone: agreed with the
owner 2026-11-30 19:34 IST, and owner 2026-12-01 "i still see Heard - not for
me, i thought we already removed as per yesterday's discussion".  Every final
the page's open mic sends is now a turn of that person's session, handled as
a typed message is (hart_intelligence_entry._admit_chat_turn).  Heard rows
written before stay on record, and every reader that feeds an agent or a
device still skips them (chat_messages.not_heard).
"""
from __future__ import annotations

import logging
from typing import List, Optional, Tuple

# The role and channel of the "heard" rows written before the judge was
# removed: still on record, never the person's turn (_recent_turns lists them
# apart from the chat's own turns).
from integrations.social.chat_messages import HEARD_CHANNEL, HEARD_ROLE  # noqa: F401

logger = logging.getLogger(__name__)

# How many of this chat's last turns, and apart from them how many of its
# last overheard lines, _recent_turns reads.  Context for a model, never a
# decision.
RECENT_TURNS = 6

# The app's name for its AI (owner 2026-11-25: "Nunba is like the name for the
# AI").  _agent_name returns None for a turn with no agent of its own, which
# is Nunba.
ASSISTANT_NAME = 'Nunba'


def _open_ask_for(user_id, prompt_id) -> Optional[str]:
    """The words of the turn's agent's newest ask still open for ``user_id``
    (person_ask.open_ask_ids: its own asks of the person's turns, never
    another agent's or background work's; read through person_ask.read_ask),
    '' for an open ask with no words, None when none is open.  The words are
    the card's title and its reason, which the card keeps under
    'description' (person_ask.ask)."""
    from integrations.agent_engine import person_ask
    ids = person_ask.open_ask_ids(user_id, prompt_id)
    if not ids:
        return None
    card, status = person_ask.read_ask(ids[-1], user_id)
    if status != 200:
        return None
    title = str(card.get('title') or '').strip()
    reason = str(card.get('description') or '').strip()
    if title and reason:
        return f"{title}{' ' if title[-1] in '.?!:' else ': '}{reason}"
    return title or reason


def open_question(user_id, prompt_id) -> Optional[str]:
    """The question the turn's agent still waits on from ``user_id``: its
    newest open card (_open_ask_for), else the question its running step
    sent (lifecycle_hooks.conversation_open_question: a send that asked,
    "Say ball", opens no card), '' for one without words, None when neither.
    A reader that fails is no evidence, never a crash."""
    try:
        card = _open_ask_for(user_id, prompt_id)
    except Exception:  # noqa: BLE001
        logger.debug('open question: open ask not read', exc_info=True)
        card = None
    if card is not None or not user_id or prompt_id in (None, ''):
        return card
    try:
        from hartos.lifecycle_hooks import conversation_open_question
        return conversation_open_question(f'{user_id}_{prompt_id}')
    except Exception:  # noqa: BLE001
        logger.warning("open question: the conversation's open question not read",
                       exc_info=True)
        return None


def _agent_name(prompt_id) -> Optional[str]:
    """The name the turn's agent says it has, or None for a turn with no
    agent of its own (no prompts/<prompt_id>.json).  The one name rule
    (core.agent_personality.spoken_name) on the inputs the agent's prompt
    reads (hartos.agent_identity.build_identity_prompt): its saved
    personality, else its config's, with its config's name and its id."""
    from core.cache_loaders import load_agent_config
    config = load_agent_config(prompt_id) if prompt_id not in (None, '') else None
    if not isinstance(config, dict):
        return None
    from core.agent_personality import load_personality, spoken_name
    aid = str(prompt_id)   # load_agent_config refused an id unsafe as a file name
    who = load_personality(aid)
    if who is None:
        personality = config.get('personality')
        who = dict(personality) if isinstance(personality, dict) else {}
        who.setdefault('agent_name', config.get('agent_name', ''))
    return spoken_name(who, config.get('name', ''), aid)


def _epoch(created) -> Optional[float]:
    if created is None:
        return None
    if created.tzinfo is None:
        # Stored by func.now() on SQLite: UTC without a zone.
        import calendar
        return calendar.timegm(created.timetuple()) + created.microsecond / 1e6
    return created.timestamp()


def _recent_turns(user_id, prompt_id) -> List[Tuple[str, str, Optional[float]]]:
    """[(role, text, epoch seconds)] of the turn's agent's chat with
    ``user_id`` (its rows carry the agent's prompt_id; a turn with no agent,
    the rows with none), oldest first: its last RECENT_TURNS turns, and
    apart from them its last RECENT_TURNS overheard lines under HEARD_ROLE,
    so old room talk never pushes the agent's own last line out (integrations
    .social.chat_messages' model accessor, the one that serves the chat
    feed)."""
    from integrations.social.chat_messages import _models, heard, not_heard
    get_db, ConversationEntry = _models()
    db = get_db()
    try:
        chat = db.query(ConversationEntry).filter(
            ConversationEntry.user_id == str(user_id),
            ConversationEntry.prompt_id == str(prompt_id)
            if prompt_id not in (None, '') else ConversationEntry.prompt_id.is_(None))
        rows = []
        for kind in (not_heard, heard):
            rows += (chat.filter(kind(ConversationEntry))
                     .order_by(ConversationEntry.id.desc())
                     .limit(RECENT_TURNS).all())
        return [(HEARD_ROLE if r.channel_type == HEARD_CHANNEL else str(r.role or ''),
                 str(r.content or ''), _epoch(r.created_at))
                for r in sorted(rows, key=lambda r: r.id)]
    finally:
        try:
            db.close()
        except Exception:  # noqa: BLE001
            pass


def context_hint(user_id) -> str:
    """The conversation an open-mic final belongs to, as Whisper's hint for
    its decode (design_1201 speaker_turns_live.md S5: "the hint comes from
    the conversation's context, never a word list"): the question the
    person's agent still waits on, the agent's name, then the last lines of
    its chat with the person, newest first.  faster-whisper keeps the first
    223 tokens of a hint (max_length // 2 - 1), so what it drops of a long
    one is the oldest.  The agent is the one the person's own latest turn
    was with (phonetic_tool.current_turn); with no such turn on record in
    the session window there is no conversation to give, and nothing is
    read.  Overheard lines are not the conversation.  '' when there is none
    to give.  Never raises: a hint, never a gate."""
    try:
        from integrations.service_tools.phonetic_tool import current_turn
        turn = str(current_turn(user_id) or '')
        if '_' not in turn:
            return ''
        prompt_id = turn.rsplit('_', 1)[1]
        lines = [text.strip() for role, text, _at in reversed(_recent_turns(user_id, prompt_id))
                 if role != HEARD_ROLE and text.strip()]
        question = (open_question(user_id, prompt_id) or '').strip()
        if not lines and not question:
            return ''
        return ' '.join(([question] if question else [])
                        + [_agent_name(prompt_id) or ASSISTANT_NAME] + lines)
    except Exception:  # noqa: BLE001
        logger.warning('context hint: the conversation was not read', exc_info=True)
        return ''


def _voice_hint(user_id) -> str:
    """Which voice said what on this person's device lately (integrations
    .audio.voiceprint.voice_window, the window the REUSE turn already reads),
    or ''.  A hint for a model, never a gate."""
    from integrations.audio.voiceprint import voice_window
    return voice_window(str(user_id))
