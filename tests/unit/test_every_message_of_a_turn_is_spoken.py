"""Every message the person is sent in a turn is spoken, in order.

The defect (live walk, 22 Nov 2026, rhyme agent on a desktop): the agent
sent the rhyme with the send tool and then a line of praise.  Both were
shown.  Only the praise was spoken: a turn's speech is made once, by
_chat_reply, from the reply's text, and the reply is the newest send.

The publisher of an agent's message now keeps what was delivered to the
person during a turn (crossbar_publish.turn_sends, by the turn's request
id), and _chat_reply speaks those messages in order and then the reply,
each once (crossbar_publish.turn_speech_text).  Nothing but text published
TO the person is in it: no group chat, no control text.

Review of 5f3b2633c (rv3w): a first run's (CREATE's) sends were missed, a
reply that held an earlier send was said before what came between, a
reply that repeated two sends said one twice, "Ok" after "Look, a book!"
was never said, and the joined text had no bound.  The tests in
TheReviewOfTheFirstFix are those shapes.  Review of a6dbff622 (rv3w): a
reply an earlier send held was dropped, so "Ba!" after "Say 'ba'." went
unsaid; TheReplyIsNeverDropped.

Real: publish_agent_message, turn_sends, turn_speech_text, _chat_reply, and
CREATE's send_message_to_user1 (lifted by name, as
test_send_message_tool_reports_delivery does: create_recipe cannot be
imported in a bare env).
Faked: the realtime publisher (recorded) and the speech engine (recorded).
"""
import ast
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from core.peer_link import crossbar_publish as cp  # noqa: E402

TURN = 'c0bee2d3-706e-4d53-98bf-ec7f1bd7df0f'
RHYME = 'Twinkle, twinkle, little star,\nhow I wonder what you are.'
PRAISE = 'Lovely singing, Arun!'


class _Turn(unittest.TestCase):

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._prev = os.environ.get('HEVOLVE_CACHE_DIR')
        os.environ['HEVOLVE_CACHE_DIR'] = self._tmpdir
        self.published = []
        self._attr = patch(
            'core.safe_hartos_attr.safe_hartos_attr',
            lambda name: (lambda topic, payload, **flags:
                          self.published.append(payload))
            if name == 'publish_async' else None)
        self._attr.start()
        self._kept = patch.dict(getattr(cp, '_turn_sends', {}), {}, clear=True)
        self._kept.start()

    def tearDown(self):
        self._kept.stop()
        self._attr.stop()
        if self._prev is None:
            os.environ.pop('HEVOLVE_CACHE_DIR', None)
        else:
            os.environ['HEVOLVE_CACHE_DIR'] = self._prev

    def send(self, text, turn=TURN, n=1234):
        """A mid-turn send, as send_message_to_user1 publishes it."""
        return cp.publish_agent_message(
            text=text, user_id='u1', prompt_id=7,
            request_id=f'{turn}-intermediate-{n}')

    def sends(self, turn=TURN):
        reader = getattr(cp, 'turn_sends', None)
        self.assertIsNotNone(reader, "the publisher keeps no record of a "
                                     "turn's sends")
        return reader(turn)

    def spoken(self, reply, turn=TURN, body=None):
        """What _chat_reply hands the speech engine for this turn."""
        import hart_intelligence_entry as hie
        calls = []
        with patch.object(hie, '_tts_synthesize_and_publish',
                          lambda text, *a, **k: calls.append(text)):
            with hie.app.test_request_context(
                    '/chat', json=body or {'media_mode': 'audio',
                                           'prompt': 'sing'}):
                hie._chat_reply('u1', turn, reply)
        return calls


class TheWholeTurnIsSpoken(_Turn):

    def test_the_rhyme_is_spoken_before_the_praise(self):
        """The reply is the newest send; the one before it was never said."""
        self.assertTrue(self.send(RHYME, n=1111))
        self.assertTrue(self.send(PRAISE, n=2222))
        self.assertEqual(self.spoken(PRAISE), [f'{RHYME}\n\n{PRAISE}'])

    def test_a_reply_that_is_no_send_is_spoken_after_them(self):
        self.send(RHYME)
        self.assertEqual(self.spoken('Shall we sing another?'),
                         [f'{RHYME}\n\nShall we sing another?'])

    def test_a_turn_that_sent_nothing_is_spoken_as_before(self):
        self.assertEqual(self.spoken('  Hello there.  '), ['  Hello there.  '])

    def test_one_send_that_is_the_reply_is_said_once(self):
        self.send(PRAISE)
        self.assertEqual(self.spoken(PRAISE), [PRAISE])

    def test_the_same_words_are_not_said_twice(self):
        """Sent twice, and the reply holds a send's words with more.  The
        same words sent again are said where they were said last."""
        self.send(PRAISE, n=1)
        self.send('lovely   singing,  ARUN!', n=2)
        self.send('Now the moon rhyme.', n=3)
        self.assertEqual(
            self.spoken('Now the moon rhyme. Ready?'),
            ['lovely   singing,  ARUN!\n\nNow the moon rhyme. Ready?'])

    def test_a_longer_message_takes_the_place_of_the_one_it_holds(self):
        """Where the longer one was shown: after the praise (rv3w)."""
        self.send('Twinkle, twinkle', n=1)
        self.send(PRAISE, n=2)
        self.assertEqual(
            self.spoken('Twinkle, twinkle, little star'),
            [f'{PRAISE}\n\nTwinkle, twinkle, little star'])


