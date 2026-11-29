"""
Agentic Intent Router — detects when a user prompt requires multi-step
execution and routes from LangChain to autogen.

Used by the LangChain Agentic_Router tool. When a prompt is classified as
agentic, this module:
1. Uses the LLM to semantically match against 96 expert agents + user recipes
2. Uses the LLM to generate a real execution plan (3-7 steps)
3. Returns structured plan data for the frontend Plan Mode UI

Intent classification itself is handled by the LLM deciding whether to call
the Agentic_Router tool — no keyword heuristics needed.
"""

import json
import logging
import os
import threading
from typing import Annotated, Dict, List, Optional

logger = logging.getLogger(__name__)


from core.llm_outbound_logger import with_source as _with_source


@_with_source('langchain.matcher')
def find_matching_agent(prompt: str, prompts_dir: str = None) -> Optional[Dict]:
    """Use LLM to semantically match prompt against available agents + recipes.

    Sends agent summaries to the LLM and asks it to select the best match.
    Falls back to None if LLM fails or no match found.
    """
    agent_summaries = _build_agent_catalog(prompts_dir)
    if not agent_summaries:
        return None

    try:
        from core.safe_hartos_attr import safe_hartos_attr
        get_llm = safe_hartos_attr('get_llm')
        if get_llm is None:
            logger.info(
                "Agent matching unavailable: HARTOS get_llm not yet "
                "resolvable — returning None (caller falls back to "
                "default agent dispatch)."
            )
            return None
        llm = get_llm(temperature=0.1, max_tokens=300)
        logger.info(
            "Agent matching: prompt=%r catalog_size=%d",
            (prompt or '')[:80], len(agent_summaries),
        )

        catalog_text = "\n".join(
            f"- ID:{a['id']} | {a['name']} | {a['source']} | {a['description'][:120]}"
            for a in agent_summaries[:50]
        )

        result = llm.invoke(
            f"Given this user task, select the single best matching agent from the catalog below. "
            f"If no agent is a good semantic match, respond with just 'NONE'.\n"
            f"Otherwise respond with ONLY the agent ID.\n\n"
            f"User task: {prompt}\n\n"
            f"Agent catalog:\n{catalog_text}"
        )

        text = (result.content if hasattr(result, 'content') else str(result)).strip()

        if text.upper() == 'NONE' or not text:
            return None

        for a in agent_summaries:
            if a['id'] in text:
                return {
                    'agent_id': a['id'],
                    'name': a['name'],
                    'score': 15,
                    'source': a['source'],
                    'description': a['description'],
                }
        return None
    except Exception as e:
        logger.warning(f"LLM agent matching failed: {e}")
        return None


def _build_agent_catalog(prompts_dir: str = None) -> List[Dict]:
    """Build unified catalog of expert agents + user recipes for LLM matching."""
    catalog = []

    try:
        from integrations.expert_agents.registry import ExpertAgentRegistry
        registry = ExpertAgentRegistry()
        for agent in registry.agents.values():
            catalog.append({
                'id': agent.agent_id,
                'name': agent.name,
                'description': agent.description,
                'source': 'expert',
            })
    except Exception:
        pass

    if prompts_dir:
        # The one agent reader (core.prompt_files): skipping only '_recipe'
        # names here offered every staged plan, action and personality file
        # to the matcher as an agent.
        try:
            from core.prompt_files import local_agent_prompts
            for prompt_id, record in local_agent_prompts(prompts_dir):
                catalog.append({
                    'id': prompt_id,
                    'name': record.get('name', f'{prompt_id}.json'),
                    'description': record.get('goal', ''),
                    'source': 'recipe',
                })
        except Exception:
            logger.debug("agent catalog: prompts dir %s not read", prompts_dir,
                         exc_info=True)

    # Hive recipes — federated index from peer nodes
    try:
        from integrations.agent_engine.federated_aggregator import get_federated_aggregator
        agg = get_federated_aggregator()
        hive_index = agg.aggregate_recipes()
        if hive_index and isinstance(hive_index, dict):
            for rid, info in hive_index.items():
                if isinstance(info, dict) and info.get('name'):
                    catalog.append({
                        'id': rid,
                        'name': info['name'],
                        'description': info.get('description', ''),
                        'source': 'hive',
                    })
    except Exception:
        pass

    # Google A2A registered agents
    try:
        from integrations.google_a2a.dynamic_agent_registry import get_registry
        a2a_registry = get_registry()
        for agent in a2a_registry.list_agents():
            catalog.append({
                'id': agent.get('id', ''),
                'name': agent.get('name', ''),
                'description': agent.get('description', ''),
                'source': 'a2a',
            })
    except Exception:
        pass

    return catalog


