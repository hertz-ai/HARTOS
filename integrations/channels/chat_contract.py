"""Single source for the dual /chat request+response contract.

Two handlers answer POST /chat depending on topology, and an inbound channel
message must work against EITHER:

  - standalone HARTOS  (hart_intelligence_entry.chat):  request key 'prompt',
    response key 'response'.
  - bundled Nunba desktop (routes/chatbot_routes.chat_route, which shadows
    HARTOS's /chat on :5000):  request key 'text', response key 'text'.

So the bridge sends BOTH request keys and reads EITHER response key.  Both
inbound paths — FlaskChannelIntegration._handle_message and SelfChatHandler —
go through here, so the contract lives in exactly ONE place (no parallel
prompt-only / response-only path that silently breaks on the bundled app).

Verified live against the INSTALLED bundled Nunba: a prompt-only payload 400'd
"Text is required", and a response-only read fell back to the canned reply.

A person's turn sent to this node's own /chat on their behalf -- a channel
message (FlaskChannelIntegration.run_turn), a word spoken in a call
(agentic_router) -- is built by chat_turn_request and read by
chat_turn_result, so every such caller sends the same body and the same
credentials and reads the answer the same way.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

#: Default seconds a /chat caller waits for a full agent turn.
DEFAULT_AGENT_TURN_TIMEOUT_S = 120


def chat_request_fields(content: str) -> Dict[str, str]:
    """The dual /chat REQUEST keys — send BOTH so either handler accepts it."""
    return {"prompt": content, "text": content}


def chat_reply(result: Any, default: str = "") -> str:
    """The dual /chat RESPONSE keys — read EITHER ('response' = HARTOS,
    'text' = bundled Nunba chat_route); fall back to ``default``."""
    if not isinstance(result, dict):
        return default
    return result.get("response") or result.get("text") or default


def chat_turn_kept(status: int, body: Any) -> bool:
    """Whether a /chat answer says the message was KEPT: this answer has no
    words by design.  Two meanings, told apart only by the answer's
    ``reason`` (hart_intelligence_entry._kept_reply writes both; Nunba's
    /chat passes the mark on):

      * the message came while the agent was still answering an earlier
        message of the same conversation, so it is read with that turn and
        answered there (_admit_chat_turn);
      * the open mic heard the words and the turn's own model chose to say
        nothing (core.agent_tools.stay_silent): the words stay in the
        conversation as context, and no answer to them follows.

    Either way it is neither a reply nor a failure: the caller says and
    sends nothing for it, and never answers it some other way.  The one
    reader of the mark for every caller of /chat on a person's behalf."""
    return status == 200 and isinstance(body, dict) and body.get('kept') is True


class _TurnKept(str):
    """The type of TURN_KEPT: a string with no words, so a caller that only
    says or sends what it was given says and sends nothing."""
    __slots__ = ()

    def __repr__(self):
        return 'TURN_KEPT'


#: What a reader of a turn's reply hands back for a kept message
#: (chat_turn_kept), where it hands back the words or None for "no reply"
#: (agentic_router.agent_turn_reply), and what a turn whose model chose to say
#: nothing returns to /chat (core.agent_tools.silent_turn_reply).  Told apart
#: by identity, ``reply is TURN_KEPT``: no words, and not a failure either.
TURN_KEPT = _TurnKept()