class OnlyThisTurnsSends(_Turn):

    def test_another_turns_send_is_not_spoken_here(self):
        self.send(RHYME, turn='another-turn')
        self.assertEqual(self.spoken(PRAISE), [PRAISE])
        self.assertEqual(self.sends('another-turn'), [RHYME])

    def test_a_turn_is_spoken_once(self):
        self.send(RHYME)
        self.spoken(PRAISE)
        self.assertEqual(self.spoken(PRAISE), [PRAISE])

    def test_a_message_published_outside_a_turn_is_not_kept(self):
        """Reel Studio's notices carry their own request id."""
        self.assertTrue(cp.publish_agent_message(
            text='Your reel is ready.', user_id='u1', prompt_id=7,
            request_id='reel-job-42'))
        self.assertEqual(self.sends('reel-job-42'), [])
        self.assertEqual(dict(getattr(cp, '_turn_sends', {'x': 1})), {})

    def test_a_send_that_was_not_delivered_is_not_spoken(self):
        with patch('core.safe_hartos_attr.safe_hartos_attr',
                   lambda name: None):
            self.assertFalse(self.send(RHYME))
        self.assertEqual(self.spoken(PRAISE), [PRAISE])

    def test_a_send_whose_publish_raised_is_not_spoken(self):
        def boom(topic, payload, **flags):
            raise RuntimeError('realtime is down')
        with patch('core.safe_hartos_attr.safe_hartos_attr',
                   lambda name: boom):
            self.assertFalse(self.send(RHYME))
        self.assertEqual(self.spoken(PRAISE), [PRAISE])

    def test_empty_text_is_not_kept(self):
        self.send('   ')
        self.assertEqual(self.sends(), [])

    def test_the_text_kept_is_the_text_published(self):
        self.send(RHYME)
        self.assertEqual(self.published[-1]['text'], [RHYME])
        self.assertEqual(self.sends(), [RHYME])

    def test_only_so_many_turns_are_kept(self):
        """A background turn's sends are never collected."""
        cap = getattr(cp, '_TURN_SENDS_KEPT', 0)
        self.assertGreater(cap, 0)
        for i in range(cap + 5):
            self.send('one', turn=f'turn-{i}')
        self.assertEqual(len(cp._turn_sends), cap)
        self.assertEqual(self.sends('turn-0'), [])
        self.assertEqual(self.sends(f'turn-{cap + 4}'), ['one'])


class ASilentTurnStaysSilent(_Turn):

    def test_a_text_mode_turn_speaks_nothing_and_leaves_nothing_behind(self):
        self.send(RHYME)
        self.assertEqual(
            self.spoken(PRAISE, body={'media_mode': 'text', 'prompt': 'x'}),
            [])
        self.assertEqual(self.sends(), [])

    def test_a_background_turn_speaks_nothing(self):
        self.send(RHYME, turn='daemon_goal-1')
        import hart_intelligence_entry as hie
        calls = []
        with patch.object(hie, '_tts_synthesize_and_publish',
                          lambda text, *a, **k: calls.append(text)):
            with hie.app.app_context():
                hie._chat_reply('u1', 'daemon_goal-1', PRAISE)
        self.assertEqual(calls, [])


_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))


def _create_send(request_id_list):
    """CREATE's real send_message_to_user1, lifted by name.  On a desktop
    (is_bundled) it publishes through publish_agent_message."""
    path = os.path.join(_ROOT, 'hartos', 'create_recipe.py')
    with open(path, encoding='utf-8') as f:
        src = f.read()
    fn = next(n for n in ast.parse(src).body
              if isinstance(n, ast.FunctionDef)
              and n.name == 'send_message_to_user1')
    from core.config_cache import is_bundled
    ns = {'json': json, 'request_id_list': request_id_list,
          'is_bundled': is_bundled}
    exec(ast.get_source_segment(src, fn), ns)
    return ns['send_message_to_user1']


