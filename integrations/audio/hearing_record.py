"""What the speech models heard on this device's own mic, kept as audio while
the device's owner asks for it (#336).

Owner 2026-12-05 ~18:45 IST: "these stray speech heard are via the correct
mic? or some other mic? can you record audio of what the models hear at each
layer within pipeline and give it?"

Off unless ``<data dir>/hearing_record/record_minutes`` holds a positive number
of minutes.  A recording runs from that file's last change for that many
minutes; writing the file again sets a new end.  Nothing in the app writes it.
A person's own mic is recorded: the device's mic streams, and a phone's clip,
which the stream hears as that person's own mic (whisper_tool.transcribe_clip,
labelled by the phone's 'source').  Never a call (a call carries other
people's voices).  No words are written anywhere, only counts and tags
(C1): the audio is what the owner listens to.

One folder per recording, ``<data dir>/hearing_record/<when>_<kind>/``:

  stream.wav              every chunk the STT server got from the page, after
                          the browser's echo cancelling, noise suppression and
                          auto gain (L0).  On an open (continuous) mic this is
                          what the speech-turns model was fed; a push-to-talk
                          stream has no labels.  Its seconds are connection
                          seconds: what the mic heard while the agent's voice
                          played is not in it (a page muted it, or sends it
                          marked as the agent's voice, below), so those gaps
                          are not in it (each index line's 'at' is the wall
                          time)
  agent-voice-NNN.wav     what the mic heard, after the browser's echo
                          cancelling, while the agent's voice played (#361
                          P0): a page that sends it marks each chunk
                          {"control":"agent_voice"}, and it is kept here only,
                          never in stream.wav, the labels or any decode.  One
                          clip per span, written as it arrives; its index
                          lines 'agent_voice' (n, file, 'after': where in
                          stream.wav it fell) and 'agent_voice_end' (seconds)
  final-NNN.wav           the bytes Whisper decoded for final NNN (L2).  Less
                          its 'carried_s' tail, it is the voiceprint's 'whole'
                          input and, on a final with one voice, what the
                          phones heard; HevolveAI's learner got it too when
                          words were sent and consent holds
  final-NNN-speech.wav    the speech the speech-turns model labelled in it (L1)
  final-NNN-voice-K-T.wav each voice's audio after who-spoke-when, heard by the
                          voiceprint and the phonetic model as voice T (S4)
  index.jsonl             one line per event, times in stream.wav seconds (a
                          final or caption that began before the recording
                          opened has negative ones): open, config, interim (a
                          caption decode), cut (audio the labels called
                          silent, cut before the final's decode), final,
                          agent_voice and agent_voice_end, stop.
                          A final's 'voiceprint' says what the voice hearing
                          got (L3): 'voices' (each voice's file), 'whole'
                          (final-NNN.wav), 'speech' (the speech file) or
                          'none' (no voiceprint); null when nothing was
                          heard

Not kept: the who-spoke-when request (earlier finals and this one, up to
DIARIZE_MAX_SECONDS).

Only a person's own mic: a stream with a call_id is never recorded, the STT
server listens on 127.0.0.1 only, and both call producers (discord, livekit)
always send a call_id.  A phone's uploaded clip comes in as its person's own
mic (transcribe_clip), with the phone's 'source' as its mic label, so the
record says which device it came from.  Nothing else records audio (the audit trail keeps
words and a sha256, the decode's temp WAV is deleted, Nunba keeps none), so
this is the one recorder.

Under one switch, recordings never let the free disk where they are fall below
what was free when the first began times (1 - DISK_SHARE), whoever uses the
space; they stop themselves then and none starts again until the switch is
written again.  An error turns it off for that stream, logged, never raised
into the stream.  Every call comes from the stream's event loop, one at a time.
"""
import json
import logging
import math
import os
import re
import time
import wave
from typing import Optional

logger = logging.getLogger(__name__)

#: The folder under the data dir that holds the switch and the recordings.
FOLDER = 'hearing_record'
#: The switch: a positive number of minutes, counted from the file's last change.
SWITCH = 'record_minutes'
#: The share of the free disk, measured when a switch's first recording
#: begins, its recordings may come to take (with everything else written
#: meanwhile) before they stop.
DISK_SHARE = 0.5
#: What a page may say about its mic (Nunba sttConfigMessage's ``mic``).
MIC_SETTINGS = ('autoGainControl', 'echoCancellation', 'noiseSuppression',
                'sampleRate', 'channelCount')

