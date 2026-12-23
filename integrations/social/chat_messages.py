"""Chat-sync service — canonical writer + cursor-pull reader for
cross-device chat mirroring (U1-U9 workstream, task #389).

Design principles (CLAUDE.md Gates):
  * Gate 2 (DRY): extends the existing ``ConversationEntry`` table —
    does NOT introduce a parallel ChatMessage model.  Every chat turn
    (/chat hot path, channel adapters, LangChain prep_outputs) already
    lands here; this module gives it a stable API + cursor-pull +
    WAMP publish in one place.
  * Gate 3 (SRP):
      - ``persist(...)`` writes one row (per role) and returns the row.
      - ``pull_since(...)`` reads rows since a cursor, capped by row- +
        byte-budget from ``core.constants.CHAT_CURSOR_PULL_MAX_*``.
      - ``publish_new(...)`` fires the chat.new WAMP event (synchronous
        call — ``publish_async`` already routes its HTTP leg through
        its own executor, so the MessageBus hand-off is O(1)).
      - ``persist_and_publish_async(...)`` submits both to a module
        executor so callers on the chat hot path incur no latency.
    NO I/O mixing; the HTTP handler in Nunba's main.py stays pure glue.
  * Gate 4 (no parallel paths): ONE persistence helper — this one.
    ``world_model_bridge._persist_to_conversation_entry`` is preserved
    for now (other call sites), but new writes go through here.
  * Gate 8 (security): ``user_id`` is attacker-controllable via body;
    the HTTP gate (Nunba main.py) confirms JWT→user_id BEFORE calling
    ``persist`` / ``pull_since``.  This module trusts its inputs.
    Dedup-on-msg_id verifies user_id matches before returning — a
    cross-user msg_id collision (astronomically unlikely) would NOT
    leak the other user's row.

Public API
----------
    persist(user_id, role, content, *, msg_id=None, agent_id=None,
            prompt_id=None, request_id=None, device_id=None,
            lang=None, attachments=None, channel_type='chat') -> dict|None
        Insert one ConversationEntry; return the ``to_dict()`` of the
        inserted row or None on failure.

    pull_since(user_id, since_id=0, *, limit=None, channel_type=None,
               agent_id=None, prompt_id=None) -> list[dict]
        Cursor pull.

    pull_conversation(user_id, prompt_id) -> list[dict]
        One person's conversation with one agent, in the order it was
        said: each turn's words before its reply.

    publish_new(row_dict) -> None
        Synchronous (but internally fast) WAMP publish.

    persist_and_publish_async(...) -> None
        Fire-and-forget.  Submits persist+publish to a module executor.

    record_question_outcome(user_id, ask_id, outcome) -> bool
        How an agent's question (person_ask) ended, on its saved message.

    keep_persons_words(environ, words, request_id, **kind) -> None
    take_persons_words(environ) -> str
        The person's side of a /chat turn: kept on the request when the
        message is the person's own, taken once by the reply exit that
        saves both rows.

    keep_joined_words(environ, request, words) -> None
    take_joined_words(environ) -> list[dict]
        The same for messages that joined the turn while it ran.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

logger = logging.getLogger(__name__)

# Lazy module cache — keep this file import-cheap so tests that only
# exercise ``_generate_msg_id`` don't need SQLAlchemy on the path.
_MODELS_CACHE: dict[str, Any] = {}
_CACHE_LOCK = threading.Lock()

# Module-level executor for persist-and-publish off the hot path.  Bound
# small (2 workers) — we are not CPU-bound here; the bottleneck is a DB
# round-trip.  max_workers>1 lets a slow write (network hiccup to a
# regional MySQL) not block the next turn's persist.  Thread-name prefix
# so it shows up distinctly in ``core.diag`` thread-dump output.
_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix='chat-sync')


def _models():
    """Return ``(get_db, ConversationEntry)`` — cached on first call.

    Raises ImportError if HARTOS social models can't be loaded, in which
    case the caller should degrade (skip the write, do NOT crash).
    """
    if 'get_db' in _MODELS_CACHE:
        return _MODELS_CACHE['get_db'], _MODELS_CACHE['ConversationEntry']
    with _CACHE_LOCK:
        if 'get_db' in _MODELS_CACHE:
            return _MODELS_CACHE['get_db'], _MODELS_CACHE['ConversationEntry']
        from integrations.social.models import ConversationEntry, get_db
        _MODELS_CACHE['get_db'] = get_db
        _MODELS_CACHE['ConversationEntry'] = ConversationEntry
    return _MODELS_CACHE['get_db'], _MODELS_CACHE['ConversationEntry']


def _generate_msg_id() -> str:
    """ULID-like 16-char hex id.

    48 bits of milliseconds (12 hex chars) + 16 bits random (4 hex).
    Sortable by embedding time first — not cryptographically secure,
    collision-resistant enough for per-user dedup.  For busy multi-user
    servers, clients should supply their own msg_id; this is a fallback.
    """
    ms = int(time.time() * 1000) & 0xFFFFFFFFFFFF  # 48-bit cap
    rnd = int.from_bytes(os.urandom(2), 'big')
    return f"{ms:012x}{rnd:04x}"


# Public alias so other fan-out paths (realtime.py post/comment/
# notification events) can stamp the same shape of idempotency key
# without re-implementing the generator.  Single source of truth.
make_msg_id = _generate_msg_id


# Words the always-on mic heard that the open mic's judge called not said to
# the agent, written by its record_heard until the judge was removed (agreed
# with the owner 2026-11-30 19:34 IST, owner 2026-12-01).  Nothing writes
# them now; the rows written before stay on record, but never as the
# person's turn: they have their
# own role, so no reader takes them for what the person said to the agent,
# and every reader that feeds an agent or a device (the agent's history tool,
# pull_since, the unified inbox) skips them with not_heard() unless it asks
# for HEARD_CHANNEL.  Review of 4e58dddcb: written as role 'user', "my PIN is
# 4471, do not tell the kid" came back from the agent's get_chat_history
# tool as the person's words.  Rows written before HEARD_ROLE carry role
# 'user' on HEARD_CHANNEL, so a row is heard by either.
HEARD_ROLE = 'heard'
HEARD_CHANNEL = 'open_mic_heard'


def heard(model):
    """SQL condition on ``model`` (ConversationEntry): the row holds words
    the open mic overheard (HEARD_ROLE, or HEARD_CHANNEL on older rows)."""
    from sqlalchemy import or_
    return or_(model.role == HEARD_ROLE, model.channel_type == HEARD_CHANNEL)


def not_heard(model):
    """SQL condition every reader that feeds an agent or a device puts on
    its ConversationEntry query, unless it asks for heard speech: the row is
    not heard().  Both columns are NOT NULL, so the negation keeps every
    other row."""
    return ~heard(model)


def _payload_bytes(obj: Any) -> int:
    """Cheap JSON-encoded size estimate for the byte cap in pull_since."""
    try:
        return len(json.dumps(obj, separators=(',', ':'), default=str))
    except Exception:  # noqa: BLE001
        return 0


def persist(
    user_id: str,
    role: str,
    content: str,
    *,
    msg_id: str | None = None,
    agent_id: str | None = None,
    prompt_id: str | None = None,
    request_id: str | None = None,
    device_id: str | None = None,
    lang: str | None = None,
    attachments: list[dict] | None = None,
    channel_type: str = 'chat',
) -> dict | None:
    """Insert one ConversationEntry.  Returns the row dict or None.

    Deduplication: if ``msg_id`` already exists for THIS user, the
    existing row is returned without a second insert.  Across users a
    msg_id collision (astronomically unlikely with 64 bits of entropy)
    is refused — we do not return another user's data.

    Identity provenance (per
    ``memory/feedback_unification_reuse_contract.md`` F1):
        For agent-authored entries (``role='assistant'``), populate:
          * ``agent_id``      → the agent's prompt_id (top-level column,
                                already supported)
          * ``attachments``   → include
                                ``{'kind': 'agent_provenance',
                                   'agent_id': '<prompt_id>',
                                   'bound_to': '<owner_user_id>'}``
        This lets receiving platforms render trust badges
        ("verified by Alice") and audit logs attribute agent actions
        to the human who owns the agent — without any new column,
        new transport, or new persist call.  Single canonical writer
        contract: every agent-authored persist goes through here.
    """
    if not user_id or not role or not content:
        return None
    if role not in ('user', 'assistant', 'system', HEARD_ROLE):
        logger.debug("chat_messages.persist: invalid role %r", role)
        return None

    msg_id = msg_id or _generate_msg_id()
    try:
        get_db, ConversationEntry = _models()
    except ImportError:
        logger.debug("chat_messages.persist: social models unavailable")
        return None

    db = None
    try:
        db = get_db()
        existing = db.query(ConversationEntry).filter(
            ConversationEntry.msg_id == msg_id
        ).first()
        if existing is not None:
            if str(existing.user_id) != str(user_id):
                # Cross-user msg_id collision: refuse rather than leak
                # the other user's row.  Caller retries with a new id.
                logger.warning(
                    "chat_messages.persist: msg_id %r cross-user collision "
                    "(owner=%r, caller=%r); refusing",
                    msg_id, existing.user_id, user_id,
                )
                return None
            return existing.to_dict()

        entry = ConversationEntry(
            user_id=str(user_id),
            channel_type=channel_type,
            role=role,
            content=content[:10000],
            agent_id=agent_id,
            prompt_id=prompt_id,
            msg_id=msg_id,
            request_id=request_id,
            device_id=device_id,
            lang=lang,
            attachments=attachments,
        )
        db.add(entry)
        db.commit()
        db.refresh(entry)
        return entry.to_dict()
    except Exception as e:  # noqa: BLE001
        logger.debug("chat_messages.persist failed: %s", e)
        if db is not None:
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
        return None
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass


def pull_since(
    user_id: str,
    since_id: int = 0,
    *,
    limit: int | None = None,
    channel_type: str | None = None,
    agent_id: str | None = None,
    prompt_id: str | None = None,
) -> list[dict]:
    """Return ConversationEntry rows with ``id > since_id`` for this user.

    Ordered by id ASC (monotonic cursor).  Truncated at the row budget
    AND the byte budget — whichever fires first.  Always returns at
    least one row if matches exist and the first row is smaller than
    the byte cap.  Empty list on error or nothing-new.

    Words the open mic overheard (heard()) are another device's chat
    only when ``channel_type`` asks for HEARD_CHANNEL; otherwise skipped.

    ``prompt_id`` keeps one agent's turns: /chat's reply exit saves both
    rows of a turn under the agent's prompt_id, and leaves agent_id empty
    (hart_intelligence_entry._chat_reply).  The plan writer reads its
    conversation back through pull_conversation (hartos.gather_agentdetails,
    F1).
    """
    try:
        from core.constants import (
            CHAT_CURSOR_PULL_MAX_BYTES,
            CHAT_CURSOR_PULL_MAX_ROWS,
        )
    except ImportError:
        CHAT_CURSOR_PULL_MAX_ROWS = 500
        CHAT_CURSOR_PULL_MAX_BYTES = 2 * 1024 * 1024

    try:
        lim = int(limit) if limit is not None else CHAT_CURSOR_PULL_MAX_ROWS
    except (TypeError, ValueError):
        lim = CHAT_CURSOR_PULL_MAX_ROWS
    row_cap = min(max(1, lim), CHAT_CURSOR_PULL_MAX_ROWS)

    try:
        since = int(since_id or 0)
    except (TypeError, ValueError):
        since = 0
    if since < 0:
        since = 0

    if not user_id:
        return []

    try:
        get_db, ConversationEntry = _models()
    except ImportError:
        return []

    db = None
    try:
        db = get_db()
        q = db.query(ConversationEntry).filter(
            ConversationEntry.user_id == str(user_id),
            ConversationEntry.id > since,
        )
        if channel_type:
            q = q.filter(ConversationEntry.channel_type == channel_type)
        if channel_type != HEARD_CHANNEL:
            q = q.filter(not_heard(ConversationEntry))
        if agent_id:
            q = q.filter(ConversationEntry.agent_id == agent_id)
        if prompt_id:
            q = q.filter(ConversationEntry.prompt_id == str(prompt_id))
        q = q.order_by(ConversationEntry.id.asc()).limit(row_cap)

        out: list[dict] = []
        running = 0
        for row in q.all():
            d = row.to_dict()
            # Back-fill msg_id for legacy rows written before v38 so
            # clients can dedup safely.  Uses ``legacy-<seq>`` — never
            # collides with a real 16-char hex msg_id.  Not written
            # back to DB — pulled-dict-only.
            if not d.get('msg_id'):
                d['msg_id'] = f"legacy-{d['id']}"
            size = _payload_bytes(d)
            if out and running + size > CHAT_CURSOR_PULL_MAX_BYTES:
                break
            out.append(d)
            running += size
        return out
    except Exception as e:  # noqa: BLE001
        logger.debug("chat_messages.pull_since failed: %s", e)
        return []
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass


def _words_before_their_reply(rows: list[dict]) -> list[dict]:
    """``rows`` with each turn's words before its reply.

    A turn is a request_id, the column that pairs its two rows.  /chat's
    reply exit gives them to _EXECUTOR as two jobs
    (persist_and_publish_async), so the reply can take the lower id: 54 of
    200 turns on the real writer (review rv_e109, 17 Dec 2026).  Two
    neighbouring rows of one request_id, a person's words and a reply, are
    one turn: words first, and the pair is passed, so a request_id sent
    twice ([words, reply, words, reply]) keeps its order.  Every other row
    stays where it is: a row moves one place at most, never past another
    turn's row or a row with no request_id.  O(n) time, one copy of the
    list."""
    said = list(rows)
    i = 0
    while i + 1 < len(said):
        first, second = said[i], said[i + 1]
        turn = first.get('request_id')
        if (turn and turn == second.get('request_id')
                and {first.get('role'), second.get('role')} == {'user', 'assistant'}):
            if first.get('role') == 'assistant':
                said[i], said[i + 1] = second, first
            i += 2
        else:
            i += 1
    return said


def pull_conversation(user_id: str, prompt_id: str | int) -> list[dict]:
    """One person's conversation with one agent (``prompt_id``), in the
    order it was said: pull_since's rows for that agent, each turn's words
    before its reply (_words_before_their_reply).  pull_since keeps the id
    order, the cursor the devices sync by.  The same caps
    (CHAT_CURSOR_PULL_MAX_ROWS 500, CHAT_CURSOR_PULL_MAX_BYTES 2 MB) and the
    same empty list on a failure."""
    return _words_before_their_reply(pull_since(user_id, prompt_id=prompt_id))


def publish_new(row_dict: dict) -> None:
    """Publish chat.new for a freshly-persisted row.

    Routes through ``core.peer_link.message_bus`` — that handles LOCAL
    in-memory delivery synchronously (microseconds) and fans out to
    PeerLink + Crossbar asynchronously via its own executor.  We import
    the bus module here rather than pulling ``hart_intelligence_entry``
    because the latter has a heavy langchain/torch import chain that
    is inappropriate for a synchronous hot-path helper and also breaks
    unit tests that don't have GPU-grade memory available.  Safe to
    call on the hot path.
    """
    if not row_dict or not row_dict.get('user_id'):
        return
    try:
        from core.peer_link.message_bus import get_message_bus
    except ImportError:
        logger.debug("chat_messages.publish_new: message_bus unavailable")
        return
    try:
        bus = get_message_bus()
        # The bus topic, addressed to the row's user: the SSE leg routes it
        # to that user's streams only, and the Crossbar leg maps it to
        # CHAT_TOPIC_NEW.<user_id> (TOPIC_MAP['chat.new']).  The raw URI
        # with no user went to every user's stream and to no WAMP topic.
        bus.publish('chat.new', row_dict, user_id=str(row_dict['user_id']))
    except Exception as e:  # noqa: BLE001
        logger.debug("chat_messages.publish_new failed for user %s: %s",
                     row_dict.get('user_id'), e)


def record_question_outcome(user_id: str, ask_id: str, outcome: str) -> bool:
    """Write how an agent's question ended on its saved chat message.

    person_ask.ask saves a question as the asking agent's message: the row
    of ``user_id`` whose msg_id is the ask id, with one ``agent_ask``
    attachment (``{'kind', 'ask_id', 'card'}``).  That attachment gains
    ``outcome`` ('answered', 'answered_in_chat', 'dismissed', 'expired',
    'build_finished'), so a client reading the chat's history shows the
    question closed (design_1125 A).  The list is assigned anew, never
    changed in place: a JSON column changed in place is never saved.

    True when written; False when the ask has no saved message (an ask with
    no agent has none) or the write failed (logged).  Never raises.
    """
    if not user_id or not ask_id or not outcome:
        return False
    db = None
    try:
        get_db, ConversationEntry = _models()
        db = get_db()
        row = db.query(ConversationEntry).filter(
            ConversationEntry.msg_id == str(ask_id),
            ConversationEntry.user_id == str(user_id),
        ).first()
        kept = list(row.attachments or []) if row is not None else []
        if not any(isinstance(a, dict) and a.get('kind') == 'agent_ask'
                   and a.get('ask_id') == str(ask_id) for a in kept):
            return False
        row.attachments = [
            dict(a, outcome=outcome)
            if isinstance(a, dict) and a.get('kind') == 'agent_ask'
            and a.get('ask_id') == str(ask_id) else a
            for a in kept]
        db.commit()
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("chat_messages.record_question_outcome: question %s of user %s "
                       "not marked %s: %s", ask_id, user_id, outcome, e)
        if db is not None:
            try:
                db.rollback()
            except Exception as rollback_err:  # noqa: BLE001
                logger.debug("question outcome: rollback failed: %s", rollback_err)
        return False
    finally:
        if db is not None:
            try:
                db.close()
            except Exception as close_err:  # noqa: BLE001
                logger.debug("question outcome: db close failed: %s", close_err)


def persist_and_publish_async(
    user_id: str,
    role: str,
    content: str,
    *,
    before: list[dict] | tuple = (),
    **kwargs: Any,
) -> None:
    """Fire-and-forget persist + publish.  Safe on the chat hot path.

    ``before``: rows (persist's own arguments) saved ahead of this one by the
    same job, so the store keeps their order; two jobs may finish in either.

    Submits to a bounded module executor; the caller returns immediately
    with no DB or WAMP latency.  On executor saturation the submit
    itself could block — but max_workers=2 is only saturated when two
    previous persists are stuck, which is already a symptom of DB
    trouble; we deliberately let backpressure surface there rather
    than queue unbounded.
    """
    def _run() -> None:
        for one in (*before, dict(kwargs, user_id=user_id, role=role,
                                  content=content)):
            row = persist(one.pop('user_id'), one.pop('role'),
                          one.pop('content'), **one)
            if row:
                publish_new(row)

    try:
        _EXECUTOR.submit(_run)
    except RuntimeError as e:
        # Executor shut down (interpreter exit).  Fall back to inline.
        logger.debug("chat_messages.persist_and_publish_async: executor "
                     "unavailable (%s); running inline", e)
        try:
            _run()
        except Exception:  # noqa: BLE001
            pass


def persist_external_room_event(
    user_id: str,
    platform: str,
    room_id: str,
    sender_id: str,
    text: str,
    *,
    kind: str = 'external_room_msg',
    timestamp: float | None = None,
    role: str | None = None,
    msg_id: str | None = None,
    lang: str | None = None,
    extra: dict | None = None,
) -> None:
    """Canonical SINGLE-WRITER for cross-channel external-room events
    (UNIF-G3).  Channel adapters and the agent_voice_bridge worker MUST
    call this when an inbound message arrives from an external room
    (Discord channel msg, Slack channel msg, voice transcript segment,
    Matrix room post, Telegram super-group msg, WhatsApp group msg, etc.).

    Why a thin wrapper around ``persist_and_publish_async`` rather than
    each adapter calling that directly: this is the ONE place that
    encodes the canonical (platform, room_id, sender, ts, kind) shape
    into the existing ``ConversationEntry`` columns
    (``channel_type``, ``request_id``, ``device_id``, ``attachments``).
    A new adapter wires up cross-channel ingest by importing this one
    helper — no per-adapter copy of the field-mapping logic.

    Field mapping into the canonical ``ConversationEntry``:
      - ``channel_type`` ← ``f"{platform}:{room_id}"`` (composite — both
        platform AND room are addressable in the recall surface)
      - ``request_id``   ← ``room_id`` (groups all events from the same
        room for thread-style recall)
      - ``device_id``    ← ``f"adapter:{platform}"`` (tells the chat-sync
        consumer this came from an external adapter, not a local device)
      - ``role``         ← caller-specified or auto-derived from sender
                            (matches the agent's own user_id → role='assistant',
                            else role='user')
      - ``content``      ← the raw text of the external event
      - ``attachments``  ← ``[{kind, platform, room_id, author, t}]``
                            for full provenance recall

    Voice transcript segments use ``kind='transcript_segment'`` (with
    ``extra={'t0', 't1', 'speaker'}``) — the agent_voice_bridge worker
    pipes whisper_tool's streaming WebSocket output through here.

    Per ``feedback_test_what_we_ship.md`` — this helper has unit tests
    in ``tests/unit/test_chat_messages_external.py``.

    Best-effort: never raises out of the hot path.
    """
    if not user_id or not platform or not room_id or not text:
        logger.debug(
            "chat_messages.persist_external_room_event: skipping "
            "(missing required field): platform=%r room=%r sender=%r",
            platform, room_id, sender_id)
        return

    # Auto-derive role: anything from "the agent itself" is 'assistant';
    # everything else is 'user'.  Caller can override.
    if role is None:
        # Heuristic: sender id of the form "agent:..." or matching the
        # owner's agent identity → assistant.  Default to 'user'.
        role = 'assistant' if str(sender_id or '').startswith('agent:') else 'user'

    attachment = {
        'kind': kind,
        'platform': platform,
        'room_id': room_id,
        'author': sender_id,
    }
    if timestamp is not None:
        attachment['t'] = timestamp
    if extra:
        # Merge caller-supplied per-kind metadata (e.g. transcript
        # segment t0/t1/speaker) — keep adapter-specific keys out of
        # the canonical attachment shape.
        for k, v in extra.items():
            if k not in attachment:
                attachment[k] = v

    persist_and_publish_async(
        user_id,
        role,
        text,
        msg_id=msg_id,
        request_id=room_id,
        device_id=f'adapter:{platform}',
        lang=lang,
        attachments=[attachment],
        channel_type=f'{platform}:{room_id}',
    )


# The person's side of a /chat turn (#302b).  /chat's one reply exit
# (hart_intelligence_entry._chat_reply) saves both rows of a turn, but most
# of its callers hand it no words: a saved agent's turn saved its reply and
# not what the person said.  /chat keeps the words on the request, in the
# request's WSGI environ, so they live and die with that one request; the
# reply exit takes them once.
PERSONS_WORDS = 'hartos.persons_words'
#: The messages that joined the turn while it ran, saved after its own words.
JOINED_WORDS = 'hartos.joined_words'


def is_persons_own_message(request_id, *, channel_context=None, probe=False,
                           intermediate=False, channel_type=None) -> bool:
    """True when a /chat message is words a person wrote in an app to the
    agent, so this module saves them as the person's row of the turn.

    False for words that are not the person's or that their own door saved:
    a background goal (dispatch.is_genuine_user_request), another agent's ask
    or a channel's message (``channel_context``; the channel saved it), a
    probe, an intermediate call, and a thread other than 'chat', such as an
    interview, whose prompt is its own wrapped question.  O(1).
    """
    if channel_context or probe or intermediate:
        return False
    if (channel_type or 'chat') != 'chat':
        return False
    # Imported here: this module stays import-cheap (see _models).
    from integrations.agent_engine.dispatch import is_genuine_user_request
    return is_genuine_user_request(request_id)


def keep_persons_words(environ, words, request_id, **kind) -> None:
    """Keep ``words`` on the request (``environ``) for the reply exit when
    is_persons_own_message(request_id, **kind) holds.  The words are the
    prompt as /chat's input gates left it (guardrail, secret redactor)."""
    if words and is_persons_own_message(request_id, **kind):
        environ[PERSONS_WORDS] = words


def keep_joined_words(environ, request: dict, words: str) -> None:
    """Keep ``words`` of ``request``, a message kept while its conversation
    was busy (hart_intelligence_entry._kept_request) that this running turn
    then read (hartos.helper.joins_kept_words), on the running request
    (``environ``): /chat answered it with no words, so it has no reply exit
    of its own.  The same rule as keep_persons_words; its body names whose it
    is (/chat put the verified user id there before keeping it), its agent
    and its device."""
    body = request['body']
    if is_persons_own_message(
            request['request_id'], channel_context=body.get('channel_context'),
            probe=body.get('probe', False),
            intermediate=body.get('intermediate', False),
            channel_type=body.get('channel_type')):
        environ.setdefault(JOINED_WORDS, []).append({
            'user_id': str(body['user_id']), 'role': 'user', 'content': words,
            'prompt_id': body.get('prompt_id'),
            'request_id': str(request['request_id']),
            'device_id': body.get('device_id'),
            'lang': body.get('preferred_lang') or body.get('language')})


def take_persons_words(environ) -> str:
    """The words keep_persons_words kept on this request, taken off it so
    one request saves them once; '' when none were kept."""
    if environ is None:
        return ''
    return environ.pop(PERSONS_WORDS, '') or ''


def take_joined_words(environ) -> list[dict]:
    """The rows keep_joined_words kept on this request, in the order sent,
    taken off it so one request saves them once."""
    return environ.pop(JOINED_WORDS, [])