class TheReviewOfTheFirstFix(_Turn):
    """rv3w's shapes, measured on 5f3b2633c."""

    def test_a_first_runs_sends_are_spoken(self):
        """CREATE writes the turn's id with '-intermediate-<n>' after it
        (create_recipe.send_message_to_user1 through crossbar_publish
        .send_request_id; it wrote no number until rv_voice F3)."""
        send = _create_send({'u1_7': TURN})
        with patch.dict(os.environ, {'NUNBA_BUNDLED': '1'}):
            out = send('u1', RHYME, '', 7)
        rid = self.published[-1]['request_id']
        self.assertTrue(rid.startswith(f'{TURN}-intermediate-'), rid)
        self.assertEqual(out, 'Message sent successfully to user with '
                              f'request_id: {rid}')
        self.assertEqual(self.spoken(PRAISE), [f'{RHYME}\n\n{PRAISE}'])

    def test_a_reply_that_holds_a_send_is_said_after_what_came_between(self):
        """"Great!", the rhyme, then the reply "Great! You sang it all.":
        the reply is said where it was shown, after the rhyme."""
        self.send('Great!', n=1)
        self.send(RHYME, n=2)
        self.assertEqual(self.spoken('Great! You sang it all.'),
                         [f'{RHYME}\n\nGreat! You sang it all.'])

    def test_a_reply_that_repeats_two_sends_says_each_once(self):
        """The marks around a word are not part of it: 'Arun!' is 'Arun.'."""
        self.send(PRAISE, n=1)
        self.send('Now the moon rhyme.', n=2)
        reply = 'Lovely singing, Arun. Now the moon rhyme!'
        self.assertEqual(self.spoken(reply), [reply])

    def test_a_short_reply_is_said_though_a_send_has_its_letters(self):
        """The parent said the reply on every turn.  5f3b2633c compared
        letters: 'ok' was found in 'Look' and the reply never said.  Words
        are compared whole, and the reply is the last thing said."""
        for sent, reply in (('Look, a book!', 'Ok'),
                            ('Yesterday we sang the star rhyme.', 'Yes')):
            with self.subTest(reply=reply):
                turn = f'turn-{reply}'
                self.send(sent, turn=turn)
                said = self.spoken(reply, turn=turn)
                self.assertEqual(len(said), 1, said)
                self.assertEqual(said[0].split('\n\n')[-1], reply, said)

    def test_a_word_is_whole_in_every_script(self):
        """A Tamil vowel sign is part of its word: amma (mother) after ammi
        (grinding stone) is another word, and said."""
        self.send('அம்மி', n=1)
        self.assertEqual(self.spoken('அம்மா'), ['அம்மி\n\nஅம்மா'])

    def test_the_same_words_sent_again_are_said_where_they_were_last(self):
        """The marks before a word are not part of it either."""
        self.send("Say 'ba'!", n=1)
        self.send('Good try!', n=2)
        self.assertEqual(self.spoken('Say ba.'), ['Good try!\n\nSay ba.'])

    def test_a_reply_an_earlier_send_already_says_is_said_again(self):
        """The reply is never dropped (review of a6dbff622)."""
        held = f'{PRAISE} Now the moon rhyme.'
        self.send(held)
        self.assertEqual(self.spoken(PRAISE), [f'{held}\n\n{PRAISE}'])

    def test_a_long_turn_says_every_message(self):
        """No length leaves a message out (#386, owner 12-09: "we just need
        a new synth for beyond the limit").  A turn's speech went past
        2,000 characters and its oldest messages were dropped; each message
        is now said in order, and the speech is made one sentence at a time
        (_speak_by_sentence), so no single synth call grows with the turn.
        No message is cut, so a rhyme never stops mid-line."""
        verses = ['\n'.join(f'Line {k}.{i} of the verse, sung slowly.'
                            for i in range(8))
                  for k in range(15)]
        self.assertGreater(sum(len(v) for v in verses), 4000)
        for k, verse in enumerate(verses):
            self.send(verse, n=k)
        self.assertEqual(self.spoken(PRAISE),
                         ['\n\n'.join(verses + [PRAISE])])

    def test_a_turn_of_1500_600_and_50_chars_says_all_three(self):
        """rv_383c finding 1: the 600 that crossed 2,000 was heard nowhere."""
        first = ('One two three four five. ' * 60)[:1500]
        second = ('Six seven eight nine ten. ' * 24)[:600]
        third = ('Eleven twelve. ' * 4)[:50]
        for n, text in enumerate((first, second, third), start=1):
            self.send(text, n=n)
        self.assertEqual(self.spoken(PRAISE),
                         [f'{first}\n\n{second}\n\n{third}\n\n{PRAISE}'])

    def test_the_reply_is_never_left_out(self):
        """A long send after one that holds the reply's words: every message
        is said, the reply last."""
        holder = f'{PRAISE} Now the moon rhyme.'
        big = ('Hey diddle diddle, ' * 140).strip()
        self.send(holder, n=1)
        self.send(big, n=2)
        self.assertEqual(self.spoken(PRAISE),
                         [f'{holder}\n\n{big}\n\n{PRAISE}'])

    def test_a_long_reply_is_said_whole_after_the_sends(self):
        reply = 'Once upon a time there was a star. ' * 70
        self.send(RHYME)
        self.assertEqual(self.spoken(reply), [f'{RHYME}\n\n{reply}'])

    def test_a_long_send_that_holds_the_reply_is_said_before_it(self):
        """The reply is never dropped because a send holds its words."""
        long_send = f"{PRAISE} {'Sing it again and again. ' * 100}"
        self.send(long_send)
        self.assertEqual(self.spoken(PRAISE), [f'{long_send}\n\n{PRAISE}'])

    def test_an_empty_reply_says_nothing_and_leaves_nothing_behind(self):
        self.send(RHYME)
        self.assertEqual(self.spoken(''), [])
        self.assertEqual(self.sends(), [])
        speech = getattr(cp, 'turn_speech_text', None)
        self.assertIsNotNone(speech, "no reader of a turn's speech")
        self.send(RHYME)
        self.assertEqual(speech(TURN, ''), '')
        self.assertEqual(self.sends(), [])

    def test_a_send_with_no_turn_id_is_not_kept(self):
        """'-intermediate-<n>' with nothing in front names no turn: two such
        turns, of two people, would be spoken each other's sends."""
        self.send(RHYME, turn='')
        self.assertEqual(self.sends(''), [])