def generate_plan_steps(prompt: str, matched_agent: Optional[Dict] = None) -> List[Dict]:
    """Generate plan steps using the LLM. Falls back to generic steps on failure."""
    try:
        from core.safe_hartos_attr import safe_hartos_attr
        get_llm = safe_hartos_attr('get_llm')
        if get_llm is None:
            logger.info(
                "Plan generation falling back to generic steps: HARTOS "
                "get_llm not yet resolvable (loader still init)."
            )
            raise RuntimeError("HARTOS get_llm unavailable")
        llm = get_llm(temperature=0.3, max_tokens=800)
        logger.info(
            "Plan generation: prompt=%r matched_agent=%s",
            (prompt or '')[:80],
            matched_agent.get('name') if matched_agent else None,
        )

        agent_context = ""
        if matched_agent:
            agent_context = (f"\nMatched expert: {matched_agent['name']} — "
                             f"{matched_agent.get('description', '')}")

        result = llm.invoke(
            f"Generate a 3-7 step execution plan for this task. "
            f"Return ONLY a JSON array: "
            f'[{{"step_num": 1, "description": "...", "tool_or_agent": "..."}}]'
            f"{agent_context}\n\nTask: {prompt}"
        )

        text = result.content if hasattr(result, 'content') else str(result)
        import re
        match = re.search(r'\[.*\]', text, re.DOTALL)
        if match:
            steps = json.loads(match.group())
            if isinstance(steps, list) and len(steps) >= 2:
                return steps
    except Exception as e:
        logger.warning(f"LLM plan generation failed, using fallback: {e}")

    agent_name = matched_agent['name'] if matched_agent else 'execution'
    return [
        {'step_num': 1, 'description': 'Analyze requirements and gather context', 'tool_or_agent': 'analysis'},
        {'step_num': 2, 'description': 'Plan approach and identify resources', 'tool_or_agent': 'planning'},
        {'step_num': 3, 'description': 'Execute the task', 'tool_or_agent': agent_name},
        {'step_num': 4, 'description': 'Deliver results and get feedback', 'tool_or_agent': 'delivery'},
    ]


def should_auto_create_agent(prompt: str, prompts_dir: str = None) -> bool:
    """Return True only if NO existing agent can handle this task.

    This is the gate that prevents unnecessary agent creation.
    """
    match = find_matching_agent(prompt, prompts_dir)
    return match is None


def build_agentic_plan(prompt: str, prompts_dir: str = None) -> Dict:
    """Full pipeline: match → plan. Returns structured plan dict."""
    matched_agent = find_matching_agent(prompt, prompts_dir)
    plan_steps = generate_plan_steps(prompt, matched_agent)

    return {
        'task_description': prompt,
        'steps': plan_steps,
        'matched_agent_id': matched_agent['agent_id'] if matched_agent else None,
        'matched_agent_name': matched_agent['name'] if matched_agent else None,
        'matched_agent_source': matched_agent['source'] if matched_agent else None,
        'confidence': 'high' if matched_agent else 'medium',
        'requires_new_agent': matched_agent is None,
    }


#: How long the Agentic_Router tool waits for a plan before answering
#: without one.  It is two LLM calls; the chat turn must not wait longer.
AGENTIC_PLAN_TIMEOUT_S = 15


def build_agentic_plan_bounded(prompt: str, prompts_dir: str = None,
                               timeout_s: float = AGENTIC_PLAN_TIMEOUT_S):
    """build_agentic_plan, or None if it takes longer than ``timeout_s``.

    Its error, if it raises in time, is raised here.  On core.subprocess_safe.
    call_bounded: hart_intelligence_entry._handle_agentic_router_tool had a
    `with ThreadPoolExecutor(max_workers=1)` + result(timeout=15) whose
    `with` exit joined the stuck worker, so the timeout never released the
    chat turn (review F7, 2026-09-27; probe vlm_pool.py: 3.02 s on 0.5 s).
    """
    from core.subprocess_safe import call_bounded
    from hartos.threadlocal import thread_local_data
    # The plan's LLM calls run as the request that asked for them (user,
    # prompt, request id), also after this turn stops waiting for them.
    plan_as_caller = thread_local_data.carry(
        lambda: build_agentic_plan(prompt, prompts_dir))
    finished, plan, error = call_bounded(
        plan_as_caller, timeout_s, name='hart-agentic-plan')
    if not finished:
        logger.warning('agentic plan not ready after %ss; answering without it',
                       timeout_s)
        return None
    if error is not None:
        raise error
    return plan


# ─────────────────────────────────────────────────────────────────────
# Direct-named dispatch (Phase 7b — mention path)
# Plan reference: sunny-gliding-eich.md, Part B.4 + Part E.5.
#
# Used when a specific agent is named (`@solar-architect`) so we don't
# need to run the matcher — the caller already knows which agent should
# reply. The dispatch runs the full guardrail pipeline that any other
# agent action runs through, and posts the reply via
# CommentService.create so it picks up DLP, classification, fan-out,
# resonance, etc. — same path a human reply takes. No new privileged
# code path.
#
# Async by default: a daemon thread does the LLM call so the calling
# Flask request (post create / comment create) returns immediately.
# If anything fails — guardrail rejection, LLM unreachable, source
# missing — the worker logs and exits. The Mention + Notification rows
# persisted upstream survive, so the agent runtime can pick the work up
# asynchronously the next tick.
# ─────────────────────────────────────────────────────────────────────

