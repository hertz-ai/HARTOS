"""What the speech models heard is kept as audio while the device's owner asks (#336).

Owner 2026-12-05 ~18:45 IST: "these stray speech heard are via the correct
mic? or some other mic? can you record audio of what the models hear at each
layer within pipeline and give it?"

Pinned here (integrations/audio/hearing_record.py, and through the real
whisper_tool stream handler with a scripted socket and a stand-in decoder,
the open-mic and long-cut harnesses of the tests next to this one):
  * off without the switch file: nothing is written, and the page gets
    exactly its final and its flush marker (the messages, the log line);
  * on: stream.wav holds exactly the chunks the server got, final-NNN.wav the
    exact bytes Whisper decoded (a 60 s cut says how much went on), the
    speech file the labelled speech, each voice its own clip, and the line
    says what the voiceprint got (voices, speech, or the whole final when
    the speech is too short); the index has counts and tags, never a word;
  * it stops when the switch's minutes are up, and before the free disk where
    it writes falls under half of what it was; then no recording, this
    stream's or a reconnected one's, until the switch is written again;
  * a call stream (other people's voices) is never recorded;
  * an error inside it, the close's too, turns it off for the stream, never
    into the stream;
  * the mic a page says it opened is logged once and kept;
  * what the mic heard while the agent's voice played (#361 P0, a page's
    {"control":"agent_voice","pcm":...} message) goes to its own clip,
    agent-voice-NNN.wav, written as it arrives, one clip per span, only while
    the switch is on; never to stream.wav, the buffer, the stream's position
    or a decode, and a bad message never reaches the stream.
"""
import array
import asyncio
import glob
import json
import os
import sys
import tempfile
import time
import types
import unittest
import wave
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from integrations.audio import hearing_record as hr  # noqa: E402
from integrations.service_tools import whisper_tool as wt  # noqa: E402
from tests.unit.test_each_voice_of_a_final_reaches_the_voice_window import (  # noqa: E402
    Diarizer, _open_mic, _runs, _two_voices)
from tests.unit.test_the_desktop_mic_stream_stays_alive import (  # noqa: E402
    CONTINUOUS, ROOM, VOICE, _frames)
from tests.unit.test_the_long_cut_never_splits_a_sentence import (  # noqa: E402
    _speak, _wordy_model, _words)

RATE = wt.STREAM_SAMPLE_RATE
WIDTH = wt.STREAM_BYTES_PER_SAMPLE
SAID = 'hello do you hear me'


def _audio(seconds, level=3000):
    n = int(RATE * seconds)
    return array.array('h', [level if i % 2 else -level for i in range(n)]).tobytes()


def _chunks(data, step=4096 * 2):
    return [data[i:i + step] for i in range(0, len(data), step)]


def _wav_bytes(path):
    with wave.open(path, 'rb') as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, WIDTH, RATE)
        return w.readframes(w.getnframes())


def _index(folder):
    with open(os.path.join(folder, 'index.jsonl'), encoding='utf-8') as f:
        return [json.loads(line) for line in f if line.strip()]


def _every_file_text(folder):
    """Every byte the recording wrote, as text, to look for words in."""
    out = []
    for path in glob.glob(os.path.join(folder, '**', '*'), recursive=True):
        if os.path.isfile(path):
            with open(path, 'rb') as f:
                out.append(f.read().decode('latin-1'))
    return '\n'.join(out)


def _remove_tree(root):
    """The test folder removed by walking it (shutil.rmtree reaches
    os._walk_symlinks_as_files, which a mixed stdlib does not have)."""
    for folder, _dirs, files in os.walk(root, topdown=False):
        for name in files:
            try:
                os.remove(os.path.join(folder, name))
            except OSError:
                pass
        try:
            os.rmdir(folder)
        except OSError:
            pass


