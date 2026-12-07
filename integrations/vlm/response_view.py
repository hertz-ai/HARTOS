"""One reader for what the VLM loop reports — commands fired, and its reasoning.

WHY THIS MODULE EXISTS.  ``run_local_agentic_loop`` accumulates a record of
every iteration into ``extracted_responses`` and returns it with an
``exit_reason``, ON EVERY EXIT — done, max_iterations, timeout, stopped,
action_error.  Its own comment states the contract:

    status mirrors exit_reason: only 'done' is a real success.  Callers
    (LangChain router, autogen) can inspect exit_reason to craft an honest
    response instead of confidently lying when the loop timed out.

Four consumers read that structure.  ONE of them (``hart_intelligence_entry.
_handle_computer_action_tool``) honours the contract.  The other three were
written against message types the producer has never emitted:

    producer emits          'action'      'completion'   'error'
    three consumers parse   'analysis'    'next_action'

A filter that matches nothing fails SILENTLY — it yields an empty list, the
caller falls through to a default, and a plausible string comes back.  So the
defect survived every review and every test.

WHAT IT COST, measured 2026-09-11 against the recipes on disk:

    vlm_agent files banked                                    : 106
    recipe is EXACTLY the instruction restated (the fallback)  : 106
    recipe carrying a real observed step                       :   0

Every VLM-authored recipe step in the store is the instruction echoed back,
because ``create_recipe``'s extraction matched nothing and fell through to
``recipe_steps.append({"steps": instructions})``.  On the reuse side the same
fiction meant the tool handed the model its own request under the heading of
an observation.

The shape is the producer's, so the reader lives beside the producer.  A
consumer that renders it differently is free to; a consumer that PARSES it
again is a second source of truth for "what did the tool see", and those
drift — that is exactly how this happened.

Guarded by tests/unit/test_vlm_response_is_read_as_produced.py, whose drift
check reads the producer's own ``"type": "..."`` literals and fails if any
consumer compares against a type the producer cannot emit.
"""

from core.constants import TOOL_OBSERVATION_MAX_CHARS

# The producer's vocabulary, in the producer's words.  local_loop appends
# exactly these three and nothing else.  The drift guard re-derives this list
# from local_loop.py at test time rather than trusting this tuple, so a new
# producer type fails the suite instead of being silently dropped here.
VLM_MESSAGE_TYPES = ('action', 'completion', 'error')

# What the loop calls the tool when it records a step, so a banked recipe step
# names the tool that can actually replay it.
_REPLAY_TOOL = 'execute_windows_or_android_command'

# The heading a failure refusal lists the run's steps under
# (failure_refusal), whose sentences name it, so it is written once.
STEPS_HEADING = 'What it did before stopping'

# The problem sentence when the run's own account cannot be read.
_UNFINISHED = 'the computer-use run did not finish'

# Lines starting with these are grounding mechanics, not observations: they
# describe WHERE the model clicked, not WHAT it found.  Kept verbatim from the
# three inline copies this module replaces so the recipe text does not change
# shape for anything already reading it.
_NOISE_PREFIXES = ('Next Action:', 'Box ID:', 'box_centroid_coordinate:',
                   'value:')


def _clean(text):
    """Drop grounding mechanics, keep what was observed."""
    keep = []
    for line in str(text or '').split('\n'):
        if not line.strip().startswith(_NOISE_PREFIXES):
            keep.append(line)
    return '\n'.join(keep)


def observed_records(response):
    """The loop's own account of the run, oldest first.

    Returns ``[{kind, text, ok, iteration}]`` — one entry per recorded
    iteration.  ``kind`` is the producer's type verbatim.  This is the ONLY
    parse of ``extracted_responses``; every other function here renders what
    it returns.

    Never raises.  It runs on tool-return and error paths, where an exception
    would cost a result that was really produced.
    """
    out = []
    try:
        for msg in (response or {}).get('extracted_responses') or []:
            if not isinstance(msg, dict):
                continue
            kind = msg.get('type', '')
            content = msg.get('content', '')
            iteration = msg.get('iteration')

            if kind == 'action' and isinstance(content, dict):
                # The command fired, why, and what it produced.  `result` is
                # the action's real stdout for deterministic actions (shell,
                # read_file_and_understand) and is empty for a click.
                bits = []
                act = str(content.get('action') or '').strip()
                reasoning = _clean(content.get('reasoning')).strip()
                result = str(content.get('result') or '').strip()
                if act:
                    bits.append(act)
                if reasoning:
                    bits.append(reasoning)
                text = ' - '.join(bits)
                if result:
                    text = '%s\n    output: %s' % (text, result) if text \
                        else result
                out.append({'kind': kind, 'text': text,
                            'ok': bool(content.get('ok', True)),
                            'iteration': iteration})
            elif kind in ('completion', 'error'):
                out.append({'kind': kind, 'text': _clean(content).strip(),
                            'ok': kind != 'error', 'iteration': iteration})
            elif isinstance(content, dict):
                # An unknown type carrying structured content: keep it rather
                # than drop it.  Dropping is what produced this whole defect.
                out.append({'kind': kind or 'unknown',
                            'text': _clean(content.get('reasoning')
                                           or content.get('result') or '')
                            .strip(),
                            'ok': True, 'iteration': iteration})
            else:
                out.append({'kind': kind or 'unknown',
                            'text': _clean(content).strip(),
                            'ok': True, 'iteration': iteration})
    except Exception:
        return out
    return [r for r in out if r['text']]


