"""Whisper's two scores no longer drop decoded text (owner 2026-12-17, on
installed build #53: "the cuyrrent whisper is discarding lots of real speech
words decoded"; "it shd be like transcribing the room word for word for what
any one says"; "ypur rules are only ever hrting").

Live on #53: 61 finals in 16 minutes, 53 with no words kept.  The cases
below carry the scores of segments that build dropped (the log's "STT
segment dropped" lines; scores only, never words).  A segment that looped is
still dropped.  The two scores decide nothing in the decode: the one more
decode in the person's next language that they fed was retired on 2026-12-21
(owner: one shot for the language and the words).  They travel with each
kept word (KEPT_WORDS) to speech_confidence, which judges the words the
speech labels leave undecided (_speech_or_not).
"""
import json
import types
from unittest import mock

import pytest

from integrations.service_tools import whisper_tool as wt


def _segment(text, no_speech, logprob, ratio=1.0, start=0.0, end=1.5):
    words = [types.SimpleNamespace(start=start, end=end, word=text, probability=0.5)]
    return types.SimpleNamespace(text=text, no_speech_prob=no_speech, avg_logprob=logprob,
                                 compression_ratio=ratio, words=words, start=start, end=end,
                                 temperature=0.0)


def _decode(decodes, closed='pause', languages=None, scores=None):
    """One call of the real faster-whisper path on a stub model.  ``decodes``
    maps a language code (None when no language is passed) to its segments."""
    calls = []

    def transcribe(source, **kw):
        calls.append(kw.get('language'))
        return (iter(decodes.get(kw.get('language'), [])),
                types.SimpleNamespace(language=kw.get('language') or 'en', duration=6.0))

    model = types.SimpleNamespace(transcribe=transcribe)
    patches = [mock.patch.object(wt, '_decode_on_faster_whisper',
                                 lambda size, decode: decode(model)),
               mock.patch.object(wt, 'faster_whisper_model_size', lambda: 'small')]
    if languages:
        ranked = sorted(languages, key=lambda c: (scores or {}).get(c, 0.0), reverse=True)
        patches.append(mock.patch.object(
            wt, '_narrowed_language',
            lambda m, source, narrow: (source, ranked[0])))
    for p in patches:
        p.start()
    try:
        out = json.loads(wt._faster_whisper_transcribe('clip.wav', closed=closed,
                                                       languages=languages))
    finally:
        for p in patches:
            p.stop()
    return out, calls


# The scores of segments build #53 dropped on 2026-12-17 (no_speech, logprob, ratio).
DROPPED_LIVE = [(0.72, -0.73, 1.68), (0.74, -0.64, 1.44), (0.68, -0.91, 1.61),
                (0.51, -1.06, 0.93), (0.45, -1.06, 1.00), (0.35, -1.47, 0.77),
                (0.71, -0.55, 0.97), (0.84, -0.95, 0.56)]


@pytest.mark.parametrize('no_speech,logprob,ratio', DROPPED_LIVE)
def test_a_final_keeps_the_text_whisper_decoded(no_speech, logprob, ratio):
    out, _ = _decode({None: [_segment(' said in the room', no_speech, logprob, ratio)]})
    assert out['text'] == 'said in the room'
    assert [w[2] for w in out[wt.KEPT_WORDS]] == [' said in the room']


@pytest.mark.parametrize('no_speech,logprob,ratio', DROPPED_LIVE)
def test_a_caption_keeps_it_too(no_speech, logprob, ratio):
    out, _ = _decode({None: [_segment(' said in the room', no_speech, logprob, ratio)]},
                     closed=False)
    assert out['text'] == 'said in the room'


@pytest.mark.parametrize('no_speech,logprob', [(0.72, -0.73), (0.45, -1.06), (0.9, -1.5)])
def test_the_keep_no_longer_reads_the_two_scores(no_speech, logprob):
    assert wt._segment_is_speech(no_speech, logprob, 1.0)
    assert wt._segment_is_speech(no_speech, logprob, None)


def test_a_looped_segment_is_still_dropped():
    assert not wt._segment_is_speech(0.1, -0.1, 10.63)
    out, _ = _decode({None: [_segment(' la la la la la', 0.46, -0.11, 10.63),
                             _segment(' and then this', 0.7, -0.8, 1.2, 2.0, 3.0)]})
    assert out['text'] == 'and then this'


def test_the_kept_words_still_carry_whispers_scores():
    out, _ = _decode({None: [_segment(' hello', 0.72, -0.73, 1.68)]})
    assert out[wt.KEPT_WORDS] == [[0.0, 1.5, ' hello', 0.5, 0.72, -0.73]]


def test_a_final_whisper_scored_badly_is_decoded_once():
    # Owner 2026-12-21: one shot, no retries.  Build #49's case (Tamil
    # decoded in English at -1.06) is no longer decoded again in Tamil.
    # RED on 80bbed28e: calls == ['en', 'ta'].
    out, calls = _decode({'en': [_segment(' first decode', 0.45, -1.06, 1.0)],
                          'ta': [_segment(' the words', 0.3, -0.61, 1.2)]},
                         languages=['ta', 'en'], scores={'en': 0.2, 'ta': 0.1})
    assert calls == ['en']
    assert out['text'] == 'first decode'


def test_a_final_with_a_well_and_a_badly_scored_segment_is_decoded_once():
    out, calls = _decode({'en': [_segment(' hello', 0.1, -0.3, 1.0),
                                 _segment(' mumble', 0.4, -1.3, 1.0, 2.0, 3.0)],
                          'ta': [_segment(' other', 0.1, -0.2, 1.0)]},
                         languages=['ta', 'en'], scores={'en': 0.2, 'ta': 0.1})
    assert calls == ['en']
    assert out['text'] == 'hello mumble'


def test_room_sound_scored_no_speech_costs_one_decode():
    out, calls = _decode({'en': [_segment(' room', 0.84, -0.95, 0.56)],
                          'ta': [_segment(' other', 0.1, -0.2, 1.0)]},
                         languages=['ta', 'en'], scores={'en': 0.2, 'ta': 0.1})
    assert calls == ['en']
    assert out['text'] == 'room'


def test_a_caption_is_never_decoded_twice():
    out, calls = _decode({'en': [_segment(' not the words', 0.45, -1.06, 1.0)],
                          'ta': [_segment(' the words', 0.3, -0.61, 1.2)]},
                         closed=False, languages=['ta', 'en'], scores={'en': 0.2, 'ta': 0.1})
    assert calls == ['en']


def test_a_final_whose_decode_only_looped_is_empty_and_not_decoded_again():
    # Until 2026-12-21 (rv_87c6 F1) such a final was decoded again in the
    # next language and took its words.  One shot: the loop is dropped and
    # the final is empty.  RED on 80bbed28e: calls == ['ta', 'en'].
    out, calls = _decode({'ta': [_segment(' la la la la', 0.46, -0.11, 10.63)],
                          'en': [_segment(' words said', 0.44, -1.42, 1.25)]},
                         languages=['ta', 'en'], scores={'ta': 0.3, 'en': 0.2})
    assert calls == ['ta']
    assert out['text'] == ''
    assert out['language'] == 'unknown'
