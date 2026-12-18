"""Guard: a fabricated completion RE-STEERS the agent to actually run the
action's tool — it is never silently force-completed by a spent budget.

Live root cause 2026-09-05 (Trading reuse 33204307184, installed build):
the StatusVerifier claimed action 1 "completed" BEFORE its google_search had
run (the real HTTP call landed ~40s later).  The fabrication gate held exactly
once (`_reuse_resteer_counts.get(_rk, 0) < 1`) and then FELL THROUGH to
COMPLETED/TERMINATED — so the very next claim advanced an action whose tool had
still never executed.  Six actions advanced that way.  That is precisely the
"action force-completed by a stuck-loop guard or a nudge" the verification
contract forbids: the ledger says completed, the tool never ran.

Second half of the same defect (review 2026-09-03 #1): _advance_reuse_action
returns (None, False) for BOTH "fabricated" and "all actions done / state
error", so every caller treated a refusal as done and ended the turn with an
empty reply instead of steering the agent to run the tool.

Fix (both halves guarded here):
  A. the gate re-steers up to _REUSE_FAB_STEER_MAX (>1) times, recording the
     unrun tools each time, and only then advances — LOUDLY, at error level,
     naming the output as not tool-backed, so it can still never permanently
     stall;
  B. _reuse_fab_steer_message() pops that record so callers can tell a
     fabrication refusal from "all done", and EVERY _advance_reuse_action call
     site consults it and steers instead of returning an empty turn.

AST/text guard (no live llama needed).
"""
import ast
import os
import unittest


SRC = os.path.join(os.path.dirname(__file__), '..', '..', 'hartos', 'reuse_recipe.py')


