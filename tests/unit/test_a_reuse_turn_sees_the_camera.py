"""A reuse turn sees what the person's camera showed, without the model having
to think of calling the camera tool.

MEASURED live 2026-11-11 on build 69 (00:14-00:47 IST, Syllable Coach
1793359802508, a test child account): the caption rows were right ("A simple
stick figure pushes a red cart", "A brown square sits on a beige floor"), and
the agent's turns never looked: the child turning to a toy car and the chair
going empty changed nothing.  A reuse turn's opening message carried the
person's words and the action only; the canonical context builder
(core.user_context through reuse_recipe.get_action_user_details) renders a
tagged five-minute camera window and had no caller in reuse_recipe
(claude-autostart-29's read of fffdffc96).

Now the opening message carries that window, read for the turn's own account
only.  It sat between the person's words and the steps until 12-13; it follows
the steps now, so an old order's copy is what the wire trim cuts first.  With no camera captions the message is as
before.

Review of the first version (65ffa46b7, REJECTED): the window went into every
turn, so a background or A2A peer turn on a shared agent carried the owner's
camera and could answer another node with it; it had no header, right after
"their reply follows"; and a busy scene put 73 captions in the message head.
Now only a person's own turn reads it, under a header that says these are
camera captions, and the renderer keeps the newest CAMERA_WINDOW_MAX_CAPTIONS.
"""
import os
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..'))

from core import user_context  # noqa: E402
from hartos import reuse_recipe  # noqa: E402

_UP = 'child-1_4242'
_PERSON_RID = '1762822187123'      # the Nunba adapter's timestamp id for a person's turn
_ACTION = 'Ask the child to say "ball" and wait for the attempt.'
_WORDS = 'car! vroom vroom... ba'
_WINDOW = ('<Last_5_Minutes_Visual_Context_Start>, '
           'A simple stick figure pushes a red cart on 2026-11-11T00:19:47, '
           '<Last_5_Minutes_Visual_Context_End>')
_ACTIONS_WITH_WINDOW = (f'opened the app on 2026-11-11T00:14:00, {_WINDOW}, '
                        "If a person is identified in Visual_Context section that's most "
                        'probably the user (me) & most likely not taking any selfie., '
                        '<Last_2_Minutes_Screen_Context_Start>, a code editor on '
                        '2026-11-11T00:19:50, <Last_2_Minutes_Screen_Context_End>')


class _FakeTask:
    current_action = 1
    evidence_seen_call_ids = set()

    def get_action(self, idx):
        return {'action': _ACTION}


