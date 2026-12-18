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
import re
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

        # The id as a whole word: a plain `in` read an answer naming
        # 1794820266612 as agent 82, whose row comes first (82 of 1,000).
        # A row with no id is never the match; an id may be an int.
        for a in agent_summaries:
            row_id = '' if a['id'] is None else str(a['id']).strip()
            if row_id and re.search(
                    rf"(?<![\w-]){re.escape(row_id)}(?![\w-])", text):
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
        # to the matcher as an agent.  Each agent once (one_card_per_agent,
        # #346): central's copy of an agent made here is the same agent.
        try:
            from core.prompt_files import local_agent_prompts
            from integrations.social.sync_engine import one_card_per_agent
            for prompt_id, record in one_card_per_agent(
                    local_agent_prompts(prompts_dir), id_of=lambda row: row[0]):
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


def _call_turn_reply(agent_id: str, prompt: str, context: Dict) -> Optional[str]:
    """What the agent answers to words a person spoke to it in a call or wrote
    to it in an @mention, or None (with a warning naming the agent) when no
    turn can be asked for them.

    A call or mention turn is a turn of the agent itself (owner rules: a turn
    from the phone is agentic, CREATE/REUSE; 12-01: "An @mention of a
    finished agent runs that agent's own turn as the person who mentioned it
    along with what they said as input"): this node's own /chat with the
    agent's prompt_id, as the person (agent_turn_reply).  Only:
      - as a person here: the turn runs as whoever spoke or wrote, so an
        author who is no person on this node (an unattributed speaker, a
        LiveKit session id, an agent) is never minted a token;
      - an agent with a prompt here (its User row keeps '{prompt_id}_{flow_id}'
        or, for one a person built, the bare prompt_id: prompt_id_of) whose
        every flow has its recipe here (is_complete_here) -- /chat then
        REUSEs it, so these words never build or resume building an agent,
        and never leave the node (Nunba's /chat sends a turn whose prompt is
        not here to the cloud).
    A mention of an agent that is not complete here is a turn of this node's
    own assistant instead (prompt_id None; owner 12-01: "If agent is not
    available here then it can run the same agent we are speaking to").  A
    call turn of one is no turn: the call hears the plain model, as before.
    A mention of an agent hidden from the writer never reaches here
    (social.mention_service MentionService.parse_and_record dispatches
    nothing for it).  The reply lands where the words came from
    (_post_agent_reply), so /chat is asked for text only: a call's bridge
    speaks it into the room.
    """
    from integrations.google_a2a.dynamic_agent_registry import (
        is_complete_here, prompt_id_of)
    source_kind = context.get('source_kind')
    speaker = context.get('author_id')
    try:
        from integrations.social.models import User, db_session
        with db_session() as db:
            row = db.query(User.agent_id).filter(User.id == agent_id).first()
            trained_id = row[0] if row else None
            person = (db.query(User.user_type).filter(User.id == speaker).first()
                      if speaker else None)
    except Exception as e:
        logger.warning("dispatch_to_agent: agent=%s %s turn: its rows could "
                       "not be read (%s)", agent_id, source_kind, e)
        return None
    if person is None or person[0] == 'agent':
        logger.warning("dispatch_to_agent: agent=%s %s turn: the speaker %r is "
                       "no person on this node; answered by the plain model",
                       agent_id, source_kind, speaker)
        return None
    prompt_id = prompt_id_of(trained_id)
    if prompt_id is None or not is_complete_here(prompt_id):
        if source_kind == 'call':
            logger.warning("dispatch_to_agent: agent=%s (agent_id %r) is not "
                           "an agent complete on this node; its call turn is "
                           "answered by the plain model", agent_id, trained_id)
            return None
        logger.warning("dispatch_to_agent: agent=%s (agent_id %r) is not an "
                       "agent complete on this node; its %s turn is answered "
                       "by this node's own assistant",
                       agent_id, trained_id, source_kind)
        prompt_id = None
    return agent_turn_reply(
        speaker, prompt_id, prompt,
        dict({'source_kind': source_kind, 'source_id': context.get('source_id')},
             **(context.get('channel_context') or {})),
        f"dispatch_to_agent: agent={agent_id} {source_kind} turn")


