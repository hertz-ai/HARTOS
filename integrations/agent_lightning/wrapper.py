"""
Agent Lightning Wrapper

Wraps AutoGen agents with Agent Lightning instrumentation for training and optimization.
Provides minimal-change integration with automatic tracing.
"""

import logging
import time
import json
import weakref
from typing import Any, Dict, List, Optional, Callable
from datetime import datetime
from functools import wraps

from .config import get_agent_config, is_enabled
from .tracer import LightningTracer
from .rewards import RewardCalculator, RewardType

logger = logging.getLogger(__name__)


# Instrumentation patches the real AutoGen agent in place.  Keep a weak lookup
# to that existing wrapper so the lifecycle can attach the final, verified
# outcome to the same trace without changing GroupChat identity or introducing
# a second training pipeline.
_instrumented_wrappers = weakref.WeakValueDictionary()
_agent_wrappers = weakref.WeakKeyDictionary()


def _is_recoverable_generation_failure(exc) -> bool:
    """True when the serving engine failed to produce THIS generation.

    Decided by the OpenAI-compatible exception class and status range every
    engine speaks (llama.cpp, vLLM, TGI, hosted) — never by an engine's
    message text.  5xx: the engine could not serve the reply (llama.cpp
    --jinja answers 500 when the model's tool-call text will not parse;
    other engines fail their own way).  A connection dropped or timed out
    mid-generation is the same class of event.  4xx is the caller's request
    (context overflow, auth) and is left to its own handlers.

    Not recoverable: the wire hook's own answer that no completion came
    (core.llm_outbound_logger.is_no_completion_answer, read by its error
    code): its 502 for a 2xx reply that carried no completion, and its 503
    for the node's own model still loading when the hook's wait for it ran
    out (#291E; a re-sample would only wait the same bound again).  The
    provider sent nothing, so a re-sample only spends calls; the hook
    already tells the SDK not to retry it.  Re-sampled, one
    entry answering 200 with no choices cost 3 calls and the person got this
    wrapper's fallback sentence as the Assistant's answer (review of
    f8af9b3af); propagated, the turn fails as a failed turn.
    """
    try:
        import openai
    except ImportError:
        return False
    if isinstance(exc, openai.APIConnectionError):
        return True
    if not (isinstance(exc, openai.APIStatusError) and exc.status_code >= 500):
        return False
    from core.llm_outbound_logger import is_no_completion_answer
    return not is_no_completion_answer(exc)


def _describe_llm_failure(exc) -> str:
    """The failure, with the endpoint it happened on.

    Sibling of ``_is_recoverable_generation_failure``: that one reads the
    exception's CLASS to decide what to do, this one reads its IDENTITY to
    say what happened.  Both exist because ``str(exc)`` is not enough.

    ``openai.APIConnectionError``'s message is the constant string
    ``"Connection error."`` — the SDK raises it as
    ``APIConnectionError(request=request) from err`` for ANY failure inside
    ``httpx.send``, so the two facts that identify it live on the object and
    never in its message:

        exc.request.url   the endpoint that was dialled
        exc.__cause__     the real error, e.g. WinError 10061 / a closed client

    Measured 2026-09-09: eleven generations failed in one reuse drive and all
    eleven logged only ``Connection error.``, on a box with two live LLM
    endpoints (:5000, :8080) and two dead ones (:8081, :6777).  "the expert
    tier answered 5xx" and "we dialled a dead port" want opposite fixes and
    were indistinguishable.  model_registry.py:515 records the same chain
    costing a live investigation on 2026-09-03.

    Endpoint FIRST so it survives the callers' truncation.  Never raises: it
    runs inside ``except`` on the chat hot path, where a throwing formatter
    would turn a recoverable generation failure into a crash.
    """
    parts = []
    try:
        url = getattr(getattr(exc, 'request', None), 'url', None)
        if url:
            parts.append('endpoint=%s' % (url,))
    except Exception as e:
        logger.debug('LLM failure has no readable request url: %r', e)
    try:
        msg = str(exc)
    except Exception:
        msg = ''
    parts.append(msg or type(exc).__name__)
    try:
        cause = exc.__cause__
        if cause is not None:
            ctext = str(cause)
            # A 5xx already carries its status and body in `msg`; only append
            # a cause that says something the message does not.
            if ctext and ctext not in msg:
                parts.append('cause=%s: %s' % (type(cause).__name__, ctext))
    except Exception as e:
        logger.debug('LLM failure cause unreadable: %r', e)
    return ' | '.join(parts)