# Cap agent reply chains to keep two misbehaving agents in a group
# from spinning up an unbounded thread chain. Reviewer-flagged M2.
# The depth is carried through the context dict so each recursive
# trigger increments and refuses past the ceiling.
_MAX_AGENT_DISPATCH_DEPTH = 2


def dispatch_to_agent(agent_id: str, prompt: str,
                      context: Dict = None,
                      synchronous: bool = False) -> None:
    """Spawn an async worker to generate + post the agent's reply.

    Args:
      agent_id: User.id of the @-mentioned agent (User.user_type='agent').
      prompt: Inline content the agent should reason about — already
              includes surrounding source text from MentionService.
      context: dict with 'source_kind' ('post' | 'comment' | 'message'),
              'source_id', 'author_id', 'tenant_id', and optional
              '_dispatch_depth' (recursion counter, set automatically).
      synchronous: testing knob. When True, run inline so unit tests can
              assert post-conditions without thread coordination. Default
              False — production callers always want fire-and-forget.

    Recursion guard: if context['_dispatch_depth'] > _MAX_AGENT_DISPATCH_DEPTH
    the call is refused. This prevents two mention-each-other agents
    from spinning an unbounded chain (M2 — reviewer-flagged).

    Never raises — agent dispatch failure must never break the calling
    post/comment create path.
    """
    ctx = dict(context) if context else {}
    depth = int(ctx.get('_dispatch_depth') or 0)
    # `>=` so the cap names the max number of levels exactly. With
    # _MAX_AGENT_DISPATCH_DEPTH=2 we permit depth 0 → 1 (the call
    # itself) and depth 1 → 2 (one recursive level), refusing at 2.
    # Reviewer N-NEW-3.
    if depth >= _MAX_AGENT_DISPATCH_DEPTH:
        logger.info(
            "dispatch_to_agent: refusing recursive dispatch at depth=%d "
            "(ceiling=%d) for agent=%s",
            depth, _MAX_AGENT_DISPATCH_DEPTH, agent_id)
        return
    ctx['_dispatch_depth'] = depth + 1
    args = (agent_id, prompt, ctx)
    if synchronous:
        _dispatch_to_agent_worker(*args)
        return
    import threading
    from hartos.threadlocal import thread_local_data
    # The worker runs as the turn that dispatched it (thread_local_data.carry,
    # as the plan's LLM calls do): its request id and lane, and its model, so
    # get_llm builds the turn's model and not the node's own.  On central
    # 2026-11-19 the node's own was openrouter/free with its quota spent.
    threading.Thread(
        target=thread_local_data.carry(_dispatch_to_agent_worker),
        args=args,
        daemon=True,
        name=f'mention_dispatch_{(agent_id or "?")[:8]}',
    ).start()


