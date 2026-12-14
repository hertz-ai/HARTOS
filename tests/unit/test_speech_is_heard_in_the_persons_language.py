"""Which languages a person's speech is heard in (core.user_lang.stt_languages).

Owner 2026-12-05 ~09:55 IST: "we get users preferred lang during onboarding
and agent can very well ask the preferred language and user can very well
override that language to any language mid conversation"; ~10:00: "lets say
wh8sper confidently s3lects q language then that is 4th source"; ~14:30: "the
user can learn any language the language narrower shd not penalise the new
language the user is learning while biased towards the language he already
speaks as well" and "agents shd have control over this (the agent set
preferred language I already mentioned)".  So a window Whisper is unsure of
is decoded in one of: every language the person's current agent saved for
them (the language they speak and any they are learning, under the key the
agent named), their preferred language, and English.  A saved answer that
names no language is skipped.  Whisper's sure guesses are the decode's own
(whisper_tool).
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from core import user_lang  # noqa: E402


class ASavedAnswerNamesItsLanguages(unittest.TestCase):

    def test_names_codes_and_native_names(self):
        cases = {
            'Tamil': ['ta'], 'tamil.': ['ta'], 'தமிழ்': ['ta'], 'ta': ['ta'],
            'ta-IN': ['ta'], 'en-IN': ['en'], 'English (Indian)': ['en'],
            'Chinese (Mandarin)': ['zh'], 'Tamil and English': ['ta', 'en'],
            'Hindi/English': ['hi', 'en'], 'Tamil or English': ['ta', 'en'],
            # Odia's own code is the word 'or' (rv_L2 N1).
            'or': ['or'], 'or-IN': ['or'], 'Odia or English': ['or', 'en'],
        }
        for value, codes in cases.items():
            with self.subTest(value=value):
                self.assertEqual(user_lang.language_codes(value), codes)

    def test_an_answer_that_names_no_language_names_none(self):
        # Flow 8 once saved `true`; a blank the form left; a child's name.
        for value in (True, None, '', 'Okay', '<home_language>', 'Sandhya', 42):
            with self.subTest(value=value):
                self.assertEqual(user_lang.language_codes(value), [])

    def test_a_list_of_answers_names_each_language_once(self):
        self.assertEqual(user_lang.language_codes(['Hindi', 'English', 'Hindi']), ['hi', 'en'])


class TheSetIsThePersonsLanguageAndEnglish(unittest.TestCase):

    # The agent's own definition is stubbed to none: these pin the saved and the
    # preferred language, and must not read the real prompts/ folder (rv_langcode F1).
    def _set(self, store, preferred='en', prompt_id='95568353503'):
        with mock.patch('core.cache_loaders.load_agent_config', lambda pid: None), \
                mock.patch('core.cache_loaders.load_agent_data', lambda store_id: store), \
                mock.patch('core.cache_loaders.person_store_ids', lambda user_id: [], create=True), \
                mock.patch.object(user_lang, '_global_lang', lambda **kw: preferred):
            return user_lang.stt_languages('10202', prompt_id)

    def test_the_agents_saved_language_comes_first(self):
        self.assertEqual(self._set({'home_language': 'Tamil'}), ['ta', 'en'])

    def test_it_is_read_from_the_persons_own_store_for_that_agent(self):
        ids = []
        with mock.patch('core.cache_loaders.load_agent_config', lambda pid: None), \
                mock.patch('core.cache_loaders.load_agent_data',
                           lambda store_id: ids.append(store_id) or {'home_language': 'Tamil'}), \
                mock.patch('core.cache_loaders.person_store_ids', lambda user_id: [], create=True), \
                mock.patch.object(user_lang, '_global_lang', lambda **kw: 'en'):
            user_lang.stt_languages('10202', '95568353503')
        from core.agent_tools import person_store_for
        self.assertEqual(ids, [person_store_for('10202', '95568353503')])

    def test_a_saved_answer_that_names_no_language_falls_to_the_preferred_one(self):
        self.assertEqual(self._set({'home_language': True}, preferred='hi'), ['hi', 'en'])

    def test_no_agent_yet_uses_the_preferred_language(self):
        self.assertEqual(self._set({'home_language': 'Tamil'}, preferred='ta',
                                   prompt_id=None), ['ta', 'en'])

    def test_nothing_chosen_is_english_alone(self):
        # Right after a reset: no home_language, and the language file's 'en'.
        self.assertEqual(self._set(None), ['en'])

    def test_english_is_always_in_the_set_and_never_twice(self):
        self.assertEqual(self._set({'home_language': 'Tamil and English'}), ['ta', 'en'])
        self.assertEqual(self._set({'home_language': 'English'}), ['en'])

    def test_a_language_the_person_is_learning_is_heard_beside_the_one_they_speak(self):
        self.assertEqual(self._set({'home_language': 'Tamil', 'learning_language': 'French'}),
                         ['ta', 'fr', 'en'])

    def test_the_language_they_speak_stays_when_the_agent_saved_only_the_one_they_learn(self):
        self.assertEqual(self._set({'target_language': 'French'}, preferred='ta'),
                         ['fr', 'ta', 'en'])

    def test_the_agent_names_the_key(self):
        self.assertEqual(self._set({'language_to_learn': 'Spanish', 'preferred_lang': 'hi'}),
                         ['es', 'hi', 'en'])

    def test_a_language_saved_inside_an_object_counts(self):
        # The speech agent saved its answers as one object.
        self.assertEqual(self._set({'profile': {'name': 'x', 'home_language': 'Tamil'}}),
                         ['ta', 'en'])

    def test_a_language_key_that_holds_no_language_is_skipped(self):
        self.assertEqual(self._set({'language_level': 'beginner'}, preferred='hi'), ['hi', 'en'])

    def test_a_store_that_cannot_be_read_falls_to_the_preferred_language(self):
        def broken(store_id):
            raise OSError('locked')

        with mock.patch('core.cache_loaders.load_agent_config', lambda pid: None), \
                mock.patch('core.cache_loaders.load_agent_data', broken), \
                mock.patch('core.cache_loaders.person_store_ids', lambda user_id: [], create=True), \
                mock.patch.object(user_lang, '_global_lang', lambda **kw: 'ta'):
            self.assertEqual(user_lang.stt_languages('10202', '95568353503'), ['ta', 'en'])


class AnAgentsStatedLanguageIsHeard(unittest.TestCase):
    """Owner 2026-12-08 ~20:05 IST, "an agent's stated language counts": a
    language the agent's own definition names is heard in, after the languages
    it saved for the person and before the device's.  Rumi's fields below are
    the installed prompts/368.json's, word for word (desktop session 10202_368,
    where 104 of 239 Tamil guesses were decoded as English).  The definition is
    read through core.cache_loaders.load_agent_config; the device's language is
    _global_lang's."""

    RUMI = {
        'name': 'Rumi',
        'goal': ('To be a cute, friendly Tamil-speaking companion for a young child, '
                 'listening warmly and answering with kind, playful, short sentences.'),
        'personality': {'identity': ('A gentle Tamil-speaking companion who makes every '
                                     'child feel safe and heard.')},
        'personas': [{'name': 'GentleFriend',
                      'description': ('A warm, Tamil-speaking companion who listens to '
                                      'children and replies with 2-3 short, simple, kind, '
                                      'and playful sentences.')}],
    }

    def _set(self, agent, saved=None, device='en', prompt_id='368'):
        asked = []

        def definition(pid):
            asked.append(pid)
            return agent

        with mock.patch('core.cache_loaders.load_agent_config', definition), \
                mock.patch('core.cache_loaders.load_agent_data', lambda store_id: saved), \
                mock.patch('core.cache_loaders.person_store_ids', lambda user_id: [], create=True), \
                mock.patch.object(user_lang, '_global_lang', lambda **kw: device):
            heard = user_lang.stt_languages('10202', prompt_id)
        return heard, asked

    def test_rumi_a_tamil_speaking_companion_is_heard_in_tamil(self):
        heard, asked = self._set(self.RUMI)
        self.assertEqual(heard, ['ta', 'en'])
        self.assertEqual(asked, ['368'])

    def test_it_comes_after_the_saved_languages_and_before_the_devices(self):
        heard, _ = self._set(self.RUMI, saved={'home_language': 'Hindi'}, device='fr')
        self.assertEqual(heard, ['hi', 'ta', 'fr', 'en'])

    def test_a_language_key_on_the_definition_counts(self):
        heard, _ = self._set({'name': 'Kutty', 'language': 'Malayalam'})
        self.assertEqual(heard, ['ml', 'en'])

    def test_a_native_name_counts(self):
        heard, _ = self._set({'name': 'Kutty', 'personality': {'identity': 'தமிழ் பேசும் தோழி'}})
        self.assertEqual(heard, ['ta', 'en'])

    def test_a_word_that_is_only_a_language_code_is_not_a_language(self):
        # 'hi', 'it', 'as', 'is', 'or', 'my', 'he' and 'id' are language codes,
        # also before a hyphen (rv_langc N1).
        heard, _ = self._set({'name': 'Kutty', 'goal': 'Say hi to it as it is, or my way.',
                              'personality': {'identity': 'He gives a hi-five to my-friend; '
                                                          'his id is safe.'}})
        self.assertEqual(heard, ['en'])

    def test_the_flows_are_the_tasks_not_the_agent(self):
        heard, _ = self._set({'name': 'Kutty', 'flows': [{'sub_goal': 'Speak Tamil with the child'}]})
        self.assertEqual(heard, ['en'])

    def test_a_malformed_definition_keeps_the_saved_languages(self):
        # rv_langc N3: load_agent_config returns any dict.
        heard, _ = self._set({'goal': 5, 'personality': 'Tamil', 'personas': 'Tamil'},
                             saved={'home_language': 'Hindi'})
        self.assertEqual(heard, ['hi', 'en'])

    def test_no_agent_reads_no_definition(self):
        heard, asked = self._set(self.RUMI, prompt_id=None)
        self.assertEqual(heard, ['en'])
        self.assertEqual(asked, [])


