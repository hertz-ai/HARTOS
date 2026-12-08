"""An agent's default voice follows its avatar's gender (#123, #192).

Owner, 12-08: "the gender selection controlled by agent for live conversation" and
"the agent avatar and audio signature controlling the voice signature by default".
Einstein spoke with a female voice: the chat reply never passed the avatar's gender
(core/teacher_avatar.lookup_avatar 'gender', #128) to the engine.

The gender is engine-agnostic, so the reply passes it on with the line, and each engine's
tool picks its own preset for it, as dvitts_tool.preset_for picks from its own voice index.
Kokoro's preset ids carry the gender (af_ female, am_ male).  A recorded voice (the agent's
audio signature) still goes to the cloner first, and an unknown gender passes nothing.
"""
import os
import shutil
import sys
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..'))

from tests.unit.module_swap import swap_modules  # noqa: E402

from integrations.channels.media import tts_text_normalizer as tn  # noqa: E402


class _InlineExecutor:
    def submit(self, fn, *args, **kwargs):
        fn(*args, **kwargs)


class TheReplyPassesTheAvatarsGender(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.default = os.path.join(self.tmp, 'default_reply.wav')
        with open(self.default, 'wb') as fh:
            fh.write(b'RIFF')

    def _speak(self, gender, voice=None):
        import hart_intelligence_entry as hie
        calls = []

        def _synthesize_text(text, language='en', **kwargs):
            calls.append(kwargs)
            return self.default

        engine_mod = types.ModuleType('tts.tts_engine')
        engine_mod.get_tts_engine = lambda: types.SimpleNamespace(backend_name='fake-engine')
        engine_mod.synthesize_text = _synthesize_text
        pkg = types.ModuleType('tts')
        pkg.tts_engine = engine_mod
        avatar = {'image_url': None, 'voice_id': None, 'audio_sample_url': None,
                  'openvoice': False, 'gender': gender}
        with swap_modules({'tts': pkg, 'tts.tts_engine': engine_mod}), \
                patch.object(hie, '_tts_executor', _InlineExecutor()), \
                patch.object(tn, 'normalize_for_tts', MagicMock(side_effect=lambda t, *a, **k: t)), \
                patch('core.teacher_avatar.voice_reference', return_value=voice), \
                patch('core.teacher_avatar.lookup_avatar', return_value=avatar), \
                patch.object(hie, '_speak_in_voice', return_value=None), \
                patch.object(hie, 'publish_async', lambda topic, payload: None), \
                patch.object(hie, '_offer_voice_clone_setup', lambda lang: None):
            hie._tts_synthesize_and_publish('Hello there, friend.', 'user-1', 'req-1',
                                            language='en', avatar_id=7, realtime=True)
        return calls

    def test_a_male_avatar_is_spoken_as_male(self):
        calls = self._speak('male')
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].get('voice_gender'), 'male')

    def test_a_female_avatar_is_spoken_as_female(self):
        self.assertEqual(self._speak('female')[0].get('voice_gender'), 'female')

    def test_an_unknown_gender_passes_nothing(self):
        """None is never guessed as 'male' (design_123 C): the call stays as it was."""
        self.assertNotIn('voice_gender', self._speak(None)[0])


class KokoroSaysTheGenderWithItsOwnPreset(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _said_with(self, male_voice='am_adam', **req):
        import numpy as np
        from integrations.service_tools import kokoro_tool
        used = []

        def _pipeline(text, voice=None, speed=1.0):
            used.append(voice)
            yield None, None, np.zeros(240, dtype=np.float32)

        out = kokoro_tool._synthesize(
            {'pipeline': _pipeline, 'device': 'cpu', 'male_voice': male_voice},
            dict(text='Hello.', output_path=os.path.join(self.tmp, 'k.wav'), **req))
        self.assertNotIn('error', out)
        self.assertEqual(out.get('voice'), used[0])
        return used[0]

    def _loaded(self, load_voice):
        """kokoro_tool._load with a stand-in KPipeline (no kokoro package, no torch, no
        download)."""
        from integrations.service_tools import kokoro_tool
        fake = types.ModuleType('kokoro')
        fake.KPipeline = lambda lang_code, device: types.SimpleNamespace(load_voice=load_voice)
        with patch('integrations.channels.media.tts_router.gpu_preferred_device',
                   return_value='cpu'), \
                swap_modules({'kokoro': fake, 'torch': types.ModuleType('torch')}):
            return kokoro_tool._load()

    def test_male_gets_a_male_preset(self):
        self.assertTrue(self._said_with(voice_gender='male').startswith('am_'))

    def test_the_male_preset_is_fetched_at_the_warm_up(self):
        from integrations.service_tools import kokoro_tool
        asked = []
        model = self._loaded(asked.append)
        self.assertEqual(asked, [kokoro_tool._MALE_VOICE])
        self.assertEqual(model['male_voice'], kokoro_tool._MALE_VOICE)

    def test_a_male_avatar_with_no_cached_male_preset_speaks_in_the_default_voice(self):
        """Offline and not cached (rv_f37): the warm-up does not fail, and the male line
        is spoken in the default voice with no error, so nothing counts against kokoro."""
        from huggingface_hub.utils import LocalEntryNotFoundError
        from integrations.service_tools import kokoro_tool

        def _offline(voice):
            raise LocalEntryNotFoundError('offline and not in the cache')

        model = self._loaded(_offline)
        self.assertIsNone(model['male_voice'])
        self.assertEqual(self._said_with(male_voice=model['male_voice'], voice_gender='male'),
                         kokoro_tool._DEFAULT_VOICE)

    def test_female_and_unknown_keep_the_default(self):
        from integrations.service_tools import kokoro_tool
        self.assertEqual(self._said_with(voice_gender='female'), kokoro_tool._DEFAULT_VOICE)
        self.assertEqual(self._said_with(), kokoro_tool._DEFAULT_VOICE)

    def test_a_named_voice_wins(self):
        self.assertEqual(self._said_with(voice='bf_emma', voice_gender='male'), 'bf_emma')

    def test_the_gender_reaches_the_worker(self):
        from integrations.service_tools import kokoro_tool
        with patch.object(kokoro_tool._tool, 'synthesize', return_value='{}') as synth:
            kokoro_tool.kokoro_synthesize('Hello.', voice_gender='male')
        self.assertEqual((synth.call_args.kwargs.get('extra_request') or {}).get('voice_gender'),
                         'male')

    def test_no_gender_sends_no_extra(self):
        from integrations.service_tools import kokoro_tool
        with patch.object(kokoro_tool._tool, 'synthesize', return_value='{}') as synth:
            kokoro_tool.kokoro_synthesize('Hello.')
        self.assertIsNone(synth.call_args.kwargs.get('extra_request'))


if __name__ == '__main__':
    unittest.main()
