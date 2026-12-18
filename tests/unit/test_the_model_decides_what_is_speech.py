"""The speech model decides what is speech: no rule of ours stands in front of
it or behind it, and every word it writes is kept unless the segment looped.

Owner, 2026-11-30: "its filtering out geunine speech"; "remove all the
frigging hand crafted filters which fails".

Measured that evening: Silero, run before the decode and again inside it
(``vad_filter``), heard no speech in 2 of the 20 room clips at full loudness
and in 6 of 20 at a tenth of it, "Hello! Can you hear me?" among them.  A
window it refused was not decoded (an interim), or was decoded under an
8-token cap and kept only under a 0.3 no-speech line (a closed utterance);
live, 31 of 34 such utterances kept nothing.  Text that survived was dropped
once more after the decode when the VAD had heard nothing.

Owner, 2026-12-04: "on Nov 30th I meant we remove our loudness filter etc".
So OUR rules stay out (the Silero pre-check that refused a window, the
8-token cap, the 0.3 no-speech line, the loudness floor).  Whisper's own
segment line (keep a segment only when no_speech_prob <= 0.6 and avg_logprob
>= -1.0) came back that day, after room sound became turns (Japanese "thank
you for watching", Korean, Chinese).
Whisper's built-in speech detector (vad_filter) stays OFF: owner 2026-12-04
~22:35 IST, after a bench of this decode on the 20 recorded room clips, where
the detector lost 14 of 48 words ("I want the red ball." whole, twice).

Owner, 2026-12-17, on installed build #53: "the cuyrrent whisper is
discarding lots of real speech words decoded"; "it shd be like transcribing
the room word for word for what any one says with speech tagging".  Every
segment of one decode window carries the same two scores, so that line kept
or dropped a whole utterance, and it left 53 of 61 finals with no words.  It
is retired: a segment with text is kept whatever its two scores, for a final
and a caption alike, and reports its language; only a segment that looped
(Whisper's repetition line) is dropped and logged.  Retired with it, by
name: "room sound scored no speech is dropped" (12-04) and "language unknown"
for such text.  The scores still say whether a decode got the words, which
decides the one more decode in the person's next language.  More cases:
test_whisper_keeps_every_word_it_decodes.py.
"""
import json
import os
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from integrations.service_tools import whisper_tool as wt  # noqa: E402
from tests.unit.module_swap import swap_modules


def _segment(text, no_speech_prob, avg_logprob=-0.3, ratio=None):
    seg = types.SimpleNamespace(text=text, no_speech_prob=no_speech_prob,
                                avg_logprob=avg_logprob, tokens=list(range(12)), seek=0)
    if ratio is not None:
        seg.compression_ratio = ratio   # faster-whisper's own repetition score
    return seg


class _Model:
    def __init__(self, segments):
        self.segments = segments
        self.calls = []

    def transcribe(self, source, **kwargs):
        self.calls.append((source, kwargs))
        return iter(self.segments), types.SimpleNamespace(language='en')


class _Passes:
    """A model that answers its first transcribe call with the first pass's
    segments, its second with the second's, and so on."""

    def __init__(self, *passes):
        self.passes = list(passes)
        self.calls = []

    def transcribe(self, source, **kwargs):
        self.calls.append((source, kwargs))
        segments = self.passes[min(len(self.calls), len(self.passes)) - 1]
        return iter(segments), types.SimpleNamespace(language='en', language_probability=0.27)