class TheReplyIsNeverDropped(_Turn):
    """Review of a6dbff622 (rv3w): a reply whose words an earlier send held
    was dropped, so the child's cue to repeat went unsaid.  The parent
    spoke the reply on every turn."""

    def test_the_cue_after_say_ba_is_said(self):
        self.send("Say 'ba'.", n=1)
        self.send('Good try!', n=2)
        self.assertEqual(self.spoken('Ba!'),
                         ["Say 'ba'.\n\nGood try!\n\nBa!"])

    def test_the_tamil_model_word_is_said(self):
        """'Say amma.', then the reply 'Amma!'."""
        self.send('அம்மா என்று சொல்லுங்கள்.', n=1)
        self.assertEqual(self.spoken('அம்மா!'),
                         ['அம்மா என்று சொல்லுங்கள்.\n\nஅம்மா!'])

    def test_again_after_say_ba_again_is_said(self):
        self.send('Say ba again!', n=1)
        self.send('Listen: ba, ba, ba.', n=2)
        self.assertEqual(
            self.spoken('Again!'),
            ['Say ba again!\n\nListen: ba, ba, ba.\n\nAgain!'])

    def test_a_send_an_earlier_send_holds_is_said_too(self):
        """A later send is a cue as well: nothing is left out because an
        earlier message holds its words."""
        self.send("Say 'ba'.", n=1)
        self.send('Ba!', n=2)
        self.assertEqual(self.spoken('Good try!'),
                         ["Say 'ba'.\n\nBa!\n\nGood try!"])

    def test_an_earlier_message_a_later_one_has_the_letters_of_is_said(self):
        """Only whole words take a message's place: "Ok" is no word of
        "Look, a book!", nor "Yes" of "Yesterday"."""
        for sent, reply in (('Ok', 'Look, a book!'),
                            ('Yes', 'Yesterday we sang the star rhyme.')):
            with self.subTest(sent=sent):
                turn = f'turn-{sent}'
                self.send(sent, turn=turn)
                self.assertEqual(self.spoken(reply, turn=turn),
                                 [f'{sent}\n\n{reply}'])

    def test_a_fault_in_the_turns_speech_costs_the_sends_not_the_reply(self):
        import hart_intelligence_entry as hie
        self.send(RHYME)
        calls = []

        def broken(request_id, reply):
            raise RuntimeError('a fault in the turn speech')

        with patch.object(cp, 'turn_speech_text', broken), \
                patch.object(hie, '_tts_synthesize_and_publish',
                             lambda text, *a, **k: calls.append(text)):
            with hie.app.test_request_context(
                    '/chat', json={'media_mode': 'audio', 'prompt': 'sing'}):
                try:
                    resp = hie._chat_reply('u1', TURN, PRAISE)
                except RuntimeError as e:
                    self.fail(f'the reply was lost with the speech: {e}')
        self.assertEqual(resp.get_json()['response'], PRAISE)
        self.assertEqual(calls, [PRAISE])


class _VoicedTurn(_Turn):
    """A turn whose /chat handler kept its voice on the thread, with the
    clips the speech engine was asked for recorded in ``self.clips``."""

    def setUp(self):
        super().setUp()
        self.clips = []
        self._attr.stop()

        def attr(name):
            if name == 'publish_async':
                return lambda topic, payload, **flags: \
                    self.published.append(payload)
            if name == '_tts_synthesize_and_publish':
                return lambda text, user_id, request_id, **kw: \
                    self.clips.append((text, request_id, kw))
            return None

        self._attr = patch('core.safe_hartos_attr.safe_hartos_attr', attr)
        self._attr.start()
        self._spoken_kept = patch.dict(cp._turn_spoken, {}, clear=True)
        self._spoken_kept.start()
        from hartos.threadlocal import thread_local_data
        self.tld = thread_local_data

    def tearDown(self):
        self.tld.set_turn_voice(None)
        self.tld.set_request_id(None)
        self._spoken_kept.stop()
        super().tearDown()

    def chat(self, body=None, turn=TURN):
        """What the /chat handler does for a turn: keep its voice."""
        self.tld.set_turn_voice(cp.turn_voice(
            body or {'media_mode': 'audio', 'preferred_lang': 'ta'}, turn))