class TheLanguagesFollowThePersonAcrossTheirAgents(unittest.TestCase):
    """Owner 2026-12-11 ~00:20 IST: "it's not a special feature ony for speech
    herapy agent ... nothing is hardcoded to any agent", and "it's a requirement
    for the engine to detect language ... why are we leaving that on the table
    and saying english only".  Live, installed build #41, 00:21 IST: the owner
    (10202) spoke one Tamil sentence to agent 365.  Whisper guessed 'ta' 0.42
    over the whole utterance, the set for 10202 in 365 was ['en'] (the Tamil
    two of their other agents saved for them sits in those agents' stores), so
    the sentence was decoded in English (0.03) and nothing reached the agent.
    A language any of a person's own agents saved for them is one they speak or
    learn: it is heard in every agent of theirs (preferences cascade, owner
    2026-12-06), after the current agent's and before the stated and the
    device's.  RED on 4d40fd2d9: only the current agent's store is read."""

    def _heard(self, stores, prompt_id='365', device='en'):
        loaded = []

        def load(store_id):
            loaded.append(store_id)
            return stores.get(store_id)

        with mock.patch('core.cache_loaders.load_agent_config', lambda pid: None), \
                mock.patch('core.cache_loaders.load_agent_data', load), \
                mock.patch('core.cache_loaders.person_store_ids',
                           lambda user_id: sorted(stores), create=True), \
                mock.patch.object(user_lang, '_global_lang', lambda **kw: device):
            return user_lang.stt_languages('10202', prompt_id), loaded

    def test_a_language_another_of_the_persons_agents_saved_is_heard_here(self):
        heard, _ = self._heard({'10202_355': {'home_language': 'Tamil'}})
        self.assertEqual(heard, ['ta', 'en'])

    def test_the_current_agents_languages_come_first(self):
        heard, _ = self._heard({'10202_365': {'learning_language': 'French'},
                                '10202_355': {'home_language': 'Tamil'}})
        self.assertEqual(heard, ['fr', 'ta', 'en'])

    def test_the_current_agents_store_is_read_once(self):
        _, loaded = self._heard({'10202_365': {'learning_language': 'French'},
                                 '10202_355': {'home_language': 'Tamil'}})
        self.assertEqual(sorted(loaded), ['10202_355', '10202_365'])

    def test_no_current_agent_still_hears_the_persons_saved_languages(self):
        heard, _ = self._heard({'10202_355': {'home_language': 'Tamil'}}, prompt_id=None)
        self.assertEqual(heard, ['ta', 'en'])

    def test_one_store_that_cannot_be_read_keeps_the_others(self):
        def load(store_id):
            if store_id == '10202_355':
                raise OSError('locked')
            return {'home_language': 'Hindi'}

        with mock.patch('core.cache_loaders.load_agent_config', lambda pid: None), \
                mock.patch('core.cache_loaders.load_agent_data', load), \
                mock.patch('core.cache_loaders.person_store_ids',
                           lambda user_id: ['10202_355', '10202_9'], create=True), \
                mock.patch.object(user_lang, '_global_lang', lambda **kw: 'en'):
            self.assertEqual(user_lang.stt_languages('10202', '365'), ['hi', 'en'])

    def test_a_current_agent_whose_store_cannot_be_named_keeps_the_rest(self):
        """Post-commit review of 792cb8b73: the store-id lookup had moved out
        of the try, so a failure there raised out of a function that says it
        never raises, and the caller then narrowed to nothing at all.  The
        person's other agents' languages and the device's still apply."""
        def unnamed(user_id, prompt_id):
            raise RuntimeError('no store id')

        with mock.patch('core.cache_loaders.load_agent_config', lambda pid: None),                 mock.patch('core.cache_loaders.load_agent_data',
                           lambda store_id: {'home_language': 'Tamil'}),                 mock.patch('core.cache_loaders.person_store_ids',
                           lambda user_id: ['10202_355'], create=True),                 mock.patch('core.agent_tools.person_store_for', unnamed),                 mock.patch.object(user_lang, '_global_lang', lambda **kw: 'hi'):
            self.assertEqual(user_lang.stt_languages('10202', '365'), ['ta', 'hi', 'en'])