class TheDecodeKeepsEveryWordWhisperWrites(unittest.TestCase):
    # Until 2026-12-17: TheDecodeKeepsWhatWhispersOwnChecksKeep.

    def _decode(self, segments, **call):
        model = _Model(segments)
        with mock.patch.object(wt, '_decode_on_faster_whisper',
                               lambda size, decode: decode(model)), \
                mock.patch.object(wt, 'faster_whisper_model_size', lambda: 'small'):
            raw = wt._faster_whisper_transcribe('clip.wav', **call)
        return model, json.loads(raw)

    def test_whispers_built_in_detector_stays_off(self):
        # RED on a055b18a1, which turned it on: on the recorded room clips it
        # lost 14 of 48 words (owner 12-04 picked "Line only").
        model, _ = self._decode([_segment(' Hello! Can you hear me?', 0.2)])
        self.assertEqual(len(model.calls), 1)
        self.assertIs(model.calls[0][1].get('vad_filter'), False)

    def test_whisper_answers_on_its_first_pass(self):
        # Owner 12-05 picked "New build before demo" for Whisper's first pass
        # only: on the 20 room clips + 70 sounds its retries found 0 words and
        # made one sign-off up; first pass only = same 44/48, less decode time.
        model, _ = self._decode([_segment(' Hello! Can you hear me?', 0.2)])
        self.assertEqual(model.calls[0][1].get('temperature'), 0.0)
        self.assertEqual(len(model.calls), 1)

    def test_no_token_cap_is_put_on_the_decode(self):
        model, _ = self._decode([_segment(' Hello! Can you hear me?', 0.2)])
        self.assertNotIn('max_new_tokens', model.calls[0][1])

    def test_the_model_is_handed_the_clip_itself(self):
        # Not audio a pre-check or a detector cut first: the whole clip.
        model, _ = self._decode([_segment(' hello', 0.05)])
        self.assertEqual(model.calls[0][0], 'clip.wav')

    def test_no_language_is_pinned(self):
        # Owner 2026-11-27: "multilanguage lang agnostic".  Moved here from
        # test_stt_decodes_only_speech_and_is_bounded.py when its VAD and
        # token-bound tests went with that code (2026-12-01).
        model, _ = self._decode([_segment(' hello', 0.05)])
        kw = model.calls[0][1]
        self.assertNotIn('language', kw)
        self.assertIs(kw['multilingual'], True)

    def test_a_language_the_caller_names_is_kept(self):
        model, _ = self._decode([_segment(' vanakkam', 0.05)], language='ta')
        kw = model.calls[0][1]
        self.assertEqual(kw['language'], 'ta')
        self.assertNotIn('multilingual', kw)

    def test_an_interim_window_reaches_the_model_with_no_pre_check_of_ours(self):
        model, out = self._decode([_segment(' ball', 0.2)], closed=False)
        self.assertEqual(len(model.calls), 1, 'the window was refused before the model')
        self.assertEqual(out['text'], 'ball')

    def test_text_is_kept_by_whispers_own_line_not_a_stricter_one(self):
        # 0.5 is over our removed 0.3 "sure" line (and under Whisper's 0.6,
        # which drops no text either since 2026-12-17).
        _, out = self._decode([_segment(' water', 0.5)], closed='pause')
        self.assertEqual(out['text'], 'water')

    def test_no_threshold_of_ours_is_handed_to_the_model(self):
        model, _ = self._decode([_segment(' hello', 0.05)])
        kw = model.calls[0][1]
        self.assertNotIn('no_speech_threshold', kw)
        self.assertNotIn('log_prob_threshold', kw)

    def test_text_whisper_scored_as_no_speech_is_kept_with_its_language(self):
        # The 12-04 shape: text decoded with confidence (log probability
        # -0.15) at a no-speech probability of 0.85.  From 12-04 it was
        # dropped as room sound, and real words at the same scores went with
        # it.  Owner 2026-12-17 retired that by name: whatever Whisper writes
        # is in the transcript, with its language.  RED before: '' and
        # 'unknown'.
        _, out = self._decode([_segment(' Thank you for watching.', 0.85, avg_logprob=-0.15)],
                              closed='pause')
        self.assertEqual(out['text'], 'Thank you for watching.')
        self.assertEqual(out['language'], 'en')

    def test_a_segment_over_whispers_no_speech_line_is_kept(self):
        # Owner 2026-12-17: build #20's real "Mama" scored 0.75 and was lost
        # whole; it is kept.  RED before: ''.
        _, out = self._decode([_segment(' Mama', 0.75)])
        self.assertEqual(out['text'], 'Mama')

    def test_a_segment_under_whispers_log_probability_line_is_kept(self):
        # Owner 2026-12-17.  RED before: ''.
        _, out = self._decode([_segment(' garbled', 0.2, avg_logprob=-1.2)])
        self.assertEqual(out['text'], 'garbled')

    def test_a_segment_on_both_lines_is_kept(self):
        _, out = self._decode([_segment(' ball', 0.6, avg_logprob=-1.0)])
        self.assertEqual(out['text'], 'ball')

    def test_a_segment_with_no_scores_is_kept(self):
        seg = types.SimpleNamespace(text=' ball', tokens=list(range(12)), seek=0)
        _, out = self._decode([seg])
        self.assertEqual(out['text'], 'ball')


class ThePauseIsTimedFromAWordTheModelKept(unittest.TestCase):
    # Review rv_36c0 F5: the quiet after the words was timed from the last
    # segment with text, including one that was dropped.  The quiet is timed
    # from the last segment the text keeps.  Since 2026-12-17 the only
    # segment a final drops is one that looped.

    def _quiet(self, segments, duration, closed=False):
        model = _Model(segments)
        model.transcribe = lambda source, **kw: (
            iter(segments), types.SimpleNamespace(language='en', duration=duration))
        with mock.patch.object(wt, '_decode_on_faster_whisper',
                               lambda size, decode: decode(model)),                 mock.patch.object(wt, 'faster_whisper_model_size', lambda: 'small'):
            return json.loads(wt._faster_whisper_transcribe('clip.wav', closed=closed))

    def _seg(self, text, end, no_speech_prob, avg_logprob=-0.3, ratio=None):
        seg = _segment(text, no_speech_prob, avg_logprob, ratio)
        seg.end = end
        seg.words = [types.SimpleNamespace(end=end)]
        return seg

    def test_the_quiet_is_timed_from_the_last_word_the_text_keeps(self):
        # The looped segment of this final is dropped, so the 5 s after
        # 'hello' are quiet.
        out = self._quiet([self._seg(' hello', 1.0, 0.1),
                           self._seg(' you you you you you', 5.5, 0.1, ratio=6.0)],
                          6.0, closed='pause')
        self.assertEqual(out['text'], 'hello')
        self.assertEqual(out[wt.QUIET_AFTER_WORDS], 5.0)

    def test_text_whisper_scored_as_no_speech_is_a_word_the_quiet_is_timed_from(self):
        # Owner 2026-12-17: the text is kept, so the pause is timed from it,
        # on a caption and on a final.  Until then ' Thank you.' at no-speech
        # 0.9 was dropped and the quiet read 5.0.
        for closed in (False, 'pause'):
            out = self._quiet([self._seg(' hello', 1.0, 0.1),
                               self._seg(' Thank you.', 5.5, 0.9)], 6.0, closed=closed)
            self.assertEqual(out['text'], 'hello Thank you.', closed)
            self.assertEqual(out[wt.QUIET_AFTER_WORDS], 0.5, closed)

    def test_a_kept_last_word_is_what_the_quiet_is_timed_from(self):
        out = self._quiet([self._seg(' hello', 1.0, 0.1), self._seg(' there', 5.5, 0.1)], 6.0)
        self.assertEqual(out[wt.QUIET_AFTER_WORDS], 0.5)