#: The switch as last read: its (path, mtime), the time a recording runs to,
#: the free bytes its recordings stop at (set by the first to open), and
#: whether a disk stop used it up.  A changed switch starts all of them anew.
_switch = {'mtime': None, 'until': None, 'floor': None, 'spent': False}


def root() -> str:
    """Where the switch and the recordings live.  Creates nothing."""
    from core.platform_paths import get_data_dir
    return os.path.join(get_data_dir(), FOLDER)


def recording_until(folder: str) -> Optional[float]:
    """The time (epoch seconds) a recording runs to by the switch in
    ``folder``, or None: no switch, or one that holds no positive number of
    minutes.  Read again only when the file changes."""
    path = os.path.join(folder, SWITCH)
    try:
        mtime = os.stat(path).st_mtime
    except OSError:
        return None
    if _switch['mtime'] != (path, mtime):
        try:
            with open(path, encoding='utf-8') as f:
                minutes = float(f.read().strip() or 0)
        except (OSError, ValueError):
            minutes = 0.0
        _switch.update(mtime=(path, mtime), floor=None, spent=False,
                       until=(mtime + minutes * 60
                              if math.isfinite(minutes) and minutes > 0 else None))
    return _switch['until']


def mic_line(mic) -> str:
    """One line naming the mic a page said it opened: the device's name and
    how the browser processes it ('Microphone Array (...) agc=on ns=on
    aec=on 16000 Hz 1 ch').  '' when it said nothing usable."""
    if not isinstance(mic, dict):
        return ''
    settings = mic.get('settings') if isinstance(mic.get('settings'), dict) else {}

    def onoff(v):
        return 'on' if v is True else 'off' if v is False else '?'

    parts = [str(mic.get('label') or 'unnamed mic')[:200]]
    parts += ['agc=' + onoff(settings.get('autoGainControl')),
              'ns=' + onoff(settings.get('noiseSuppression')),
              'aec=' + onoff(settings.get('echoCancellation'))]
    if settings.get('sampleRate'):
        parts.append('%s Hz' % settings['sampleRate'])
    if settings.get('channelCount'):
        parts.append('%s ch' % settings['channelCount'])
    return ' '.join(parts)


def _kept_config(message: dict) -> dict:
    """The parts of a stream's config message the record keeps."""
    kept = {}
    if message.get('language'):
        kept['language'] = str(message['language'])[:20]
    if 'continuous' in message:
        kept['continuous'] = message['continuous'] is True
    mic = message.get('mic')
    if isinstance(mic, dict):
        settings = mic.get('settings') if isinstance(mic.get('settings'), dict) else {}
        kept['mic'] = {'label': str(mic.get('label') or '')[:200],
                       'settings': {k: settings[k] for k in MIC_SETTINGS if k in settings}}
    return kept