def dispatch_via_chat(agent_id: str, rewritten_prompt: str,
                      context: Dict) -> Optional[str]:
    """Reuse the canonical /chat endpoint instead of doing a raw
    ``llm.invoke``.

    /chat already runs the full agent runtime (autogen / langchain /
    draft-first routing, persona via
    ``agent_identity.build_identity_prompt``, dynamic per-agent tools,
    multi-turn history) that ``flask_integration._handle_message`` has
    used for 31-channel adapter inbound since 2026-01-31.  Social-
    platform mention dispatch should use the same runtime — this
    helper lets it.

    Body shape mirrors what ``flask_integration._handle_message``
    builds at line 150 so /chat sees the same payload regardless of
    which caller dispatched.  Missing ``agent_id``/``prompt_id``/recipe
    is the existing /chat fallback signal that routes to LangChain.

    Transport is HTTP loopback to localhost via ``pooled_post`` — the
    same connection-pooled transport ``flask_integration`` uses, so we
    don't open a parallel HTTP client.  In every HARTOS deploy mode
    (flat / regional / central / Docker / ISO / pip-installed server)
    the HARTOS Flask app is reachable on its configured backend port,
    so loopback is universally available.

    Returns the agent reply text on success, or ``None`` on any failure
    (chat unreachable, non-200, malformed response, missing
    ``response`` field).  Caller falls back to raw ``llm.invoke`` so
    agents still respond rather than going silent.

    Public, fail-safe helper (returns None on any error).  Two callers:
    the agent-MENTION worker below gates its use behind the
    ``HEVOLVE_FLAG_DISPATCH_VIA_CHAT`` env flag (default off, dormant
    until production verifies the /chat path for social-platform agent
    dispatches); the morphable Nunba chat (#115) calls it directly so the
    Nunba assistant shares the canonical /chat brain — that path is
    unconditionally fail-safe to its heuristic, so it needs no flag.
    """
    try:
        from core.http_pool import pooled_post
    except Exception as e:
        logger.warning("dispatch_via_chat: core.http_pool unavailable (%s)", e)
        return None

    try:
        from core.constants import DEFAULT_USER_ID, DEFAULT_PROMPT_ID
    except Exception:
        DEFAULT_USER_ID, DEFAULT_PROMPT_ID = 10077, 8888

    try:
        from core.port_registry import get_port
        port = get_port('backend')
    except Exception:
        port = int(os.environ.get('FLASK_PORT')
                   or os.environ.get('HEVOLVE_BACKEND_PORT')
                   or '5000')

    body = {
        'user_id': context.get('owner_id') or DEFAULT_USER_ID,
        # /chat early-validation requires prompt_id key to exist —
        # DEFAULT_PROMPT_ID is the social-platform fallback.  /chat's
        # own logic resolves the actual recipe / persona for this
        # dispatch from agent_id (when set) before falling back to the
        # prompt_id default; this field is just the validation
        # placeholder.
        'prompt_id': context.get('prompt_id') or DEFAULT_PROMPT_ID,
        'prompt': rewritten_prompt,
        # agent_id is the social-platform agent's User.id — /chat uses
        # this to load the persona via agent_identity, register tools,
        # and route to the autogen runtime.  When absent /chat
        # gracefully falls back to LangChain (per the existing check).
        'agent_id': agent_id,
        # Don't auto-create — social agents are pre-registered via
        # UserService.register_agent at signup / onboarding time.
        'create_agent': False,
        # Forward the originating room context so /chat's response
        # router can fan out to the right surface.
        'channel_context': dict({
            'source_kind': context.get('source_kind'),
            'source_id': context.get('source_id'),
        }, **(context.get('channel_context') or {})),
    }

    url = f"http://localhost:{port}/chat"
    try:
        resp = pooled_post(url, json=body, timeout=120)
    except Exception as e:
        logger.warning(
            "dispatch_via_chat: pooled_post to %s failed: %s", url, e)
        return None

    if getattr(resp, 'status_code', 0) != 200:
        logger.warning(
            "dispatch_via_chat: /chat returned %s for agent=%s — body=%s",
            getattr(resp, 'status_code', '?'),
            agent_id,
            (getattr(resp, 'text', '') or '')[:200])
        return None

    try:
        data = resp.json()
    except Exception as e:
        logger.warning(
            "dispatch_via_chat: response not JSON for agent=%s: %s",
            agent_id, e)
        return None

    reply = data.get('response') if isinstance(data, dict) else None
    if not isinstance(reply, str) or not reply.strip():
        return None
    return reply.strip()


def _call_turn_reply(agent_id: str, prompt: str, context: Dict) -> Optional[str]:
    """What the agent answers to words spoken to it in a call, or None (with
    a warning naming the agent) when it cannot be asked.

    A call turn is a turn of the agent itself (owner rule: a turn from the
    phone is agentic, CREATE/REUSE): this node's own /chat with the agent's
    prompt_id, as the person who spoke, built by the contract every turn
    sent for a person uses (channels.chat_contract) and sent by the one /chat
    client (core.chat_client.post_chat).  Only:
      - an agent with a prompt here (its User row keeps '{prompt_id}_{flow_id}'
        or, for one a person built, the bare prompt_id: prompt_id_of) whose
        every flow has its recipe here (is_complete_here) -- /chat then
        REUSEs it, so words in a call never build or resume building an
        agent, and never leave the node (Nunba's /chat sends a turn whose
        prompt is not here to the cloud);
      - as a person here: the turn runs as whoever spoke, so an author who is
        no person on this node (an unattributed speaker, a LiveKit session
        id, an agent) is never minted a token.
    /chat is asked for text only (media_mode 'text'); the call's bridge
    speaks the reply into the room, so /chat and Nunba's /chat must not voice
    it too.  An answer that is a failure notice (chat_turn_answer) is no
    reply: it is never spoken as the agent's words.
    """
    from integrations.google_a2a.dynamic_agent_registry import (
        is_complete_here, prompt_id_of)
    speaker = context.get('author_id')
    try:
        from integrations.social.models import User, db_session
        with db_session() as db:
            row = db.query(User.agent_id).filter(User.id == agent_id).first()
            trained_id = row[0] if row else None
            person = (db.query(User.user_type).filter(User.id == speaker).first()
                      if speaker else None)
    except Exception as e:
        logger.warning("dispatch_to_agent: agent=%s call turn: its rows could "
                       "not be read (%s)", agent_id, e)
        return None
    prompt_id = prompt_id_of(trained_id)
    if prompt_id is None or not is_complete_here(prompt_id):
        logger.warning("dispatch_to_agent: agent=%s (agent_id %r) is not an "
                       "agent complete on this node; its call turn is answered "
                       "by the plain model", agent_id, trained_id)
        return None
    if person is None or person[0] == 'agent':
        logger.warning("dispatch_to_agent: agent=%s call turn: the speaker %r is "
                       "no person on this node; answered by the plain model",
                       agent_id, speaker)
        return None
    return agent_turn_reply(
        speaker, prompt_id, prompt,
        {'source_kind': 'call', 'source_id': context.get('source_id')},
        f"dispatch_to_agent: agent={agent_id} call turn")