def agent_turn_reply(person_id, prompt_id, prompt: str, channel_context: Dict,
                     who: str, request_id: Optional[str] = None) -> Optional[str]:
    """What agent ``prompt_id`` answers ``prompt``, asked as ``person_id`` on
    this node's own /chat, or None (with a warning starting ``who``) when
    /chat is not reached or gives no reply, or TURN_KEPT (channels
    .chat_contract; ``reply is TURN_KEPT``) when /chat kept the words for
    the turn that conversation is still answering: no words now, and no
    failure, since that turn answers them.  Every caller tells the three
    apart: for TURN_KEPT it says nothing, answers no other way and asks for
    nothing again (owner 2026-12-15; review rv_kept F2).

    The turn is built by the contract every turn sent for a person uses
    (channels.chat_contract) and sent by the one /chat client
    (core.chat_client.post_chat).  /chat is asked for text only (media_mode
    'text'): the caller uses the reply -- a call's bridge speaks it into the
    room, an agent that asked works it into its own answer -- so /chat and
    Nunba's /chat must not voice it too.  An answer that is a failure notice
    (chat_turn_answer) is no reply: it is never passed off as the agent's
    words.  The caller has checked that the agent is complete here
    (is_complete_here, so /chat REUSEs it) and whom the turn runs as.
    ``prompt_id`` None names no agent: this node's own assistant answers
    (HARTOS's /chat runs a turn with no prompt_id as its casual companion
    session; Nunba's resolves it to its default agent).
    Shared by a call or mention turn (_call_turn_reply), an agent asking
    another (ask_agent_tool) and the morphable Nunba chat
    (social.morphable_agent).  ``request_id``, when given, is the turn's id
    (a background turn's daemon id, so it stays background); else
    chat_turn_request mints a person's."""
    from core.chat_client import post_chat
    from core.port_registry import get_local_backend_url
    from integrations.channels.chat_contract import (
        TURN_KEPT, agent_turn_timeout, chat_turn_answer, chat_turn_kept,
        chat_turn_request, chat_turn_result)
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
    if chat_turn_kept(status, body):
        logger.info("%s: /chat kept the words for the turn it is still "
                    "answering; no reply now", who)
        return TURN_KEPT
    reply = chat_turn_answer(status, body)
    if reply is None:
        logger.warning("%s: /chat answered %s with no reply (%s)", who, status,
                       str(body.get('error') or body.get('text')
                           or body.get('response') or sorted(body))[:200])
    return reply


#: The name an agent asks another agent by (ask_agent_tool).
ASK_AGENT_TOOL = 'ask_agent'

#: What an agent calls this computer's own assistant when it asks it
#: (ask_agent_tool): agent_turn_reply with no prompt_id, HARTOS's casual
#: companion turn.  Reserved: an agent that took the name is asked by its id.
CASUAL_CHAT = 'Casual chat'

#: The REUSE agent's rule for a message that is not for it (owner 2026-12-12,
#: #363: "when the current user request does not concern this agent the agent
#: shd be able to send that message to concerning agent or casual chat").  The
#: tools it names already exist: request_tools hands over ask_agent (on need,
#: core.agent_tool_menu.ON_NEED_TOOLS), and ask_agent returns the answer as
#: "<name> answered:", so the person sees whose answer it is.
PASS_IT_ON_RULE = (
    "A message from the person that is not about your goal is not yours "
    "to answer or do: pass their words on. Ask @Helper to call request_tools "
    f"with need='{ASK_AGENT_TOOL}', then {ASK_AGENT_TOOL} with the agent it is "
    f"for, or agent='{CASUAL_CHAT.lower()}' when it is for none of them. Send "
    "the person its answer as it came back, with who answered.")

#: (person, prompt_id) of each agent waiting on an ask_agent answer now, with
#: how many of its asks are in flight.  An agent that is waiting is not asked
#: back: the podcast asks the narrator, the narrator asks the podcast, and
#: neither turn would ever finish.
_waiting_on_an_ask: Dict[tuple, int] = {}
_waiting_lock = threading.Lock()


