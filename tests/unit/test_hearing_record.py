"""What the speech models heard is kept as audio while the device's owner asks (#336).

Owner 2026-12-05 ~18:45 IST: "these stray speech heard are via the correct
mic? or some other mic? can you record audio of what the models hear at each
layer within pipeline and give it?"

Pinned here (integrations/audio/hearing_record.py, and through the real
whisper_tool stream handler with a scripted socket and a stand-in decoder):
  * off without the switch file: nothing is written, and the stream's finals
    are the same with the recorder as without it;
  * on: stream.wav holds exactly the chunks the server got, final-NNN.wav the
    exact bytes Whisper decoded, the speech file the labelled speech, each
    voice its own clip; the index has counts and tags, never a word;
  * it stops when the switch's minutes are up, and before the free disk where
    it writes falls under half of what it was, and then stays off until the
    switch is written again;
  * a call stream (other people's voices) is never recorded;
  * an error inside it turns it off for the stream, never into the stream;
  * the mic a page says it opened is logged once and kept.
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
        for value in ('', 'abc', '0', '-3', 'nan', 'inf'):
            with self.subTest(value=value):
                self.switch(value)
                rec = self.record()
                rec.frames(_audio(0.5), 0)
                self.assertEqual(self.recordings(), [])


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
        rec.voice('A', data[:RATE * WIDTH])
        rec.voice('Child', data[RATE * WIDTH:])
        rec.final(data, end, len(data), speech, [[2.0, 3.0]],
                  kind='pause', decoded=5, sent=5, language='en', tags=['A', 'Child'],
                  undecided=0, judged_out=0, tail=True, person=True)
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
        (folder,) = self.recordings()
        self.assertEqual(_wav_bytes(os.path.join(folder, 'stream.wav')), chunk * 2)
        self.assertEqual(_index(folder)[-1]['why'], 'disk')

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

    def test_the_mic_stream_is_recorded_as_each_model_got_it(self):
        self.switch('5')
        data = _audio(3)
        decoded = []
        socket = _Socket(self._messages(data))
        with self.assertLogs(wt.logger, 'INFO') as logs:
            self._serve(socket, decoded)
        self.assertEqual(socket.finals(), [SAID])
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

    def test_off_it_writes_nothing_and_the_stream_is_the_same(self):
        data = _audio(3)
        off, on = [], []
        socket_off = _Socket(self._messages(data))
        self._serve(socket_off, off)
        self.assertEqual(self.recordings(), [])
        self.switch('5')
        socket_on = _Socket(self._messages(data))
        self._serve(socket_on, on)
        self.assertEqual(socket_off.sent, socket_on.sent)
        self.assertEqual(off, on)

    def test_a_call_is_never_recorded(self):
        self.switch('5')
        decoded = []
        socket = _Socket(self._messages(_audio(2)), path='/?call_id=room-1&user_id=alice')
        with mock.patch.object(wt, '_maybe_enqueue_call_segment'):
            self._serve(socket, decoded)
        self.assertEqual(self.recordings(), [])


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