def observation_text(response, max_chars=TOOL_OBSERVATION_MAX_CHARS):
    """What the machine showed, as text a model can read.  '' when nothing.

    Bounded because an unbounded screen dump would spend the very slot it is
    trying to inform (n_ctx 12288, ~6144/slot — #539/#734).  Empty in, empty
    out, so a caller can keep its plain sentence rather than append a blank
    section.  Never raises.
    """
    try:
        lines = ['- %s' % r['text'] for r in observed_records(response)]
        if not lines:
            return ''
        return '\n'.join(lines)[:max_chars]
    except Exception:
        return ''


def _last_step_result_unknown(response):
    """True when the loop's last action was let go of while still running.

    local_loop records such a step ok=None (its status 'unknown'): it did
    not fail and did not succeed, it may yet complete (review F2,
    2026-09-27).  Read from the raw record, since observed_records folds
    ok into a bool.
    """
    msgs = [m for m in (response or {}).get('extracted_responses') or []
            if isinstance(m, dict) and m.get('type') == 'action'
            and isinstance(m.get('content'), dict)]
    return bool(msgs) and msgs[-1]['content'].get('ok', True) is None


def outcome_summary(response):
    """An HONEST one-liner about how the loop ended, for any exit_reason.

    ``exit_reason`` is published by the producer precisely so a caller need
    not pretend success.  This is the one table of endings for the command
    tools' replies.  Direct chat
    (``hart_intelligence_entry._handle_computer_action_tool``) reads its
    pause sentence from here; its other endings are its own first-person
    lines, older than this table and kept as they are.
    """
    try:
        resp = response or {}
        reason = resp.get('exit_reason') or (
            'done' if resp.get('status') == 'success' else 'incomplete')
        n = len(observed_records(resp))
        secs = resp.get('execution_time_seconds') or 0
        # The one fact that decides a retry is said in this line as well as
        # in the listed steps: the line is also read on its own, as the
        # refusal's problem sentence (failure_refusal).
        unknown = (' Its last step was still running when it stopped; that '
                   'result is unknown - check its effect before repeating it.'
                   if reason in ('timeout', 'stopped')
                   and _last_step_result_unknown(resp) else '')
        return {
            'done': 'Completed in %.0fs after %d step(s).' % (secs, n),
            'timeout': 'Ran out of time after %.0fs (%d step(s)) before '
                       'finishing.' % (secs, n) + unknown,
            'max_iterations': 'Tried %d step(s) without reaching a clear '
                              'completion.' % n,
            'action_error': 'Hit errors on 3 consecutive actions after %d '
                            'step(s) and stopped.' % n,
            # Said about the owner, not to the model: "you resumed using the
            # computer" told the agent it was the one at the desk.
            'user_active': 'Paused because the owner started using this '
                           'computer after %d step(s).' % n,
            'stopped': "Stopped at the owner's request after %d step(s)." % n
                       + unknown,
            'grounding_failed': 'Could not reliably locate the UI element '
                                'after %d attempt(s).' % n,
            'no_progress': 'Stopped after %d step(s): it kept repeating a '
                           'step that brought nothing new.' % n,
            'consent_required': 'Did not act: the owner has not allowed '
                                'agents to control this computer yet.',
        }.get(reason, "Loop exited with reason '%s' after %d step(s)."
              % (reason, n))
    except Exception:
        return ''