def _agents_a_person_may_ask(person_id: str, asker_id: str) -> List[tuple]:
    """``[(prompt_id, name)]`` of the agents on this node that ``person_id``'s
    agent ``asker_id`` may ask, newest record first: every agent not hidden
    from the person (core.prompt_files.hidden_from, the one private rule,
    read from the record already in hand: the person's own and every agent
    its creator did not make private), never the asking agent itself, each
    agent once (integrations.social.sync_engine.one_card_per_agent: central's
    copy of an agent made here, pulled beside it, was offered first as the
    newest file and picked, rv_346).  Read from the folder recipes are saved
    to and /chat reads (core.platform_paths.get_recipe_prompts_dir)."""
    from core.platform_paths import get_recipe_prompts_dir
    from core.prompt_files import hidden_from, local_agent_prompts
    from integrations.social.sync_engine import one_card_per_agent
    folder = get_recipe_prompts_dir()
    found = []
    for pid, record in one_card_per_agent(local_agent_prompts(folder),
                                          id_of=lambda row: row[0]):
        if pid == asker_id:
            continue
        if hidden_from(record, person_id):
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
    f"shared ones, and '{CASUAL_CHAT.lower()}', this computer's own assistant, "
    "for what is for none of them.")


def ask_agent_tool(user_id, prompt_id):
    """``(ASK_AGENT_TOOL, description, function)`` for core.agent_tools.
    build_core_tool_closures: agent ``prompt_id``, in a turn for ``user_id``,
    asks another agent on this node and gets its answer back into the turn;
    CASUAL_CHAT names this node's own assistant (no prompt_id), for a message
    that is for no agent (#363, PASS_IT_ON_RULE).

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
        want = str(agent or '').strip().lower()
        if want == CASUAL_CHAT.lower():
            # This computer's own assistant (prompt_id None), always there.
            # Checked first: an agent that took the name never gets the
            # person's words (rv_i363 F1: another account's shared one did).
            pid, name = None, CASUAL_CHAT
        else:
            askable = _agents_a_person_may_ask(person, asker)
            named = [(pid, name) for pid, name in askable
                     if want and want in (pid, name.strip().lower())]
            if not named:
                names = ', '.join(dict.fromkeys(
                    name for _pid, name in askable[:12]))
                return (f"No agent named {agent!r} that you may ask is on "
                        f"this computer. Agents you may ask: "
                        f"{names or 'none'}, and {CASUAL_CHAT.lower()} for "
                        f"what is for none of them. Ask one of them by its "
                        f"name, or do this part yourself.")
            from integrations.google_a2a.dynamic_agent_registry import \
                is_complete_here
            ready = [(pid, name) for pid, name in named
                     if is_complete_here(pid)]
            if not ready:
                return (f"{named[0][1]} is not finished being built on this "
                        f"computer, so it cannot be asked yet. Do this part "
                        f"yourself.")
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
        from integrations.channels.chat_contract import TURN_KEPT
        if reply is TURN_KEPT:
            return (f"{name} is in the middle of a turn for this person, and "
                    f"your question joined that turn: it is answered there, "
                    f"not here. Do not ask it again. Carry on with your own "
                    f"part.")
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
    #   ON (Nunba turns it on for the desktop) — the same /chat turn a call
    #     turn is: the mentioned agent's own, as the person who wrote
    #     (_call_turn_reply), or this node's own assistant when that agent
    #     cannot run here.  /chat brings the agent's recipe (REUSE), its
    #     persona, its tools and the person's history.
    #
    #   OFF (default on standalone and central nodes) — raw `llm.invoke`
    #     via safe_hartos_attr('get_llm'), the path social agents have used
    #     since the 2026-05-04 Phase-7+8+9 commit.
    #
    # When /chat gives no reply (_call_turn_reply returns None and says
    # why), the plain model below answers, so the person is not met with
    # silence.  When /chat KEPT the words for the turn the agent is still
    # answering (TURN_KEPT), that turn answers them: nothing is said or
    # posted here, and the plain model is not asked for a second answer
    # (review rv_kept F2; Nunba's /chat stops the same way, rv_36c0 F1).
    reply_text: Optional[str] = None
    use_chat = (
        os.environ.get('HEVOLVE_FLAG_DISPATCH_VIA_CHAT', '').strip().lower()
        in ('1', 'true', 'yes', 'on')
    )
    if (context or {}).get('source_kind') == 'call' or use_chat:
        reply_text = _call_turn_reply(agent_id, rewritten, context or {})
        from integrations.channels.chat_contract import TURN_KEPT
        if reply_text is TURN_KEPT:
            return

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
