"""MMS-TTS answers text it cannot speak with an error, not a crash.

RCA 2026-11-29: tts_mms_tts.err held "RuntimeError: The input size 0, plus
negative padding 0 and 0 resulted in a negative output size" (28 Nov and
18 May), and the engine was demoted.  Reproduced with the real
facebook/mms-tts-eng checkpoint in the installed app's python: text with no
character in the voice's alphabet ('नमस्ते', '😊🎉' or '...' to the English
voice) tokenizes to zero ids and VitsModel crashes on it; 'Hello there.' and
Hindi text to the Hindi voice speak.  _synthesize now refuses an empty
tokenization with a non-transient error before running the model.
"""
from __future__ import annotations

import os
import sys
import types

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))

from integrations.service_tools import mms_tts_tool  # noqa: E402


class _Ids:
    def __init__(self, n):
        self.shape = (1, n)


class _Tokenizer:
    is_uroman = False

    def __init__(self, n):
        self.n = n

    def __call__(self, text, return_tensors):
        return {'input_ids': _Ids(self.n), 'attention_mask': _Ids(self.n)}


class _Model:
    called = False

    def __call__(self, **inputs):
        _Model.called = True
        raise RuntimeError('The input size 0, plus negative padding 0 and 0 '
                           'resulted in a negative output size')


def _state(n):
    return types.SimpleNamespace(cache={'eng': (_Tokenizer(n), _Model())}, device='cpu')


def test_text_with_no_speakable_character_is_refused_before_the_model(tmp_path):
    _Model.called = False
    r = mms_tts_tool._synthesize(_state(0), {
        'text': 'नमस्ते', 'language': 'en', 'output_path': str(tmp_path / 'o.wav')})
    assert 'error' in r
    assert r.get('transient') is False
    assert 'eng' in r['error']
    assert _Model.called is False