class AgentLightningWrapper:
    """
    Wraps an AutoGen agent with Agent Lightning instrumentation

    Provides:
    - Automatic tracing of agent interactions
    - Reward tracking for reinforcement learning
    - Performance monitoring
    - Zero impact on agent behavior (transparent wrapper)

    Registered as a virtual subclass of autogen.Agent so isinstance()
    checks pass in GroupChat speaker selection and transition validation.
    """

    def __init__(
        self,
        agent: Any,
        agent_id: str,
        track_rewards: bool = True,
        auto_trace: bool = True
    ):
        """
        Initialize wrapper

        Args:
            agent: AutoGen agent to wrap
            agent_id: Unique identifier for this agent
            track_rewards: Enable reward tracking
            auto_trace: Enable automatic tracing
        """
        # Ensure the autogen.Agent ABC registration is in place before this
        # wrapper participates in any GroupChat isinstance() check (deferred
        # off module-load to keep autogen out of the boot import — see the
        # _ensure_autogen_agent_registration docstring below).
        _ensure_autogen_agent_registration()

        self.agent = agent
        self.agent_id = agent_id
        self.track_rewards = track_rewards
        self.auto_trace = auto_trace

        # Get agent-specific configuration
        self.config = get_agent_config(agent_id)

        # Initialize components
        self.tracer = LightningTracer(agent_id) if auto_trace else None
        self.reward_calculator = RewardCalculator(agent_id) if track_rewards else None

        # Execution tracking
        self.execution_count = 0
        self.start_time = None
        self.current_span_id = None

        # Wrap agent methods
        self._wrap_agent_methods()

        logger.info(f"AgentLightningWrapper initialized for {agent_id}")

    def _wrap_agent_methods(self):
        """Wrap key agent methods for instrumentation"""
        if not is_enabled():
            logger.info("Agent Lightning disabled, skipping method wrapping")
            return

        # Wrap generate_reply if it exists (AutoGen pattern)
        if hasattr(self.agent, 'generate_reply'):
            original_generate_reply = self.agent.generate_reply
            self.agent.generate_reply = self._wrap_generate_reply(original_generate_reply)

        # Wrap _execute_function if it exists (tool execution)
        if hasattr(self.agent, '_execute_function'):
            original_execute = self.agent._execute_function
            self.agent._execute_function = self._wrap_tool_execution(original_execute)

    def _wrap_generate_reply(self, original_func: Callable) -> Callable:
        """Wrap generate_reply method"""
        @wraps(original_func)
        def wrapped(*args, **kwargs):
            # Start span
            span_id = None
            if self.tracer:
                span_id = self.tracer.start_span(
                    span_type='generate_reply',
                    context={'args': str(args)[:200], 'kwargs': str(kwargs)[:200]}
                )
                self.current_span_id = span_id

            start_time = time.time()

            try:
                # Execute original function
                result = original_func(*args, **kwargs)

                # Calculate execution time
                execution_time = time.time() - start_time

                # Emit events
                if self.tracer and span_id:
                    self.tracer.emit_prompt(
                        span_id=span_id,
                        prompt=str(args)[:500],
                        context={'execution_time': execution_time}
                    )

                    self.tracer.emit_response(
                        span_id=span_id,
                        response=str(result)[:500],
                        context={'execution_time': execution_time}
                    )

                    # End span
                    self.tracer.end_span(
                        span_id=span_id,
                        status='success',
                        result={'execution_time': execution_time}
                    )

                self.execution_count += 1
                return result

            except Exception as e:
                logger.error("Error in generate_reply: %s", _describe_llm_failure(e))

                # Track failure
                if self.tracer and span_id:
                    self.tracer.end_span(
                        span_id=span_id,
                        status='error',
                        result={'error': str(e)}
                    )

                # Negative reward for failure
                if self.reward_calculator:
                    reward = self.reward_calculator.calculate_reward(
                        reward_type=RewardType.TASK_FAILURE,
                        context={'error': str(e)}
                    )

                    if self.tracer and span_id:
                        self.tracer.emit_reward(span_id, reward)

                # The engine failed to serve THIS generation (5xx, or the
                # connection dropped/timed out mid-reply).  Classified by
                # exception class and status range, never by an engine's
                # message text (_is_recoverable_generation_failure), so one
                # ladder covers llama.cpp, vLLM/TGI or a hosted endpoint.
                # Before this ladder the exception propagated:
                # get_response_group moved the action to `error`, the
                # lifecycle FSM rejected the transition repeatedly (600+
                # "Invalid transition" lines) and the STUCK-LOOP guard fired
                # after 5 stuck iterations — ~20-30 wasted completions per
                # incident (langchain.log 2026-05-14, 22 occurrences).
                if _is_recoverable_generation_failure(e):
                    # Re-sample the same request first: a single bad sample
                    # (unescaped quote, emoji or mid-string truncation in a
                    # tool call; a dropped socket) is the common cause, and
                    # autogen agents sample at temp>0, so re-running
                    # generate_reply usually clears it.
                    _GEN_RETRIES = 2
                    _last_exc = e
                    for _attempt in range(1, _GEN_RETRIES + 1):
                        logger.warning(
                            "[LLM-GEN-FAIL] %s (attempt %d/%d) — re-sampling "
                            "generate_reply. Error: %s",
                            type(_last_exc).__name__, _attempt, _GEN_RETRIES,
                            _describe_llm_failure(_last_exc)[:400])
                        try:
                            _retry_result = original_func(*args, **kwargs)
                            logger.info(
                                "[LLM-GEN-FAIL] recovered on retry %d",
                                _attempt)
                            return _retry_result
                        except Exception as _retry_exc:
                            _last_exc = _retry_exc
                            if not _is_recoverable_generation_failure(_retry_exc):
                                # A different class of failure on retry —
                                # stop re-sampling, fall through to report
                                # + fallback.
                                break

                    # Route to the canonical self-heal pipeline so a SUSTAINED
                    # pattern on this agent's model creates a self_heal goal.
                    # Same helper every subsystem uses — pattern_key
                    # 'RuntimeError::llm.<agent_id>::generate_reply' lets
                    # SelfHealingDispatcher cluster repeated occurrences.
                    _failure_kind = ('generation_5xx'
                                     if getattr(e, 'status_code', None)
                                     else 'generation_connection')
                    try:
                        from hartos.exception_collector import report_subsystem_failure
                        report_subsystem_failure(
                            subsystem='llm',
                            identifier=str(self.agent_id),
                            exc=e,
                            function='generate_reply',
                            failure_kind=_failure_kind,
                            retries_exhausted=_GEN_RETRIES,
                        )
                    except Exception:
                        pass

                    logger.error(
                        "[LLM-GEN-FAIL] engine failed this generation after %d "
                        "retries (%s: %s).  Returning the fallback reply "
                        "instead of propagating, to avoid lifecycle FSM "
                        "churn.", _GEN_RETRIES,
                        type(_last_exc).__name__,
                        _describe_llm_failure(_last_exc)[:400])
                    # States what happened and asks the person for nothing
                    # (owner ruling 2026-12-02; #291E W2).
                    return (
                        "I had trouble getting a usable response from the "
                        "model for that step."
                    )

                raise

        return wrapped

    def record_verified_task_outcome(self, succeeded: bool, context: Optional[Dict] = None) -> None:
        """Record a ledger-verified task outcome on this agent's trace.

        A reply or tool invocation only proves that an attempt occurred.  The
        lifecycle invokes this after it has accepted a concrete receipt, so
        Agent Lightning learns from the same outcome the task ledger exposes.
        """
        if not self.reward_calculator or not self.tracer:
            return
        context = dict(context or {})
        context['success'] = bool(succeeded)
        span_id = self.tracer.start_span('verified_task_outcome', context)
        reward_type = RewardType.TASK_COMPLETION if succeeded else RewardType.TASK_FAILURE
        reward = self.reward_calculator.calculate_reward(reward_type, context)
        self.tracer.emit_reward(span_id, reward, context)
        self.tracer.end_span(
            span_id,
            'success' if succeeded else 'error',
            {'verified': True, 'success': bool(succeeded)},
        )

    def _wrap_tool_execution(self, original_func: Callable) -> Callable:
        """Wrap tool execution method"""
        @wraps(original_func)
        def wrapped(*args, **kwargs):
            # Emit tool call event
            if self.tracer and self.current_span_id:
                self.tracer.emit_tool_call(
                    span_id=self.current_span_id,
                    tool_name=str(args[0]) if args else 'unknown',
                    tool_args=str(args[1:])[:200] if len(args) > 1 else '',
                    context=kwargs
                )

            start_time = time.time()

            try:
                # Execute original function
                result = original_func(*args, **kwargs)

                execution_time = time.time() - start_time

                # Tool execution reward
                if self.reward_calculator:
                    reward = self.reward_calculator.calculate_reward(
                        reward_type=RewardType.TOOL_USE_EFFICIENCY,
                        context={
                            'execution_time': execution_time,
                            'success': True
                        }
                    )

                    if self.tracer and self.current_span_id:
                        self.tracer.emit_reward(self.current_span_id, reward)

                return result

            except Exception as e:
                logger.error("Error in tool execution: %s", _describe_llm_failure(e))

                # Negative reward for tool failure
                if self.reward_calculator:
                    reward = self.reward_calculator.calculate_reward(
                        reward_type=RewardType.TASK_FAILURE,
                        context={'error': str(e), 'tool': True}
                    )

                    if self.tracer and self.current_span_id:
                        self.tracer.emit_reward(self.current_span_id, reward)

                raise

        return wrapped

    def emit_custom_reward(self, reward_value: float, context: Optional[Dict] = None):
        """
        Emit custom reward value

        Args:
            reward_value: Reward value
            context: Optional context
        """
        if self.tracer and self.current_span_id:
            self.tracer.emit_reward(self.current_span_id, reward_value, context)

    def get_statistics(self) -> Dict[str, Any]:
        """
        Get agent statistics

        Returns:
            Dictionary with statistics
        """
        stats = {
            'agent_id': self.agent_id,
            'execution_count': self.execution_count,
            'config': self.config
        }

        if self.tracer:
            stats['tracer_stats'] = self.tracer.get_statistics()

        if self.reward_calculator:
            stats['reward_stats'] = self.reward_calculator.get_statistics()

        return stats

    def __getattr__(self, name: str):
        """Delegate attribute access to wrapped agent"""
        return getattr(self.agent, name)

    def __repr__(self) -> str:
        return f"AgentLightningWrapper({self.agent_id}, wrapped={self.agent.__class__.__name__})"