class _Base(unittest.TestCase):

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix='hearing_record_')
        self.addCleanup(_remove_tree, self.root)

    def switch(self, minutes='5', age_s=0.0):
        path = os.path.join(self.root, hr.SWITCH)
        with open(path, 'w', encoding='utf-8') as f:
            f.write(minutes)
        if age_s:
            then = time.time() - age_s
            os.utime(path, (then, then))
        return path

    def recordings(self):
        return sorted(p for p in glob.glob(os.path.join(self.root, '*')) if os.path.isdir(p))

    def record(self):
        return hr.Record('mic', rate=RATE, width=WIDTH, folder=self.root)


class OffWithoutTheSwitch(_Base):

    def test_nothing_is_written(self):
        rec = self.record()
        for c in _chunks(_audio(2)):
            rec.frames(c, 0)
        rec.final(_audio(1), RATE * WIDTH, RATE * WIDTH, None, None, decoded=5, sent=5)
        rec.close()
        self.assertEqual(os.listdir(self.root), [])

    def test_a_switch_that_names_no_minutes_is_off(self):
        # Each value in its own folder, so none is answered from the switch
        # read before it (the read is cached by path and mtime).
        for i, value in enumerate(('', 'abc', '0', '-3', 'nan', 'inf')):
            with self.subTest(value=value):
                folder = os.path.join(self.root, 'v%d' % i)
                os.makedirs(folder)
                with open(os.path.join(folder, hr.SWITCH), 'w', encoding='utf-8') as f:
                    f.write(value)
                rec = hr.Record('mic', rate=RATE, width=WIDTH, folder=folder)
                rec.frames(_audio(0.5), 0)
                self.assertEqual(sorted(os.listdir(folder)), [hr.SWITCH])


