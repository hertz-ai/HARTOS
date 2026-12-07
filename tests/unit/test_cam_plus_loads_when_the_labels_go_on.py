"""The speaker model (CAM++) is asked for when an open mic's speech labels go
on, so it is loaded before the stream's first labelled final (C7, identity
design 12-03, F:/claude_scratch/66e67cad/identity_design_1203.md, reviewed GO).

Live 12-03: CAM++ loaded at 07:22:44.494, after the first turn had left at
07:22:43.877.  It was asked for only inside voiceprint.hear, which runs at a
final, so the stream's first voice was never told apart.  CAM++ runs on the
CPU and books no GPU memory (its catalog row, model_type 'speaker').

The ask goes out where the labels check's answer is read (_SpeechLabels.on):
the check as the stream opens, and C0's one re-check when the labeller
arrives mid-stream.  It is its own executor call, sent once the answer is
read, so the labels never wait for it; model setup loads the model in the
background (voiceprint.ready).  Only a stream that hears voices asks (a
signed-in person, never a call: the finals _emit_final hears).

Through the real stream handler, as the open-mic tests run it: a socket that
hands over microphone frames, a scripted speech_in, a stand-in decode, the
real voiceprint.ready, and a stand-in for model setup that records each
model asked for.
"""
import os
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from integrations.audio import speaker_turns, voiceprint  # noqa: E402
from integrations.service_tools import model_orchestrator  # noqa: E402
from tests.unit.test_the_desktop_mic_stream_stays_alive import (  # noqa: E402
    CONTINUOUS, ROOM, VOICE, _frames)
from tests.unit.test_the_open_mic_keeps_what_the_labels_call_speech import (  # noqa: E402
    _labeller, _Mic, _serve_labelled, _transcriber)
from tests.unit.test_the_open_mic_labels_once_the_labeller_arrives import (  # noqa: E402
    LOADED_AT)

#: A voice between room, on a signed-in mic: interims, then a pause final.
SPEECH = [CONTINUOUS, *_frames(2.0, ROOM), *_frames(1.5, VOICE), *_frames(3.0, ROOM)]
#: The same after 15 s of room, so the labeller can arrive first (LOADED_AT).
LATE_SPEECH = [CONTINUOUS, *_frames(15.0, ROOM), *_frames(1.5, VOICE), *_frames(3.0, ROOM)]


class _Stream:
    """One open-mic stream with the labeller's loader loaded or not, a labels
    check that says yes exactly when it is (unless ``says`` answers), and
    model setup stood in.  ``events``, in the order they happened, across
    threads: ('check', ok, thread), ('speaker', thread) for each time model
    setup was asked for the speaker model, ('decode', kind) for each decode
    as it starts."""

    def __init__(self, loaded=True, says=None):
        self.loaded = loaded
        self.says = says
        self.events = []
        self._lock = threading.Lock()

    def _note(self, event):
        with self._lock:
            self.events.append(event)

    def check(self):
        ok = bool(self.loaded if self.says is None else self.says())
        self._note(('check', ok, threading.get_ident()))
        return ok

    def _asked(self, model_type, *args, **kwargs):
        if model_type == 'speaker':
            self._note(('speaker', threading.get_ident()))

    def _load(self):
        self.loaded = True

    def run(self, messages, loads_after=None, path='/?user_id=42'):
        model = _transcriber([])

        def _decode(buf, keep_buffer=False, language=None, kind='final', languages=None):
            self._note(('decode', 'interim' if keep_buffer else kind))
            return model(buf, keep_buffer=keep_buffer, language=language, kind=kind)
        setup = mock.Mock()
        setup.ensure_loaded_async.side_effect = self._asked
        after = {loads_after: self._load} if loads_after is not None else None
        with mock.patch.object(model_orchestrator, 'get_orchestrator', lambda: setup), \
                mock.patch.object(voiceprint, '_extractor', None), \
                mock.patch.object(speaker_turns.SpeakerTurnsLoader, 'is_loaded',
                                  lambda _loader, _entry: self.loaded):
            return _serve_labelled(_Mic(messages, path=path, after=after),
                                   _labeller(), _decode, check=self.check)

    def before_first(self, kind=None):
        """The events before the first decode (of ``kind``, or any)."""
        for i, e in enumerate(self.events):
            if e[0] == 'decode' and (kind is None or e[1] == kind):
                return self.events[:i]
        raise AssertionError('no decode%s in %s' % (' of ' + kind if kind else '', self.events))

    def checks(self):
        return [e[1] for e in self.events if e[0] == 'check']


class LabelsOn(unittest.TestCase):

    def test_the_speaker_model_is_asked_for_once_before_the_first_decode(self):
        """RED on 9403d9e05: the first ask came from the first final's hear,
        after its decode."""
        s = _Stream()
        socket = s.run(SPEECH)
        self.assertEqual(s.checks(), [True])
        before = s.before_first()
        asked = [e for e in before if e[0] == 'speaker']
        self.assertEqual(len(asked), 1, s.events)
        # Asked once the check said yes.
        check = next(e for e in before if e[0] == 'check')
        self.assertLess(before.index(check), before.index(asked[0]))
        self.assertTrue(socket.finals(), 'the voice gave no final')

    def test_a_stream_that_hears_no_voices_asks_for_nothing(self):
        # No signed-in person, or a call: no final of it is heard for a
        # voice window (_emit_final), so the speaker model is not wanted.
        for path in ('/', '/?call_id=7&user_id=42'):
            s = _Stream()
            s.run(SPEECH, path=path)
            self.assertEqual(s.checks(), [True], path)
            self.assertEqual([e for e in s.events if e[0] == 'speaker'], [], path)


class LabelsOff(unittest.TestCase):

    def test_a_no_asks_for_nothing(self):
        # The labels check says no and the loader is already loaded, so there
        # is no re-check: the stream runs without labels, and the speaker
        # model is asked for only where it was before, inside a final's hear.
        s = _Stream(loaded=True, says=lambda: False)
        socket = s.run(SPEECH)
        self.assertEqual(s.checks(), [False])
        self.assertEqual([e for e in s.before_first() if e[0] == 'speaker'], [])
        self.assertTrue(socket.finals(), 'the voice gave no final')


class TheReCheck(unittest.TestCase):

    def test_the_re_check_asks_when_the_labeller_arrives(self):
        """RED on 9403d9e05: C0's re-check said yes and asked for nothing."""
        s = _Stream(loaded=False)
        s.run(LATE_SPEECH, loads_after=LOADED_AT)
        self.assertEqual(s.checks(), [False, True])
        yes = next(e for e in s.events if e[0] == 'check' and e[1])
        upto_yes = s.events[:s.events.index(yes)]
        self.assertEqual([e for e in upto_yes if e[0] == 'speaker'], [],
                         'the speaker model was asked for while the labels were off')
        # Asked once, after the re-check said yes, before any final decode.
        asked = [e for e in s.before_first('pause') if e[0] == 'speaker']
        self.assertEqual(len(asked), 1, s.events)
        self.assertLess(s.events.index(yes), s.events.index(asked[0]))


if __name__ == '__main__':
    unittest.main()