def record_verified_outcome(agent_id: str, succeeded: bool, context: Optional[Dict] = None) -> bool:
    """Attach a canonical lifecycle outcome to an already-instrumented agent."""
    wrapper = _instrumented_wrappers.get(agent_id)
    if wrapper is None:
        return False
    wrapper.record_verified_task_outcome(succeeded, context)
    return True


def record_verified_outcome_for_agents(agents, succeeded: bool,
                                       context: Optional[Dict] = None) -> bool:
    """Credit the instrumented participant that actually owns this chat.

    CREATE and REUSE may both have wrappers alive for the same session key.
    The registered GroupChat is the canonical ownership boundary, so matching
    its real participant objects avoids rewarding the inactive flow.
    """
    for agent in agents or ():
        # A GroupChat may carry a participant that cannot be weak-referenced
        # (a plain object, a slotted class).  WeakKeyDictionary.get raises
        # TypeError on those, which would abandon the scan before reaching a
        # real instrumented agent later in the list -- the outcome would then
        # look "not credited" for a reason that has nothing to do with it.
        try:
            wrapper = _agent_wrappers.get(agent)
        except TypeError:
            logger.debug(
                'Skipping non-weak-referenceable GroupChat participant %r '
                'while crediting a verified outcome', type(agent).__name__)
            continue
        if wrapper is not None:
            wrapper.record_verified_task_outcome(succeeded, context)
            return True
    return False