class ReuseFabricationResteers(unittest.TestCase):
    def setUp(self):
        self.src = open(SRC, encoding='utf-8').read()
        self.tree = ast.parse(self.src)  # also proves the module still parses

    # --- Fix A: bounded RE-STEER, not a one-shot budget then silent advance ---
    def test_steer_budget_is_more_than_one(self):
        self.assertIn('_REUSE_FAB_STEER_MAX', self.src,
                      "the re-steer budget must be a named constant")
        for node in ast.walk(self.tree):
            if (isinstance(node, ast.Assign)
                    and any(getattr(t, 'id', None) == '_REUSE_FAB_STEER_MAX'
                            for t in node.targets)):
                self.assertIsInstance(node.value, ast.Constant)
                self.assertGreater(
                    node.value.value, 1,
                    "one hold then fail-open is what advanced a tool-less action "
                    "live on 2026-09-05; the agent needs real chances to run it")
                break
        else:
            self.fail("_REUSE_FAB_STEER_MAX assignment not found")

    def test_old_one_shot_budget_is_gone(self):
        self.assertNotIn("_reuse_resteer_counts.get(_rk, 0) < 1", self.src,
                         "the one-shot budget must not come back — it is what "
                         "let a fabricated completion advance on the 2nd claim")

    def _function(self, name):
        found = [n for n in ast.walk(self.tree)
                 if isinstance(n, ast.FunctionDef) and n.name == name]
        self.assertEqual(len(found), 1, f"{name} must be defined exactly once")
        return found[0]

    @staticmethod
    def _names_called(func):
        return {n.func.id for n in ast.walk(func)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}

    @staticmethod
    def _pending_writes(node):
        """Every `_reuse_fab_pending[...] = value` under ``node``."""
        return [n for n in ast.walk(node)
                if isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Subscript)
                        and getattr(t.value, 'id', None) == '_reuse_fab_pending'
                        for t in n.targets)]

    def test_gate_records_unrun_tools_for_the_caller(self):
        # Each refusal must record WHICH tools never ran so the caller can
        # name them when steering.  The record has one writer,
        # _reuse_record_tool_refusal, and the gate goes through it.
        self.assertIn('_reuse_fab_pending[_rk] = list(tools)', self.src,
                      "each refusal must record WHICH tools never ran so the "
                      "caller can name them when steering")
        writer = self._function('_reuse_record_tool_refusal')
        self.assertEqual(
            len(self._pending_writes(writer)), 1,
            "_reuse_record_tool_refusal must write the record exactly once")
        self.assertIn(
            '_reuse_record_tool_refusal',
            self._names_called(self._function('_advance_reuse_action')),
            "the fabrication gate must record its refusal through the one "
            "writer")
        # The only other writes are the two sentinel records the gate already
        # made (no output / another action named): a list literal that opens
        # with a *_SENTINEL name.  Any other write is a second writer of the
        # tool record.
        writer_writes = {id(n) for n in self._pending_writes(writer)}
        others = [n for n in self._pending_writes(self.tree)
                  if id(n) not in writer_writes]
        for node in others:
            first = (node.value.elts[0]
                     if isinstance(node.value, ast.List) and node.value.elts
                     else None)
            self.assertTrue(
                isinstance(first, ast.Name) and first.id.endswith('_SENTINEL'),
                f"line {node.lineno} writes _reuse_fab_pending outside "
                f"_reuse_record_tool_refusal — a second writer is back")
        self.assertEqual(
            len(others), 2,
            f"expected the two sentinel records only; found {len(others)} "
            f"writes outside _reuse_record_tool_refusal")

    def test_exhausted_evidence_records_retryable_failure(self):
        self.assertIn('ActionState.GAVE_UP', self.src,
                      "missing evidence after the steer budget must use the "
                      "existing honest-failure state, never complete")
        self.assertNotIn('advancing to avoid a permanent stall', self.src,
                         "the old false-success tradeoff must not return")

    # --- Fix B: refusal is distinguishable and every caller re-steers ---
    def test_steer_message_helper_defined_once(self):
        self.assertEqual(self.src.count('def _reuse_fab_steer_message('), 1,
                         "one helper, no parallel copy")

    def test_helper_pops_the_pending_record(self):
        self.assertIn('_reuse_fab_pending.pop((user_prompt, current_action_id), None)',
                      self.src,
                      "the helper must CONSUME the refusal so one refusal "
                      "produces exactly one steer")

    def test_advance_and_steer_have_exactly_one_call_site_each(self):
        # The advance-and-steer rule lives in ONE helper, _advance_or_steer.
        # Five sites used to inline it (w1-completed / w1 / w1-regex / w2 /
        # w2-regex), so the fabrication fix had to be applied five times and
        # the [HALLUCINATION?] check four.  Enforce the single home: exactly
        # one caller of each primitive, and it is the helper.
        n_advance = (self.src.count('_advance_reuse_action(')
                     - self.src.count('def _advance_reuse_action('))
        n_steer = (self.src.count('_reuse_fab_steer_message(')
                   - self.src.count('def _reuse_fab_steer_message('))
        self.assertEqual(
            n_advance, 1,
            f"_advance_reuse_action must have exactly ONE caller "
            f"(_advance_or_steer); found {n_advance} — an inline copy is back")
        self.assertEqual(
            n_steer, 1,
            f"_reuse_fab_steer_message must have exactly ONE caller "
            f"(_reuse_post_resteer); found {n_steer} — an inline copy is back")

    def test_helper_is_the_only_advance_caller(self):
        # Prove by AST that the one call sits inside _advance_or_steer, not
        # that it merely happens to be a count of one somewhere in the file.
        helper = next(
            (n for n in ast.walk(self.tree)
             if isinstance(n, ast.FunctionDef) and n.name == '_advance_or_steer'),
            None)
        self.assertIsNotNone(helper, "_advance_or_steer helper must exist")
        called = {
            n.func.id for n in ast.walk(helper)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        }
        self.assertIn('_advance_reuse_action', called)
        # The steer is posted by the one poster, _reuse_post_resteer, which
        # _advance_or_steer calls on a refusal; the steer text has exactly
        # one caller and it is that poster.
        self.assertIn('_reuse_post_resteer', called)
        self.assertIn(
            '_reuse_fab_steer_message',
            self._names_called(self._function('_reuse_post_resteer')),
            "_reuse_post_resteer must be the caller of the steer text")
        steer_callers = [
            f.name for f in ast.walk(self.tree)
            if isinstance(f, ast.FunctionDef)
            and '_reuse_fab_steer_message' in self._names_called(f)]
        self.assertEqual(
            steer_callers, ['_reuse_post_resteer'],
            f"_reuse_fab_steer_message must be called only from "
            f"_reuse_post_resteer; found {steer_callers}")
        advance_callers = [
            f.name for f in ast.walk(self.tree)
            if isinstance(f, ast.FunctionDef)
            and '_advance_reuse_action' in self._names_called(f)]
        self.assertEqual(
            advance_callers, ['_advance_or_steer'],
            f"_advance_reuse_action must be called only from "
            f"_advance_or_steer; found {advance_callers}")

    def test_hallucination_check_is_not_duplicated(self):
        # Four reuse sites each had their own copy of this warning, and the
        # create loop had another.  The rule now lives once, in
        # lifecycle_hooks.settled_action_id, shared by reuse and create (#106).
        self.assertEqual(
            self.src.count('[HALLUCINATION?] LLM claims action_id='), 0,
            "reuse must not carry its own copy of the claimed-vs-assigned check")
        helper = next(n for n in ast.walk(self.tree)
                      if isinstance(n, ast.FunctionDef) and n.name == '_advance_or_steer')
        called = {n.func.id for n in ast.walk(helper)
                  if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
        self.assertIn('settled_action_id', called,
                      "_advance_or_steer must use the shared rule")
        hooks = open(os.path.join(os.path.dirname(SRC), 'lifecycle_hooks.py'),
                     encoding='utf-8').read()
        self.assertEqual(hooks.count('[HALLUCINATION?] LLM claims action_id='), 1,
                         "the shared rule is written once")

    def test_location_named_locals_are_gone(self):
        # The user's own review point: a local named after the loop it sits
        # in (_w2_current, _rc_next, _next2, _steer2) tells a reader nothing
        # about the value it holds.
        import re
        code = re.sub(r'""".*?"""', '', self.src, flags=re.S)  # drop docstrings
        for dead in ('_w2_current', '_w2_ledger', '_w2_task', '_rc_next',
                     '_rc_ok', '_rc_steer', '_next2', '_ok2', '_steer2'):
            self.assertNotIn(
                dead, code,
                f"{dead!r} names a code location, not a value — it must not "
                f"come back")

    def test_session_reset_clears_pending(self):
        self.assertIn('for _k in [k for k in _reuse_fab_pending if k[0] == user_prompt]',
                      self.src,
                      "a stale pending refusal must not steer the next session "
                      "about a tool it already ran")


if __name__ == '__main__':
    unittest.main()