def _fake_faster_whisper(audio):
    """sys.modules entries for faster_whisper.audio, whose decode_audio hands
    back ``audio``: the test venv has no faster-whisper, and the narrowing
    reads the clip once itself (_narrowed_language)."""
    audio_mod = types.ModuleType('faster_whisper.audio')
    audio_mod.decode_audio = lambda path, sampling_rate=16000: audio
    pkg = types.ModuleType('faster_whisper')
    pkg.audio = audio_mod
    return {'faster_whisper': pkg, 'faster_whisper.audio': audio_mod}


class _Guessing:
    """A multilingual model as the narrowing sees it: its language head's
    guess (top, how sure, every score) and what transcribe was handed."""

    def __init__(self, top, sure, scores,
                 supported=('en', 'ta', 'nn', 'jw', 'fr', 'zh', 'hi')):
        self.top, self.sure, self.scores = top, sure, dict(scores)
        self.supported_languages = list(supported)
        self.feature_extractor = types.SimpleNamespace(sampling_rate=16000,
                                                       n_samples=16000 * 30)
        self.model = types.SimpleNamespace(is_multilingual=True)
        self.guessed = 0
        self.calls = []

    def detect_language(self, audio=None, **kwargs):
        self.guessed += 1
        return self.top, self.sure, list(self.scores.items())

    def transcribe(self, source, **kwargs):
        self.calls.append((source, kwargs))
        return (iter([_segment(' hello', 0.1)]),
                types.SimpleNamespace(language=kwargs.get('language') or self.top,
                                      language_probability=1.0))