class Record:
    """The hearing record of one mic stream.  ``rate`` and ``width``: the
    stream's samples per second and bytes per sample (whisper_tool's
    STREAM_SAMPLE_RATE / STREAM_BYTES_PER_SAMPLE, mono).  ``folder``: where
    the switch and recordings live (root() by default)."""

    def __init__(self, kind: str = 'mic', rate: int = 16000, width: int = 2,
                 folder: Optional[str] = None):
        self.kind, self.rate, self.width = kind, rate, width
        self.bps = rate * width
        self.folder = folder
        self.dir = None          # the open recording's folder
        self._wav = None         # its stream.wav
        self._index = None       # its index.jsonl
        self._first = 0          # the connection byte stream.wav starts at
        self._floor = 0          # the free bytes it stops at (the switch's)
        self._until = None       # when it ends by the switch
        self._finals = 0         # finals written to it
        self._config = None      # the stream's config, as kept
        self._dead = False       # an error turned it off for this stream
        self._voice = None       # the open agent-voice clip's writer
        self._voices = 0         # agent-voice clips written to it
        self._voice_bytes = 0    # bytes in the open agent-voice clip

    # ---- the stream's events ------------------------------------------------

    def frames(self, pcm: bytes, at: int) -> None:
        """A chunk the stream got, starting at connection byte ``at``.  It
        ends an open agent-voice clip: the page is sending the mic as the
        person's again."""
        try:
            self._end_voice()
            if not pcm or not self._on(len(pcm)):
                return
            if self.dir is None and not self._open(at):
                return
            self._wav.writeframes(pcm)
        except Exception:
            self._fail('a chunk')

    def agent_voice(self, pcm: bytes, at: int) -> None:
        """What the mic heard while the agent's voice played (#361 P0), sent
        by the page at connection byte ``at`` (where the stream stands: these
        bytes are not part of it).  Into its own clip, agent-voice-NNN.wav,
        written as it arrives, so a stuck voice state or a crash never holds
        it in memory; a normal chunk or the end of the recording closes it.
        A trailing half sample is not written."""
        try:
            pcm = pcm[:len(pcm) - len(pcm) % self.width] if pcm else b''
            if not pcm or not self._on(len(pcm)):
                return
            if self.dir is None and not self._open(at):
                return
            if self._voice is None:
                self._voices += 1
                name = 'agent-voice-%03d.wav' % self._voices
                self._voice = self._writer(os.path.join(self.dir, name))
                self._voice_bytes = 0
                self._line('agent_voice', n=self._voices, file=name, after=self._s(at))
            self._voice.writeframes(pcm)
            self._voice_bytes += len(pcm)
        except Exception:
            self._fail("the agent's voice")

    def config(self, message: dict) -> None:
        """The stream's config message (language, continuous, mic)."""
        try:
            self._config = _kept_config(message)
            if self.dir is not None and self._on(0):
                self._line('config', **self._config)
        except Exception:
            self._fail('the config')

    def cut(self, start: int, end: int) -> None:
        """Connection bytes [start, end) the labels called silent and cut
        before the final's decode (a caption may have decoded them)."""
        try:
            if self.dir is not None and self._on(0):
                self._line('cut', start=self._s(start), end=self._s(end))
        except Exception:
            self._fail('a cut')

    def interim(self, end: int, nbytes: int, text: str, language) -> None:
        """A caption decode of the ``nbytes`` ending at connection byte
        ``end``: how many words, never which."""
        try:
            if self.dir is not None and self._on(0):
                self._line('interim', start=self._s(end - nbytes), end=self._s(end),
                           words=len((text or '').split()), language=language)
        except Exception:
            self._fail('a caption')

    def final(self, audio: bytes, end: Optional[int], kept: int, speech,
              spans, voices=(), **counts) -> None:
        """One final, after it was sent: ``audio`` the bytes Whisper decoded,
        ending at connection byte ``end``; ``kept`` how many of them stayed in
        it after a 60 s flush cut (the rest went to the next utterance);
        ``speech`` the speech its labels placed in the kept part (None: no
        labels; b'': none); ``spans`` those labels' speech spans in
        connection seconds; ``voices`` (tag, audio) for each voice after who
        spoke when (S4); ``counts``: numbers and tags only (decoded, sent,
        voiceprint, ...)."""
        try:
            voices = [(tag, clip) for tag, clip in voices if clip]
            size = len(audio) + len(speech or b'') + sum(len(c) for _, c in voices)
            if not audio or self.dir is None or not self._on(size):
                return
            self._finals += 1
            n = self._finals
            name = 'final-%03d.wav' % n
            self._clip(name, audio)
            line = {'n': n, 'file': name, **counts}
            if end is not None:
                line['start'] = self._s(end - len(audio))
                line['end'] = self._s(end)
            if kept < len(audio):
                line['carried_s'] = round((len(audio) - kept) / float(self.bps), 3)
            if speech:
                line['speech_file'] = 'final-%03d-speech.wav' % n
                self._clip(line['speech_file'], speech)
            if spans:
                first_s = self._first / float(self.bps)
                line['speech_spans'] = [[round(s - first_s, 3), round(e - first_s, 3)]
                                        for s, e in spans]
            written = []
            for k, (tag, clip) in enumerate(voices, 1):
                file = 'final-%03d-voice-%d-%s.wav' % (
                    n, k, re.sub(r'[^A-Za-z0-9_-]', '_', str(tag or '_'))[:40])
                self._clip(file, clip)
                written.append({'tag': str(tag or '?')[:40], 'file': file})
            if written:
                line['voices'] = written
            self._line('final', **line)
        except Exception:
            self._fail('a final')

    def close(self) -> None:
        """The stream ended."""
        try:
            if self.dir is not None:
                self._stop('stream ended')
        except Exception:
            self._fail('the close')

    # ---- inside -------------------------------------------------------------

    def _on(self, nbytes: int) -> bool:
        """Whether to record ``nbytes`` more now; an open recording whose time
        or disk ran out is stopped here."""
        if self._dead:
            return False
        folder = self.folder if self.folder is not None else root()
        until = recording_until(folder)
        if until is None or time.time() >= until:
            if self.dir is not None:
                self._stop('time')
            return False
        if _switch['spent']:
            # The disk ran short under this switch: no recording, this
            # stream's or the next one's, until the switch is written again.
            if self.dir is not None:
                self._stop('disk')
            return False
        self._until = until
        if self.dir is not None and self._free() - nbytes < self._floor:
            _switch['spent'] = True
            self._stop('disk')
            return False
        return True

    def _open(self, at: int) -> bool:
        from core.platform_paths import free_bytes
        base = self.folder if self.folder is not None else root()
        free = free_bytes(base)
        stamp = time.strftime('%Y-%m-%d_%H-%M-%S')
        path, k = os.path.join(base, '%s_%s' % (stamp, self.kind)), 1
        while os.path.exists(path):
            k += 1
            path = os.path.join(base, '%s_%s_%d' % (stamp, self.kind, k))
        os.makedirs(path)
        self.dir, self._first, self._finals, self._voices = path, at, 0, 0
        if _switch['floor'] is None:
            _switch['floor'] = free * (1 - DISK_SHARE)
        self._floor = _switch['floor']
        self._index = open(os.path.join(path, 'index.jsonl'), 'a', encoding='utf-8')
        self._wav = self._writer(os.path.join(path, 'stream.wav'))
        self._line('open', kind=self.kind, first_byte=at, rate=self.rate,
                   until=time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(self._until)),
                   free_mb=round(free / 1e6))
        if self._config is not None:
            self._line('config', **self._config)
        logger.info('hearing record: recording this %s stream to %s until %s',
                    self.kind, path, time.strftime('%H:%M:%S', time.localtime(self._until)))
        return True

    def _writer(self, path):
        w = wave.open(path, 'wb')
        w.setnchannels(1)
        w.setsampwidth(self.width)
        w.setframerate(self.rate)
        return w

    def _clip(self, name: str, pcm: bytes) -> None:
        w = self._writer(os.path.join(self.dir, name))
        try:
            w.writeframes(pcm)
        finally:
            w.close()

    def _free(self) -> int:
        from core.platform_paths import free_bytes
        return free_bytes(self.dir)

    def _s(self, byte: int) -> float:
        """A connection byte as stream.wav seconds."""
        return round((byte - self._first) / float(self.bps), 3)

    def _line(self, event: str, **fields) -> None:
        self._index.write(json.dumps({'at': time.strftime('%Y-%m-%dT%H:%M:%S'),
                                      'event': event, **fields}) + '\n')
        self._index.flush()

    def _end_voice(self) -> None:
        """Close the open agent-voice clip, if any, with its length."""
        voice, self._voice = self._voice, None
        if voice is None:
            return
        try:
            if self._index is not None:
                self._line('agent_voice_end', n=self._voices,
                           seconds=round(self._voice_bytes / float(self.bps), 3))
        finally:
            voice.close()

    def _stop(self, why: str) -> None:
        try:
            self._end_voice()
        except Exception:
            logger.debug("hearing record: the agent's voice clip did not close", exc_info=True)
        path, wav, index = self.dir, self._wav, self._index
        self.dir, self._wav, self._index = None, None, None
        try:
            seconds = wav.getnframes() / float(self.rate) if wav is not None else 0.0
            if index is not None:
                index.write(json.dumps({'at': time.strftime('%Y-%m-%dT%H:%M:%S'),
                                        'event': 'stop', 'why': why,
                                        'seconds': round(seconds, 1)}) + '\n')
            logger.info('hearing record: stopped (%s), %.1f s of stream in %s',
                        why, seconds, path)
        finally:
            for f in (wav, index):
                try:
                    if f is not None:
                        f.close()
                except Exception:
                    logger.debug('hearing record: a file did not close', exc_info=True)

    def _fail(self, what: str) -> None:
        logger.warning('hearing record: off for this stream after %s failed', what,
                       exc_info=True)
        self._dead = True
        if self.dir is not None:
            try:
                self._stop('error')
            except Exception:
                logger.debug('hearing record: the stop failed too', exc_info=True)