def _refusal(tool, problem, reason, steps_listed):
    """The ToolRefused for a run that ended for ``reason`` without finishing:
    what to do and whether calling again can help follow from the reason."""
    from core.tool_refusal import (
        RETRY_AFTER_FIX, RETRY_LATER, RETRY_NEVER, ToolRefused)
    if reason == 'user_active':
        return ToolRefused(
            tool, problem,
            'The same step continues from the screen as it is on the next '
            'dispatch, once the owner is idle; of the steps listed under '
            '"%s", those that did not fail are '
            'done, so do not start the step over' % STEPS_HEADING,
            retry=RETRY_LATER)
    if reason in ('stopped', 'consent_required', 'destructive_operation'):
        # RETRY_NEVER carries the sentence that tells the person; the fix
        # keeps only what it adds (F3: said once).
        return ToolRefused(
            tool, problem,
            ('Say which of the steps listed were done and which were not, '
             'and do not take the computer again unless the person asks'
             if steps_listed else
             'Do not take the computer again unless the person asks'),
            retry=RETRY_NEVER)
    return ToolRefused(
        tool, problem,
        'Call it again only with a different approach than the steps '
        'listed under "%s"; the same instruction '
        'repeats them' % STEPS_HEADING, retry=RETRY_AFTER_FIX)


def failure_refusal(response, tool=_REPLAY_TOOL):
    """The core.tool_refusal.ToolRefused a command tool raises for a run that
    did not finish; None for one that did.  Its problem is outcome_summary's
    sentence, then the run's steps under STEPS_HEADING; what to do and
    whether calling again can help follow from the exit_reason.

    Owner 2026-11-09: every refusal says what was refused and what to do.
    Both command tools' failure replies were TOOL_FAILURE_RESULTS +
    outcome_summary + the observation, not built by refuse(), and after a
    pause the model restarted the step from its first sentence (live
    2026-11-21, agent 15004929489, 13:22:02 to 13:34:22).  Owner 2026-12-01
    (D2): a call that cannot be done raises, so CREATE's and REUSE's command
    tools raise this one refusal, which replaces the reply each built by hand
    and then through failure_reply; the executor's one catch answers the
    model with its text (core.tool_logging.refusal_for), which opens
    "Error:", so core.constants.tool_reply_failed reads it as failed.

    A run whose screen could not be captured (the response's message) says
    that the companion app is not running, as TOOL_FAILURE_RESULTS[1] said
    for REUSE, without its "try again".  Never raises: a reader that breaks
    leaves the plain problem sentence."""
    resp = response if isinstance(response, dict) else {}
    if resp.get('status') == 'success':
        return None
    try:
        reason = resp.get('exit_reason') or ''
        problem = outcome_summary(resp) or _UNFINISHED
        observed = observation_text(resp)
        no_screen = 'Failed to capture screenshot' in str(
            resp.get('message') or '')
    except Exception:
        reason, problem, observed, no_screen = '', _UNFINISHED, '', False
    if observed:
        problem = '%s\n%s:\n%s' % (problem, STEPS_HEADING, observed)
    if no_screen:
        from core.tool_refusal import RETRY_LATER, ToolRefused
        return ToolRefused(
            tool,
            "the screen of that computer could not be captured: the Hevolve "
            "AI companion app is not running on it. " + problem,
            'The person can open the companion app on that computer; this '
            'step can run once it is open', retry=RETRY_LATER)
    return _refusal(tool, problem, reason, bool(observed))


def refused_before_start(reason, refusal, tool=_REPLAY_TOOL):
    """The ToolRefused a command tool raises when integrations.vlm.safety
    refused its run before anything ran: ``reason`` 'destructive_operation'
    or 'consent_required' (vlm_adapter's exit_reason for the same two checks
    at its door) and ``refusal``, safety's own sentence, as the problem.

    Why here: CREATE's and REUSE's command tools make the same two checks
    and returned TOOL_FAILURE_RESULTS[0] + the sentence, each by hand; a
    run refused at the VLM's door answers through failure_refusal.  One
    table (_refusal) says what to do after either."""
    return _refusal(tool, str(refusal or '').strip() or _UNFINISHED,
                    reason, False)


def recipe_steps(response, fallback_instruction, tool_name=_REPLAY_TOOL):
    """The banked recipe's steps — what the run DID, not what it was asked.

    Falls back to the instruction only when the loop recorded nothing at all.
    Before this module that fallback fired 106 times out of 106, because the
    extraction above it matched no producer type.
    """
    steps = []
    try:
        for r in observed_records(response):
            steps.append({
                'steps': r['text'],
                'tool_name': tool_name,
                'agent_to_perform_this_action': 'Helper',
            })
    except Exception:
        pass
    if not steps:
        steps.append({
            'steps': fallback_instruction,
            'tool_name': tool_name,
            'agent_to_perform_this_action': 'Helper',
        })
    return steps
