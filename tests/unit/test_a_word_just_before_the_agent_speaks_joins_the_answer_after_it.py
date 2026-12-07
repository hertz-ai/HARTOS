"""A room word just before the agent speaks joins the answer given right after
its voice (C3, pipeline wiring plan 12-03).

The chat page's mic sends nothing while the agent's voice plays, nor for a
short tail after it (Demopage _useStreamingWhisper, hearsAgentVoice).  Until
C3 the page also ended the utterance the server held when the voice started
({control: final}), so a word the room said in the last second before the
voice was decoded on its own and sent as a turn, and the person's answer
after the tail was a second turn.  Owner 12-03: the client sends after a 1 s
pause, nothing else ends an utterance.  The page now ends nothing at the
voice's start; the voice's seconds are never sent, so the server hears the
word and the answer with no pause between them and sends ONE final.

Through the real stream handler and the real _SpeechLabels, with the page
stood in for by _TheAgentSpeaks (test_each_voice_of_a_final_reaches_the_voice
_window), the labels by a stand-in that hears like the model, and Whisper by
one that writes a word per sound.
"""
import os
import sys
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from integrations.service_tools import whisper_tool as wt  # noqa: E402
from tests.unit.test_each_voice_of_a_final_reaches_the_voice_window import (  # noqa: E402
    AGENT_SPEAKS, _TheAgentSpeaks)
from tests.unit.test_the_desktop_mic_stream_stays_alive import (  # noqa: E402
    CONTINUOUS, RATE, ROOM, VOICE, _frames)
from tests.unit.test_the_open_mic_keeps_what_the_labels_call_speech import (  # noqa: E402
    LINE, _labeller, _serve_labelled)

ROOM_WORD = 1500    # a word from the room: a voice to the labels, softer than the person's


def _whisper():
    """A decode that writes one word per sound, with its times: 'Okay' for
    the room's word, 'Ball.' for the person's answer.  An interim says 'hel'
    where a sound is, and how long ago the last one ended."""
    def _transcribe(buf, keep_buffer=False, language=None, kind='final', languages=None):
        data = buf.getvalue()
        x = np.abs(np.frombuffer(data[:len(data) - len(data) % 2], dtype='<i2').astype(np.int32))
        loud = (x >= LINE).astype(np.int8)
        if keep_buffer:
            last = np.flatnonzero(loud)
            wt._decode_timing.quiet_s = (None if not len(last)
                                         else (len(x) - 1 - last[-1]) / float(RATE))
            return ('hel' if len(last) else '', 'en')
        edges = np.flatnonzero(np.diff(np.concatenate(([0], loud, [0]))))
        words = [[s / float(RATE), e / float(RATE), ' Ball.' if x[s] >= VOICE else ' Okay']
                 for s, e in zip(edges[::2], edges[1::2])]
        wt._decode_timing.kept_words = words
        return (''.join(w[2] for w in words).strip(), 'en')
    return _transcribe


class AWordJustBeforeTheAgentSpeaks(unittest.TestCase):

    def test_it_and_the_answer_after_the_voice_are_one_final(self):
        """The room says a word in the last 0.5 s before the agent's voice;
        the person answers 'Ball.' right after the tail.  RED with the page
        as it was until C3 (its end marker at the voice's start): 'Okay' and
        'Ball.' came out as two turns."""
        stream = [CONTINUOUS, *_frames(2.0, ROOM), *_frames(0.3, ROOM_WORD), *_frames(0.2, ROOM),
                  AGENT_SPEAKS, *_frames(0.2, ROOM), *_frames(0.5, VOICE), *_frames(3.0, ROOM)]
        socket = _serve_labelled(_TheAgentSpeaks(stream), _labeller(), _whisper())
        self.assertEqual(socket.finals(), ['Okay Ball.'])
        self.assertEqual(socket.ends(), [])


if __name__ == '__main__':
    unittest.main()