class EachSendIsSpokenAsItIsSent(_VoicedTurn):
    """Owner, 2026-11-24 17:46 IST: "regardless of cause a text reaching the
    tablet shd also get the audio delivered as and when it was fanned out
    isnt?"  Owner, 2026-11-27, after a 20-minute demo turn from the phone
    whose questions were shown and never heard: "only final reply is ever
    spoke wtf we have send user to message as a tool, why are they not
    spoken when did we regress".  The phone plays only clips the server
    makes, and since 2026-11-24 (Nunba 5c8ee27d) the desktop page speaks
    only its own turns, so a phone turn's sends were spoken by no device
    until the turn ended.

    The /chat handler keeps the turn's voicing decision on the thread
    (crossbar_publish.turn_voice); a send of that turn is spoken when it is
    published, under its own id, and the turn's reply leaves out what was
    already said."""

    def test_a_send_is_spoken_when_it_is_sent_under_its_own_id(self):
        self.chat()
        self.assertTrue(self.send("What is her name?", n=11))
        self.assertEqual(len(self.clips), 1)
        text, rid, kw = self.clips[0]
        self.assertEqual(text, "What is her name?")
        self.assertEqual(rid, f'{TURN}-intermediate-11')
        self.assertEqual(kw.get('language'), 'ta')
        self.assertIs(kw.get('llm_rewrite'), False)
        self.assertTrue(self.published[-1].get('voiced'))
        self.assertEqual(self.published[-1]['request_id'],
                         f'{TURN}-intermediate-11')

    def test_each_send_gets_its_own_clip_in_order(self):
        self.chat()
        self.send('Look, a ball!', n=1)
        self.send('Say "ball".', n=2)
        self.assertEqual([c[0] for c in self.clips],
                         ['Look, a ball!', 'Say "ball".'])
        self.assertEqual([c[1] for c in self.clips],
                         [f'{TURN}-intermediate-1', f'{TURN}-intermediate-2'])

    def test_the_reply_leaves_out_what_was_already_said(self):
        self.chat()
        self.send(RHYME, n=1)
        self.send(PRAISE, n=2)
        said = [t for t in self.spoken(PRAISE) if t.strip()]
        self.assertEqual(said, [])

    def test_a_reply_that_says_more_than_a_send_is_said(self):
        self.chat()
        self.send("Say 'ba'.", n=1)
        self.assertEqual(self.spoken('Ba!'), ['Ba!'])
        self.chat()
        self.send('Great job!', n=2)
        self.assertEqual(self.spoken('Great job! Now say ball.'),
                         ['Great job! Now say ball.'])

    def test_a_send_spoken_twice_is_left_out_twice(self):
        self.chat()
        self.send('Ready?', n=1)
        self.send('Ready?', n=2)
        self.assertEqual([t for t in self.spoken('Ready?') if t.strip()], [])

    def test_a_text_mode_turn_speaks_no_send(self):
        self.chat(body={'media_mode': 'text'})
        self.send(RHYME, n=1)
        self.assertEqual(self.clips, [])
        self.assertNotIn('voiced', self.published[-1])
        self.assertEqual(self.spoken(PRAISE, body={'media_mode': 'text'}), [])

    def test_a_background_turn_speaks_no_send(self):
        self.chat(turn='daemon_goal-1')
        self.send(RHYME, turn='daemon_goal-1', n=1)
        self.assertEqual(self.clips, [])
        self.assertNotIn('voiced', self.published[-1])

    def test_another_turns_send_is_not_spoken_on_this_thread(self):
        """A send stamped with another turn's id (a scheduled run that took
        an old id) is not this thread's turn: no clip now; that turn's own
        reply says it, as before."""
        self.chat()
        self.send(RHYME, turn='an-older-turn', n=1)
        self.assertEqual(self.clips, [])
        self.assertNotIn('voiced', self.published[-1])
        self.assertEqual(self.spoken(PRAISE, turn='an-older-turn'),
                         [f'{RHYME}\n\n{PRAISE}'])

    def test_with_no_turn_on_the_thread_the_reply_says_the_sends_as_before(self):
        self.tld.set_turn_voice(None)
        self.send(RHYME, n=1)
        self.assertEqual(self.clips, [])
        self.assertEqual(self.spoken(PRAISE), [f'{RHYME}\n\n{PRAISE}'])

    def test_a_send_that_was_not_delivered_is_not_spoken(self):
        self.chat()
        self._attr.stop()
        self._attr = patch('core.safe_hartos_attr.safe_hartos_attr',
                           lambda name: None)
        self._attr.start()
        self.assertFalse(self.send(RHYME, n=1))
        self.assertEqual(self.clips, [])

    def test_a_speech_fault_costs_the_clip_not_the_message(self):
        self.chat()
        self._attr.stop()

        def attr(name):
            if name == 'publish_async':
                return lambda topic, payload, **flags: \
                    self.published.append(payload)
            if name == '_tts_synthesize_and_publish':
                def broken(*a, **k):
                    raise RuntimeError('no engine')
                return broken
            return None

        self._attr = patch('core.safe_hartos_attr.safe_hartos_attr', attr)
        self._attr.start()
        self.assertTrue(self.send(RHYME, n=1))
        self.assertEqual(self.spoken(PRAISE), [f'{RHYME}\n\n{PRAISE}'])


