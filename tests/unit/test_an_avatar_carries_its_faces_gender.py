"""An avatar carries its face's gender, read through the one avatar lookup (#128).

Owner 2026-12-03 ~20:40 IST: "also avatar upload shd understand the gender from the face
recognition we have".  That evening Rumi (a woman's face) spoke in a man's voice.  Nunba's
/upload/image asks the image model once whether the face is a man's or a woman's and stores the
answer on the avatar row (teacher_avatar.gender: 'female', 'male' or NULL).  Here, HARTOS's side:
- lookup_avatar, the one lookup a video and a spoken reply share, returns it as 'gender' (None
  when the row has none: central's rows, an avatar still being described, a face the model could
  not tell);
- Generate_video posts the avatar's gender where it posted the literal 'male', and 'male' when
  there is none (exactly as before);
- the video service takes the gender it is sent, and its own default ('male' when absent) is
  untouched;
- forget(avatar_id) drops that avatar's remembered lookups, so a gender that lands after the
  upload is heard on the next reply, not ten minutes later (LOOKUP_TTL_S).
Reviewed: a9bb389f (APPROVE-WITH-CHANGES); boundary agreed with hevolve-66e6 (the voice chosen by
gender is the TTS lane's; None means "no preference", never 'male').
"""
from unittest.mock import patch

import pytest

from core import teacher_avatar as ta
from tests.unit.test_teacher_avatar import _fake_db, _posted_body

DB = 'http://db.test'


@pytest.fixture(autouse=True)
def _fresh_lookups(monkeypatch):
    monkeypatch.setattr(ta, '_lookups', {})


class TestTheLookupCarriesIt:
    @pytest.mark.parametrize('stored, expected', [
        ('female', 'female'),
        ('male', 'male'),
        (' Female ', 'female'),
    ])
    def test_a_described_face(self, stored, expected):
        fake, _ = _fake_db(image={'image_url': 'u', 'voice_id': None, 'gender': stored})
        with patch.object(ta, 'pooled_get', fake):
            assert ta.lookup_avatar(5, DB)['gender'] == expected

    @pytest.mark.parametrize('row', [
        {'image_url': 'u', 'voice_id': None},                    # central: no such column
        {'image_url': 'u', 'voice_id': None, 'gender': None},    # still being described
        {'image_url': 'u', 'voice_id': None, 'gender': 'unsure'},
        {'image_url': 'u', 'voice_id': None, 'gender': 7},
    ])
    def test_no_known_gender_is_none_never_male(self, row):
        fake, _ = _fake_db(image=row)
        with patch.object(ta, 'pooled_get', fake):
            assert ta.lookup_avatar(5, DB)['gender'] is None

    def test_a_failed_lookup_has_no_gender(self):
        fake, _ = _fake_db(image_exc=ConnectionError('down'))
        with patch.object(ta, 'pooled_get', fake):
            assert ta.lookup_avatar(5, DB)['gender'] is None


class TestTheVideoRequestCarriesIt:
    def test_generate_video_posts_the_avatars_gender(self):
        fake, _ = _fake_db(image={'image_url': 'http://img/a.png', 'voice_id': None,
                                  'gender': 'female'})
        assert _posted_body(fake, realtime=True)['gender'] == 'female'

    def test_generate_video_posts_male_when_the_avatar_has_none(self):
        fake, _ = _fake_db(image={'image_url': 'http://img/a.png', 'voice_id': None})
        assert _posted_body(fake, realtime=True)['gender'] == 'male'

    @pytest.mark.parametrize('data, expected', [
        ({'gender': 'female'}, 'female'),
        ({}, 'male'),
    ])
    def test_the_video_service_takes_the_gender_it_is_sent(self, data, expected):
        """Generate_video never sends None (it sends the avatar's gender or 'male'), so the video
        service's own default is untouched (review a3a3e08b B1: a second copy of the default)."""
        from integrations.agent_engine.video_orchestrator import VideoGenRequest
        assert VideoGenRequest(dict(data, text='hi', user_id='u1')).gender == expected


class TestALateGenderIsHeardNextReply:
    def _lookup(self, fake, avatar_id):
        with patch.object(ta, 'pooled_get', fake), \
                patch('core.config_cache.get_db_url', return_value=DB), \
                patch('core.config_cache.get_central_db_url', return_value=''):
            return ta.lookup_avatar(avatar_id)

    def test_forget_drops_only_that_avatars_remembered_lookup(self):
        rows = {5: {'image_url': 'u5', 'voice_id': None},
                6: {'image_url': 'u6', 'voice_id': None}}
        calls = []

        class _R:
            def __init__(self, body):
                self._b = body

            def json(self):
                return self._b

        def fake(url, *a, **k):
            calls.append(url)
            return _R(dict(rows[int(url.rsplit('/', 1)[1])]))

        assert self._lookup(fake, 5)['gender'] is None
        assert self._lookup(fake, 6)['gender'] is None
        rows[5]['gender'] = 'female'            # the description landed after the upload
        ta.forget(5)
        assert self._lookup(fake, 5)['gender'] == 'female'
        self._lookup(fake, 6)
        assert calls == [f'{DB}/get_image_by_id/5', f'{DB}/get_image_by_id/6',
                         f'{DB}/get_image_by_id/5'], 'avatar 6 is still answered from memory'

    def test_forget_never_raises(self):
        ta.forget(None)
        ta.forget('not-a-number')
        ta.forget(123456)