class AnUnsureWindowIsDecodedInThePersonsLanguage(unittest.TestCase):
    # Owner 2026-12-05 (picked "Language narrowing first"): on build #28 room
    # sound guessed as Norwegian (0.40) and Javanese (0.20) reached the agent
    # as "ʔ ʔ ʔ ..." x75 and "ლლლ...".  Whisper's own guess is used when it is
    # at least 0.65 sure (owner ~10:02: "0.65 is confid3nce threshold"); below
    # that the window is decoded in whichever of the person's language and
    # English Whisper scores highest.  RED on e3ebac097: there is no
    # ``languages``, every window is decoded in Whisper's own guess.

    def _decode(self, model, seconds=6.0, **call):
        audio = [0.0] * int(16000 * seconds)
        with swap_modules(_fake_faster_whisper(audio)), \
                mock.patch.object(wt, '_decode_on_faster_whisper',
                                  lambda size, decode: decode(model)), \
                mock.patch.object(wt, 'faster_whisper_model_size', lambda: 'small'):
            out = json.loads(wt._faster_whisper_transcribe('clip.wav', closed='pause', **call))
        return out, audio

    def test_room_sound_guessed_as_norwegian_is_decoded_in_english(self):
        model = _Guessing('nn', 0.40, {'nn': 0.40, 'en': 0.30, 'ta': 0.10, 'jw': 0.05})
        _, audio = self._decode(model, languages=['ta', 'en'])
        source, kwargs = model.calls[0]
        self.assertEqual(kwargs['language'], 'en')
        self.assertNotIn('multilingual', kwargs)
        self.assertIs(source, audio, 'the clip is read once and handed on')

    def test_the_live_tamil_sentence_is_decoded_in_tamil(self):
        # Installed build #41, 2026-12-11 00:21 IST: the owner's Tamil sentence
        # to agent 365, whole utterance guessed 'ta' 0.42 with English at 0.03,
        # was decoded in English because the set was ['en'].  The set is the
        # one core.user_lang.stt_languages builds for this person: the Tamil
        # another of their agents saved for them is in it.
        from core import user_lang
        stores = {'10202_355': {'home_language': 'Tamil'}}
        with mock.patch('core.cache_loaders.load_agent_config', lambda pid: None), \
                mock.patch('core.cache_loaders.load_agent_data', stores.get), \
                mock.patch('core.cache_loaders.person_store_ids',
                           lambda user_id: sorted(stores), create=True), \
                mock.patch.object(user_lang, '_global_lang', lambda **kw: 'en'):
            languages = user_lang.stt_languages('10202', '365')
        model = _Guessing('ta', 0.42, {'ta': 0.42, 'en': 0.03, 'si': 0.20, 'ml': 0.15})
        self._decode(model, languages=languages)
        self.assertEqual(model.calls[0][1]['language'], 'ta')

    def test_room_sound_with_only_english_known_stays_english(self):
        # Same hour, 00:20:02: room sound guessed 'nn' 0.48, English 0.16.
        # With nothing known but English the junk guess is still not decoded.
        model = _Guessing('nn', 0.48, {'nn': 0.48, 'en': 0.16})
        self._decode(model, languages=['en'])
        self.assertEqual(model.calls[0][1]['language'], 'en')

    def test_the_persons_language_wins_when_whisper_scores_it_higher(self):
        # Real Tamil on this mic scored 0.23 to 0.52, two of them topped by
        # jw; with Tamil in the set it is decoded as Tamil.
        model = _Guessing('jw', 0.27, {'jw': 0.27, 'ta': 0.25, 'en': 0.10})
        self._decode(model, languages=['ta', 'en'])
        self.assertEqual(model.calls[0][1]['language'], 'ta')

    def test_a_learners_unsure_attempt_is_decoded_in_the_language_they_learn(self):
        # Owner ~14:30: "the language narrower shd not penalise the new
        # language the user is learning while biased towards the language he
        # already speaks as well".  An accented first attempt at French is
        # where Whisper is unsure; French is in the set, so it is not forced
        # into Tamil or English.
        model = _Guessing('fr', 0.41, {'fr': 0.41, 'ta': 0.30, 'en': 0.12})
        self._decode(model, languages=['ta', 'fr', 'en'])
        self.assertEqual(model.calls[0][1]['language'], 'fr')

    def test_a_sure_guess_is_used_whatever_the_set(self):
        # The 4th source: a switch nobody announced is still heard.
        model = _Guessing('fr', 0.91, {'fr': 0.91, 'en': 0.05, 'ta': 0.01})
        self._decode(model, languages=['ta', 'en'])
        self.assertEqual(model.calls[0][1]['language'], 'fr')

    def test_a_window_longer_than_whispers_own_segment_is_narrowed_too(self):
        # Live 2026-12-13, installed build #48: 14 of 292 open-mic finals were
        # longer than Whisper's own 30 s segment and were left out of the
        # narrowing, so each 30 s of them was decoded in Whisper's own guess
        # (dropped segments read nn 19 times and jw 5, repetition ratio 9 to
        # 21) and they took 299 of the day's 901 s of decode.  A long window
        # is decoded by the same rule as a short one.  What that costs: its
        # one language comes from its first 30 s (what detect_language
        # scores), and a turn that changes language after them is decoded in
        # the first.
        model = _Guessing('nn', 0.40, {'nn': 0.40, 'en': 0.30, 'ta': 0.10})
        _, audio = self._decode(model, seconds=45.0, languages=['ta', 'en'])
        source, kwargs = model.calls[0]
        self.assertEqual(model.guessed, 1)
        self.assertIs(source, audio, 'the clip is read once, not again by the decode')
        self.assertEqual(kwargs['language'], 'en')
        self.assertNotIn('multilingual', kwargs)

    def test_a_sure_guess_on_a_long_window_is_used_whatever_the_set(self):
        model = _Guessing('fr', 0.91, {'fr': 0.91, 'en': 0.05, 'ta': 0.01})
        self._decode(model, seconds=45.0, languages=['ta', 'en'])
        self.assertEqual(model.calls[0][1]['language'], 'fr')

    def test_a_forced_language_is_never_narrowed(self):
        model = _Guessing('nn', 0.40, {'nn': 0.40, 'en': 0.30})
        self._decode(model, language='ta', languages=['en'])
        self.assertEqual(model.guessed, 0)
        self.assertEqual(model.calls[0][1]['language'], 'ta')

    def test_no_set_decodes_as_before(self):
        # A call's speakers, the upload route, the agents' whisper tool.
        model = _Guessing('nn', 0.40, {'nn': 0.40, 'en': 0.30})
        self._decode(model)
        source, kwargs = model.calls[0]
        self.assertEqual((model.guessed, source), (0, 'clip.wav'))
        self.assertIs(kwargs['multilingual'], True)

    def test_a_person_whose_language_whisper_cannot_decode_keeps_whispers_own_guess(self):
        # rv_L F6: an unknown code raises inside faster-whisper, and a raise
        # on cuda turns cuda off until restart, so 'kok' is never passed.
        # rv_L2 P3 + owner ~14:30 ("shd not penalise"): a Konkani speaker's
        # unsure window is not pushed into English either; it decodes as
        # before, in Whisper's own guess.
        for languages in (['kok', 'en'], ['kok']):
            with self.subTest(languages=languages):
                model = _Guessing('nn', 0.40, {'nn': 0.40, 'en': 0.30})
                _, audio = self._decode(model, languages=languages)
                source, kwargs = model.calls[0]
                self.assertEqual(model.guessed, 0)
                self.assertNotIn('language', kwargs)
                self.assertIs(kwargs['multilingual'], True)
                self.assertIs(source, audio)

    def test_the_choice_is_logged_where_the_live_tools_read_it(self):
        model = _Guessing('nn', 0.40, {'nn': 0.40, 'en': 0.30, 'ta': 0.10})
        with self.assertLogs(wt.logger, 'INFO') as logs:
            self._decode(model, languages=['ta', 'en'])
        line = next(m for m in logs.output if 'Detected language' in m)
        self.assertIn("Detected language 'nn' with probability 0.40; "
                      "decoded in 'en' (0.30) of ta,en", line)


