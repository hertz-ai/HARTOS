"""
morphable_agent — Server-side orchestrator for the NunbaHero chat.

Plan reference: sunny-gliding-eich.md, Part B.4 + Part E.5.

Responsibility:
  - Each user turn → ask the existing
    `integrations.agentic_router.find_matching_agent` whether the
    prompt matches a specialist.
  - If a specialist matched (LLM semantic match), record state
    'specialist' + active_specialist=<name> in the user's TaskLedger
    and route the turn to that specialist via the existing
    `agentic_router.dispatch_to_agent` (same path used by every other
    agent dispatch in HARTOS).
  - If no specialist matched, route through autogen's default
    GroupChat with chat_instructor as the user-facing persona.  The
    `speaker_selection_method` callback we hand autogen reads the
    ledger to decide which of (chat_instructor / assistant / verifier /
    executor) speaks next.

The state-vocabulary used by this module ('casual', 'specialist',
'returning') is module-local; TaskLedger doesn't impose it.

Heuristic fallback: when neither agentic_router nor autogen is
importable (test env, no LLM keys) we emit a deterministic reply
that still drives the ledger so end-to-end tests can exercise the
plumbing without live models.
"""

from __future__ import annotations

import logging
from typing import Dict, Optional, Tuple

from . import task_ledger

logger = logging.getLogger('hevolve_social.morphable_agent')


# Names of the four autogen personas we rotate through.  These match
# the agent names created in helper.py:2069 area.
PERSONA_CHAT_INSTRUCTOR = 'chat_instructor'
PERSONA_ASSISTANT = 'assistant'
PERSONA_VERIFIER = 'verifier'
PERSONA_EXECUTOR = 'executor'

NUNBA_CONVERSATION_HANDLE = 'nunba'


def is_nunba_conversation(conv_id: str) -> bool:
    """Return True if the given conversation_id is the morphable
    Nunba chat — covers the canonical 'nunba' handle plus the
    per-user variant 'nunba:<user_id>'."""
    if not conv_id:
        return False
    s = str(conv_id)
    return s == NUNBA_CONVERSATION_HANDLE or s.startswith('nunba:')


# ── Rotation policy (pure logic — no model calls) ────────────────────────
# Given the current ledger state and the agent that just spoke, pick
# the agent name that should speak next.  Kept as a pure function so
# unit tests don't need autogen installed.

def _rotation_for_state(state: str, last_speaker_name: str) -> str:
    if state == 'casual':
        return PERSONA_CHAT_INSTRUCTOR
    if state == 'specialist':
        # Caller substitutes the active specialist; this signals
        # "not one of the rotation regulars".
        return '__specialist__'
    if state == 'returning':
        return PERSONA_CHAT_INSTRUCTOR
    # Default rotation when there's no specialist — autogen default
    # is fine.  We don't manufacture additional states.
    return PERSONA_CHAT_INSTRUCTOR


def make_speaker_selection(ledger: task_ledger.TaskLedger):
    """Return an autogen-compatible speaker_selection_method.

    The callback reads ledger.state at call time (not at closure-
    capture time) so the rotation always reflects the latest turn.
    """
    def select(last_speaker, group_chat):
        last_name = getattr(last_speaker, 'name', '') or ''
        target_name = _rotation_for_state(ledger.state, last_name)

        if target_name == '__specialist__':
            specialist = ledger.active_specialist
            if specialist:
                for a in group_chat.agents:
                    if getattr(a, 'name', '') == specialist:
                        return a
            target_name = PERSONA_CHAT_INSTRUCTOR

        for a in group_chat.agents:
            if getattr(a, 'name', '') == target_name:
                return a
        # Last-resort: autogen default round-robin.
        return None
    return select


# ── Specialist match (delegate to existing HARTOS) ───────────────────────

def _match_specialist(prompt: str) -> Optional[str]:
    """Ask `agentic_router.find_matching_agent` if this prompt should
    be handed to one of the 96 expert agents.

    Returns the matched agent's name (string) or None.  Never raises —
    falls through to None on any error so the morphable chat keeps
    flowing even when the matcher is unavailable.
    """
    if not prompt or not prompt.strip():
        return None
    try:
        from integrations import agentic_router
        m = agentic_router.find_matching_agent(prompt)
        if m and isinstance(m, dict):
            name = m.get('name') or m.get('agent_id')
            return str(name) if name else None
    except Exception as e:
        logger.debug("morphable_agent: agentic_router unavailable (%s)", e)
    return None


