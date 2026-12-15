"""Only the person's words stay in the head of a reuse turn's opening order.

MEASURED 2026-12-08 on the installed build (llm_outbound.jsonl, counts only):
51 of 234 4B bodies went out with the system prompt cut.  The wire trim never
cuts a dispatch turn's head (ContextFit.must_keep_head: the marker and the
words, up to ACTION_STEPS_SEPARATOR), and the opening order carried the app's
own text in that head beside the person's words: the camera window, the voice
window, the sing line and the ready jobs.  Every old order in the conversation
kept its copy whole, so the trim paid for them with the system prompt.  The
memory sink stored the same head as what the person said: 193 stored rows
carried a window header (192 voice, 1 camera).

Now the app's text follows the steps, outside the head the trim never cuts,
and the head is the marker, the action and the person's words.  The memory sink reads a
person seat's step line for the words only, as it does ChatInstructor's.

Design: ctx_budget/design_r2.md D3 + D4, review rv_r2 (stage 1).  The reply
preface stays where it was: its wording changes with the move and waits for
the owner.
"""
import os
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..'))

from core.constants import ACTION_STEPS_SEPARATOR, PERSON_SEATS  # noqa: E402
from core.llm_outbound_logger import ContextFit  # noqa: E402
from hartos import reuse_recipe  # noqa: E402
from hartos.threadlocal import thread_local_data  # noqa: E402
from integrations.channels.media import tts_text_normalizer  # noqa: E402
from integrations.channels.memory.shared_history import graph_conversation_sink  # noqa: E402

_UP = 'child-1_4343'
_PERSON_RID = '1762822187123'
_ACTION = 'Deliver the reply as Rumi in 2-3 short, kind sentences.'
_WORDS = 'Rumi, what did I just show you?'
_SPOKEN = {'turn': _PERSON_RID, 'avatar_id': 'rumi', 'media_mode': 'audio', 'language': 'en'}
_CAMERA = ('<Last_5_Minutes_Visual_Context_Start>, A child holds up a red toy car on '
           '2026-12-08T12:18:20, <Last_5_Minutes_Visual_Context_End>')
_VOICES = 'VOICE-WINDOW-SENTINEL: voice A said nine words, voice B said two.'
_READY = 'READY-JOB-SENTINEL: the song asked for earlier is made.'


class _FakeTask:
    current_action = 1
    evidence_seen_call_ids = set()

    def get_action(self, idx):
        return {'action': _ACTION}


class _Graph:
    def __init__(self):
        self.rows = []

    def register_conversation(self, speaker, content, session_id):
        self.rows.append((speaker, content))


