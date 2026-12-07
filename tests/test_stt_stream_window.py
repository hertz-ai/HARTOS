"""Unit tests for the streaming-STT realtime window bound + GPU device
selection in ``integrations.service_tools.whisper_tool``.

Why these tests exist
---------------------
Live symptom: the streaming STT WS server (port 8005) responded but was
VERY DELAYED — latency grew the longer the user spoke.  Root cause: the
INTERIM transcription path re-decoded the ENTIRE accumulated audio buffer
every ``STREAM_CHUNK_SECONDS`` (O(n²) over an utterance).  The fix bounds
the interim re-decode to the most-recent ``STREAM_INTERIM_WINDOW_SECONDS``
of audio while the FINAL pass (control 'final' + MAX_BUFFER force-flush)
still decodes the full utterance for accuracy.

A secondary fix makes the device-selection log a clear WARNING (naming the
reason) when ctranslate2 CUDA is unavailable, so an operator on a CUDA box
knows the GPU isn't engaged.

These tests mock the model + the subprocess transcribe entirely — they do
NOT require a real GPU or real audio.
"""
from __future__ import annotations

import asyncio
import io
import sys
import types
import unittest
from unittest import mock

from integrations.service_tools import whisper_tool


def _pcm(n_bytes: int) -> bytes:
    """A blob of raw PCM16 bytes of the requested length (content irrelevant)."""
    return b"\x01\x02" * (n_bytes // 2)


class _FakeWS:
    """Minimal async-iterable websocket double for ``_stt_stream_handler``.

    Yields a scripted list of messages, records every ``send`` payload, and
    exposes an empty ``request.path`` (no ``?call_id=``) so the call-segment
    enqueue helper degrades to a no-op.
    """

    class _Req:
        path = "/"

    def __init__(self, messages):
        self._messages = list(messages)
        self.sent = []
        self.request = self._Req()

    def __aiter__(self):
        async def _gen():
            for m in self._messages:
                yield m
        return _gen()

    async def send(self, payload):
        self.sent.append(payload)


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class InterimWindowBoundTest(unittest.TestCase):
    """Part A — interim transcription is invoked on a BOUNDED slice."""

    def setUp(self):
        # Every final the handler tests below drive reaches the learner
        # producer with real PCM: _emit_final reads the PCM before the
        # transcribe, and the _transcribe_buffer stand-ins return non-empty
        # text.  A stand-in that empties the buffer would not change that.
        # The real producer reads the consent DB
        # and posts to HevolveAI whenever the box declares an owner
        # (HEVOLVE_OWNER_USER_ID); a window test must do neither.  What the
        # producer receives is pinned in
        # tests/unit/test_whisper_stream_call_id.py.
        patcher = mock.patch.object(
            whisper_tool, "_maybe_ingest_audio_sensor")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_tail_window_buffer_caps_length_and_aligns(self):
        # Source buffer larger than the window → tail is exactly the window
        # size (already even) and is the LAST bytes, not the first.
        full = bytes(range(256)) * 100  # 25600 bytes
        src = io.BytesIO(full)
        src.seek(123)  # arbitrary position — must be read non-destructively
        window = 6000
        out = whisper_tool._tail_window_buffer(src, window)
        tail = out.getvalue()
        self.assertEqual(len(tail), window)
        self.assertEqual(tail, full[-window:])
        # Source untouched (position + contents preserved).
        self.assertEqual(src.getvalue(), full)
        self.assertEqual(src.tell(), 123)

    def test_tail_window_buffer_odd_window_aligns_down_to_sample(self):
        full = _pcm(20000)
        out = whisper_tool._tail_window_buffer(full and io.BytesIO(full), 5001)
        # 5001 is odd; start = 20000-5001 = 14999 → aligned down to 14998
        # (even), so tail length = 20000-14998 = 5002 (even, whole samples).
        self.assertEqual(len(out.getvalue()) % whisper_tool.STREAM_BYTES_PER_SAMPLE, 0)

    def test_tail_window_buffer_short_buffer_returns_all(self):
        full = _pcm(2000)
        out = whisper_tool._tail_window_buffer(io.BytesIO(full), 6000)
        self.assertEqual(out.getvalue(), full)

    def test_interim_decode_is_bounded_while_buffer_is_larger(self):
        """Drive the handler with > window seconds of audio and assert every
        INTERIM call to ``_transcribe_buffer`` sees <= window bytes, even
        though the accumulated buffer is much larger."""
        window = whisper_tool.STREAM_INTERIM_WINDOW_BYTES
        chunk = whisper_tool.STREAM_CHUNK_BYTES

        # Feed ~10 chunks of 2s each → ~20s total, far exceeding the 6s
        # interim window, but below the 30s MAX_BUFFER force-flush.
        n_chunks = 10
        messages = [_pcm(chunk) for _ in range(n_chunks)]
        ws = _FakeWS(messages)

        seen_interim_sizes = []

        def _fake_transcribe(buf, keep_buffer=False, language=None, kind='final', languages=None):
            # keep_buffer=True is the interim path; record its byte length.
            if keep_buffer:
                seen_interim_sizes.append(len(buf.getvalue()))
            return ("partial text", "en")

        with mock.patch.object(whisper_tool, "_transcribe_buffer", _fake_transcribe):
            _run(whisper_tool._stt_stream_handler(ws))

        self.assertTrue(seen_interim_sizes, "no interim transcription happened")
        # Total accumulated audio far exceeds the window → had it been
        # unbounded, sizes would climb past `window`.  With the fix, every
        # interim decode is capped at the window (+/- one sample alignment).
        for sz in seen_interim_sizes:
            self.assertLessEqual(
                sz, window + whisper_tool.STREAM_BYTES_PER_SAMPLE,
                f"interim decode size {sz} exceeded window {window}")
        # And the buffer genuinely grew past the window (otherwise the bound
        # would be vacuously true).
        self.assertGreater(n_chunks * chunk, window)

    def test_final_control_decodes_full_buffer(self):
        """Part A — the 'final' control still transcribes the FULL buffer."""
        chunk = whisper_tool.STREAM_CHUNK_BYTES
        # More chunks than one interim window holds, then a 'final' control
        # message (counted from the window, so a change of tick keeps it true).
        import json as _json
        n = whisper_tool.STREAM_INTERIM_WINDOW_BYTES // chunk + 2
        messages = [_pcm(chunk) for _ in range(n)] + [
            _json.dumps({"control": "final"})]
        ws = _FakeWS(messages)

        final_sizes = []
        interim_sizes = []

        def _fake_transcribe(buf, keep_buffer=False, language=None, kind='final', languages=None):
            if keep_buffer:
                interim_sizes.append(len(buf.getvalue()))
            else:
                final_sizes.append(len(buf.getvalue()))
            return ("done", "en")

        with mock.patch.object(whisper_tool, "_transcribe_buffer", _fake_transcribe):
            _run(whisper_tool._stt_stream_handler(ws))

        self.assertEqual(len(final_sizes), 1, "expected exactly one final decode")
        # The final decode must see the FULL accumulated buffer (4 chunks),
        # not just the interim window.
        self.assertGreaterEqual(final_sizes[0], n * chunk - chunk)  # ~full
        self.assertGreater(final_sizes[0], whisper_tool.STREAM_INTERIM_WINDOW_BYTES)
        # A final is_final=True frame was sent.
        self.assertTrue(any('"is_final": true' in s for s in ws.sent))

    def test_config_language_is_threaded_to_transcribe(self):
        """#131: a {type:config, language} control sets the forced language for
        the connection; every subsequent _transcribe_buffer call receives it
        (the docstring promised this; the code used to hardcode None)."""
        import json as _json
        chunk = whisper_tool.STREAM_CHUNK_BYTES
        messages = [
            _json.dumps({"type": "config", "language": "hi"}),
            _pcm(chunk), _pcm(chunk),
            _json.dumps({"control": "final"}),
        ]
        ws = _FakeWS(messages)
        seen_langs = []

        def _fake_transcribe(buf, keep_buffer=False, language=None, kind='final', languages=None):
            seen_langs.append(language)
            return ("ok", "hi")

        with mock.patch.object(whisper_tool, "_transcribe_buffer", _fake_transcribe):
            _run(whisper_tool._stt_stream_handler(ws))

        self.assertTrue(seen_langs, "no transcribe happened")
        self.assertTrue(all(lang == "hi" for lang in seen_langs),
                        f"forced language not threaded to every call: {seen_langs}")

    def test_absent_config_keeps_language_none_autodetect(self):
        """Regression guard: with NO config message, language stays None so
        faster-whisper auto-detects exactly as before this change."""
        import json as _json
        chunk = whisper_tool.STREAM_CHUNK_BYTES
        messages = [_pcm(chunk), _json.dumps({"control": "final"})]
        ws = _FakeWS(messages)
        seen_langs = []

        def _fake_transcribe(buf, keep_buffer=False, language=None, kind='final', languages=None):
            seen_langs.append(language)
            return ("ok", "en")

        with mock.patch.object(whisper_tool, "_transcribe_buffer", _fake_transcribe):
            _run(whisper_tool._stt_stream_handler(ws))

        self.assertTrue(seen_langs)
        self.assertTrue(all(lang is None for lang in seen_langs),
                        f"language must default to None (auto-detect): {seen_langs}")

    def test_max_buffer_force_flush_decodes_full_buffer(self):
        """Part A — the MAX_BUFFER force-flush is a FINAL decode (keep_buffer
        False) over the whole buffer, not a windowed interim."""
        # One frame at/over the 30s max → triggers force-flush before interim.
        big = _pcm(whisper_tool.STREAM_MAX_BUFFER_BYTES)
        ws = _FakeWS([big])

        final_sizes = []

        def _fake_transcribe(buf, keep_buffer=False, language=None, kind='final', languages=None):
            if not keep_buffer:
                final_sizes.append(len(buf.getvalue()))
            return ("flushed", "en")

        with mock.patch.object(whisper_tool, "_transcribe_buffer", _fake_transcribe):
            _run(whisper_tool._stt_stream_handler(ws))

        self.assertEqual(len(final_sizes), 1)
        self.assertGreaterEqual(final_sizes[0], whisper_tool.STREAM_MAX_BUFFER_BYTES)


class DeviceSelectionFallbackTest(unittest.TestCase):
    """Part B — device selection falls back to CPU without raising when
    ctranslate2 CUDA is absent, and emits a clear WARNING naming the reason.

    The fake ctranslate2 answers like the real one (2026-09-16 RCA): the
    probe that says whether a GPU exists is ``get_cuda_device_count()``, and
    ``get_supported_compute_types('cuda')`` returns COMPUTE TYPES
    ({'int8', 'float16', ...}) -- never the string 'cuda'.  The loader used
    to test ``'cuda' in get_supported_compute_types('cuda')``, which no real
    answer satisfies, so an RTX 3070 box ran STT on CPU int8 for months while
    the earlier version of this test fed the fake a 'cuda' member and passed.
    """

    def setUp(self):
        # Reset the module-level model cache so the loader runs fresh.
        self._saved_model = whisper_tool._faster_whisper_model
        self._saved_size = whisper_tool._faster_whisper_model_size
        whisper_tool._faster_whisper_model = None
        whisper_tool._faster_whisper_model_size = None
        # A cuda failure turns cuda off for the rest of the PROCESS; each
        # test here is its own fresh process as far as the loader knows.
        self._saved_cuda_error = whisper_tool._faster_whisper_cuda_error
        whisper_tool._faster_whisper_cuda_error = None
        # Reset breaker/backoff so they don't short-circuit the load (and put
        # them back after: test_whisper_backoff runs in the same process and
        # needs the module's real breaker).
        self._saved_breaker = whisper_tool._whisper_load_breaker
        self._saved_backoff = whisper_tool._whisper_load_backoff
        whisper_tool._whisper_load_breaker = None
        whisper_tool._whisper_load_backoff = None

    def tearDown(self):
        whisper_tool._faster_whisper_model = self._saved_model
        whisper_tool._faster_whisper_model_size = self._saved_size
        whisper_tool._faster_whisper_cuda_error = self._saved_cuda_error
        whisper_tool._whisper_load_breaker = self._saved_breaker
        whisper_tool._whisper_load_backoff = self._saved_backoff

    def _install_fake_modules(self, cuda_supported, cuda_load_fails=False):
        """Inject fake faster_whisper + ctranslate2 into sys.modules.

        ``cuda_supported``: bool | 'raise' -- whether the fake reports a CUDA
        device (``get_cuda_device_count``) / whether the probe raises.
        ``cuda_load_fails``: WhisperModel(device='cuda') raises (a CUDA OOM
        or a missing cuBLAS DLL at load time).
        """
        captured = {"loads": []}

        fake_fw = types.ModuleType("faster_whisper")

        class _FakeWhisperModel:
            def __init__(self, model_size, device="cpu", compute_type="int8"):
                captured["loads"].append((model_size, device, compute_type))
                if device == "cuda" and cuda_load_fails:
                    raise RuntimeError("CUDA failed with error out of memory")
                captured["model_size"] = model_size
                captured["device"] = device
                captured["compute_type"] = compute_type
        fake_fw.WhisperModel = _FakeWhisperModel

        fake_ct = types.ModuleType("ctranslate2")

        def _count():
            if cuda_supported == "raise":
                raise RuntimeError("broken CUDA runtime")
            return 1 if cuda_supported else 0

        def _gsct(name):
            if cuda_supported == "raise":
                raise RuntimeError("broken CUDA runtime")
            if name == "cuda" and not cuda_supported:
                raise ValueError("unsupported device cuda")
            # The real answer: compute types, never the device name.
            return {"int8", "int8_float16", "float16", "float32"}
        fake_ct.get_cuda_device_count = _count
        fake_ct.get_supported_compute_types = _gsct

        return fake_fw, fake_ct, captured

    def test_cpu_fallback_when_no_cuda(self):
        fake_fw, fake_ct, captured = self._install_fake_modules(cuda_supported=False)
        with mock.patch.dict(sys.modules, {"faster_whisper": fake_fw,
                                           "ctranslate2": fake_ct}):
            with self.assertLogs(whisper_tool.logger, level="WARNING") as cm:
                model = whisper_tool._get_faster_whisper_model("base")
        self.assertIsNotNone(model)
        self.assertEqual(captured["device"], "cpu")
        self.assertEqual(captured["compute_type"], "int8")
        # A clear WARNING naming WHY we fell back (operator signal).
        joined = "\n".join(cm.output)
        self.assertIn("CUDA not available", joined)
        self.assertIn("CPU", joined)

    def test_cpu_fallback_when_ctranslate2_probe_raises(self):
        fake_fw, fake_ct, captured = self._install_fake_modules(cuda_supported="raise")
        with mock.patch.dict(sys.modules, {"faster_whisper": fake_fw,
                                           "ctranslate2": fake_ct}):
            # Must NOT raise — broken CUDA runtime degrades to CPU.
            with self.assertLogs(whisper_tool.logger, level="WARNING"):
                model = whisper_tool._get_faster_whisper_model("base")
        self.assertIsNotNone(model)
        self.assertEqual(captured["device"], "cpu")

    def test_cuda_selected_when_available(self):
        fake_fw, fake_ct, captured = self._install_fake_modules(cuda_supported=True)
        with mock.patch.dict(sys.modules, {"faster_whisper": fake_fw,
                                           "ctranslate2": fake_ct}):
            model = whisper_tool._get_faster_whisper_model("medium")
        self.assertIsNotNone(model)
        self.assertEqual(captured["model_size"], "medium")
        self.assertEqual(captured["device"], "cuda")
        # The fake card offers int8_float16, which _gpu_compute_type takes
        # first since 3115ba479 (same words, 603 MiB against float16's 859).
        # A card with no int8_float16 still gets float16: that fallback is
        # pinned in tests/unit/test_stt_cuda_runtime_fallback.py.
        self.assertEqual(captured["compute_type"], "int8_float16")

    def test_cuda_load_failure_falls_back_to_the_cpu_size_once(self):
        """A CUDA load that raises (OOM, missing cuBLAS) must not kill STT:
        the loader retries on CPU int8 with the CPU default size, warns
        once, and later requests for the SAME size reuse that model instead
        of re-hitting the failing CUDA load on every 2 s interim window."""
        fake_fw, fake_ct, captured = self._install_fake_modules(
            cuda_supported=True, cuda_load_fails=True)
        with mock.patch.dict(sys.modules, {"faster_whisper": fake_fw,
                                           "ctranslate2": fake_ct}):
            with self.assertLogs(whisper_tool.logger, level="WARNING") as cm:
                first = whisper_tool._get_faster_whisper_model("medium")
            second = whisper_tool._get_faster_whisper_model("medium")
        self.assertIsNotNone(first)
        self.assertIs(second, first)
        self.assertEqual(captured["device"], "cpu")
        self.assertEqual(captured["model_size"], whisper_tool.STT_CPU_MODEL_SIZE)
        self.assertEqual(
            [d for (_s, d, _c) in captured["loads"]], ["cuda", "cpu"],
            "exactly one CUDA attempt, then one CPU load, no retry storm")
        self.assertIn("medium", "\n".join(cm.output))


if __name__ == "__main__":
    unittest.main()