def chat_turn_request(user_id, prompt_id, content: str,
                      **fields) -> Tuple[Dict[str, Any], Optional[Dict[str, str]]]:
    """The /chat body and headers of one person's turn, sent for them.

    ``fields`` are the request's other /chat keys (create_agent,
    channel_context, media_mode, ...), added after the person, the agent
    ``prompt_id`` and both request keys (chat_request_fields: ``text``
    repeats ``prompt``, for the metered relay too, whose /chat reads
    ``prompt``; a long /analyze document travels twice over the loopback
    hop, the price of one builder for both dialects, measured by the review
    of af5c75099).  The body carries a request_id
    (core.chat_client.normalize_chat_body: one a field names passes through,
    else one is minted), so /chat takes it as a person's turn -- ahead of
    the daemons, which yield to it -- and not as background work, which is
    what a turn with no id is (dispatch.is_genuine_user_request; the steward
    rule of 2026-08-09: a conversation-backed turn is priority).

    The headers carry the person's own identity, minted by the one
    internal-auth helper (agent_engine.dispatch._internal_auth_headers):
    /chat trusts the token over the body, so a default identity would put
    every person's turn in one shared agent session (its docstring has the
    2026-08-06 incident; the metered API's self-POST had the same collapse
    until it came here, task #153).  The mint is asked for role 'user',
    never an administrator's; the identity is what the token carries (the
    hardened signer writes no role claim, the legacy encoder does, and
    nothing reads one from a JWT).  A token is minted on every tier (or
    HEVOLVE_API_KEY sent); None only when minting fails (logged): central
    and regional then answer 401.

    A ``lane`` among ``fields`` is the node's own word about the turn
    (core.request_lane; the metered API says 'revenue' for a paying tier).
    It stays in the body, which /chat believes beside the node's key, and
    when a JWT is minted it is also that token's claim, bound to this
    turn's request id by the token's 'rid' claim and alive for minutes
    (security.jwt_manager.TURN_TOKEN_EXPIRY): a person's credential is not
    the node's, so /chat believes the word from it only as a claim the
    node's secret signed, and only for the request id it was signed for
    (task #157).
    """
    from core.chat_client import normalize_chat_body
    payload = {"user_id": user_id, "prompt_id": prompt_id,
               **chat_request_fields(content)}
    payload.update(fields)
    payload = normalize_chat_body(payload)
    lane = fields.get('lane')
    try:
        from integrations.agent_engine.dispatch import _internal_auth_headers
        headers = _internal_auth_headers(user_id=str(user_id), role='user', lane=lane,
                                         rid=payload.get('request_id') if lane else None)
    except Exception as e:  # never block a turn on this
        logger.warning(
            "internal auth header unavailable, calling /chat "
            "unauthenticated (central/regional will answer 401): %s", e)
        headers = None
    return payload, headers


def chat_turn_answer(status: int, body: Any) -> Optional[str]:
    """The reply in a /chat answer when the turn produced one, else None.

    Not a reply, whatever its words: a non-200; an answer that says it
    failed -- 'success' False or an 'error' (Nunba's busy, starting and
    refusal notices are HTTP 200 with both), still loading ('loading', or
    the adapter's source 'hartos_loading', the notice
    dispatch.local_chat_dispatch also refuses to count), or a route speaking
    for itself (source 'system': Nunba's model-setup card); and a failure
    sentence dressed as a reply (core.agent_tools.is_user_facing_error,
    HARTOS's own).  For callers that must not pass such words off as the
    agent's -- a call speaks the reply in the agent's voice.
    """
    if status != 200 or not isinstance(body, dict):
        return None
    if (body.get('success') is False or body.get('error') or body.get('loading')
            or body.get('source') in ('hartos_loading', 'system')):
        return None
    reply = chat_reply(body).strip()
    if not reply:
        return None
    from core.agent_tools import is_user_facing_error
    return None if is_user_facing_error(reply) else reply


def chat_turn_result(response) -> Tuple[int, Dict[str, Any]]:
    """``(status, body)`` of a /chat answer.  A body that is not /chat's JSON
    object (a proxy's or server's error page) keeps its words, cut at 500
    characters, under 'error'."""
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        body = {'error': str(getattr(response, 'text', '') or '')[:500]}
    return response.status_code, body


def agent_turn_timeout() -> int:
    """Seconds a caller of /chat waits for a full agent turn.

    ONE budget for every client of the same multi-agent turn (channel inbound,
    self-chat, the speculative dispatcher's local expert re-entry), read at call
    time so HEVOLVE_CHANNEL_AGENT_TIMEOUT applies to all of them alike.
    """
    from core.config_cache import env_int
    return env_int('HEVOLVE_CHANNEL_AGENT_TIMEOUT',
                   DEFAULT_AGENT_TURN_TIMEOUT_S, minimum=1)