def agent_turn_reply(person_id, prompt_id, prompt: str, channel_context: Dict,
                     who: str, request_id: Optional[str] = None) -> Optional[str]:
    """What agent ``prompt_id`` answers ``prompt``, asked as ``person_id`` on
    this node's own /chat, or None (with a warning starting ``who``) when
    /chat is not reached or gives no reply.

    The turn is built by the contract every turn sent for a person uses
    (channels.chat_contract) and sent by the one /chat client
    (core.chat_client.post_chat).  /chat is asked for text only (media_mode
    'text'): the caller uses the reply -- a call's bridge speaks it into the
    room, an agent that asked works it into its own answer -- so /chat and
    Nunba's /chat must not voice it too.  An answer that is a failure notice
    (chat_turn_answer) is no reply: it is never passed off as the agent's
    words.  The caller has checked that the agent is complete here
    (is_complete_here, so /chat REUSEs it) and whom the turn runs as.
    Shared by a call turn (_call_turn_reply) and an agent asking another
    (ask_agent_tool).  ``request_id``, when given, is the turn's id (a
    background turn's daemon id, so it stays background); else
    chat_turn_request mints a person's."""
    from core.chat_client import post_chat
    from core.port_registry import get_local_backend_url
    from integrations.channels.chat_contract import (
        agent_turn_timeout, chat_turn_answer, chat_turn_request, chat_turn_result)
    payload, headers = chat_turn_request(
        person_id, prompt_id, prompt, create_agent=False, media_mode='text',
        channel_context=channel_context,
        **({'request_id': request_id} if request_id else {}))
    try:
        response = post_chat(get_local_backend_url() + '/chat', payload,
                             headers=headers, timeout=agent_turn_timeout())
        status, body = chat_turn_result(response)
    except Exception as e:
        logger.warning("%s: /chat not reached (%s)", who, e)
        return None
    reply = chat_turn_answer(status, body)
    if reply is None:
        logger.warning("%s: /chat answered %s with no reply (%s)", who, status,
                       str(body.get('error') or body.get('text')
                           or body.get('response') or sorted(body))[:200])
    return reply


#: The name an agent asks another agent by (ask_agent_tool).
ASK_AGENT_TOOL = 'ask_agent'

#: (person, prompt_id) of each agent waiting on an ask_agent answer now, with
#: how many of its asks are in flight.  An agent that is waiting is not asked
#: back: the podcast asks the narrator, the narrator asks the podcast, and
#: neither turn would ever finish.
_waiting_on_an_ask: Dict[tuple, int] = {}
_waiting_lock = threading.Lock()


def _agents_a_person_may_ask(person_id: str, asker_id: str) -> List[tuple]:
    """``[(prompt_id, name)]`` of the agents on this node that ``person_id``'s
    agent ``asker_id`` may ask, newest record first: the person's own
    (core.prompt_files.agent_account) and every agent its creator did not
    make private (core.prompt_files.record_made_private, the one private
    rule, read from the record already in hand), never the asking agent
    itself.  Read from the folder recipes are saved to and /chat reads
    (core.platform_paths.get_recipe_prompts_dir)."""
    from core.platform_paths import get_recipe_prompts_dir
    from core.prompt_files import (
        agent_account, local_agent_prompts, record_made_private)
    folder = get_recipe_prompts_dir()
    found = []
    for pid, record in local_agent_prompts(folder):
        if pid == asker_id:
            continue
        if agent_account(record) != person_id and record_made_private(record):
            continue
        try:
            changed = os.path.getmtime(os.path.join(folder, f'{pid}.json'))
        except OSError:
            changed = 0.0
        found.append((changed, pid, str(record.get('name') or pid)))
    found.sort(reverse=True)
    return [(pid, name) for _changed, pid, name in found]


ASK_AGENT_DESCRIPTION = (
    "Ask another agent on this computer for its part of your work and get its "
    "answer back here, by its name: for example ask Story Narrator for a short "
    "story on the topic. Say what you need and what it needs to know. Use its "
    "answer in your own work. You may ask the person's own agents and the "
    "shared ones.")