class TheStreamCarriesThePersonsLanguages(unittest.TestCase):
    # The set is read for the person whose own mic it is, on the decode's
    # thread, and travels with the window to the worker.

    def test_a_persons_own_mic_reads_their_set_for_their_current_agent(self):
        from core import user_lang
        from integrations.service_tools import phonetic_tool
        with mock.patch.object(phonetic_tool, 'current_agent', lambda person: '95568353503'), \
                mock.patch.object(user_lang, 'stt_languages',
                                  lambda person, agent: [f'{person}:{agent}']):
            self.assertEqual(wt._narrowing_languages('10202'), ['10202:95568353503'])

    def test_a_call_or_a_forced_language_reads_nothing(self):
        from core import user_lang
        with mock.patch.object(user_lang, 'stt_languages') as read:
            self.assertIsNone(wt._narrowing_languages(None))
            self.assertIsNone(wt._narrowing_languages('10202', language='ta'))
        read.assert_not_called()

    def test_a_set_that_cannot_be_read_narrows_nothing(self):
        from core import user_lang

        def broken(person, agent):
            raise OSError('store unreadable')

        with mock.patch.object(user_lang, 'stt_languages', broken):
            self.assertIsNone(wt._narrowing_languages('10202'))

    def test_the_final_and_its_caption_send_the_set_to_the_worker(self):
        import io
        requests = []
        with mock.patch.object(wt, '_narrowing_languages',
                               lambda person, language=None: ['ta', 'en']), \
                mock.patch.object(wt, '_stt_call',
                                  lambda req: requests.append(req) or {'text': 'ball',
                                                                       'language': 'ta'}):
            wt._transcribe_final(io.BytesIO(b'\x10\x00' * 16000), kind='pause', person='10202')
            wt._transcribe_with_quiet(io.BytesIO(b'\x10\x00' * 16000), person='10202')
        self.assertEqual([r['languages'] for r in requests], [['ta', 'en'], ['ta', 'en']])

    def test_the_worker_hands_the_set_to_the_decode(self):
        seen = {}

        def impl(audio_path, language=None, model_size=None, closed=False, languages=None):
            seen['languages'] = languages
            return json.dumps({'text': '', 'language': 'unknown'})

        with mock.patch.object(wt, '_transcribe_impl', impl):
            wt._synthesize(None, {'op': 'transcribe', 'audio_path': 'clip.wav',
                                  'languages': ['ta', 'en']})
        self.assertEqual(seen['languages'], ['ta', 'en'])


class ADroppedSegmentSaysWhy(unittest.TestCase):
    # Owner 2026-12-05: "before i said I'm satish two actual speech were
    # filtered out and I'm not sure what filtered that out".  The log had only
    # decoded=0 and decode times of 9.4 s and 5.9 s.  Each segment with text
    # that is dropped leaves one line with the scores it was dropped on,
    # never its words (C1).  RED on e3ebac097: no such line.  Since
    # 2026-12-17 (owner: every decoded word is kept) only a looped segment is
    # dropped, so only a loop leaves the line.

    def _decode(self, segments):
        model = _Passes(segments)
        with mock.patch.object(wt, '_decode_on_faster_whisper',
                               lambda size, decode: decode(model)), \
                mock.patch.object(wt, 'faster_whisper_model_size', lambda: 'small'):
            with self.assertLogs(wt.logger, 'INFO') as logs:
                out = json.loads(wt._faster_whisper_transcribe('clip.wav', closed='pause'))
        return out, [m for m in logs.output if 'STT segment dropped' in m]

    def test_a_dropped_segment_is_logged_by_its_scores_not_its_words(self):
        # The one segment still dropped is a looped one (ratio over 2.4).
        seg = _segment(' my child is Arjun', 0.85, -0.15, ratio=3.1)
        seg.temperature, seg.start, seg.end = 0.0, 0.0, 2.5
        out, lines = self._decode([seg])
        self.assertEqual(out['text'], '')
        self.assertEqual(len(lines), 1)
        line = lines[0]
        for part in ('no_speech=0.85', 'logprob=-0.15', 'ratio=3.10', 'temperature=0.00',
                     'language=en start=', 'characters=17'):
            self.assertIn(part, line)
        # rv_L2 P2: no probability, which read (1.00) on every narrowed window.
        self.assertNotIn('(0.27)', line)
        self.assertNotIn('Arjun', line)
        self.assertNotIn('child', line)

    def test_a_segment_kept_over_whispers_two_lines_is_not_logged_as_dropped(self):
        # Owner 2026-12-17: the same scores without a loop are kept, and a
        # kept segment leaves no "dropped" line.  Until then this was the
        # logged drop.
        seg = _segment(' my child is Arjun', 0.85, -1.15, ratio=1.1)
        seg.temperature, seg.start, seg.end = 0.0, 0.0, 2.5
        model = _Passes([seg])
        with mock.patch.object(wt, '_decode_on_faster_whisper',
                               lambda size, decode: decode(model)), \
                mock.patch.object(wt, 'faster_whisper_model_size', lambda: 'small'), \
                mock.patch.object(wt.logger, 'info') as info:
            out = json.loads(wt._faster_whisper_transcribe('clip.wav', closed='pause'))
        self.assertEqual(out['text'], 'my child is Arjun')
        self.assertFalse([c for c in info.call_args_list if 'dropped' in str(c.args[:1])])

    def test_a_kept_segment_is_not_logged_as_dropped(self):
        seg = _segment(' hello', 0.1, -0.2, ratio=0.7)
        model = _Passes([seg])
        with mock.patch.object(wt, '_decode_on_faster_whisper',
                               lambda size, decode: decode(model)), \
                mock.patch.object(wt, 'faster_whisper_model_size', lambda: 'small'), \
                mock.patch.object(wt.logger, 'info') as info:
            out = json.loads(wt._faster_whisper_transcribe('clip.wav', closed='pause'))
        self.assertEqual(out['text'], 'hello')
        self.assertFalse([c for c in info.call_args_list if 'dropped' in str(c.args[:1])])


