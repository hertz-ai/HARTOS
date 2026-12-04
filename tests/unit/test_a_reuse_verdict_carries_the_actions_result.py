"""A REUSE verifier is told that its completed verdict is what later actions
read, so the verdict must carry the action's result itself.

Live 2026-11-29 06:48 IST (build #11, News Channel, request 1795915033):
action 1 read the BBC feed (10 real items reached the model), and its
verdict said "Successfully fetched and parsed the BBC RSS feed. The tool
returned 10 top headlines with full article links and summaries. The action
is complete."  The raw result was then removed for room, as the trim is
meant to do, so the combine step had a promise of 10 headlines and none of
them: it wrote "Ukraine war continues..." and "Climate summit reaches
breakthrough agreement..." with links that do not exist (0 of 3 real).  The
verifier's prompt said only "message": "message here".

What the verifier writes is for the model to decide; this pins that it is
told what its message is for, in both REUSE groups.
"""
import ast
import os

SRC = os.path.join(os.path.dirname(__file__), '..', '..', 'hartos',
                   'reuse_recipe.py')


def _verifier_prompts():
    tree = ast.parse(open(SRC, encoding='utf-8').read())
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        kw = {k.arg: k.value for k in node.keywords}
        name = kw.get('name')
        if (isinstance(name, ast.Constant) and name.value == 'StatusVerifier'
                and isinstance(kw.get('system_message'), ast.Constant)):
            found.append(kw['system_message'].value)
    return found


def test_both_reuse_verifiers_are_built_here():
    assert len(_verifier_prompts()) == 2


def test_each_is_told_its_message_is_what_later_actions_read():
    for prompt in _verifier_prompts():
        assert 'ONLY record of this action that the later actions read' in prompt
        assert 'copied from the tool result' in prompt
        assert 'full links' in prompt


def test_each_is_told_a_count_is_not_a_result():
    for prompt in _verifier_prompts():
        assert 'Never write only that it succeeded or how many items' in prompt


def test_the_verdict_shape_the_trim_reads_is_unchanged():
    """core.llm_outbound_logger.ContextFit.reports_in finds '{"status": "completed"'."""
    for prompt in _verifier_prompts():
        assert '{"status": "completed","action": "current action"' in prompt


def test_the_per_turn_request_says_what_the_message_is_for_too():
    """Review of 77728045f: the request posted when a verdict could not be
    read still said only "message": "message here"."""
    src = open(SRC, encoding='utf-8').read()
    at = src.index("'Hey @StatusVerifier Agent, Please verify the status of the action '")
    line = src[at:src.index('\n', at)]
    assert '"message here"' not in line
    assert 'later actions read only this' in line
