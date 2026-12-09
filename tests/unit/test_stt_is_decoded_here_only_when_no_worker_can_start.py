"""whisper_transcribe is the one STT entry: it decides where a clip is decoded.

On the worker, always, except in a build where no worker can start (cx_Freeze
on macOS).  There this process decodes, with the same post-filter and audit
line, and stops trying to start a worker.  The rule lived in Nunba's
/voice/transcribe alone (713d4658), so HARTOS's own /api/voice/transcribe and
the macOS native mic had no fallback, a start that would have passed loaded a
second model beside the worker's, and a build that cannot spawn spawned once
per clip (review rv_stt1).
"""
import json

import pytest

import integrations.service_tools.whisper_tool as wt

HEARD = json.dumps({'text': 'say ball', 'language': 'en'})


class _Tool:
    """The STT worker, stood in for: answers what the test queued."""

    def __init__(self, seen):
        # run_mode: the place the worker was started for, as ToolWorker
        # carries it; _stt_call reads it on every request (#333).
        self.seen, self.vram_budget, self.run_mode = seen, None, None

    def is_alive(self):
        return True

    def stop(self):
        self.seen.setdefault('stops', []).append(1)

    def call(self, req):
        self.seen['worker'].append(req.get('audio_path'))
        self.seen['ops'].append(req.get('op'))
        return self.seen['answers'].pop(0)


@pytest.fixture
def stt(monkeypatch):
    seen = {'worker': [], 'ops': [], 'here': [], 'audit': [], 'answers': []}

    def _here(path, language=None, model_size=None, closed=False, languages=None):
        seen['here'].append((path, language))
        if isinstance(seen.get('here_says'), Exception):
            raise seen['here_says']
        return seen.get('here_says', HEARD)
    monkeypatch.setattr(wt, '_stt_tool', _Tool(seen))
    monkeypatch.setattr(wt, '_stt_worker_size', 'small')
    monkeypatch.setattr(wt, '_transcribe_impl', _here)
    monkeypatch.setattr(wt, '_detect_language_impl',
                        lambda path, model_size=None: (
                            seen['here'].append((path, 'detect'))
                            or json.dumps({'language': 'ta', 'probability': 0.9})))
    monkeypatch.setattr(wt, 'faster_whisper_model_size', lambda: 'small')
    monkeypatch.setattr(wt, '_audit_transcript',
                        lambda path, raw, language: seen['audit'].append(raw))
    monkeypatch.setattr(wt, '_stt_worker_cannot_start', None)
    return seen


def test_a_clip_is_decoded_by_the_worker_and_nowhere_else(stt):
    stt['answers'] = [{'raw_json': HEARD}]
    assert wt.whisper_transcribe('a.wav') == HEARD
    assert stt['here'] == [] and stt['audit'] == [HEARD]


@pytest.mark.parametrize('answer', [
    # may pass: the worker comes back, and a model loaded here would stay
    {'error': 'whisper worker startup failed: died', 'start_failed': True,
     'transient': True, 'cause': 'OSError: [Errno 28] No space left on device'},
    {'error': 'whisper is held back after a failed start', 'start_failed': True,
     'transient': True, 'held_back': True, 'retry_at': 1.0},
    {'error': 'whisper worker error: worker is not running',
     'start_failed': True, 'transient': True},
    # waits for the owner's key; a decode here would hit the same repo
    {'error': 'this voice needs a key', 'start_failed': True,
     'needs_key': 'HF_TOKEN', 'key_refused': False},
    # a worker that started: what failed in it would run inside the app
    {'error': 'whisper crashed: died mid-request', 'transient': True},
    {'error': 'whisper worker error: bad request'},
    {'error': 'No STT engine available'},
])
def test_these_failures_are_answered_not_decoded_here(stt, answer):
    stt['answers'] = [dict(answer), {'raw_json': HEARD}]
    assert json.loads(wt.whisper_transcribe('a.wav')) == answer
    assert stt['here'] == [] and stt['audit'] == []
    # and the worker is asked again on the next clip
    assert wt.whisper_transcribe('b.wav') == HEARD
    assert stt['worker'] == ['a.wav', 'b.wav']


def test_a_build_whose_worker_cannot_start_decodes_here_and_stops_spawning(stt):
    stt['answers'] = [{'error': 'whisper worker startup failed: exited 0',
                       'cause': 'exited with code 0', 'start_failed': True}]
    assert wt.whisper_transcribe('a.wav', 'ta') == HEARD
    assert wt.whisper_transcribe('b.wav') == HEARD
    assert wt.whisper_transcribe('c.wav') == HEARD
    assert stt['worker'] == ['a.wav'], 'one failed start, not one per clip'
    assert stt['here'] == [('a.wav', 'ta'), ('b.wav', None), ('c.wav', None)]
    assert stt['audit'] == [HEARD] * 3, 'each transcript is on the audit trail'