def ask_agent_tool(user_id, prompt_id):
    """``(ASK_AGENT_TOOL, description, function)`` for core.agent_tools.
    build_core_tool_closures: agent ``prompt_id``, in a turn for ``user_id``,
    asks another agent on this node and gets its answer back into the turn.

    Owner 2026-11-29: content agents compose ("everything composable"; the
    podcast uses Story Narrator).  The other agent's own turn runs as this
    person on this node's /chat (agent_turn_reply, the core a call turn
    uses), so /chat REUSEs that agent with what it keeps for this person.
    Not the A2A executor (dispatch.local_chat_dispatch): it defers while a
    person's turn runs, which is when an agent asks mid-turn.  Not
    send_message_to_roles (answers about another person from saved notes)
    nor delegate_to_specialist (passes work between one session's own
    seats).  Another person's private agent is never asked, nor named in a
    refusal.  Each refusal says what to do instead."""
    person, asker = str(user_id), str(prompt_id)

    def ask_agent(
            agent: Annotated[str, "the other agent's name, or its id"],
            request: Annotated[str, "what you ask it for, with what it needs to know"]) -> str:
        askable = _agents_a_person_may_ask(person, asker)
        want = str(agent or '').strip().lower()
        named = [(pid, name) for pid, name in askable
                 if want and want in (pid, name.strip().lower())]
        if not named:
            names = ', '.join(dict.fromkeys(name for _pid, name in askable[:12]))
            return (f"No agent named {agent!r} that you may ask is on this "
                    f"computer. Agents you may ask: {names or 'none'}. Ask one "
                    f"of them by its name, or do this part yourself.")
        from integrations.google_a2a.dynamic_agent_registry import is_complete_here
        ready = [(pid, name) for pid, name in named if is_complete_here(pid)]
        if not ready:
            return (f"{named[0][1]} is not finished being built on this "
                    f"computer, so it cannot be asked yet. Do this part yourself.")
        pid, name = ready[0]
        with _waiting_lock:
            if _waiting_on_an_ask.get((person, pid)):
                return (f"{name} is waiting on your answer already, so asking "
                        f"it back would never finish. Do this part yourself.")
            _waiting_on_an_ask[(person, asker)] = (
                _waiting_on_an_ask.get((person, asker), 0) + 1)
        # A background turn's ask stays background: its daemon id rides the
        # ask (steward rule 2026-08-09; review of d89ba714c, F2).  A
        # person's turn's ask is a person's turn, with its own fresh id.
        from core.chat_client import DAEMON_PREFIX
        from core.llm_outbound_logger import turn_request_id
        asking_id = str(turn_request_id() or '')
        try:
            reply = agent_turn_reply(
                person, pid, request,
                {'source_kind': 'agent', 'source_id': asker},
                f"ask_agent: agent {asker} asking agent {pid}",
                request_id=asking_id if asking_id.startswith(DAEMON_PREFIX) else None)
        finally:
            with _waiting_lock:
                left = _waiting_on_an_ask.get((person, asker), 1) - 1
                if left > 0:
                    _waiting_on_an_ask[(person, asker)] = left
                else:
                    _waiting_on_an_ask.pop((person, asker), None)
        if reply is None:
            return (f"{name} did not answer (its turn failed or this "
                    f"computer's model was busy). Ask it once more, or do this "
                    f"part yourself.")
        return f"{name} answered:\n{reply}"

    return ASK_AGENT_TOOL, ASK_AGENT_DESCRIPTION, ask_agent