class OnItKeepsWhatEachModelGot(_Base):

    def test_the_stream_the_decoded_final_the_speech_and_each_voice(self):
        self.switch('5')
        rec = self.record()
        rec.config({'type': 'config', 'continuous': True, 'mic': {
            'label': 'Microphone Array (Intel(R) Smart Sound Technology)',
            'settings': {'autoGainControl': True, 'noiseSuppression': True,
                         'echoCancellation': True, 'sampleRate': 16000, 'deviceId': 'x'}},
            'user_id': 'never kept'})
        head = _audio(1, 30)                       # the room before recording...
        data = _audio(3)
        at = len(head)                             # ...recording begins mid-stream
        for i, c in enumerate(_chunks(data)):
            rec.frames(c, at + i * len(_chunks(data)[0]))
        end = at + len(data)
        rec.interim(end, RATE * WIDTH, SAID, 'en')
        rec.cut(at, at + RATE * WIDTH // 2)
        speech = data[RATE * WIDTH:2 * RATE * WIDTH]
        rec.final(data, end, len(data), speech, [[2.0, 3.0]],
                  voices=[('A', data[:RATE * WIDTH]), ('Child', data[RATE * WIDTH:])],
                  kind='pause', decoded=5, sent=5, language='en', tags=['A', 'Child'],
                  undecided=0, judged_out=0, tail=True, voiceprint='voices', person=True)
        rec.close()

        (folder,) = self.recordings()
        self.assertEqual(_wav_bytes(os.path.join(folder, 'stream.wav')), data)
        self.assertEqual(_wav_bytes(os.path.join(folder, 'final-001.wav')), data)
        self.assertEqual(_wav_bytes(os.path.join(folder, 'final-001-speech.wav')), speech)
        self.assertEqual(_wav_bytes(os.path.join(folder, 'final-001-voice-1-A.wav')),
                         data[:RATE * WIDTH])
        self.assertEqual(_wav_bytes(os.path.join(folder, 'final-001-voice-2-Child.wav')),
                         data[RATE * WIDTH:])

        lines = _index(folder)
        self.assertEqual([x['event'] for x in lines],
                         ['open', 'config', 'interim', 'cut', 'final', 'stop'])
        self.assertEqual(lines[0]['first_byte'], at)
        self.assertEqual(lines[1]['mic']['label'],
                         'Microphone Array (Intel(R) Smart Sound Technology)')
        self.assertNotIn('deviceId', lines[1]['mic']['settings'])
        self.assertNotIn('user_id', lines[1])
        self.assertEqual((lines[2]['start'], lines[2]['end'], lines[2]['words']), (2.0, 3.0, 5))
        self.assertEqual((lines[3]['start'], lines[3]['end']), (0.0, 0.5))
        final = lines[4]
        self.assertEqual((final['start'], final['end']), (0.0, 3.0))
        self.assertEqual((final['decoded'], final['sent'], final['tags']), (5, 5, ['A', 'Child']))
        self.assertEqual(final['speech_file'], 'final-001-speech.wav')
        self.assertEqual(final['voiceprint'], 'voices')
        self.assertEqual([v['tag'] for v in final['voices']], ['A', 'Child'])
        # The labels' spans, from connection seconds to stream.wav seconds.
        self.assertEqual(final['speech_spans'], [[1.0, 2.0]])
        self.assertEqual(lines[5]['why'], 'stream ended')
        self.assertNotIn(SAID, _every_file_text(folder))

    def test_a_flush_cut_says_how_much_went_to_the_next_utterance(self):
        self.switch('5')
        rec = self.record()
        data = _audio(4)
        rec.frames(data, 0)
        rec.final(data, len(data), len(data) - RATE * WIDTH, None, None, kind='flush')
        (folder,) = self.recordings()
        self.assertEqual(_index(folder)[-1]['carried_s'], 1.0)


class ItStopsByItself(_Base):

    def test_when_the_minutes_are_up(self):
        path = self.switch('1')
        rec = self.record()
        first = _audio(0.5)
        rec.frames(first, 0)
        then = time.time() - 120
        os.utime(path, (then, then))
        rec.frames(_audio(0.5), len(first))
        (folder,) = self.recordings()
        self.assertEqual(_wav_bytes(os.path.join(folder, 'stream.wav')), first)
        self.assertEqual(_index(folder)[-1]['why'], 'time')

    def test_before_the_free_disk_falls_under_half_and_stays_off(self):
        self.switch('5')
        rec = self.record()
        chunk = _audio(0.25)
        free = iter([10_000_000, 10_000_000, 5_000_100, 9_000_000, 9_000_000])
        with mock.patch('core.platform_paths.free_bytes', lambda path: next(free)):
            rec.frames(chunk, 0)                 # opens (free 10 MB)
            rec.frames(chunk, len(chunk))        # 10 MB free: kept
            rec.frames(chunk, 2 * len(chunk))    # would end under 5 MB: stops
            rec.frames(chunk, 3 * len(chunk))    # same switch: no new recording
            again = self.record()                # the page reconnects
            again.frames(chunk, 0)               # same switch: still none
        (folder,) = self.recordings()
        self.assertEqual(_wav_bytes(os.path.join(folder, 'stream.wav')), chunk * 2)
        self.assertEqual(_index(folder)[-1]['why'], 'disk')

    def test_a_switch_written_again_after_a_disk_stop_records_again(self):
        self.switch('5', age_s=60)
        rec = self.record()
        chunk = _audio(0.25)
        free = iter([10_000_000, 4_000_000, 9_000_000])
        with mock.patch('core.platform_paths.free_bytes', lambda path: next(free)):
            rec.frames(chunk, 0)                 # opens (free 10 MB)
            rec.frames(chunk, len(chunk))        # under 5 MB: stops
            self.switch('5')                     # the owner writes it again
            rec.frames(chunk, 2 * len(chunk))    # a new recording (free 9 MB)
            rec.close()
        first, second = self.recordings()
        self.assertEqual(_index(first)[-1]['why'], 'disk')
        self.assertEqual(_wav_bytes(os.path.join(second, 'stream.wav')), chunk)

    def test_a_close_that_fails_never_reaches_the_stream(self):
        self.switch('5')
        rec = self.record()
        rec.frames(_audio(0.25), 0)
        rec._index = mock.Mock(write=mock.Mock(side_effect=OSError(28, 'No space left')))
        with self.assertLogs(hr.logger, 'WARNING') as logs:
            rec.close()
        self.assertTrue(any('after the close failed' in m for m in logs.output))

    def test_an_error_inside_turns_it_off_and_never_reaches_the_stream(self):
        self.switch('5')
        rec = self.record()
        with mock.patch.object(hr.Record, '_writer', side_effect=OSError('disk gone')), \
                self.assertLogs(hr.logger, 'WARNING') as logs:
            rec.frames(_audio(0.25), 0)
            rec.frames(_audio(0.25), 8000)
        self.assertTrue(any('off for this stream' in m for m in logs.output))
        (folder,) = self.recordings()
        self.assertEqual(_index(folder)[-1]['why'], 'error')


class _Socket:
    def __init__(self, messages, path='/'):
        self._messages = list(messages)
        self.request = types.SimpleNamespace(path=path)
        self.close_code, self.close_reason = 1000, ''
        self.sent = []

    def __aiter__(self):
        async def _gen():
            for m in self._messages:
                await asyncio.sleep(0)
                yield m
        return _gen()

    async def send(self, payload):
        self.sent.append(json.loads(payload))

    def finals(self):
        return [m['text'] for m in self.sent if m.get('is_final') and m.get('text')]


def _transcribe(decoded):
    def _stand_in(buf, keep_buffer=False, language=None, kind='final', languages=None):
        if keep_buffer:
            return ('hel', 'en')
        decoded.append(buf.getvalue())
        return (SAID, 'en')
    return _stand_in


class ThroughTheStream(_Base):

    def _serve(self, socket, decoded):
        loop = asyncio.new_event_loop()
        try:
            with mock.patch.object(hr, 'root', lambda: self.root), \
                    mock.patch.object(wt, '_transcribe_buffer', _transcribe(decoded)), \
                    mock.patch.object(wt, '_maybe_ingest_audio_sensor'), \
                    mock.patch.object(wt, '_hear_voice'):
                loop.run_until_complete(wt._stt_stream_handler(socket))
        finally:
            loop.close()

    def _messages(self, data):
        mic = {'label': 'Microphone Array (Intel(R) Smart Sound Technology)',
               'settings': {'autoGainControl': True, 'noiseSuppression': True,
                            'echoCancellation': True}}
        return ([json.dumps({'type': 'config', 'mic': mic})] + _chunks(data)
                + [json.dumps({'control': 'final'})])

    #: What the page gets for this stream, captions aside: its one final, then
    #: the flush marker (no empty final, no notice).
    PAGE = [{'text': SAID, 'language': 'en', 'is_final': True}, {'flushed': True}]

    @staticmethod
    def _page(socket):
        return [m for m in socket.sent if m.get('is_final') is not False]

    def test_the_mic_stream_is_recorded_as_each_model_got_it(self):
        self.switch('5')
        data = _audio(3)
        decoded = []
        socket = _Socket(self._messages(data))
        with self.assertLogs(wt.logger, 'INFO') as logs:
            self._serve(socket, decoded)
        self.assertEqual(self._page(socket), self.PAGE)
        self.assertTrue(any('STT final (client): ' in m and 'decoded=5 sent=5' in m
                            for m in logs.output))
        self.assertTrue(any('STT stream mic: Microphone Array' in m and 'agc=on' in m
                            for m in logs.output))
        (folder,) = self.recordings()
        self.assertEqual(_wav_bytes(os.path.join(folder, 'stream.wav')), data)
        self.assertEqual(decoded, [data])
        self.assertEqual(_wav_bytes(os.path.join(folder, 'final-001.wav')), decoded[0])
        lines = _index(folder)
        finals = [x for x in lines if x['event'] == 'final']
        self.assertEqual(len(finals), 1)
        self.assertEqual((finals[0]['decoded'], finals[0]['sent'], finals[0]['kind']),
                         (5, 5, 'client'))
        self.assertEqual((finals[0]['start'], finals[0]['end']), (0.0, 3.0))
        self.assertTrue([x for x in lines if x['event'] == 'interim'])
        self.assertEqual(lines[-1]['why'], 'stream ended')
        self.assertNotIn(SAID, _every_file_text(folder))

    def test_off_it_writes_nothing_and_the_page_gets_its_final(self):
        # The path every mic stream runs while nobody records: exactly the
        # final and the flush marker, and the final's log line.
        data = _audio(3)
        decoded = []
        socket = _Socket(self._messages(data))
        with self.assertLogs(wt.logger, 'INFO') as logs:
            self._serve(socket, decoded)
        self.assertEqual(self.recordings(), [])
        self.assertEqual(decoded, [data])
        self.assertEqual(self._page(socket), self.PAGE)
        self.assertTrue(any('STT final (client): ' in m and 'decoded=5 sent=5' in m
                            for m in logs.output))

    def test_a_call_is_never_recorded(self):
        self.switch('5')
        decoded = []
        socket = _Socket(self._messages(_audio(2)), path='/?call_id=room-1&user_id=alice')
        with mock.patch.object(wt, '_maybe_enqueue_call_segment'):
            self._serve(socket, decoded)
        self.assertEqual(self.recordings(), [])


class ThroughTheOpenMic(_Base):
    """The open mic of test_each_voice_of_a_final_reaches_the_voice_window
    (the real handler, speech labels and voiceprint), recording: the line
    says what the voiceprint got, and each file holds what that model got."""

    def _open(self, messages):
        self.switch('5')
        with mock.patch.object(hr, 'root', lambda: self.root):
            _s, finals, _i, heard, _l = _open_mic(self, messages, Diarizer())
        (folder,) = self.recordings()
        (line,) = [x for x in _index(folder) if x['event'] == 'final']
        (decoded,) = [d for d in finals if _runs(d)]
        self.assertEqual(_wav_bytes(os.path.join(folder, line['file'])), decoded)
        return folder, line, heard

    def test_two_voices_are_kept_as_each_voice_was_heard(self):
        folder, line, heard = self._open(_two_voices())
        self.assertEqual(line['voiceprint'], 'voices')
        self.assertEqual([v['tag'] for v in line['voices']], ['A', 'B'])
        self.assertEqual([_wav_bytes(os.path.join(folder, v['file'])) for v in line['voices']],
                         [pcm for _u, pcm, _w in heard])
        speech = _wav_bytes(os.path.join(folder, line['speech_file']))
        self.assertEqual({v for _s, _e, v in _runs(speech)}, {0, 1})

    def test_one_voice_is_heard_from_its_labelled_speech(self):
        folder, line, _h = self._open(
            [CONTINUOUS, *_frames(2.0, ROOM), *_frames(1.5, VOICE), *_frames(3.0, ROOM)])
        self.assertEqual(line['voiceprint'], 'speech')
        self.assertNotIn('voices', line)
        speech = _wav_bytes(os.path.join(folder, line['speech_file']))
        self.assertEqual([v for _s, _e, v in _runs(speech)], [0])
        self.assertAlmostEqual(len(speech) / float(RATE * WIDTH), 1.5, places=1)

    def test_speech_too_short_for_a_voiceprint_is_kept_and_the_whole_final_was_heard(self):
        # rv_hear F1, the owner's stray one-word sounds: under voiceprint's
        # MIN_SECONDS the voiceprint got the whole final (C8b), and the short
        # labelled speech is still kept.
        folder, line, _h = self._open(
            [CONTINUOUS, *_frames(2.0, ROOM), *_frames(0.3, VOICE), *_frames(3.0, ROOM)])
        self.assertEqual(line['voiceprint'], 'whole')
        speech = _wav_bytes(os.path.join(folder, line['speech_file']))
        self.assertEqual([v for _s, _e, v in _runs(speech)], [0])
        self.assertLess(len(speech), wt.STREAM_SAMPLE_RATE * WIDTH // 2)


class ThroughALongCut(_Base):
    """The 60 s ceiling's cut (test_the_long_cut_never_splits_a_sentence's
    harness), recording."""

    def test_the_first_final_keeps_what_was_decoded_and_says_what_went_on(self):
        self.switch('5')
        sizes = []
        layout = [(0.5, 'room'), *_words(83, 0.5, 0.1), (1.2, 'room'),
                  *_words(32, 0.5, 0.1), (0.5, 'room')]
        with mock.patch.object(hr, 'root', lambda: self.root):
            _speak(layout, _wordy_model(final_pcms=sizes))
        (folder,) = self.recordings()
        first, second = [x for x in _index(folder) if x['event'] == 'final']
        self.assertEqual(first['kind'], 'flush')
        self.assertEqual(len(_wav_bytes(os.path.join(folder, first['file']))), sizes[0])
        self.assertGreater(first['carried_s'], 0)
        # What went on is the front of the next final's audio.
        self.assertAlmostEqual(second['start'], first['end'] - first['carried_s'], places=2)


class TheMicWhileTheAgentSpeaks(_Base):
    """#361 P0 (design slot_1207/bargein_design.md, reviews bargein_review.md
    F1-F3 and bargein_review_aec.md): the page sends what its mic heard while
    the agent's voice played as {"control":"agent_voice","pcm":<base64>}.  It
    is recorded, only while the owner's switch is on, into its own clip written
    as it arrives; it never enters stream.wav, the buffer, the stream's
    position or any decode, so nothing anyone hears changes."""

    VOICE = _audio(0.5, level=1200)

    @staticmethod
    def _voice_message(pcm):
        import base64
        return json.dumps({'control': 'agent_voice', 'pcm': base64.b64encode(pcm).decode('ascii')})

    def test_the_voice_goes_to_its_own_clip_as_it_arrives_never_to_the_stream(self):
        self.switch('5')
        rec = self.record()
        before, after = _audio(1), _audio(1, level=2000)
        rec.frames(before, 0)
        half = len(self.VOICE) // 2
        rec.agent_voice(self.VOICE[:half], len(before))
        rec.agent_voice(self.VOICE[half:], len(before))
        (folder,) = self.recordings()
        clip = os.path.join(folder, 'agent-voice-001.wav')
        # Written as it arrives: readable whole before the clip is closed.
        self.assertEqual(_wav_bytes(clip), self.VOICE)
        rec.frames(after, len(before))      # a normal frame ends the clip
        rec.close()
        self.assertEqual(_wav_bytes(os.path.join(folder, 'stream.wav')), before + after)
        self.assertEqual(_wav_bytes(clip), self.VOICE)
        lines = _index(folder)
        start = [x for x in lines if x['event'] == 'agent_voice']
        end = [x for x in lines if x['event'] == 'agent_voice_end']
        self.assertEqual([(x['n'], x['file'], x['after']) for x in start],
                         [(1, 'agent-voice-001.wav', 1.0)])
        self.assertEqual([(x['n'], x['seconds']) for x in end], [(1, 0.5)])
        self.assertLess(lines.index(end[0]), [x['event'] for x in lines].index('stop'))

    def test_the_voice_first_opens_the_recording(self):
        self.switch('5')
        rec = self.record()
        rec.agent_voice(self.VOICE, 0)
        rec.close()
        (folder,) = self.recordings()
        self.assertEqual(_wav_bytes(os.path.join(folder, 'agent-voice-001.wav')), self.VOICE)
        self.assertEqual(_wav_bytes(os.path.join(folder, 'stream.wav')), b'')
        events = [x['event'] for x in _index(folder)]
        self.assertEqual(events, ['open', 'agent_voice', 'agent_voice_end', 'stop'])

    def test_each_span_of_the_voice_is_its_own_clip(self):
        self.switch('5')
        rec = self.record()
        rec.agent_voice(self.VOICE, 0)
        rec.frames(_audio(0.25), 0)
        rec.agent_voice(self.VOICE, 8000)
        rec.close()
        (folder,) = self.recordings()
        starts = [x for x in _index(folder) if x['event'] == 'agent_voice']
        self.assertEqual([(x['n'], x['file'], x['after']) for x in starts],
                         [(1, 'agent-voice-001.wav', 0.0), (2, 'agent-voice-002.wav', 0.25)])

    def test_off_nothing_is_written(self):
        rec = self.record()
        rec.agent_voice(self.VOICE, 0)
        rec.close()
        self.assertEqual(os.listdir(self.root), [])

    def test_a_half_sample_is_never_written(self):
        # A second message after the odd one: a written half sample would
        # shift every sample after it (the wav reader hides a lone trailing
        # byte, so one message alone could not show it; rv_34a2 F1).
        self.switch('5')
        rec = self.record()
        rec.agent_voice(self.VOICE + b'\x01', 0)
        rec.agent_voice(self.VOICE, 0)
        rec.close()
        (folder,) = self.recordings()
        self.assertEqual(_wav_bytes(os.path.join(folder, 'agent-voice-001.wav')),
                         self.VOICE + self.VOICE)

    def test_through_the_stream_it_is_recorded_and_never_decoded(self):
        self.switch('5')
        data = _audio(3)
        half = len(data) // 2
        stream = ThroughTheStream()
        stream.root = self.root
        decoded = []
        socket = _Socket([json.dumps({'type': 'config'})] + _chunks(data[:half])
                         + [self._voice_message(self.VOICE)] + _chunks(data[half:])
                         + [json.dumps({'control': 'final'})])
        stream._serve(socket, decoded)
        self.assertEqual(decoded, [data])
        self.assertEqual(ThroughTheStream._page(socket), ThroughTheStream.PAGE)
        (folder,) = self.recordings()
        self.assertEqual(_wav_bytes(os.path.join(folder, 'stream.wav')), data)
        self.assertEqual(_wav_bytes(os.path.join(folder, 'agent-voice-001.wav')), self.VOICE)
        (line,) = [x for x in _index(folder) if x['event'] == 'agent_voice']
        self.assertEqual(line['after'], round(half / float(RATE * WIDTH), 3))
        # The voice never moved the stream's position: the final covers
        # exactly the 3 s of mic audio (rv_34a2 F2).
        (final,) = [x for x in _index(folder) if x['event'] == 'final']
        self.assertEqual((final['start'], final['end']), (0.0, 3.0))

    def test_through_the_stream_off_it_is_dropped_and_never_decoded(self):
        data = _audio(2)
        stream = ThroughTheStream()
        stream.root = self.root
        decoded = []
        socket = _Socket(_chunks(data) + [self._voice_message(self.VOICE),
                                          json.dumps({'control': 'final'})])
        stream._serve(socket, decoded)
        self.assertEqual(decoded, [data])
        self.assertEqual(ThroughTheStream._page(socket), ThroughTheStream.PAGE)
        self.assertEqual(self.recordings(), [])

    def test_a_bad_voice_message_never_reaches_the_stream(self):
        self.switch('5')
        data = _audio(2)
        stream = ThroughTheStream()
        stream.root = self.root
        decoded = []
        bad = [json.dumps({'control': 'agent_voice', 'pcm': 'not base64 !!'}),
               json.dumps({'control': 'agent_voice', 'pcm': 5}),
               json.dumps({'control': 'agent_voice'})]
        socket = _Socket(_chunks(data) + bad + [json.dumps({'control': 'final'})])
        stream._serve(socket, decoded)
        self.assertEqual(decoded, [data])
        self.assertEqual(ThroughTheStream._page(socket), ThroughTheStream.PAGE)
        (folder,) = self.recordings()
        self.assertFalse(glob.glob(os.path.join(folder, 'agent-voice-*.wav')))


class TheMicLine(unittest.TestCase):

    def test_names_the_device_and_its_processing(self):
        self.assertEqual(
            hr.mic_line({'label': 'Microphone (USB)', 'settings': {
                'autoGainControl': False, 'noiseSuppression': True,
                'echoCancellation': True, 'sampleRate': 48000, 'channelCount': 1}}),
            'Microphone (USB) agc=off ns=on aec=on 48000 Hz 1 ch')

    def test_says_nothing_for_nothing(self):
        self.assertEqual(hr.mic_line(None), '')
        self.assertEqual(hr.mic_line({}), 'unnamed mic agc=? ns=? aec=?')


if __name__ == '__main__':
    unittest.main()