def test_no_worker_and_a_decode_here_that_fails_is_an_error_answer(stt):
    stt['answers'] = [{'error': 'whisper worker startup failed: exited 0',
                       'cause': 'exited with code 0', 'start_failed': True}]
    stt['here_says'] = RuntimeError('no faster_whisper in this build')
    answer = json.loads(wt.whisper_transcribe('a.wav'))
    assert 'text' not in answer
    assert 'no faster_whisper in this build' in answer['error']
    assert answer['cause'] == 'exited with code 0'
    assert stt['audit'] == []


# ── every caller shares the decision (rv_stt1, probe B2) ────────────────

CANNOT = {'error': 'whisper worker startup failed: exited 0',
          'cause': 'exited with code 0', 'start_failed': True}


def test_after_the_file_route_finds_no_worker_the_stream_starts_none_either(stt):
    stt['answers'] = [dict(CANNOT)]
    assert wt.whisper_transcribe('a.wav') == HEARD
    # what the always-on stream and the language detect send
    streamed = wt._stt_call({'op': 'transcribe', 'audio_path': 'chunk.wav',
                             'language': None})
    detected = wt._stt_call({'op': 'detect_language', 'audio_path': 'b.wav'})
    assert streamed['text'] == 'say ball' and detected['language'] == 'ta'
    assert stt['worker'] == ['a.wav'], 'no second worker start: one Whisper'


def test_when_the_stream_finds_no_worker_first_the_file_route_follows(stt):
    stt['answers'] = [dict(CANNOT)]
    first = wt._stt_call({'op': 'transcribe', 'audio_path': 'chunk.wav'})
    assert first['text'] == 'say ball'
    assert wt.whisper_transcribe('a.wav') == HEARD
    assert stt['worker'] == ['chunk.wav']
    assert stt['here'] == [('chunk.wav', None), ('a.wav', None)]


def test_a_stream_chunk_whose_start_may_pass_is_not_decoded_here(stt):
    held = {'error': 'whisper is held back after a failed start',
            'start_failed': True, 'transient': True, 'held_back': True}
    stt['answers'] = [dict(held), {'raw_json': HEARD, 'text': 'say ball'}]
    assert wt._stt_call({'op': 'transcribe', 'audio_path': 'c1.wav'}) == held
    assert wt._stt_call({'op': 'transcribe', 'audio_path': 'c2.wav'})['text'] == 'say ball'
    assert stt['here'] == [] and stt['worker'] == ['c1.wav', 'c2.wav']


# ── rv_stt2 F1 and F2 ───────────────────────────────────────────────────

def test_a_worker_that_starts_after_speech_moved_here_is_stopped(stt, monkeypatch):
    """A request already waiting on the worker when another's start failed:
    its own start then works.  Its answer is used, and that late worker is
    stopped, so it holds no second model beside the one in this process."""
    def _late_call(req):
        # while this request waited, another one found no worker can start
        monkeypatch.setattr(wt, '_stt_worker_cannot_start', 'start timed out')
        stt['worker'].append(req.get('audio_path'))
        return {'raw_json': HEARD, 'text': 'say ball'}
    monkeypatch.setattr(wt._stt_tool, 'call', _late_call)
    assert wt._stt_call({'op': 'transcribe', 'audio_path': 'w.wav'})['text'] == 'say ball'
    assert stt.get('stops') == [1]
    # and from now on nothing reaches a worker
    assert wt.whisper_transcribe('a.wav') == HEARD
    assert stt['worker'] == ['w.wav'] and stt['here'] == [('a.wav', None)]


def test_a_worker_that_answers_normally_is_never_stopped(stt):
    stt['answers'] = [{'raw_json': HEARD, 'text': 'say ball'}]
    wt._stt_call({'op': 'transcribe', 'audio_path': 'a.wav'})
    assert 'stops' not in stt


def test_the_size_is_decided_once_for_the_process_that_holds_the_model(stt, monkeypatch):
    asked = []
    monkeypatch.setattr(wt, '_stt_worker_size', None)
    monkeypatch.setattr(wt, 'faster_whisper_model_size',
                        lambda: asked.append(1) or 'small')
    monkeypatch.setattr(wt, '_stt_worker_cannot_start', 'exited with code 0')
    for n in range(5):
        wt._stt_call({'op': 'transcribe', 'audio_path': f'c{n}.wav'})
    assert len(asked) == 1, 'resolved again on every request'
