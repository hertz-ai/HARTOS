"""DviTTS-Nano (CPU) joins the one voice ladder for Hindi, Marathi, Bengali, Punjabi, Gujarati
and Odia, first.

Owner 2026-12-03 ~20:30 IST: "https://huggingface.co/prakharkhatri/IndiCodec-Lite add this engline
for realtime speech in these languages Hindi, Bengali, Gujarati, Kannada, Malayalam, Marathi, Odia,
Punjabi, Tamil and Telugu".  IndiCodec-Lite is a speech codec; the text-to-speech on it is DviTTS,
which speaks only en + hi, mr, bn, pa, gu, or.  The owner chose "Both DviTTS models - DviTTS-Nano on
CPU for speed, plus full DviTTS on the GPU for cloning from an agent's voice sample in those 6
languages; Tamil via Indic Parler".  Design D:/claude_scratch/60687043/design_127_dvitts.md,
reviewed by hevolve-66e6 (GO WITH CHANGES): Nano first; Tamil, Telugu, Kannada and Malayalam never
route to it; English routing untouched; weights fetched through model_storage at a pinned
revision; the engine in its own venv with exact pins.

This change is Nano only.  Full DviTTS (GPU, cloning) follows once (a) an engine's own venv can
get a CUDA torch (today install_into_venv installs PyPI's CPU torch on Windows: omnivoice, f5,
kokoro and chatterbox_turbo venvs all hold +cpu builds, measured 2026-12-03) and (b) tts_diag's
"this agent has a sample" rule lands - both hevolve-66e6's lane.
"""
import pytest

from integrations.channels.media import tts_router as tr
from tests.unit.test_catalog_populators import fresh_catalog

NANO_LANGS = ('hi', 'mr', 'bn', 'pa', 'gu', 'or')
SOUTH = ('ta', 'te', 'kn', 'ml')


class TestTheEngine:
    def test_nano_runs_on_the_cpu_in_its_own_venv(self):
        spec = tr.ENGINE_REGISTRY['dvitts_nano']
        assert spec.device == tr.TTSDevice.CPU_ONLY and spec.vram_key == ''
        assert set(spec.languages) == set(NANO_LANGS)
        assert spec.voice_clone is False
        assert spec.install_target == 'venv'
        assert (spec.tool_module, spec.tool_function) == (
            'integrations.service_tools.dvitts_tool', 'dvitts_nano_synthesize')

    def test_its_venv_plan_is_exactly_pinned_and_has_no_torch(self):
        plan = tr.ENGINE_REGISTRY['dvitts_nano'].pip_install_plan
        assert plan and all('==' in p for p in plan), plan
        names = {p.split('==')[0].lower() for p in plan}
        assert {'onnxruntime', 'tokenizers', 'numpy', 'soundfile',
                'num2words', 'indic-numtowords'} <= names
        assert not names & {'torch', 'torchaudio', 'llama-cpp-python'}

    def test_its_venv_can_import_the_worker_dispatcher(self):
        """The worker runs gpu_worker from the app root, and core/__init__ imports core.http_pool
        -> requests (review a3a3e08b A1: every other venv has it through torch/transformers,
        this one has neither, so the first Hindi start died)."""
        plan = tr.ENGINE_REGISTRY['dvitts_nano'].pip_install_plan
        assert any(p.lower().startswith('requests==') for p in plan), plan

    def test_its_worker_runs_on_the_cpu(self):
        """run_mode 'cpu': never an eviction candidate for GPU room, no VRAM row, no GPU seen
        (review A3; phonetic_tool and speaker_turns set the same field)."""
        from integrations.service_tools import dvitts_tool as dt
        assert dt._tool.run_mode == 'cpu'

    def test_the_router_runs_it(self):
        """TTSRouter._execute dispatches it like every tool engine (review A4: it answered
        'Unknown engine: dvitts_nano' on /api/voice/speak and phone-call paths)."""
        from unittest.mock import MagicMock
        router = tr.TTSRouter()
        router._call_gpu_engine = MagicMock(return_value={'path': 'x.wav'})
        spec = tr.ENGINE_REGISTRY['dvitts_nano']
        cand = tr.TTSCandidate(engine=spec, location=tr.TTSLocation.LOCAL, device='cpu',
                               estimated_latency_ms=600, quality_score=spec.quality)
        router._execute(cand, 'नमस्ते', 'hi', None, None)
        assert router._call_gpu_engine.call_args.args[:2] == (
            'integrations.service_tools.dvitts_tool', 'dvitts_nano_synthesize')