class OnePersonsStoresAreListedAndNobodyElses(unittest.TestCase):
    """core.cache_loaders.person_store_ids: the ids of the stores this person's
    agents keep for them, "<user>_<agent>", read from the folder's file names.
    Memory is sealed per account: 1020 and 102025 are other people, and a file
    with more parts is not a person's store for one agent."""

    def test_only_this_persons_own_agent_stores_are_listed(self):
        import tempfile
        from core import cache_loaders
        names = ('10202_355_agent_data.json', '10202_95530004763_agent_data.json',
                 '1020_7_agent_data.json', '102025_3_agent_data.json',
                 '10202_agent_data.json', '10202_355_extra_agent_data.json',
                 '355_agent_data.json', '10202_355_ledger.json')
        folder = tempfile.mkdtemp()

        def tidy():
            for name in names:
                os.remove(os.path.join(folder, name))
            os.rmdir(folder)

        for name in names:
            open(os.path.join(folder, name), 'w').close()
        self.addCleanup(tidy)
        with mock.patch.object(cache_loaders, 'AGENT_DATA_DIR', folder):
            self.assertEqual(sorted(cache_loaders.person_store_ids('10202')),
                             ['10202_355', '10202_95530004763'])
            self.assertEqual(cache_loaders.person_store_ids('1020'), ['1020_7'])

    def test_an_unsafe_or_empty_user_lists_nothing(self):
        from core import cache_loaders
        for user in ('', None, '../x', '*', '10202*'):
            with self.subTest(user=user):
                self.assertEqual(cache_loaders.person_store_ids(user), [])

    def test_reading_a_store_is_not_an_info_line(self):
        """Live on the installed build 2026-12-11 09:31-09:33 IST, after
        792cb8b73: each speech decode reads every store the person has (35),
        and each read wrote 'Restored agent_data ...' at INFO: 280 lines for
        8 decodes, against 67 in the whole of the day before.  A read is not
        an event worth a line each time; it stays at DEBUG."""
        import json
        import tempfile
        from core import cache_loaders
        folder = tempfile.mkdtemp()
        try:
            for name, body in (('10202_7_agent_data.json', {'data': {'home_language': 'Tamil'}}),
                               ('10202_8_agent_data.json', {'home_language': 'Hindi'})):
                with open(os.path.join(folder, name), 'w', encoding='utf-8') as f:
                    json.dump(body, f)
            with mock.patch.object(cache_loaders, 'AGENT_DATA_DIR', folder),                     mock.patch('security.crypto.decrypt_json_file',
                               side_effect=ImportError('plain files in this test')):
                with self.assertNoLogs(cache_loaders.logger, level='INFO'):
                    self.assertEqual(cache_loaders.load_agent_data('10202_7'),
                                     {'home_language': 'Tamil'})
                    self.assertEqual(cache_loaders.load_agent_data('10202_8'),
                                     {'home_language': 'Hindi'})
        finally:
            # by hand: this venv's shutil.rmtree raises on its own arguments
            for name in os.listdir(folder):
                os.remove(os.path.join(folder, name))
            os.rmdir(folder)

    def test_a_missing_folder_lists_nothing(self):
        from core import cache_loaders
        with mock.patch.object(cache_loaders, 'AGENT_DATA_DIR',
                               os.path.join(os.path.dirname(__file__), 'no_such_folder')):
            self.assertEqual(cache_loaders.person_store_ids('10202'), [])


if __name__ == '__main__':
    unittest.main()