# Register as virtual subclass of autogen.Agent so isinstance() checks pass
# in GroupChat (speaker selection, transition validation, graph validity).
# This is the ABC way to say "this class IS-A Agent" without inheriting.
#
# Deferred (was a module-level `import autogen; autogen.Agent.register(...)`):
# importing autogen at module-load time drags google.api_core (~7.6s) +
# the contrib->llmlingua->torch (~4.2s) chain onto the backend-boot path
# (this module is imported transitively via hart_intelligence_entry ->
# create_recipe).  The registration only needs to be in place BEFORE the
# first `isinstance(wrapper, autogen.Agent)` check in GroupChat — and by
# the time ANY wrapper is constructed autogen is already imported (the
# agent being wrapped is itself an autogen agent).  So we register once,
# lazily, from __init__.  IS-A semantics are byte-for-byte identical.
_AUTOGEN_ABC_REGISTERED = False


def _ensure_autogen_agent_registration() -> None:
    """Idempotently register this class as a virtual subclass of
    ``autogen.Agent``.  Safe no-op if autogen is missing or its Agent ABC
    doesn't support ``register()``.  Called from __init__ (autogen is
    guaranteed loaded by then)."""
    global _AUTOGEN_ABC_REGISTERED
    if _AUTOGEN_ABC_REGISTERED:
        return
    try:
        import autogen
        autogen.Agent.register(AgentLightningWrapper)
        _AUTOGEN_ABC_REGISTERED = True
    except (ImportError, AttributeError):
        # autogen not installed or Agent doesn't support register().
        # Mark done so we don't retry on every construction.
        _AUTOGEN_ABC_REGISTERED = True