class NothingDropsTheTextAfterTheDecode(unittest.TestCase):

    def test_nothing_of_ours_drops_the_decodes_text_afterwards(self):
        raw = json.dumps({'text': 'hello can you hear me', 'language': 'en'})
        with mock.patch.object(wt, '_run_engine_chain', lambda *a, **k: raw):
            out = json.loads(wt._transcribe_impl('clip.wav'))
        self.assertEqual(out['text'], 'hello can you hear me')


class AShortWordIsDecoded(unittest.TestCase):
    # Until 2026-11-30 any buffer under one second came back empty with no
    # decode: a child's one-word answer ("ball") is often shorter.

    def _transcribe(self, seconds):
        import io
        calls = []

        def _worker(request):
            calls.append(request)
            return {'text': 'ball', 'language': 'en'}

        pcm = b'\x10\x00' * int(wt.STREAM_SAMPLE_RATE * seconds)
        with mock.patch.object(wt, '_stt_call', _worker):
            return wt._transcribe_buffer(io.BytesIO(pcm), keep_buffer=True), calls

    def test_half_a_second_of_audio_reaches_the_model(self):
        (text, lang), calls = self._transcribe(0.5)
        self.assertEqual(len(calls), 1, 'the short buffer was refused before the model')
        self.assertEqual((text, lang), ('ball', 'en'))

    def test_a_buffer_with_no_audio_is_not_sent(self):
        (text, _), calls = self._transcribe(0)
        self.assertEqual((text, calls), ('', []))


class ALoopIsNotThePersonsWords(unittest.TestCase):
    # Owner 2026-12-14 08:2x IST, installed build #49: a Tamil-English turn
    # reached the agent as one word and "please" ten times, and a Tamil turn
    # as one compound repeated to the length limit ("lets remove loop since it
    # always makes it worse").  Whisper scores every segment's repetition
    # (compression_ratio) and, on the first pass alone, nothing acted on it.
    # RED on edb3032d4: the looped segment is the final's text.

    def _decode(self, segments):
        model = _Model(segments)
        with mock.patch.object(wt, '_decode_on_faster_whisper',
                               lambda size, decode: decode(model)), \
                mock.patch.object(wt, 'faster_whisper_model_size', lambda: 'small'):
            return json.loads(wt._faster_whisper_transcribe('clip.wav', closed='pause'))

    def test_a_segment_over_whispers_repetition_line_is_dropped(self):
        # The live shape: no-speech 0.1, log probability -0.81, ratio 2.93.
        out = self._decode([_segment(' please please please please', 0.1, -0.81, ratio=2.93)])
        self.assertEqual(out['text'], '')
        self.assertEqual(out['language'], 'unknown')

    def test_another_window_of_the_final_is_kept(self):
        # faster-whisper scores one 30 s window's text as a whole and gives
        # every segment of it that score (rv_95e7 F3), so what is kept beside
        # a loop is another window of a long final, never the words before the
        # loop in its own window.
        out = self._decode([_segment(' I want the red ball.', 0.1, -0.3, ratio=1.1),
                            _segment(' ball ball ball ball ball', 0.1, -0.2, ratio=6.0)])
        self.assertEqual(out['text'], 'I want the red ball.')

    def test_a_caption_is_timed_as_before(self):
        # rv_95e7 F2: an interim's text is what the pause is timed from where
        # speech labels do not act (a call).  Dropped there, a window that
        # keeps looping would never hear its pause and would run to the
        # ceiling; so the line is read on what is sent on, not on a caption.
        seg = _segment(' ba ba ba ba ba ba ba ba', 0.1, -0.3, ratio=3.2)
        seg.end, seg.words = 2.0, [types.SimpleNamespace(end=2.0)]
        model = _Model([seg])
        model.transcribe = lambda source, **kw: (
            iter([seg]), types.SimpleNamespace(language='en', duration=3.5))
        with mock.patch.object(wt, '_decode_on_faster_whisper',
                               lambda size, decode: decode(model)), \
                mock.patch.object(wt, 'faster_whisper_model_size', lambda: 'small'):
            out = json.loads(wt._faster_whisper_transcribe('clip.wav', closed=False))
        self.assertEqual(out['text'], 'ba ba ba ba ba ba ba ba')
        self.assertEqual(out[wt.QUIET_AFTER_WORDS], 1.5)

    def test_a_segment_on_the_repetition_line_is_kept(self):
        out = self._decode([_segment(' ba ba ba', 0.1, -0.3, ratio=wt.COMPRESSION_RATIO_MAX)])
        self.assertEqual(out['text'], 'ba ba ba')

    def test_the_line_is_whispers_own(self):
        self.assertEqual(wt.COMPRESSION_RATIO_MAX, 2.4)

    def test_both_engines_read_the_one_line(self):
        self.assertFalse(wt._segment_is_speech(0.1, -0.3, 2.93))
        self.assertTrue(wt._segment_is_speech(0.1, -0.3, None))
        model = types.SimpleNamespace(transcribe=lambda path, **kw: {
            'language': 'en',
            'segments': [{'text': ' hello', 'no_speech_prob': 0.1, 'avg_logprob': -0.3,
                          'compression_ratio': 0.8},
                         {'text': ' please please please', 'no_speech_prob': 0.1,
                          'avg_logprob': -0.3, 'compression_ratio': 2.93}]})
        with mock.patch.object(wt, '_select_legacy_model', lambda: 'base'), \
                mock.patch.object(wt, '_get_whisper_model', lambda name: model):
            out = json.loads(wt._legacy_transcribe('clip.wav'))
        self.assertEqual(out['text'], 'hello')

    def test_the_dropped_loop_is_logged_by_its_scores(self):
        model = _Model([_segment(' please please please please', 0.1, -0.81, ratio=2.93)])
        with mock.patch.object(wt, '_decode_on_faster_whisper',
                               lambda size, decode: decode(model)), \
                mock.patch.object(wt, 'faster_whisper_model_size', lambda: 'small'), \
                self.assertLogs(wt.logger, 'INFO') as logs:
            wt._faster_whisper_transcribe('clip.wav', closed='pause')
        line = next(m for m in logs.output if 'STT segment dropped' in m)
        self.assertIn('ratio=2.93', line)
        self.assertNotIn('please', line)