class TestTheTurnSeesTheCamera(unittest.TestCase):

    def setUp(self):
        self._saved_task = reuse_recipe.user_tasks.get(_UP)
        self._saved_recipe = reuse_recipe.recipes.get(_UP)
        self._saved_rid = reuse_recipe.request_id_list.get(_UP)
        reuse_recipe.user_tasks[_UP] = _FakeTask()
        reuse_recipe.recipes[_UP] = {'actions': [{'recipe': [
            {'steps': 'send the child a prompt', 'tool_name': 'send_message_to_user'}]}]}
        reuse_recipe.request_id_list[_UP] = _PERSON_RID
        self._app = mock.patch.object(reuse_recipe, 'current_app',
                                      types.SimpleNamespace(logger=mock.MagicMock()))
        self._app.start()

    def tearDown(self):
        self._app.stop()
        for store, saved in ((reuse_recipe.user_tasks, self._saved_task),
                             (reuse_recipe.recipes, self._saved_recipe),
                             (reuse_recipe.request_id_list, self._saved_rid)):
            if saved is None:
                store.pop(_UP, None)
            else:
                store[_UP] = saved

    def _seed(self, details):
        with mock.patch.object(reuse_recipe, 'get_action_user_details', details):
            return reuse_recipe._reuse_seed_message(_UP, _WORDS)

    def _plain(self):
        return reuse_recipe._build_reuse_action_message(_UP, 1, user_words=_WORDS)

    def test_the_camera_window_rides_with_the_words(self):
        seed = self._seed(mock.MagicMock(return_value=('details', _ACTIONS_WITH_WINDOW)))
        self.assertIn(_WINDOW, seed)
        from core.constants import ACTION_STEPS_SEPARATOR
        head, after = seed.split(ACTION_STEPS_SEPARATOR)
        self.assertIn(_WORDS, head)
        # After the steps since 12-13 (design_r2 D3): in the head, every old
        # order kept its window whole and the wire trim paid for it with the
        # system prompt (test_only_the_persons_words_stay_in_the_seed_head.py).
        self.assertNotIn(_WINDOW, head)
        self.assertIn(_WINDOW, after)

    def test_the_window_says_it_is_the_camera_not_their_words(self):
        seed = self._seed(mock.MagicMock(return_value=('details', _ACTIONS_WITH_WINDOW)))
        header = reuse_recipe._CAMERA_WINDOW_HEADER
        self.assertIn('not their words', header)
        self.assertIn(f'{header}\n{_WINDOW}', seed)
        self.assertLess(seed.index(_WORDS), seed.index(header))

    def test_a_background_or_peer_turn_reads_no_camera(self):
        """daemon_<goal> runs as the agent's owner; daemon_a2a_<task> answers
        another node; an untagged id is background (dispatch's one rule)."""
        for rid in ('daemon_goal-7', 'daemon_a2a_task-9', ''):
            with self.subTest(request_id=rid):
                reuse_recipe.request_id_list[_UP] = rid
                details = mock.MagicMock(return_value=('details', _ACTIONS_WITH_WINDOW))
                seed = self._seed(details)
                self.assertEqual(seed, self._plain())
                details.assert_not_called()

    def _rendered(self, captions):
        """The window as the one renderer writes it, from caption rows stamped
        the way Nunba stamps them (UTC, zone named), newest first."""
        now = datetime.now(timezone.utc)
        rows = [{'action': text, 'zeroshot_label': 'Video Reasoning',
                 'gpt3_label': 'Visual Context',
                 'created_date': (now - timedelta(seconds=5 * n)).isoformat()}
                for n, text in enumerate(captions)]
        return ('details', user_context._format_action_rich(rows))

    def test_the_renderers_own_window_rides_with_the_words(self):
        """Mutant M2d (the tag renamed in core.user_context alone) survived the
        first version: it searched for its own copy of the tag."""
        seed = self._seed(mock.MagicMock(return_value=self._rendered(
            ['A child holds a toy car'])))
        self.assertIn('A child holds a toy car', seed)
        self.assertIn(user_context.VISUAL_WINDOW_START, seed)

    def test_the_window_carries_the_newest_captions_only(self):
        cap = user_context.CAMERA_WINDOW_MAX_CAPTIONS
        captions = [f'scene {n:02d}' for n in range(cap + 3)]      # newest first
        seed = self._seed(mock.MagicMock(return_value=self._rendered(captions)))
        self.assertEqual([c for c in captions if c in seed], captions[:cap])

    def test_only_the_camera_window_is_taken(self):
        seed = self._seed(mock.MagicMock(return_value=('details', _ACTIONS_WITH_WINDOW)))
        self.assertNotIn('a code editor', seed, "the owner's screen is not this turn's camera")
        self.assertNotIn('opened the app', seed)
        self.assertNotIn('details', seed.split(_ACTION)[0])

    def test_the_window_is_read_for_the_turns_own_account(self):
        details = mock.MagicMock(return_value=('details', _ACTIONS_WITH_WINDOW))
        self._seed(details)
        details.assert_called_once_with('child-1')

    def test_with_no_camera_captions_the_message_is_as_before(self):
        seed = self._seed(mock.MagicMock(return_value=('details', 'user has not performed any actions yet.')))
        self.assertEqual(seed, self._plain())

    def test_a_window_that_cannot_be_read_leaves_the_message_as_before(self):
        seed = self._seed(mock.MagicMock(side_effect=RuntimeError('store down')))
        self.assertEqual(seed, self._plain())