class TheReviewOfThePerSendVoice(_VoicedTurn):
    """rv_voice's findings on the per-send voice (verdict 2026-11-27)."""

    def test_a_reply_equal_to_an_older_spoken_send_is_said(self):
        """F2: "Say 'ba'!" and "Good try!" were spoken as sent; the reply
        "Say ba." is the cue again after other speech, so it is said."""
        self.chat()
        self.send("Say 'ba'!", n=1)
        self.send('Good try!', n=2)
        self.assertEqual(self.spoken('Say ba.'), ['Say ba.'])

    def test_a_reply_equal_to_the_newest_send_not_spoken_is_said_once(self):
        """The newest send came from a thread with no voice, so it was not
        heard; the reply that repeats it is said once at the turn's end."""
        self.chat()
        self.send("Say 'ba'!", n=1)
        import threading
        t = threading.Thread(target=self.send, args=('Say ba.',),
                             kwargs={'n': 2})
        t.start()
        t.join()
        self.assertEqual([c[0] for c in self.clips], ["Say 'ba'!"])
        self.assertEqual(self.spoken('Say ba.'), ['Say ba.'])

    def test_a_mixed_turn_says_only_what_was_not_heard(self):
        """One send spoken on the turn's thread, one from a thread with no
        voice: the turn's end says the unheard one, then the reply."""
        self.chat()
        self.send(RHYME, n=1)
        import threading
        t = threading.Thread(target=self.send, args=('Clap with me!',),
                             kwargs={'n': 2})
        t.start()
        t.join()
        self.assertEqual([c[0] for c in self.clips], [RHYME])
        self.assertEqual(self.spoken(PRAISE),
                         [f'Clap with me!\n\n{PRAISE}'])

    def test_each_create_send_has_its_own_id_and_its_own_clip(self):
        """F3: the phone keeps one clip per id, so two CREATE sends under one
        id were heard once."""
        self.chat()
        self.tld.set_request_id(TURN)
        send = _create_send({'u1_7': TURN})
        with patch.dict(os.environ, {'NUNBA_BUNDLED': '1'}):
            send('u1', 'Look, a ball!', '', 7)
            send('u1', 'Say "ball".', '', 7)
        ids = [p['request_id'] for p in self.published]
        self.assertEqual(len(set(ids)), 2, ids)
        self.assertTrue(all(i.startswith(f'{TURN}-intermediate-') for i in ids))
        self.assertEqual([c[1] for c in self.clips], ids)

    def test_an_older_turns_send_is_filed_under_its_own_turn(self):
        """#183: the person answered while a turn ran, so the session's
        newest turn is another one; the older turn's thread files its send
        under its own turn, where it is spoken, and the newer turn's end
        does not say it."""
        self.chat(turn='older-turn')
        send = _create_send({'u1_7': 'newer-turn'})
        with patch.dict(os.environ, {'NUNBA_BUNDLED': '1'}):
            send('u1', RHYME, '', 7)
        rid = self.published[-1]['request_id']
        self.assertTrue(rid.startswith('older-turn-intermediate-'), rid)
        self.assertEqual([c[1] for c in self.clips], [rid])
        self.assertEqual(self.spoken(PRAISE, turn='newer-turn'), [PRAISE])
        self.assertEqual(self.spoken(PRAISE, turn='older-turn'), [PRAISE])

    def test_a_run_no_persons_turn_started_files_as_before(self):
        """The build-end job review binds its own run id ('job-review-<id>')
        and keeps no turn's voice: its sends go under the creator's turn,
        the session's, as before, so the creator's page still speaks them
        (rv_voice delta c)."""
        self.tld.set_request_id('job-review-7')
        send = _create_send({'u1_7': TURN})
        with patch.dict(os.environ, {'NUNBA_BUNDLED': '1'}):
            send('u1', RHYME, '', 7)
        self.assertTrue(self.published[-1]['request_id'].startswith(
            f'{TURN}-intermediate-'))
        self.assertEqual(self.spoken(PRAISE), [f'{RHYME}\n\n{PRAISE}'])

    def test_a_send_id_names_the_threads_turn_else_the_sessions(self):
        self.chat(turn='own-turn')
        self.assertTrue(cp.send_request_id('session-turn').startswith(
            'own-turn-intermediate-'))
        self.tld.set_turn_voice(None)
        self.tld.set_request_id('a-leaked-id')
        self.assertTrue(cp.send_request_id('session-turn').startswith(
            'session-turn-intermediate-'))
        self.chat(body={'media_mode': 'text'}, turn='own-turn')
        self.assertTrue(cp.send_request_id('session-turn').startswith(
            'session-turn-intermediate-'))
        a, b = cp.send_request_id('t'), cp.send_request_id('t')
        self.assertNotEqual(a, b)

    def test_a_receipt_names_the_turn_its_numbered_send_went_out_in(self):
        from hartos.lifecycle_hooks import _receipt_request
        self.assertEqual(_receipt_request(
            'Message sent successfully to user with request_id: '
            f'{TURN}-intermediate-12'), TURN)
        self.assertEqual(_receipt_request(
            f'Message sent successfully to user with request_id: {TURN}'),
            TURN)

    def test_every_send_of_a_long_turn_is_spoken_as_it_is_sent(self):
        """#386 (owner 12-09: "when cap exceed split and stitch is possible
        why shd it fallback to browser"): no send is left to the turn's end
        for its length.  A 2,500-char send, a 600-char send and a short cue
        are each spoken as they are sent, in the turn's own voice, and the
        page is told each is voiced.  The turn's end says only the reply."""
        self.chat()
        story = 'Once upon a time a star sang. ' * 84
        middle = 'The moon listened and smiled. ' * 20
        cue = 'Now you say star!'
        for n, text in enumerate((story, middle, cue), start=1):
            self.send(text, n=n)
        self.assertGreater(len(story), 2000)
        self.assertEqual([c[0] for c in self.clips], [story, middle, cue])
        self.assertEqual([p.get('voiced') for p in self.published[-3:]],
                         [True, True, True])
        self.assertEqual(self.spoken('ok'), ['ok'])

    def test_a_cue_after_a_long_send_is_still_spoken(self):
        """rv_voice N1 is gone with the bound: a cue after 1,990 spoken
        characters is spoken in its place, and the reply after it."""
        self.chat()
        long_send = ('Say the sounds with me slowly. ' * 70)[:1990]
        self.send(long_send, n=1)
        self.send('Say ba, then ma.', n=2)
        self.assertEqual([c[0] for c in self.clips],
                         [long_send, 'Say ba, then ma.'])
        self.assertEqual(self.spoken('Great!'), ['Great!'])

    def test_a_video_turns_send_is_spoken_with_its_face(self):
        """rv_voice R3-1: as audio only, a held turn whose question was its
        newest send had no face anywhere.  Each send now asks the one TTS
        path for the turn's own mode, which attaches the face; the page plays
        the turn's faces in order (F7 is held there, ttsClipPlayer)."""
        self.chat(body={'media_mode': 'video', 'preferred_lang': 'en'})
        self.send(RHYME, n=1)
        self.send(PRAISE, n=2)
        self.assertEqual([c[2].get('media_mode') for c in self.clips],
                         ['video', 'video'])

    def test_an_audio_turns_send_stays_audio(self):
        self.chat(body={'media_mode': 'audio', 'preferred_lang': 'en'})
        self.send(RHYME, n=1)
        self.assertEqual(self.clips[0][2].get('media_mode'), 'audio')

    def test_a_turns_end_clears_its_voice_off_the_thread(self):
        """F9: a reused worker thread must not speak a later request's sends
        in an ended turn's voice."""
        import hart_intelligence_entry as hie
        self.chat()
        self.assertIsNotNone(self.tld.get_turn_voice())
        hie._a_turns_model_ends_with_its_request()
        self.assertIsNone(self.tld.get_turn_voice())