class TestOnlyThePersonsWordsStayInTheHead(unittest.TestCase):

    def setUp(self):
        self._saved = [(s, s.get(_UP)) for s in (
            reuse_recipe.user_tasks, reuse_recipe.recipes, reuse_recipe.request_id_list)]
        reuse_recipe.user_tasks[_UP] = _FakeTask()
        reuse_recipe.recipes[_UP] = {'actions': [{'recipe': [
            {'steps': 'send the reply', 'tool_name': 'send_message_to_user'}]}]}
        reuse_recipe.request_id_list[_UP] = _PERSON_RID
        self._patches = [
            mock.patch.object(reuse_recipe, 'current_app',
                              types.SimpleNamespace(logger=mock.MagicMock())),
            mock.patch.object(reuse_recipe, '_reuse_voice_window', return_value=_VOICES),
            mock.patch.object(reuse_recipe, 'ready_tool_jobs', return_value=_READY),
            mock.patch.object(reuse_recipe, 'get_action_user_details',
                              mock.MagicMock(return_value=('details', _CAMERA))),
        ]
        for p in self._patches:
            p.start()
        thread_local_data.set_turn_voice(_SPOKEN)

    def tearDown(self):
        thread_local_data.set_turn_voice(None)
        for p in reversed(self._patches):
            p.stop()
        for store, saved in self._saved:
            if saved is None:
                store.pop(_UP, None)
            else:
                store[_UP] = saved

    def _seed(self):
        return reuse_recipe._reuse_seed_message(_UP, _WORDS)

    def _app_texts(self):
        return (_CAMERA, _VOICES, _READY, reuse_recipe._SING_LINE_HEADER,
                tts_text_normalizer.SING_TAG_INSTRUCTION)

    def test_the_head_ends_with_the_persons_words(self):
        seed = self._seed()
        head = seed.split(ACTION_STEPS_SEPARATOR)[0]
        self.assertTrue(head.endswith(_WORDS), head[-80:])
        for text in self._app_texts():
            self.assertNotIn(text, head)

    def test_every_app_text_rides_once_after_the_steps(self):
        seed = self._seed()
        steps_at = seed.index(ACTION_STEPS_SEPARATOR)
        self.assertIn("'tool_name': 'send_message_to_user'", seed)
        steps_end = seed.index("'tool_name': 'send_message_to_user'")
        for text in self._app_texts():
            self.assertEqual(seed.count(text), 1, text[:40])
            self.assertGreater(seed.index(text), steps_at)
            self.assertGreater(seed.index(text), steps_end, 'after the steps, not inside them')

    def test_the_uncuttable_head_holds_no_app_text(self):
        seed = self._seed()
        keep = ContextFit.must_keep_head(seed)
        self.assertGreater(keep, seed.index(_WORDS) + len(_WORDS) - 1)
        for text in self._app_texts():
            self.assertGreaterEqual(seed.index(text), keep)

    def test_the_wire_cut_takes_the_app_text_and_keeps_the_words(self):
        """An old order shortened by the trim's own cut loses its windows
        first; the marker, the action and the words stay whole."""
        seed = self._seed()
        keep = ContextFit.must_keep_head(seed)
        cut = ContextFit.keep_head_cut(seed, keep, 0, '[cut]')
        self.assertIn(_WORDS, cut)
        self.assertIn(_ACTION, cut)
        for text in self._app_texts():
            self.assertNotIn(text, cut)

    def test_a_short_cut_keeps_the_ready_job_and_the_sing_line(self):
        """The cut keeps a message's head and its end, so what sits last
        survives longest.  A ready job is handed once (ready_tool_jobs marks it
        at build) and the sing line is how this turn may sing: they sit last,
        and the windows go before them (review of 2a27e41fb, finding 1)."""
        seed = self._seed()
        line = tts_text_normalizer.SING_TAG_INSTRUCTION
        self.assertLess(seed.index(_CAMERA), seed.index(_READY))
        self.assertLess(seed.index(_VOICES), seed.index(_READY))
        self.assertLess(seed.index(_READY), seed.index(line))
        self.assertTrue(seed.endswith(line), seed[-80:])
        keep = ContextFit.must_keep_head(seed)
        tail = len(seed) - seed.index(_READY)
        cut = ContextFit.keep_head_cut(seed, keep, tail, '[cut]')
        self.assertIn(_WORDS, cut)
        self.assertIn(_READY, cut)
        self.assertIn(line, cut)
        self.assertNotIn(_CAMERA, cut)
        self.assertNotIn(_VOICES, cut)

    def test_a_turn_with_no_app_text_is_as_before(self):
        thread_local_data.set_turn_voice(None)
        with mock.patch.object(reuse_recipe, '_reuse_voice_window', return_value=''), \
                mock.patch.object(reuse_recipe, 'ready_tool_jobs', return_value=''), \
                mock.patch.object(reuse_recipe, 'get_action_user_details', mock.MagicMock(
                    return_value=('details', 'user has not performed any actions yet.'))):
            seed = self._seed()
        self.assertEqual(seed, reuse_recipe._build_reuse_action_message(
            _UP, 1, user_words=_WORDS))

    def test_memory_keeps_the_words_only_from_a_person_seat(self):
        seed = self._seed()
        for seat in sorted(PERSON_SEATS) + ['ChatInstructor']:
            graph = _Graph()
            graph_conversation_sink(graph, 's1')({'name': seat, 'content': seed})
            self.assertEqual(graph.rows, [('User', _WORDS)], seat)

    def test_a_persons_plain_message_is_stored_unchanged(self):
        graph = _Graph()
        graph_conversation_sink(graph, 's1')({'name': 'User', 'content': _WORDS})
        self.assertEqual(graph.rows, [('User', _WORDS)])


if __name__ == '__main__':
    unittest.main()