def _worded(text, no_speech_prob, avg_logprob=-0.3, ratio=None):
    """A segment with one timed word per word of ``text``."""
    seg = _segment(text, no_speech_prob, avg_logprob, ratio)
    seg.start, seg.end = 0.0, 0.5 * len(text.split())
    seg.words = [types.SimpleNamespace(start=0.5 * i, end=0.5 * i + 0.4, word=' ' + w,
                                       probability=0.9)
                 for i, w in enumerate(text.split())]
    return seg


class _GuessingPerLanguage(_Guessing):
    """A multilingual model whose decode depends on the language it is
    handed: ``by_language`` maps a code to that decode's segments."""

    def __init__(self, top, sure, scores, by_language, **kw):
        super().__init__(top, sure, scores, **kw)
        self.by_language = by_language

    def transcribe(self, source, **kwargs):
        self.calls.append((source, kwargs))
        code = kwargs.get('language') or self.top
        return (iter(self.by_language.get(code, [])),
                types.SimpleNamespace(language=code, language_probability=1.0))


class AnUnsureFinalThatFailedIsTriedInThePersonsNextLanguage(unittest.TestCase):
    # Owner 2026-12-14, installed build #49, 08:14 IST ("before initial hello,
    # I spoke in tamil"): two finals of his Tamil were guessed tl 0.53 and
    # en 0.20, decoded in English by a hair, scored as speech (no-speech 0.49
    # and 0.52) with a log probability of -1.00 to -1.06, and dropped; and a
    # Tamil-English turn was guessed en 0.51 (ta 0.04) and decoded as an
    # English loop.  Replayed, the same clips decoded in Tamil kept clean
    # words at -0.61.  So a final Whisper was unsure of, whose decode failed
    # Whisper's own checks on a segment it scored as speech, is decoded once
    # more in the person's next language.  RED on edb3032d4: one decode, the
    # failed one.
    # Since 2026-12-17 (owner: every decoded word is kept) the checks drop no
    # text, they only judge the decode: the second decode runs when nothing
    # in the first passed the checks, and it replaces the first only when
    # something in it passed; otherwise the first decode's words are sent.

    SCORES = {'tl': 0.53, 'en': 0.10, 'ta': 0.08}

    def _decode(self, model, closed='pause', **call):
        audio = [0.0] * 16000 * 6
        with swap_modules(_fake_faster_whisper(audio)), \
                mock.patch.object(wt, '_decode_on_faster_whisper',
                                  lambda size, decode: decode(model)), \
                mock.patch.object(wt, 'faster_whisper_model_size', lambda: 'small'):
            return json.loads(wt._faster_whisper_transcribe('clip.wav', closed=closed, **call))

    def _model(self, en, ta, top='tl', sure=0.53, scores=None, **by_language):
        return _GuessingPerLanguage(top, sure, scores or self.SCORES,
                                    dict({'en': en, 'ta': ta}, **by_language))

    def test_speech_decoded_badly_in_english_is_heard_in_tamil(self):
        model = self._model(en=[_worded(' tamil up a summer', 0.5, -1.06, ratio=0.8)],
                            ta=[_worded(' வணக்கம் நண்பா', 0.2, -0.61, ratio=1.3)])
        out = self._decode(model, languages=['ta', 'en'])
        self.assertEqual(out['text'], 'வணக்கம் நண்பா')
        self.assertEqual(out['language'], 'ta')
        self.assertEqual([kw['language'] for _, kw in model.calls], ['en', 'ta'])
        self.assertEqual(model.guessed, 1, 'the language is guessed once')
        self.assertEqual([row[2] for row in out[wt.KEPT_WORDS]], [' வணக்கம்', ' நண்பா'])

    def test_a_loop_in_english_is_heard_in_tamil(self):
        model = self._model(en=[_worded(' ball please please please', 0.1, -0.81, ratio=2.93)],
                            ta=[_worded(' பந்து வேணும் please', 0.1, -0.61, ratio=1.23)],
                            top='en', sure=0.51, scores={'en': 0.51, 'ta': 0.04})
        out = self._decode(model, languages=['ta', 'en'])
        self.assertEqual(out['text'], 'பந்து வேணும் please')

    def test_a_loop_in_both_languages_sends_nothing(self):
        model = self._model(en=[_worded(' please please please please', 0.1, -0.81, ratio=2.93)],
                            ta=[_worded(' பந்து பந்து பந்து பந்து', 0.1, -0.15, ratio=18.9)])
        out = self._decode(model, languages=['ta', 'en'])
        self.assertEqual((out['text'], out['language']), ('', 'unknown'))
        self.assertNotIn(wt.KEPT_WORDS, out)

    def test_a_final_with_a_window_that_passed_is_never_replaced(self):
        # rv_95e7 F1: a long final whose first decode passed Whisper's checks
        # on 5 words in one window and failed another is not decoded again,
        # however well the next language would score on what little it kept:
        # the words of the first decode are the person's and are sent.
        # Owner 2026-12-17: the window that failed is sent with them (it was
        # dropped until then).
        model = self._model(en=[_worded(' I want the red ball', 0.1, -0.45, ratio=1.0),
                                _worded(' garbled', 0.4, -1.2, ratio=0.6)],
                            ta=[_worded(' ஐ வான்ட்', 0.3, -0.2, ratio=1.2)])
        out = self._decode(model, languages=['ta', 'en'])
        self.assertEqual(out['text'], 'I want the red ball garbled')
        self.assertEqual(out['language'], 'en')
        self.assertEqual(len(model.calls), 1)
        self.assertEqual([row[2] for row in out[wt.KEPT_WORDS]],
                         [' I', ' want', ' the', ' red', ' ball', ' garbled'])

    def test_a_second_decode_that_passed_nothing_leaves_the_first_decodes_words(self):
        # Owner 2026-12-17: neither decode passed Whisper's checks, so the
        # first one's words are sent (until then: '' and 'unknown').
        model = self._model(en=[_worded(' tamil up a summer', 0.5, -1.06)],
                            ta=[_worded(' garbled', 0.4, -1.3)])
        out = self._decode(model, languages=['ta', 'en'])
        self.assertEqual((out['text'], out['language'], len(model.calls)),
                         ('tamil up a summer', 'en', 2))
        self.assertEqual([row[2] for row in out[wt.KEPT_WORDS]],
                         [' tamil', ' up', ' a', ' summer'])

    def test_a_caption_is_decoded_once(self):
        model = self._model(en=[_worded(' tamil up a summer', 0.5, -1.06)],
                            ta=[_worded(' வணக்கம் நண்பா', 0.2, -0.61)])
        self._decode(model, closed=False, languages=['ta', 'en'])
        self.assertEqual(len(model.calls), 1)

    def test_room_sound_whisper_did_not_score_as_speech_is_decoded_once(self):
        # Most finals of an open mic: no-speech over the line.  No second
        # decode; owner 2026-12-17: its text is kept (until then: '').
        model = self._model(en=[_worded(' Thank you.', 0.88, -0.99)],
                            ta=[_worded(' நன்றி', 0.2, -0.4)])
        out = self._decode(model, languages=['ta', 'en'])
        self.assertEqual((out['text'], out['language'], len(model.calls)),
                         ('Thank you.', 'en', 1))

    def test_a_clean_first_decode_is_decoded_once(self):
        model = self._model(en=[_worded(' hello there', 0.1, -0.3, ratio=0.8)],
                            ta=[_worded(' ஹலோ', 0.1, -0.2)])
        out = self._decode(model, languages=['ta', 'en'])
        self.assertEqual((out['text'], len(model.calls)), ('hello there', 1))

    def test_a_sure_guess_is_decoded_once(self):
        # Owner 2026-12-17: the one decode's text is kept though it failed
        # Whisper's log-probability check (until then: '').
        model = self._model(en=[_worded(' hello', 0.1, -0.2)], ta=[_worded(' ok', 0.1, -0.2)],
                            top='fr', sure=0.91, scores={'fr': 0.91, 'en': 0.05, 'ta': 0.01},
                            fr=[_worded(' bonjour', 0.5, -1.2)])
        out = self._decode(model, languages=['ta', 'en'])
        self.assertEqual((out['text'], out['language'], len(model.calls)),
                         ('bonjour', 'fr', 1))

    def test_one_more_decode_at_most_whatever_the_set(self):
        bad = [_worded(' garbled', 0.4, -1.2)]
        model = self._model(en=bad, ta=bad, fr=bad, hi=bad,
                            scores={'tl': 0.53, 'en': 0.10, 'ta': 0.08, 'fr': 0.05, 'hi': 0.02})
        self._decode(model, languages=['ta', 'fr', 'hi', 'en'])
        self.assertEqual([kw['language'] for _, kw in model.calls], ['en', 'ta'])

    def test_one_language_has_no_next(self):
        model = self._model(en=[_worded(' garbled', 0.4, -1.2)], ta=[])
        self._decode(model, languages=['en'])
        self.assertEqual(len(model.calls), 1)

    def test_the_second_decode_says_so_on_its_own_line(self):
        model = self._model(en=[_worded(' tamil up a summer', 0.5, -1.06)],
                            ta=[_worded(' வணக்கம் நண்பா', 0.2, -0.61)])
        with self.assertLogs(wt.logger, 'INFO') as logs:
            self._decode(model, languages=['ta', 'en'])
        self.assertEqual(len([m for m in logs.output if 'Detected language' in m]), 1)
        line = next(m for m in logs.output if 'Decoded again' in m)
        self.assertIn("in 'ta'", line)
        self.assertIn("kept 'ta'", line)
        self.assertNotIn('வணக்கம்', line)
        self.assertNotIn('summer', line)


if __name__ == '__main__':
    unittest.main()