class AHeldQuestionIsHeardOnce(_VoicedTurn):
    """Live 2026-12-19 12:30 IST on the Note10+ (speech agent 361, local 4B,
    the child's device): the held step's question went out by send and was
    spoken, a second send was spoken after it, and the turn's reply, that
    question again (a held step answers with its own question,
    reuse_recipe._reuse_synthesis_turn), was synthesized a second time into
    the same two clips, which the phone played.  turn_speech_text left out
    only a reply equal to the NEWEST spoken send; a reply equal to an older
    one is said, because a reply the agent writes that way is a cue again
    (F2 above).  The writer that makes a turn's reply one of its sends again
    says so (note_reply_is_a_send), and that reply is not said when a send
    spoken in the turn already said its words."""

    QUESTION = 'Who is this, Amma or Appa?'
    LATER = 'Take your time!'

    def setUp(self):
        super().setUp()
        self._noted = patch.dict(getattr(cp, '_turn_reply_sends', {}), {},
                                 clear=True)
        self._noted.start()

    def tearDown(self):
        self._noted.stop()
        super().tearDown()

    def note(self, text, turn=TURN):
        """What a held step's reply writer tells the turn's speech; nothing
        where the publisher keeps no such record."""
        getattr(cp, 'note_reply_is_a_send', lambda request_id, text: None)(
            turn, text)

    def said(self, reply, turn=TURN):
        return [t for t in self.spoken(reply, turn=turn) if t.strip()]

    def test_the_question_sent_before_a_later_send_is_not_said_again(self):
        """THE DEFECT, the live turn's shape."""
        self.chat()
        self.send(self.QUESTION, n=1)
        self.send(self.LATER, n=2)
        self.assertEqual([c[0] for c in self.clips],
                         [self.QUESTION, self.LATER])
        self.note(self.QUESTION)
        self.assertEqual(self.said(self.QUESTION), [], (
            'the question was heard when it was sent, and the turn said it '
            'again at its end'))

    def test_a_noted_reply_a_spoken_send_holds_is_not_said_again(self):
        """#242 item 1 / #306(a): the reply is the question, the send said
        more around it; the person heard every word of it."""
        self.chat()
        self.send('Look at this picture. ' + self.QUESTION, n=1)
        self.note(self.QUESTION)
        self.assertEqual(self.said(self.QUESTION), [])

    def test_a_noted_question_that_was_not_spoken_is_said(self):
        """Sent from a thread with no voice: shown, never heard, so the
        turn's end says it."""
        self.chat()
        import threading
        t = threading.Thread(target=self.send, args=(self.QUESTION,),
                             kwargs={'n': 1})
        t.start()
        t.join()
        self.send(self.LATER, n=2)
        self.assertEqual([c[0] for c in self.clips], [self.LATER])
        self.note(self.QUESTION)
        self.assertEqual(self.said(self.QUESTION), [self.QUESTION])

    def test_a_cue_the_agent_wrote_is_said_whatever_was_noted(self):
        """F2 holds: the note is for that reply's words only."""
        self.chat()
        self.send("Say 'ba'!", n=1)
        self.send('Good try!', n=2)
        self.note(self.QUESTION)
        self.assertEqual(self.said('Say ba.'), ['Say ba.'])

    def test_a_note_goes_with_its_turn(self):
        """Read once with the turn's sends, even by a turn that sent
        nothing, so a later turn under the same id is heard as before: the
        agent's own reply equal to an older spoken send is said (F2)."""
        self.note(self.QUESTION)
        self.assertEqual(self.said(self.QUESTION), [self.QUESTION])
        self.chat()
        self.send(self.QUESTION, n=1)
        self.send(self.LATER, n=2)
        self.assertEqual(self.said(self.QUESTION), [self.QUESTION])

    def test_another_turns_note_is_not_read_here(self):
        self.note(self.QUESTION, turn='another-turn')
        self.chat()
        self.send(self.QUESTION, n=1)
        self.send(self.LATER, n=2)
        self.assertEqual(self.said(self.QUESTION), [self.QUESTION])

    def test_only_so_many_notes_are_kept(self):
        """A turn whose reply is never spoken never reads its note."""
        kept = getattr(cp, '_turn_reply_sends', None)
        self.assertIsNotNone(kept, 'no record of replies that are sends')
        for i in range(cp._TURN_SENDS_KEPT + 5):
            self.note('one', turn=f'turn-{i}')
        self.assertEqual(len(kept), cp._TURN_SENDS_KEPT)
        self.assertNotIn('turn-0', kept)
        self.assertIn(f'turn-{cp._TURN_SENDS_KEPT + 4}', kept)


class TheTurnsVoiceIsOneDecision(unittest.TestCase):
    """crossbar_publish.turn_voice: the rules _chat_reply applied inline,
    now the one decision for the reply and the sends."""

    def test_text_mode_is_not_spoken(self):
        self.assertIsNone(cp.turn_voice({'media_mode': 'text'}, TURN))

    def test_a_background_turn_is_not_spoken(self):
        self.assertIsNone(cp.turn_voice({'media_mode': 'audio'},
                                        'daemon_goal-1'))

    def test_a_person_turn_is_spoken_in_its_language(self):
        v = cp.turn_voice({'media_mode': 'audio', 'preferred_lang': 'ta'},
                          TURN)
        self.assertEqual((v['turn'], v['language'], v['media_mode']),
                         (TURN, 'ta', 'audio'))

    def test_an_empty_id_keeps_speaking(self):
        self.assertIsNotNone(cp.turn_voice({}, ''))

    def test_a_body_that_is_not_a_mapping_is_read_as_empty(self):
        self.assertIsNotNone(cp.turn_voice(None, TURN))


if __name__ == '__main__':
    unittest.main()
