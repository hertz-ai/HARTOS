"""A spoken reuse turn carries the one sing instruction next to the person's words.

MEASURED live 2026-12-05 17:48 IST on build #29 (Rumi, prompt 368, asked
"Rumi, please sing me a short song about the moon and the sea", media_mode
audio): the reply had no <sing> part, so nothing was sung.  The wire log
(Documents/Nunba/logs/llm_outbound.jsonl, request 1796473110, 17:48:47) shows
the reuse assistant's ~16,000-character system prompt DID carry
SING_TAG_INSTRUCTION (create_agents_for_user puts it in every agent's prompt).
The model followed the seeded action instead ("Deliver the reply ... 2-3 short,
simple, kind, and playful Tamil sentences"), which sits right after the
person's words, and wrote "I am going to sing about the moon ..." with no song.

The fast path already tells a spoken turn how to sing in the turn itself
(hart_intelligence_entry.py, ``_sing_line``, by thread_local_data.
get_turn_voice()).  Now the reuse turn's opening message does the same, by the
same rule and the same constant: a spoken turn gets
tts_text_normalizer.SING_TAG_INSTRUCTION in its own message; a text turn's
message is byte-for-byte as before.  The line sat before the steps until 12-13;
it follows them now (design_r2 D3), so the head the wire trim never cuts holds
the person's words only.  Live proof of a sung turn on that layout is owed.
"""
import os
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..'))

from hartos import reuse_recipe  # noqa: E402
from hartos.threadlocal import thread_local_data  # noqa: E402
from integrations.channels.media import tts_text_normalizer  # noqa: E402
from tests.unit.module_swap import swap_modules  # noqa: E402

_UP = 'child-1_4242'
_PERSON_RID = '1762822187123'      # the Nunba adapter's timestamp id for a person's turn
_ACTION = 'Deliver the reply as Rumi in 2-3 short, kind sentences.'
_WORDS = 'Rumi, please sing me a short song about the moon and the sea.'
# What crossbar_publish.turn_voice returns for a spoken turn.
_SPOKEN = {'turn': _PERSON_RID, 'avatar_id': 'rumi', 'media_mode': 'audio', 'language': 'en'}
_NO_CAPTIONS = ('details', 'user has not performed any actions yet.')


class _FakeTask:
    current_action = 1
    evidence_seen_call_ids = set()

    def get_action(self, idx):
        return {'action': _ACTION}


class TestASpokenReuseTurnIsToldHowToSing(unittest.TestCase):

    def setUp(self):
        self._saved_task = reuse_recipe.user_tasks.get(_UP)
        self._saved_recipe = reuse_recipe.recipes.get(_UP)
        self._saved_rid = reuse_recipe.request_id_list.get(_UP)
        reuse_recipe.user_tasks[_UP] = _FakeTask()
        reuse_recipe.recipes[_UP] = {'actions': [{'recipe': [
            {'steps': 'send the reply', 'tool_name': 'send_message_to_user'}]}]}
        reuse_recipe.request_id_list[_UP] = _PERSON_RID
        self._app = mock.patch.object(reuse_recipe, 'current_app',
                                      types.SimpleNamespace(logger=mock.MagicMock()))
        self._app.start()
        self._voice = mock.patch.object(reuse_recipe, '_reuse_voice_window', return_value='')
        self._voice.start()
        thread_local_data.set_turn_voice(None)

    def tearDown(self):
        thread_local_data.set_turn_voice(None)
        self._voice.stop()
        self._app.stop()
        for store, saved in ((reuse_recipe.user_tasks, self._saved_task),
                             (reuse_recipe.recipes, self._saved_recipe),
                             (reuse_recipe.request_id_list, self._saved_rid)):
            if saved is None:
                store.pop(_UP, None)
            else:
                store[_UP] = saved

    def _seed(self, voice, details=_NO_CAPTIONS):
        thread_local_data.set_turn_voice(voice)
        with mock.patch.object(reuse_recipe, 'get_action_user_details',
                               mock.MagicMock(return_value=details)):
            return reuse_recipe._reuse_seed_message(_UP, _WORDS)

    def _plain(self):
        return reuse_recipe._build_reuse_action_message(_UP, 1, user_words=_WORDS)

    def _after_steps(self, seed):
        from core.constants import ACTION_STEPS_SEPARATOR
        return seed.split(ACTION_STEPS_SEPARATOR)[1]

    def test_a_spoken_turn_carries_the_sing_instruction_after_the_steps(self):
        seed = self._seed(_SPOKEN)
        line = tts_text_normalizer.SING_TAG_INSTRUCTION
        self.assertIn(line, self._after_steps(seed))
        self.assertLess(seed.index(_WORDS), seed.index(line))
        self.assertEqual(seed.count(line), 1)

    def test_the_line_says_it_is_the_apps_not_their_words(self):
        """It sits after "Their words:", so like the camera window it is led by
        a header saying whose it is (review rv_sing_seed F1)."""
        seed = self._seed(_SPOKEN)
        header = reuse_recipe._SING_LINE_HEADER
        self.assertIn('not their words', header)
        self.assertIn(f'{header}\n{tts_text_normalizer.SING_TAG_INSTRUCTION}', seed)
        self.assertLess(seed.index(_WORDS), seed.index(header))

    def test_a_text_turn_is_as_before(self):
        self.assertEqual(self._seed(None), self._plain())

    def test_the_line_is_the_one_constant_not_a_copy(self):
        """One sing text for every path: change the constant and the reuse
        turn says the new words."""
        new = 'SING-RULE-SENTINEL: put sung words between <sing> and </sing>.'
        with mock.patch.object(tts_text_normalizer, 'SING_TAG_INSTRUCTION', new):
            seed = self._seed(_SPOKEN)
        self.assertIn(new, self._after_steps(seed))

    def test_a_sing_line_that_cannot_be_read_is_logged_and_the_seed_is_as_before(self):
        """hartos-c9 on 4f9f79bff: the except swallowed the failure silently,
        so a spoken turn could lose its sing line with no trace (owner: no
        silent exception).  It is a warning with the traceback now; the seed
        is the text turn's."""
        warn = reuse_recipe.current_app.logger.warning
        warn.reset_mock()
        # swap_modules restores only this entry; patch.dict on sys.modules
        # evicts every module first imported inside it (module_swap.py).
        with swap_modules({'integrations.channels.media.tts_text_normalizer': None}):
            seed = self._seed(_SPOKEN)
        self.assertEqual(seed, self._plain())
        logged = [c for c in warn.call_args_list if 'sing line' in str(c.args[0])]
        self.assertEqual(len(logged), 1, warn.call_args_list)
        self.assertTrue(logged[0].kwargs.get('exc_info'))

    def test_a_spoken_turn_keeps_its_camera_window_too(self):
        window = ('<Last_5_Minutes_Visual_Context_Start>, A child waves on '
                  '2026-12-05T12:18:20, <Last_5_Minutes_Visual_Context_End>')
        seed = self._seed(_SPOKEN, details=('details', window))
        after = self._after_steps(seed)
        self.assertIn(window, after)
        self.assertIn(tts_text_normalizer.SING_TAG_INSTRUCTION, after)
        self.assertLess(seed.index(_WORDS), seed.index(window))


if __name__ == '__main__':
    unittest.main()
