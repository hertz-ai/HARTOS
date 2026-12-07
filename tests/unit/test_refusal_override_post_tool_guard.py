"""The refusal-override must stand down once a tool has already run.

Live 2026-08-22 11:34 (weather-in-chennai turn): the model called
google_search, the tool returned nothing, and the model truthfully said
"Since the tool didn't return any weather data, I can't give you the
specific forecast for Chennai right now."  _REFUSAL_PATTERN matched
"I can't give", [REFUSAL-OVERRIDE-LANGCHAIN] re-prompted with "Never
assert data is unavailable without first attempting a tool call", and
the retry FABRICATED a forecast (sunny, 32°C) that reached the user as
fact.  The override's own prompt states its contract — force ONE tool
attempt — so when the outbound prompt already carries the
TEMPLATE_TOOL_RESPONSE scaffold (a tool observation), a refusal-shaped
reply is a report, not a refusal, and must pass through unmodified.

    python -m pytest tests/unit/test_refusal_override_post_tool_guard.py --noconftest -q
"""
import os
import re
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_HIE_PATH = Path(__file__).resolve().parents[2] / 'hart_intelligence_entry.py'

# Truthful post-tool reply in the live turn's shape (fenced agent JSON;
# the live text was log-truncated, so the tail here is reconstructed to
# hit the same "I don't have … data" knowledge-cutoff branch — each
# behavioural test asserts the pattern ACTUALLY matches as a
# precondition, so this can never pass vacuously).
_POST_TOOL_REPORT = (
    '```json\n{\n    "action": "Final Answer",\n    "action_input": '
    '"Since the tool didn\'t return any weather data, I can\'t give you '
    'the specific forecast for Chennai right now. I don\'t have current '
    'weather data without it."\n}\n```'
)

# The IPL-style pre-tool refusal the override exists for (2026-05-13
# request 301eeed0) — this MUST keep triggering the retry.
_PRE_TOOL_REFUSAL = "I don't have the 2026 IPL table yet."

_SCAFFOLD = 'Okay, so what is response for this tool'


def _resp(content):
    r = MagicMock()
    r.json.return_value = {'choices': [{'message': {'content': content}}]}
    return r