class TestTheOneLadder:
    @pytest.mark.parametrize('lang', NANO_LANGS)
    def test_nano_first_the_old_ladder_after(self, lang):
        ladder = tr.LANG_ENGINE_PREFERENCE[lang]
        assert ladder[0] == 'dvitts_nano'
        assert 'omnivoice' in ladder[1:] and ladder[-1] == 'espeak'

    @pytest.mark.parametrize('lang', SOUTH)
    def test_tamil_telugu_kannada_malayalam_never_route_to_dvitts(self, lang):
        assert not any(e.startswith('dvitts') for e in tr.LANG_ENGINE_PREFERENCE[lang])
        assert lang not in tr.ENGINE_REGISTRY['dvitts_nano'].languages

    def test_english_routing_is_untouched(self):
        assert not any(e.startswith('dvitts') for e in tr.LANG_ENGINE_PREFERENCE['en'])


class TestTheCatalogRow:
    @pytest.fixture
    def cat(self):
        c = fresh_catalog()
        tr.populate_tts_catalog(c)
        return c

    def test_the_row_carries_the_ladder_as_language_priority(self, cat):
        nano = cat.get('tts-dvitts-nano')
        assert nano is not None
        for lang in NANO_LANGS:
            assert nano.language_priority[lang] == 0

    def test_on_a_gpu_tight_box_hindi_goes_to_nano_with_no_gpu_load(self, cat):
        """Rumi's night (12-03 20:20 IST): 0.96 GB free beside the LLM, Whisper and the face."""
        best = cat.select_best('tts', budget_vram_gb=0.5, budget_ram_gb=8.0,
                               gpu_available=True, language='hi')
        assert best is not None and best.id == 'tts-dvitts-nano'
        assert not best.vram_gb

    @pytest.mark.parametrize('lang', SOUTH)
    def test_tamil_and_its_neighbours_never_select_dvitts(self, cat, lang):
        best = cat.select_best('tts', budget_vram_gb=0.5, budget_ram_gb=8.0,
                               gpu_available=True, language=lang)
        assert best is None or not best.id.startswith('tts-dvitts')


class TestTheWeightsArePinned:
    def test_the_engine_names_its_repo_at_a_fixed_revision(self):
        from integrations.service_tools import dvitts_tool as dt
        assert dt.NANO_REPO == 'prakharkhatri/dvitts-nano'
        assert dt.NANO_REVISION == '64d8dc359770a59ec46cbc1a1d2e19390119330f'

    def test_weights_come_through_model_storage_at_that_revision(self, monkeypatch):
        from integrations.service_tools import dvitts_tool as dt
        # The module, by its full path: the package exports the INSTANCE under the same name.
        from integrations.service_tools.model_storage import model_storage as store
        calls = []

        def fake(tool_name, repo_id, **kw):
            calls.append((tool_name, repo_id, kw.get('revision'), kw.get('allow_patterns')))
            return store.get_tool_dir(tool_name)
        monkeypatch.setattr(store, 'download_hf_model', fake)
        dt.ensure_weights()
        assert len(calls) == 1
        tool, repo, rev, patterns = calls[0]
        assert (tool, repo, rev) == ('dvitts_nano', dt.NANO_REPO, dt.NANO_REVISION)
        assert patterns and not any(p.endswith('.gguf') for p in patterns), \
            'the llama.cpp file is never fetched'


