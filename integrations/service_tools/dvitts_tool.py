"""
DviTTS-Nano: realtime speech on the CPU for Hindi, Marathi, Bengali, Punjabi, Gujarati and Odia.

Owner 2026-12-03 ~20:30 IST: "https://huggingface.co/prakharkhatri/IndiCodec-Lite add this engline
for realtime speech in these languages ...".  IndiCodec-Lite is a speech codec; the text-to-speech
built on it is the same author's DviTTS.  DviTTS-Nano is its ONNX build (110M stage 1, a one-step
MeanFlow and the IndiCodec-Lite decoder) on ONNX Runtime's CPU provider: no torch and no GPU, so a
reply never waits for video memory.  It speaks English plus hi, mr, bn, pa, gu, or (not ta, te,
kn, ml); the router sends it only the six Indian languages (tts_router.LANG_ENGINE_PREFERENCE).
Voices: 18 named presets (voices/index.json: id -> lang, gender); it does not clone.  Full
DviTTS (GPU, cloning) is a later change (design_127_dvitts.md).

Licences (read 2026-12-03): model and runner Apache-2.0; AudioSeal watermark, Silero VAD and the
indic-numtowords data MIT (THIRD_PARTY_LICENSES in the repo); the preset voices are speakers from
Rasa and IndicVoices-R (AI4Bharat) and LibriTTS-R, CC BY 4.0, credited in HARTOS's NOTICE.  Every
line carries the AudioSeal watermark the model ships with.

Weights: model_storage.download_hf_model into this tool's own model directory at NANO_REVISION,
never the hub cache, and only the files the CPU runner reads (not the 151 MB llama.cpp stage 1).
The runner (dvitts_onnx.py and its frontend.py) is part of that repo and runs as code in the
worker, so each is checked against the git blob id the hub lists at NANO_REVISION first.

Runs: a ToolWorker subprocess on the engine's own venv (install_target 'venv'; exact pins in
tts_router.ENGINE_REGISTRY['dvitts_nano'].pip_install_plan).

Public API (parent):  dvitts_nano_synthesize(text, language, voice, output_path) -> JSON
Worker entry (dispatcher):  python -m integrations.service_tools.gpu_worker \\
    integrations.service_tools.dvitts_tool
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import os
import sys
from pathlib import Path
from typing import Optional

from integrations.service_tools.gpu_worker import ToolWorker

logger = logging.getLogger(__name__)

TOOL_NAME = 'dvitts_nano'
NANO_REPO = 'prakharkhatri/dvitts-nano'
NANO_REVISION = '64d8dc359770a59ec46cbc1a1d2e19390119330f'
#: What the CPU runner reads at NANO_REVISION (config.json 'files': s1, mf, dec / dec_x86, wm,
#: vad), its front end's data, the presets, and the licences that travel with them.
NANO_FILES = (
    'dvitts_onnx.py', 'frontend.py', 'frontend_numwords.json', 'text_map.json',
    'tokenizer.json', 'config.json', 'consts.npz', 'manifest.json',
    's1_q8e4.onnx', 'mf_q4_a4.onnx', 'dec_lite_fp32.onnx', 'dec_lite_i8.onnx',
    'wm_q8.onnx', 'silero_vad.onnx', 'voices/*', 'LICENSE', 'THIRD_PARTY_LICENSES',
)
#: Git blob ids the hub lists for the two files run as code (tree API at NANO_REVISION).
RUNNER_OIDS = {
    'dvitts_onnx.py': '71776f5cf344441e658a947bfe5d2e2a4de6a0c3',
    'frontend.py': '40a56b1029c0c3d01facfaa640cdaa6a1c1f8d37',
}
SAMPLE_RATE = 24000
#: The Indian languages it speaks; the runner guesses a language from the script when it is
#: not named, and Devanagari reads as Hindi, so Marathi must always be named.
LANGUAGES = ('hi', 'mr', 'bn', 'pa', 'gu', 'or')
#: ONNX Runtime threads: half the cores, the share the local LLM server takes beside a GPU
#: (llamacpp_manager's rule), never a fixed machine number.
THREADS = max(1, (os.cpu_count() or 4) // 2)


def ensure_weights() -> Optional[str]:
    """This engine's files at NANO_REVISION in its own model directory; the directory, or None
    when they could not be had.  model_storage skips a download it already finished."""
    from integrations.service_tools.model_storage import model_storage
    got = model_storage.download_hf_model(TOOL_NAME, NANO_REPO, revision=NANO_REVISION,
                                          allow_patterns=list(NANO_FILES))
    return str(got) if got else None


def runner_trusted(root) -> bool:
    """True when each file run as code is the one the hub lists at NANO_REVISION."""
    for name, oid in RUNNER_OIDS.items():
        try:
            data = Path(root, name).read_bytes()
        except OSError:
            return False
        if hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest() != oid:
            return False
    return True


def runner_language(language: Optional[str]) -> Optional[str]:
    """The language named to the runner: one of LANGUAGES ('hi-IN' -> 'hi'), else None (the
    runner reads the script)."""
    code = (language or '').strip().lower().split('-')[0].split('_')[0]
    return code if code in LANGUAGES else None


def preset_for(voices: dict, voice: Optional[str], language: Optional[str]) -> Optional[str]:
    """The preset spoken: ``voice`` when it names one; else the language's first preset in
    voices/index.json; else the first preset.  A recording or a description is not a preset:
    this engine does not clone or design voices."""
    if voice and voice in voices:
        return voice
    for vid, meta in voices.items():
        if language and isinstance(meta, dict) and meta.get('lang') == language:
            return vid
    return next(iter(voices), None)


def _voice_index(root) -> dict:
    """voices/index.json as {id: {'lang', 'gender', ...}}, in its own order; the .npz names
    when there is no index."""
    try:
        index = json.loads(Path(root, 'voices', 'index.json').read_text(encoding='utf-8'))
        if isinstance(index, dict) and index:
            return index
    except (OSError, ValueError) as e:
        logger.debug('voices/index.json not read, listing the .npz presets: %s', e)
    return {p.stem: {} for p in sorted(Path(root, 'voices').glob('*.npz'))}


# ─── Worker side (runs in the engine's venv) ───────────────────────────

def _load():
    root = ensure_weights()
    if not root:
        raise RuntimeError(f'{NANO_REPO}@{NANO_REVISION[:7]} could not be fetched')
    if not runner_trusted(root):
        raise RuntimeError(f'the runner files in {root} are not the pinned {NANO_REVISION[:7]} '
                           f'ones; not run')
    spec = importlib.util.spec_from_file_location('dvitts_onnx', os.path.join(root, 'dvitts_onnx.py'))
    runner = importlib.util.module_from_spec(spec)
    sys.modules['dvitts_onnx'] = runner
    spec.loader.exec_module(runner)   # it puts its own directory first, for frontend.py
    return {'tts': runner.DviTTS(root, threads=THREADS, laptop=False),
            'voices': _voice_index(root)}


def _synthesize(state, req: dict) -> dict:
    text = (req.get('text') or '').strip()
    if not text:
        return {'error': 'Text is required'}
    output_path = req.get('output_path')
    if not output_path:
        return {'error': 'output_path is required'}
    import numpy as np
    import soundfile as sf
    lang = runner_language(req.get('language'))
    voice = preset_for(state['voices'], req.get('voice'), lang)
    audio, sr = state['tts'].say(text, voice, lang=lang)
    audio = np.asarray(audio, dtype=np.float32).reshape(-1)
    sf.write(output_path, audio, sr)
    return {'path': output_path, 'duration': round(len(audio) / sr, 2), 'sample_rate': sr,
            'engine': TOOL_NAME, 'device': 'cpu', 'language': lang or req.get('language'),
            'voice': voice}


# ─── Parent side ───────────────────────────────────────────────────────

_tool = ToolWorker(
    tool_name=TOOL_NAME,
    tool_module='integrations.service_tools.dvitts_tool',
    vram_budget='',
    output_subdir='dvitts_nano/output',
    engine=TOOL_NAME,
    startup_timeout=300.0,          # setup fetches the weights first; this covers a load
    request_timeout=120.0,
)
# CPU only: never an eviction candidate for GPU room, no VRAM row, no GPU in the worker
# (the field phonetic_tool and speaker_turns set the same way).
_tool.run_mode = 'cpu'


def dvitts_nano_synthesize(text: str, language: str = 'hi', voice: Optional[str] = None,
                           output_path: Optional[str] = None) -> str:
    """Speak ``text`` with DviTTS-Nano on the CPU.  ``voice``: a preset id (voices/index.json);
    anything else speaks the language's first preset."""
    return _tool.synthesize(text=text, language=language, voice=voice,
                            output_path=output_path, default_sample_rate=SAMPLE_RATE)

# No `if __name__ == '__main__':` block: gpu_worker's dispatcher imports this module and calls
# _load / _synthesize.