class TestPostToolGuard(unittest.TestCase):
    def _run(self, prompt_content, reply):
        """Drive _pooled_post_with_refusal_check with pooled_post mocked.

        Returns the pooled_post mock so callers can count invocations:
        1 call = override skipped, 2 calls = override retried.
        """
        import hart_intelligence_entry as hie
        pooled = MagicMock(return_value=_resp(reply))
        body = {'messages': [{'role': 'user', 'content': prompt_content}]}
        with patch.object(hie, 'pooled_post', pooled), \
                patch.dict(os.environ, {'HEVOLVE_LANGCHAIN_REFUSAL_OVERRIDE': '1'}):
            hie._pooled_post_with_refusal_check(
                'http://127.0.0.1:8080/v1/chat/completions',
                json=body, app_logger=MagicMock())
        return pooled

    def _assert_pattern_matches(self, reply):
        """Precondition: the reply must trip _REFUSAL_PATTERN, otherwise the
        behavioural assertion below would pass vacuously (no retry because
        no refusal was detected, not because the guard worked)."""
        from integrations.agent_engine.speculative_dispatcher import _REFUSAL_PATTERN
        self.assertIsNotNone(
            _REFUSAL_PATTERN.search(reply),
            f"test reply no longer matches _REFUSAL_PATTERN: {reply[:80]!r}")

    def test_post_tool_report_is_not_overridden(self):
        self._assert_pattern_matches(_POST_TOOL_REPORT)
        prompt = (
            "TOOL RESPONSE:\n---------------------\n\n\n"
            "USER'S INPUT\n--------------------\n\n" + _SCAFFOLD +
            ". If using information obtained from the tools you must mention"
        )
        pooled = self._run(prompt, _POST_TOOL_REPORT)
        self.assertEqual(
            pooled.call_count, 1,
            "a refusal-shaped reply AFTER a tool observation is a truthful "
            "report — the override retry fabricates data (live 11:34 turn)")

    def test_pre_tool_refusal_still_overridden(self):
        self._assert_pattern_matches(_PRE_TOOL_REFUSAL)
        pooled = self._run("What is the 2026 IPL table?", _PRE_TOOL_REFUSAL)
        self.assertEqual(
            pooled.call_count, 2,
            "the original IPL case — refusal with NO tool attempt — must "
            "still trigger the forced-tool retry")

    def test_non_refusal_reply_untouched(self):
        pooled = self._run("hello", "Hi! How can I help you today?")
        self.assertEqual(pooled.call_count, 1)

    def test_a_cut_prompt_is_retried_as_the_persons_words_not_the_note(self):
        """D6 F2 (rv_d6): this path's body is one user message.  When the
        wire trim cuts it with a pointer, the note that explains the pointer
        (ContextFit._pointer_note) stands first, so the retry must re-send
        the person's message, the last one, and never the note."""
        import hart_intelligence_entry as hie
        import core.llm_outbound_logger as lol
        from core.constants import WIRE_TRIM_SAFETY_MARGIN_TOKENS
        self._assert_pattern_matches(_PRE_TOOL_REFUSAL)
        words = "What is the 2026 IPL table? HEAD"
        body = {'model': 'llama', 'max_tokens': 200, 'messages': [
            {'role': 'user', 'content': words + ' word' * 3000 + ' TAIL'}]}
        per_slot = 900 + 200 + WIRE_TRIM_SAFETY_MARGIN_TOKENS
        pooled = MagicMock(return_value=_resp(_PRE_TOOL_REFUSAL))
        # The node's own llama-server, the only server W10 cuts a body for
        # (ContextFit.fit_for_url): the llm port is a wire target by
        # construction, whatever is listening.
        from core.port_registry import get_port
        local_url = 'http://127.0.0.1:%d/v1/chat/completions' % get_port('llm')
        # The window, the server's own count and the elided store are the
        # trim's boundaries; the trim itself is the real one.
        with patch.object(lol, '_get_budget_per_slot', lambda: per_slot), \
                patch.object(lol, '_server_prompt_tokens', lambda body: None), \
                patch.object(lol, '_save_elided', lambda records: True), \
                patch.object(hie, 'pooled_post', pooled), \
                patch.dict(os.environ, {'HEVOLVE_LANGCHAIN_REFUSAL_OVERRIDE': '1'}):
            hie._pooled_post_with_refusal_check(
                local_url, json=body, app_logger=MagicMock())
        self.assertEqual(pooled.call_count, 2)
        sent = pooled.call_args_list[0].kwargs['json']['messages']
        # Precondition: the trim put the note first, ahead of the person's turn.
        self.assertTrue(sent[0]['content'].startswith(
            'Some messages below were shortened to fit.'), sent[0]['content'][:80])
        retry = pooled.call_args_list[1].kwargs['json']['messages']
        self.assertEqual([m['role'] for m in retry], ['user'])
        self.assertIn(words, retry[0]['content'])
        self.assertNotIn('shortened to fit', retry[0]['content'])

    def test_scaffold_constant_bound_to_template(self):
        """TOOL_RESPONSE_SCAFFOLD must stay byte-identical to the phrase in
        TEMPLATE_TOOL_RESPONSE (hart_intelligence_entry:~7519).  The template
        cannot interpolate the constant (its braces are format-escaped), so
        this test is the binding: reword either copy and it goes red."""
        import hart_intelligence_entry as hie
        self.assertEqual(hie.TOOL_RESPONSE_SCAFFOLD, _SCAFFOLD)
        src = _HIE_PATH.read_text(encoding='utf-8')
        self.assertGreaterEqual(
            src.count(_SCAFFOLD), 2,
            "scaffold phrase must appear in BOTH the constant and the "
            "TEMPLATE_TOOL_RESPONSE template")
        m = re.search(r'TEMPLATE_TOOL_RESPONSE = """.*?"""', src, re.DOTALL)
        self.assertIsNotNone(m, "TEMPLATE_TOOL_RESPONSE template not found")
        self.assertIn(_SCAFFOLD, m.group(0))

    def test_template_instructs_alternative_tool_on_empty_result(self):
        """Directive 2026-08-22: an empty/failed tool observation must send
        the model to a DIFFERENT tool before it may conclude the information
        is unavailable (live weather turn: one empty google_search → give-up;
        with the a95bb0ad guard the give-up now stands unoverridden, so the
        fallback instruction is what turns it into a second attempt)."""
        src = _HIE_PATH.read_text(encoding='utf-8')
        m = re.search(r'TEMPLATE_TOOL_RESPONSE = """.*?"""', src, re.DOTALL)
        self.assertIsNotNone(m)
        block = m.group(0)
        self.assertIn('DIFFERENT tool', block, (
            "TEMPLATE_TOOL_RESPONSE carries no empty-result fallback "
            "instruction — the model gives up after one empty tool result"))
        self.assertIn(_SCAFFOLD, block,
                      "fallback extension must not reword the scaffold anchor")


if __name__ == '__main__':
    unittest.main()