# ── Heuristic reply fallback (no autogen, no LLM keys) ───────────────────

def _heuristic_reply(state: str, specialist: Optional[str],
                     prompt: str) -> str:
    """Deterministic, model-free reply used when autogen / LLM stack
    isn't available (test env, offline mode)."""
    if state == 'specialist':
        return (
            f"(specialist @{specialist}) Picking up: «{prompt[:80]}…».")
    if state == 'returning':
        return (
            "(chat_instructor) Wrapping up the specialist's result; "
            "ask another question whenever you're ready.")
    return (
        "(chat_instructor) I'm Nunba. Tell me what you need — I'll "
        "answer or pull in the right specialist.")


# ── Public entry point ──────────────────────────────────────────────────

def dispatch_morphable_turn(user_id: str, prompt: str,
                            *, conversation_id: str = 'nunba',
                            db=None) -> Tuple[str, Dict]:
    """Run one user turn through the morphable pipeline.

    Returns: (reply_text, metadata_dict).

    metadata_dict shape:
        {
          'state':      <new ledger state>,
          'specialist': <matched specialist name or None>,
          'persona':    <agent that produced the reply>,
        }

    The caller stores metadata in Message.metadata_json so the client
    surfaces the active persona in the chat header.
    """
    ledger = task_ledger.get_or_create(user_id, conversation_id)

    # Decision lives HERE, not in the ledger.  Step 1: ask the
    # existing semantic matcher whether this is a specialist task.
    specialist = _match_specialist(prompt)
    if specialist:
        new_state = 'specialist'
    elif ledger.state == 'specialist':
        # We were in a specialist turn and the user's new prompt
        # didn't match another specialist → return to user-facing
        # chat_instructor for the wrap-up.
        new_state = 'returning'
    else:
        new_state = 'casual'

    ledger.record(state=new_state, prompt=prompt, specialist=specialist)

    # ── Reply generation ────────────────────────────────────────────
    # Reuse the canonical /chat brain — the same runtime the main chat
    # and the 31-channel inbound adapters already use — instead of
    # standing up a SECOND chat brain (an autogen GroupChat) here.  So
    # the Nunba chat inherits /chat's routing, recall (#118/#121),
    # persona and dynamic tools for free, and chat behaviour lives in
    # exactly one place (Gate-4 / no parallel path).
    #
    # One turn of this node's own assistant (prompt_id None), as this
    # person, so /chat recall reads THEIR history, on this node's /chat:
    # agent_turn_reply, the sender a call turn and ask_agent use.  It
    # returns the reply, or None when /chat is not reached or gives no
    # reply (a failure notice is none), which falls through to the
    # deterministic heuristic, so this stays testable with no network and
    # never errors a chat turn.  No channel context: the reply comes back
    # inline.  (Routing a specialist turn to its OWN persona is a
    # follow-up: _match_specialist returns a name and that id mapping
    # needs verifying.)
    #
    # TURN_KEPT: /chat kept the words for the turn it is still answering
    # for this person (a bundled desktop's /chat gives its default agent a
    # turn of one at a time).  That turn answers them, so the heuristic must
    # not answer a second time: the reply is '' with 'kept' in the metadata
    # (review rv_kept F2).  The caller (ConversationService.send_message)
    # embeds the reply as given and has no other word for "nothing to say".
    reply: Optional[str] = None
    kept = False
    try:
        from integrations import agentic_router
        from integrations.channels.chat_contract import TURN_KEPT
        reply = agentic_router.agent_turn_reply(
            user_id, None, prompt or '', None,
            f"morphable_agent: Nunba chat turn for user {user_id}")
        kept = reply is TURN_KEPT
    except Exception as e:
        logger.warning(
            "morphable_agent: /chat dispatch failed, using heuristic: %s", e)
        reply = None
    if kept:
        reply = ''
    elif not reply:
        reply = _heuristic_reply(new_state, specialist, prompt or '')

    metadata = {
        'state': new_state,
        'specialist': specialist,
        'persona': specialist if new_state == 'specialist'
                   else PERSONA_CHAT_INSTRUCTOR,
    }
    if kept:
        metadata['kept'] = True
    return reply, metadata