def instrument_autogen_agent(
    agent: Any,
    agent_id: str,
    track_rewards: bool = True,
    auto_trace: bool = True
) -> Any:
    """
    Instrument an AutoGen agent in place and return the SAME agent.

    Args:
        agent: AutoGen agent
        agent_id: Agent identifier
        track_rewards: Enable reward tracking
        auto_trace: Enable automatic tracing

    Returns:
        ``agent`` itself, with its generate_reply / _execute_function traced.
        Never the AgentLightningWrapper.

    The wrapper patches the agent's own methods (_wrap_agent_methods), so the
    tracing lives on the agent and the patched methods keep the wrapper alive.
    Returning the wrapper put a proxy into the GroupChat of both callers
    (create_recipe, reuse_recipe).  AutoGen keys each peer's message buffer by
    agent identity; the proxy forwards send() to the real agent, so the
    manager filed every reply under the real agent while run_chat read
    last_message(proxy) -- the manager's own broadcast to the proxy -- and
    logged that as the agent's turn.  Measured 2026-09-13 (CREATE, agent
    87400889007): 25 "Execute Action" dispatches, 24 logged back as the
    Assistant's reply; replaying one logged request returned a tool call twice
    and new prose once, so the model never echoed.  Guarded by
    tests/unit/test_lightning_instrumented_agent_speaks_as_itself.py.
    """
    if not is_enabled():
        logger.info("Agent Lightning disabled, returning unwrapped agent")
        return agent

    wrapper = AgentLightningWrapper(
        agent=agent,
        agent_id=agent_id,
        track_rewards=track_rewards,
        auto_trace=auto_trace
    )
    _instrumented_wrappers[agent_id] = wrapper
    _agent_wrappers[agent] = wrapper
    return agent


__all__ = [
    'AgentLightningWrapper',
    'instrument_autogen_agent',
    'record_verified_outcome',
    'record_verified_outcome_for_agents',
]