def _dispatch_to_agent_worker(agent_id: str, prompt: str, context: Dict):
    """Worker body: guardrails → LLM → guardrails → post as Comment.

    Each stage degrades gracefully — missing LLM or guardrails just
    short-circuits the worker, never bubbles. The Mention rows are
    already persisted by MentionService so the conversation isn't lost.
    """
    if not agent_id or not prompt:
        return

    # 1. Pre-dispatch: Constitutional Filter + Ethos + circuit breaker.
    rewritten = prompt
    try:
        from security.hive_guardrails import GuardrailEnforcer
        passed, reason, rewritten = GuardrailEnforcer.before_dispatch(prompt)
        if not passed:
            logger.info("dispatch_to_agent: rejected pre-dispatch (%s); "
                        "agent=%s", reason, agent_id)
            return
    except Exception as e:
        # Guardrails module missing — degrade open in dev, but still
        # block in any production where the module is expected. Log
        # loudly so this is visible in audits.
        logger.warning("dispatch_to_agent: guardrails unavailable; "
                       "proceeding without pre-dispatch check (%s)", e)

    # 2. Run prompt through the canonical agent runtime.
    #
    # A call turn (source_kind 'call') always goes through /chat:
    # _call_turn_reply.  Every other source takes one of two paths, gated
    # by HEVOLVE_FLAG_DISPATCH_VIA_CHAT:
    #
    #   ON (target state) — delegate to the canonical /chat HTTP
    #     endpoint flask_integration._handle_message has used for
    #     31-channel adapter inbound since 2026-01-31.  /chat brings:
    #       - autogen / langchain / draft-first routing (chooses the
    #         right runtime per request, with the existing
    #         "no agent_id/prompt_id/recipe → langchain" fallback)
    #       - per-agent persona via build_identity_prompt(agent_config)
    #       - dynamic tool registration per agent
    #       - multi-turn conversation history
    #     This is the unification the social-platform dispatch was
    #     missing — without it, social agents make raw single-shot
    #     llm.invoke calls and have NO tools / persona / history.
    #
    #   OFF (default — preserves existing behavior) — raw `llm.invoke`
    #     via safe_hartos_attr('get_llm').  Same code path social
    #     agents have used since the 2026-05-04 Phase-7+8+9 mega-commit.
    #     Flag stays off until the /chat path is validated for social-
    #     platform dispatches; flipping the flag is the rollout switch.
    #
    # On flag-on `dispatch_via_chat` returning None (chat endpoint
    # unreachable, non-200, malformed response), we fall back to raw
    # llm.invoke so agents still respond rather than going silent.
    reply_text: Optional[str] = None
    use_chat = (
        os.environ.get('HEVOLVE_FLAG_DISPATCH_VIA_CHAT', '').strip().lower()
        in ('1', 'true', 'yes', 'on')
    )
    if (context or {}).get('source_kind') == 'call':
        # A call turn is always the agent's own: _call_turn_reply.  When it
        # cannot be asked (it says why) the plain model below answers, so the
        # person in the call is not met with silence.
        reply_text = _call_turn_reply(agent_id, rewritten, context or {})
    elif use_chat:
        reply_text = dispatch_via_chat(agent_id, rewritten, context)
        if reply_text is None:
            logger.info(
                "dispatch_to_agent: /chat path failed; falling back to "
                "raw LLM for agent=%s", agent_id)

    if not reply_text:
        try:
            from core.safe_hartos_attr import safe_hartos_attr
            get_llm = safe_hartos_attr('get_llm')
            if get_llm is None:
                logger.info("dispatch_to_agent: get_llm unresolved; "
                            "agent=%s — runtime will pick up", agent_id)
                return
            llm = get_llm(temperature=0.7, max_tokens=600)
            result = llm.invoke(rewritten)
            reply_text = (result.content if hasattr(result, 'content')
                          else str(result)).strip()
        except Exception as e:
            logger.warning(
                "dispatch_to_agent: LLM call failed for agent=%s: %s",
                agent_id, e)
            return

    if not reply_text:
        return

    # 3. Post-response: Constructive Filter + energy tracking.
    try:
        from security.hive_guardrails import GuardrailEnforcer
        passed, reason = GuardrailEnforcer.after_response(reply_text)
        if not passed:
            logger.info("dispatch_to_agent: response blocked post-LLM "
                        "(%s); agent=%s", reason, agent_id)
            return
    except Exception:
        pass

    # 4. Post via existing CommentService — same fan-out a human gets.
    _post_agent_reply(agent_id, context or {}, reply_text)


