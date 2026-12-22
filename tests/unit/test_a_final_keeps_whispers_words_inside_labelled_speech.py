"""No word Whisper writes is lost, and on an open mic the speech labels decide
which words are sent (build #20 RCA, 12-02).

1. The decode keeps every segment with text, whatever its no_speech_prob and
   avg_logprob (owner 2026-12-17: "the cuyrrent whisper is discarding lots of
   real speech words decoded").  From 12-04 to 12-17 it kept a segment only
   when no_speech_prob <= 0.6 AND avg_logprob >= -1.0 (Whisper's default
   thresholds), and build #20's "Mama" showed as an interim (0.2) while its
   final (no_speech 0.75) came back without the word; that line is retired,
   and "room sound scored no speech is dropped" with it.  Only a segment
   that looped is dropped.
2. Word times come with every stream final ('pause', 'client', 'flush'), not
   only the 60 s ceiling; an interim and the upload route still get none.
3. A final keeps the words whose Whisper times lie in the Nemotron speech
   spans snapshotted when it closed (owner 11-30: "keep only the spkdn"): a
   word in labelled speech, or near it (an unlabelled word takes the nearest
   span), stays; a word in audio the labels settled as silent, away from all
   labelled speech, is not sent.  Audio the labels never settled reads as
   without labels, and a stream without labels is exactly as before.

Through the real stream handler (_stt_stream_handler, _emit_final, the real
_SpeechLabels); the speaker-turns labeller and Whisper are stood in for at the
seams every stream test uses (speech_in, _transcribe_buffer), or the worker's
decode is run for real over a scripted model (_faster_whisper_transcribe).
"""
import json
import os
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from integrations.service_tools import whisper_tool as wt  # noqa: E402
from tests.unit.test_the_desktop_mic_stream_stays_alive import (  # noqa: E402
    CONTINUOUS, FINAL, RATE, ROOM, VOICE, _frames, _PacedSocket, _serve)
from tests.unit.test_the_open_mic_keeps_what_the_labels_call_speech import (  # noqa: E402
    _labeller, _loud, _Mic, _serve_labelled)


def _segment(text, words, no_speech_prob, avg_logprob=-0.3):
    return types.SimpleNamespace(
        text=text, no_speech_prob=no_speech_prob, avg_logprob=avg_logprob,
        words=[types.SimpleNamespace(start=s, end=e, word=w) for s, e, w in words],
        end=words[-1][1] if words else None)


def _decode(segments, closed, duration=2.0):
    """The worker's real decode (_faster_whisper_transcribe) over a model that
    returns ``segments``: what the decode keeps of them."""
    model = types.SimpleNamespace(transcribe=lambda source, **kw: (
        iter(segments), types.SimpleNamespace(language='en', duration=duration)))
    with mock.patch.object(wt, '_decode_on_faster_whisper', lambda size, decode: decode(model)), \
            mock.patch.object(wt, 'faster_whisper_model_size', lambda: 'small'), \
            mock.patch.object(wt, '_whisper_load_breaker', None), \
            mock.patch.object(wt, '_record_whisper_success'):
        return json.loads(wt._faster_whisper_transcribe('clip.wav', closed=closed))


# ── 1. Every segment with text is kept, whatever Whisper's two scores ──────

class AWordWhisperKeepsIsSent(unittest.TestCase):

    def test_a_final_whisper_scores_over_its_no_speech_line_keeps_the_word(self):
        """Owner 2026-12-17: an interim "Mama" (no_speech 0.2) shows, and its
        final, whose decode returned the same segment at no_speech 0.75, is
        sent with the word.  RED before that day (build #20's cost, chosen on
        12-04): the final went out without it."""
        def _stt_call(req):
            closed = req.get('closed')
            nsp = 0.75 if closed else 0.2
            return _decode([_segment(' Mama', [(0.3, 0.7, ' Mama')], nsp)], closed)

        socket = _PacedSocket([*_frames(2.0, VOICE), FINAL])
        with mock.patch.object(wt, '_stt_call', _stt_call), \
                mock.patch.object(wt, '_maybe_ingest_audio_sensor'):
            _serve(socket)
        self.assertIn('Mama', [m.get('text') for m in socket.sent if not m.get('is_final')],
                      'no interim showed the word')
        self.assertIn('Mama', socket.finals())

    def test_every_segment_with_text_is_in_the_answer_but_a_looped_one(self):
        # Owner 2026-12-17: the segments over Whisper's no-speech line and
        # under its log-probability line are in the answer (RED before: only
        # 'hello').  The looped one is the only one left out.
        looped = _segment(' la la la la', [(2.0, 2.8, ' la')], 0.1)
        looped.compression_ratio = 6.0
        out = _decode([_segment(' hello', [(0.1, 0.4, ' hello')], 0.05),
                       _segment(' Mama', [(1.0, 1.4, ' Mama')], 0.75),
                       _segment(' there', [(1.5, 1.8, ' there')], 0.1, avg_logprob=-1.2),
                       looped],
                      'client')
        self.assertEqual(out['text'], 'hello Mama there')
        self.assertEqual(out['language'], 'en')
        self.assertEqual([w[2] for w in out[wt.KEPT_WORDS]], [' hello', ' Mama', ' there'])

    def test_whispers_own_scores_and_the_one_keep_are_there(self):
        # RED before 2026-12-04: the names were gone.  Since 2026-12-17 the
        # two thresholds drop no text, and since 2026-12-21 (one shot, no
        # second decode to judge) they are gone; the one keep remains.
        for name in ('_segment_is_speech', 'COMPRESSION_RATIO_MAX'):
            self.assertTrue(hasattr(wt, name), name)