class TestTheRunnerCodeIsChecked:
    """dvitts_onnx.py and frontend.py come from the weights repo and run as code in the worker:
    each must be the file the hub lists at NANO_REVISION (its git blob id) before it runs."""

    @staticmethod
    def _oid(data: bytes) -> str:
        import hashlib
        return hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest()

    def test_the_pinned_ids_are_the_hubs(self):
        from integrations.service_tools import dvitts_tool as dt
        assert dt.RUNNER_OIDS == {
            'dvitts_onnx.py': '71776f5cf344441e658a947bfe5d2e2a4de6a0c3',
            'frontend.py': '40a56b1029c0c3d01facfaa640cdaa6a1c1f8d37',
        }

    def test_untouched_files_are_trusted_a_changed_or_missing_one_is_not(
            self, tmp_path, monkeypatch):
        from integrations.service_tools import dvitts_tool as dt
        files = {'dvitts_onnx.py': b'print("runner")\n', 'frontend.py': b'X = 1\n'}
        for name, data in files.items():
            (tmp_path / name).write_bytes(data)
        monkeypatch.setattr(dt, 'RUNNER_OIDS', {n: self._oid(d) for n, d in files.items()})
        assert dt.runner_trusted(tmp_path) is True
        (tmp_path / 'frontend.py').write_bytes(b'X = 2\n')
        assert dt.runner_trusted(tmp_path) is False
        (tmp_path / 'frontend.py').unlink()
        assert dt.runner_trusted(tmp_path) is False

    def test_an_untrusted_runner_is_never_imported(self, tmp_path, monkeypatch):
        from integrations.service_tools import dvitts_tool as dt
        (tmp_path / 'dvitts_onnx.py').write_bytes(b'raise SystemExit("ran")\n')
        (tmp_path / 'frontend.py').write_bytes(b'\n')
        monkeypatch.setattr(dt, 'ensure_weights', lambda: str(tmp_path))
        with pytest.raises(RuntimeError, match='not the pinned'):
            dt._load()


class TestTheVoiceAndLanguage:
    VOICES = {'ananya': {'lang': 'hi', 'gender': 'female'},
              'arjun': {'lang': 'hi', 'gender': 'male'},
              'sneha': {'lang': 'mr', 'gender': 'female'},
              'aditya': {'lang': 'mr', 'gender': 'male'}}

    @pytest.mark.parametrize('asked, lang, expected', [
        ('arjun', 'hi', 'arjun'),          # a preset is spoken as asked
        (None, 'hi', 'ananya'),            # none: the language's first preset
        ('default', 'mr', 'sneha'),
        ('C:/voices/rumi.wav', 'mr', 'sneha'),   # a recording: this engine does not clone
        ('female, warm', 'hi', 'ananya'),  # a descriptor: not a preset
    ])
    def test_the_preset_spoken(self, asked, lang, expected):
        from integrations.service_tools import dvitts_tool as dt
        assert dt.preset_for(self.VOICES, asked, lang) == expected

    @pytest.mark.parametrize('given, expected', [
        ('mr', 'mr'), ('hi-IN', 'hi'), ('OR', 'or'), ('en', None), ('', None), (None, None),
    ])
    def test_the_language_passed_to_the_runner(self, given, expected):
        """Devanagari text is guessed as Hindi by the runner, so Marathi must be named."""
        from integrations.service_tools import dvitts_tool as dt
        assert dt.runner_language(given) == expected

    def test_a_marathi_line_is_spoken_as_marathi_and_written(self, tmp_path):
        import soundfile as sf

        from integrations.service_tools import dvitts_tool as dt
        heard = []

        class _Runner:
            def say(self, text, voice, lang=None):
                import numpy as np
                heard.append((text, voice, lang))
                return np.zeros(2400, dtype=np.float32), 24000
        out = tmp_path / 'line.wav'
        got = dt._synthesize({'tts': _Runner(), 'voices': self.VOICES},
                             {'text': 'नमस्कार', 'language': 'mr', 'output_path': str(out)})
        assert heard == [('नमस्कार', 'sneha', 'mr')]
        assert got['path'] == str(out) and got['engine'] == 'dvitts_nano'
        assert got['device'] == 'cpu' and got['voice'] == 'sneha'
        assert sf.info(str(out)).samplerate == 24000

    def test_empty_text_or_no_output_path_is_an_error_not_a_crash(self):
        from integrations.service_tools import dvitts_tool as dt
        assert 'error' in dt._synthesize({'tts': None, 'voices': {}}, {'text': ' '})
        assert 'error' in dt._synthesize({'tts': None, 'voices': {}}, {'text': 'hi'})