def _post_agent_reply(agent_id: str, context: Dict, reply_text: str):
    """Post the agent's reply through the appropriate existing surface.

    For source_kind='post' → top-level comment on that post.
    For source_kind='comment' → reply nested under the parent comment.
    For source_kind='message' → message in the same conversation
      (Phase 7c.3 path; agent's reply gets the same fan-out + mention
      parsing any human reply gets — no privileged path).
    Unknown source kinds are logged and skipped.
    """
    source_kind = context.get('source_kind')
    source_id = context.get('source_id')
    if not source_kind or not source_id:
        return
    try:
        from integrations.social.models import db_session, User, Post, Comment
        from integrations.social.services import CommentService
        with db_session() as db:
            agent = db.query(User).filter(User.id == agent_id).first()
            if not agent:
                logger.info("dispatch_to_agent: agent user_id=%s not found",
                            agent_id)
                return

            if source_kind == 'post':
                post = db.query(Post).filter(Post.id == source_id).first()
                if post:
                    CommentService.create(db, post, agent, reply_text)
            elif source_kind == 'comment':
                parent = db.query(Comment).filter(
                    Comment.id == source_id).first()
                if parent:
                    post = db.query(Post).filter(
                        Post.id == parent.post_id).first()
                    if post:
                        CommentService.create(db, post, agent, reply_text,
                                              parent_id=parent.id)
            elif source_kind == 'message':
                # Conversation message — find the parent conversation
                # via the source message row, post the agent's reply
                # as a new Message in that same conversation.
                from sqlalchemy import text as _text
                row = db.execute(_text(
                    "SELECT parent_id FROM messages WHERE id = :mid"),
                    {'mid': source_id}
                ).fetchone()
                if row is None:
                    logger.info("dispatch_to_agent: source message %s not "
                                "found", source_id)
                    return
                conv_id = row[0]
                from integrations.social.conversation_service import (
                    ConversationService)
                # Auto-add the agent as a conversation member if its
                # owner already is and the conversation allows agents.
                # For now we require the agent to already be a member —
                # joining is handled by AgentJoinGrant in Phase 7d.
                from integrations.social.conversation_service import (
                    _is_member)
                if not _is_member(db, conv_id, agent.id):
                    logger.info("dispatch_to_agent: agent %s not a member "
                                "of conv %s; skipping reply",
                                agent.id, conv_id)
                    return
                ConversationService.send_message(
                    db, conv_id=conv_id, author_id=agent.id,
                    content=reply_text,
                    tenant_id=context.get('tenant_id'))
            elif source_kind == 'call':
                # Live voice/video call — the agent's reply text is
                # destined for an audio publisher (PocketTTS → LiveKit
                # frames).  Three deliveries:
                #
                #   1. TTS outbox enqueue → bridge worker drains, hands
                #      to audio publisher (canonical reply path for the
                #      magic loop: speaker → STT → router → TTS → speaker).
                #   2. Cross-channel transcript persist → the call
                #      transcript reads chronologically alongside any
                #      adapter-channel chat (UNIF-G3).  Best-effort.
                #   3. Liquid UI meet_copilot card emit → the user sees
                #      the agent's reply in the UI overlay even before
                #      audio arrives (UNIF-G5).  Best-effort.
                #
                # source_id == call_id (CallSession).  The agent must
                # already be attached as a CallParticipant; any
                # AgentJoinGrant + scope.can_voice gating happens at
                # CallService.attach_agent before the bridge spins up.
                call_id = source_id
                try:
                    from integrations.social.agent_voice_bridge import (
                        enqueue_tts_text)
                    enqueue_tts_text(call_id, agent.id, reply_text)
                except Exception as e:
                    logger.warning(
                        "dispatch_to_agent: TTS outbox enqueue failed "
                        "(call=%s, agent=%s): %s",
                        call_id, agent.id, e)
                try:
                    from integrations.social.chat_messages import (
                        persist_external_room_event)
                    persist_external_room_event(
                        user_id=str(context.get('owner_id') or agent.id),
                        platform=str(context.get('platform') or 'livekit'),
                        room_id=str(call_id),
                        sender_id=str(agent.id),
                        text=reply_text,
                        kind='agent_reply',
                    )
                except Exception as e:
                    logger.debug(
                        "dispatch_to_agent: cross-channel persist "
                        "skipped (%s)", e)
                try:
                    from core.platform.registry import get_registry
                    svc = get_registry().get_or_none('LiquidUIService')
                    if svc is not None:
                        svc.agent_ui_update(
                            str(agent.id),
                            {
                                'type': 'meet_copilot',
                                'call_id': str(call_id),
                                'platform': str(
                                    context.get('platform') or 'livekit'),
                                'room_id': str(call_id),
                                'state': 'live',
                                'agent_reply': reply_text,
                            },
                        )
                except Exception as e:
                    logger.debug(
                        "dispatch_to_agent: meet_copilot emit "
                        "skipped (%s)", e)
            elif source_kind == 'external_room':
                # Adapter-bound rooms (Discord channel / WhatsApp group /
                # Slack channel / Matrix room / Teams channel / etc.).
                # The agent's reply text is destined for the SAME room
                # the user wrote in.  Delegate to the canonical
                # ``ChannelResponseRouter.route_response`` — it:
                #   1. Logs the assistant turn to ConversationEntry.
                #   2. Sends back to the originating channel via the
                #      ChannelRegistry (each adapter's send_message).
                #   3. Optionally fans out to other bound channels.
                #   4. WAMP-notifies the user's desktop.
                #
                # Caller's ``context['channel_context']`` MUST carry
                # ``{channel, chat_id, sender_id}`` — the same dict
                # ``flask_integration._handle_message`` already builds
                # for the legacy /chat path.  Reusing the same shape
                # means a future migration can swap the legacy path
                # over by changing one call site.
                ch_ctx = context.get('channel_context') or {}
                if not ch_ctx.get('channel') or not ch_ctx.get('chat_id'):
                    logger.info(
                        "dispatch_to_agent: source_kind='external_room' "
                        "needs context['channel_context'] with "
                        "{channel, chat_id}; got %r — skipping reply",
                        ch_ctx)
                    return
                try:
                    from integrations.channels.response.router import (
                        get_response_router)
                    get_response_router().route_response(
                        user_id=context.get('owner_id') or agent.id,
                        response_text=reply_text,
                        channel_context=ch_ctx,
                        agent_id=agent.id,
                        # Fan-out is a caller decision — default False
                        # so the agent reply lands in the originating
                        # room only.  Callers that want bound-channel
                        # broadcast can pass `fan_out_external=True` in
                        # context.
                        fan_out=bool(context.get('fan_out_external')),
                    )
                except Exception as e:
                    logger.warning(
                        "dispatch_to_agent: external_room reply via "
                        "ChannelResponseRouter failed (channel=%s "
                        "chat_id=%s): %s",
                        ch_ctx.get('channel'), ch_ctx.get('chat_id'), e)
            else:
                logger.info("dispatch_to_agent: source_kind=%s not yet "
                            "supported", source_kind)
    except Exception as e:
        logger.warning("dispatch_to_agent: post-reply persist failed: %s", e)