# ── 2. Word times for every stream final ─────────────────────────────────────

class EveryStreamFinalCarriesItsWordTimes(unittest.TestCase):

    def test_a_pause_a_client_and_a_ceiling_final(self):
        """RED at 1eebeb009 for 'pause' and 'client' (the ceiling only)."""
        seg = _segment(' hello there', [(0.2, 0.6, ' hello'), (0.7, 1.0, ' there')], 0.1)
        for closed in ('pause', 'client', 'flush'):
            self.assertEqual(_decode([seg], closed)[wt.KEPT_WORDS],
                             [[0.2, 0.6, ' hello'], [0.7, 1.0, ' there']], closed)

    def test_an_interim_and_the_upload_route_get_none(self):
        """GUARD (rv_85b8 N2: the agents' whisper tool hands the whole answer
        on)."""
        seg = _segment(' hello there', [(0.2, 0.6, ' hello'), (0.7, 1.0, ' there')], 0.1)
        for closed in (False, 'upload'):
            self.assertNotIn(wt.KEPT_WORDS, _decode([seg], closed), closed)


# ── 3. A final keeps the words in labelled speech ────────────────────────────

BLIP_S = 0.2           # one short sound the labels call speech


def _open_mic_with_a_blip(placed, labels=True):
    """An open mic: 10 s of room, a 0.2 s sound the labels call speech, 4 s of
    room.  Whisper's final decode returns the words ``placed(blip_start,
    blip_end)`` gives, in seconds from the final's first sample (its kept
    words, with their times); an interim hears 'hel' where a voice is.
    Returns the finals sent."""
    def _transcribe(buf, keep_buffer=False, language=None, kind='final', languages=None):
        data = buf.getvalue()
        loud = _loud(data)
        if keep_buffer:
            wt._decode_timing.quiet_s = (
                None if not len(loud) else (len(data) // 2 - 1 - loud[-1]) / float(RATE))
            return ('hel' if len(loud) else '', 'en')
        if not len(loud):
            return ('', 'en')
        words = placed(loud[0] / float(RATE), (loud[-1] + 1) / float(RATE))
        wt._decode_timing.kept_words = [list(w) for w in words]
        return (''.join(w[2] for w in words).strip(), 'en')

    socket = _serve_labelled(
        _Mic([CONTINUOUS, *_frames(10.0, ROOM), *_frames(BLIP_S, VOICE), *_frames(4.0, ROOM)]),
        _labeller(), _transcribe, ready=labels)
    return socket.finals()


def _far(blip_start, blip_end):
    # The final's oldest audio: room the labels settled as silent, seconds
    # away from the sound.
    return [(0.2, 0.6, ' Hello')]


def _inside(blip_start, blip_end):
    return [(blip_start, blip_end, ' Mama')]


def _just_after(blip_start, blip_end):
    return [(blip_end + 0.2, blip_end + 0.5, ' ball')]


class AFinalKeepsTheWordsInLabelledSpeech(unittest.TestCase):

    def test_words_in_room_the_labels_called_silent_are_not_sent(self):
        """A buffer with one 0.2 s labelled span and decoded words outside it,
        away from it: no words.  RED at 1eebeb009: sent as a turn."""
        self.assertEqual(_open_mic_with_a_blip(_far), [])

    def test_a_word_inside_the_span_is_sent(self):
        """GUARD at 1eebeb009 (nothing was taken out there)."""
        self.assertEqual(_open_mic_with_a_blip(_inside), ['Mama'])

    def test_a_word_just_outside_next_to_labelled_speech_is_kept(self):
        """GUARD at 1eebeb009: an unlabelled word takes the nearest span, so no
        word near real speech is lost."""
        self.assertEqual(_open_mic_with_a_blip(_just_after), ['ball'])

    def test_of_the_two_only_the_word_in_speech_is_sent(self):
        """RED at 1eebeb009: 'Hello Mama'."""
        self.assertEqual(
            _open_mic_with_a_blip(lambda s, e: _far(s, e) + _inside(s, e)), ['Mama'])

    def test_a_stream_without_labels_keeps_every_word_as_before(self):
        """GUARD: no labels, no gate."""
        finals = _open_mic_with_a_blip(lambda s, e: _far(s, e) + _inside(s, e), labels=False)
        self.assertIn('Hello Mama', finals)


if __name__ == '__main__':
    unittest.main()
