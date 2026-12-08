"""Guard: the fabrication gate (_reuse_fabricated_tools) detects a tool as
executed if its call/result appears in ANY agent's _oai_messages buffer, not
only in group_chat.messages.

Live root cause 2026-09-05 (Trading reuse 33204307184, installed build):
google_search made a real HTTP 200 (primp log) and produced a role=='tool'
result, yet the guard logged executed=[]; unrun=['google_search'] and printed
[FABRICATED-COMPLETE].  Cause: the guard scanned only group_chat.messages,
but in this reuse flow the assistant tool_call + tool result are recorded in
the agents' pairwise _oai_messages (the same store the #725 sync reads),
NOT in the hooked group log.  A blind guard cannot tell a real completion
from a fabricated one — it "held once then advanced" regardless.

Fix: scan group_chat.messages AND every agent's _oai_messages buffers for the
role=='tool' result / assistant tool_calls.  Still keyed on the SPECIFIC
function name (never "any tool ran"), so the revwarm5407 false-positive
(an unrelated memory tool marking a never-run tool executed) cannot recur.

AST/text guard (no live llama needed).
"""
import ast
import os
import unittest


SRC = os.path.join(os.path.dirname(__file__), '..', '..', 'hartos', 'reuse_recipe.py')


class ReuseFabGuardScansAgentBuffers(unittest.TestCase):
    def setUp(self):
        self.src = open(SRC, encoding='utf-8').read()
        self.tree = ast.parse(self.src)  # also proves the module still parses

    # The two checks below were text anchors on the lines that read the
    # lists.  That definition moved to lifecycle_hooks.evidence_sources (#162,
    # one definition for REUSE and CREATE), so a text anchor here would go on
    # naming the wrong file.  Pinned behaviourally through the real gate.
    TOOL = 'google_search'
    RESULT = {'role': 'tool', 'name': 'google_search', 'tool_call_id': 'c1',
              'content': '3 results found'}

    def _unrun(self, group_messages, agent):
        from hartos import reuse_recipe as rr
        from tests.unit.test_fab_guard_counts_real_execution import (
            _GroupChat, _Task)
        key = 'u1_p1'
        rr.user_tasks[key] = _Task(f'Run {self.TOOL} to find the news')
        try:
            return rr._reuse_fabricated_tools(
                key, 1, _GroupChat(group_messages), [agent])
        finally:
            rr.user_tasks.pop(key, None)

    def test_scans_agent_oai_messages(self):
        from tests.unit.test_fab_guard_counts_real_execution import _Agent
        agent = _Agent([self.TOOL], conv={'ChatInstructor': [self.RESULT]})
        self.assertEqual(
            self._unrun([], agent), [],
            "a result held ONLY in an agent's _oai_messages buffer (where tool "
            "activity actually lands in the reuse flow) must clear the tool")

    def test_still_scans_group_chat(self):
        from tests.unit.test_fab_guard_counts_real_execution import _Agent
        self.assertEqual(
            self._unrun([self.RESULT], _Agent([self.TOOL])), [],
            "the group-chat log must still be scanned (union, not "
            "replacement)")

    def test_no_result_in_either_list_leaves_the_tool_unrun(self):
        """Control: the two checks above can fail."""
        from tests.unit.test_fab_guard_counts_real_execution import _Agent
        self.assertEqual(self._unrun([], _Agent([self.TOOL])), [self.TOOL])

    def test_still_keyed_on_specific_function_name(self):
        """Never "any tool ran" — the executed set is keyed by tool NAME.

        Re-pointed 2026-09-06.  This used to pin the tool_calls expression
        `((tc or {}).get('function') or {}).get('name')`, but that line was
        never what enforced this property, and it has been REMOVED: counting a
        bare `tool_calls` entry meant counting the model's PROPOSAL as an
        execution (1,200 proposals for one tool against 1 real body entry),
        which is what made the gate unable to fail at all.  See
        test_fab_guard_counts_real_execution.py.

        The property itself — an unrelated tool cannot clear a named one —
        is pinned through the real gate below.  The revwarm5407 case with the
        result in the group log is
        FabGuardCountsRealExecution.test_unrelated_tool_does_not_clear.

        Re-pointed again 2026-12-06: the anchor below named a line that a
        deliberate gate change moved (1bb98d54b); the property still holds.
        A second check here, an AST shape check that only _record_result may
        count a tool as run, was removed the same day (review of cf95ce43f):
        it broke on two deliberate refactors (0c9159b46, e6808a611), and
        FabGuardCountsRealExecution pins that property through the real gate
        (a placeholder, a bare proposal, another tool's result and a failure
        result each leave the tool unrun).
        """
        from tests.unit.test_fab_guard_counts_real_execution import _Agent
        # The first check was the text anchor
        # `unrun = [n for n in referenced if n not in executed]`.  1bb98d54b
        # (a step naming one name of a tool takes the other's receipt) moved
        # that comparison into lifecycle_hooks.unrun_named_tools, the one
        # rule for REUSE and CREATE, so the line is gone.  Pinned through the
        # real gate instead: a real result for a DIFFERENT registered tool,
        # held in an agent's buffer (where this flow records tool activity),
        # leaves the named tool unrun.
        other = 'search_long_term_memory'
        agent = _Agent([self.TOOL, other], conv={'ChatInstructor': [
            {'role': 'tool', 'name': other, 'tool_call_id': 'c9',
             'content': 'a real result, but for a DIFFERENT tool'}]})
        self.assertEqual(
            self._unrun([], agent), [self.TOOL],
            "executed detection must key on the SPECIFIC function name so an "
            "unrelated tool cannot mark a named tool run")

    def test_proposals_are_not_counted_as_execution(self):
        """The removed line must stay removed.

        A `tool_calls` entry is the model asking for a call.  Counting it as
        execution is what let nine fabricated 'completed' verdicts advance on
        2026-09-06 (agent 89555447799, actions 16..24).
        """
        # Re-pointed 2026-09-09 (0c9159b46: the fabrication gate resolves the
        # tool by call id, not by agent name).  The text
        # `((tc or {}).get('function') or {}).get('name')` is BACK in the file
        # (0c9159b46) and legitimately so: it builds `_call_fn`, a call-id ->
        # function-name MAP that lets a RESULT be resolved to its tool.  A map
        # is not a count.  Measured: present at HEAD and at every revision
        # back through that commit, so this assertion has been failing on the
        # refactor since 2026-09-06 while the property held.
        #
        # The property is: reading `tool_calls` may build a lookup, but must
        # not add to `executed`.  Assert exactly that.
        tree = ast.parse(self.src)
        for node in ast.walk(tree):
            if not isinstance(node, ast.For):
                continue
            it = ast.dump(node.iter)
            if "'tool_calls'" not in it:
                continue
            for inner in ast.walk(node):
                if not isinstance(inner, ast.Call):
                    continue
                f = inner.func
                self.assertFalse(
                    isinstance(f, ast.Attribute) and f.attr == 'add'
                    and isinstance(f.value, ast.Name) and f.value.id == 'executed',
                    f"line {inner.lineno}: a proposed tool_call is being added "
                    "to the executed set — that is the model asking, not the "
                    "tool running (nine fabricated 'completed' verdicts "
                    "advanced this way on 2026-09-06)")

    def test_detector_defined_once(self):
        self.assertEqual(self.src.count('def _reuse_fabricated_tools('), 1,
                         "one fabrication detector, no parallel copy")


if __name__ == '__main__':
    unittest.main()
