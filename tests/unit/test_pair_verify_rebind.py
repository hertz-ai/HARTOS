"""Regression test for /api/social/channels/pair/verify.

Pins two bugs found while testing the iOS WhatsApp QR-pairing flow
(2026-07-20):

1. PairingManager.generate_pairing_code() never persisted the newly
   generated code, so it only existed in the one-off PairingManager
   instance created inside the /pair/generate request handler — any
   later request (a fresh PairingManager instance, per
   integrations/social/api_channels.py's per-request pattern) could
   never see it, so /pair/verify always 400'd "Invalid or expired
   pairing code". Fixed in integrations/channels/security.py by
   calling self._save_state() at the end of generate_pairing_code().

2. verify_pair_code() blind-INSERTed a new UserChannelBinding without
   checking for an existing one, so re-pairing an already-connected
   channel_type+sender_id (token expiry, retry, switching devices —
   all ordinary flows) hit the uq_user_channel_sender unique
   constraint and 500'd "Verification failed". Fixed by find-or-update,
   matching the existing pattern in create_binding() in the same file.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
os.environ['HEVOLVE_DB_PATH'] = ':memory:'

import pytest
from flask import Flask

from integrations.social.models import Base, get_engine
from integrations.social.api import social_bp
from integrations.social.api_channels import channel_user_bp
from integrations.social.rate_limiter import get_limiter


@pytest.fixture
def app():
    test_app = Flask(__name__)
    test_app.config['TESTING'] = True
    test_app.register_blueprint(social_bp)
    test_app.register_blueprint(channel_user_bp)
    engine = get_engine()
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    get_limiter()._buckets.clear()
    yield test_app
    Base.metadata.drop_all(engine)


@pytest.fixture
def client(app):
    return app.test_client()


def _register(client, username='wa_tester'):
    resp = client.post('/api/social/auth/register', json={
        'username': username,
        'password': 'testpass123',
        'display_name': username.title(),
    })
    token = resp.get_json()['data']['api_token']
    return {'Authorization': f'Bearer {token}'}


def _generate_and_verify(client, headers, channel='whatsapp', sender_id=''):
    gen = client.post('/api/social/channels/pair/generate', headers=headers)
    code = gen.get_json()['data']['code']
    return client.post('/api/social/channels/pair/verify', headers=headers, json={
        'code': code, 'channel': channel, 'sender_id': sender_id,
    })


class TestPairVerifyRebind:
    def test_generate_then_verify_succeeds(self, client):
        """Bug 1: a code from /pair/generate must be accepted by the
        very next /pair/verify call (separate request handlers, each
        builds its own PairingManager instance)."""
        headers = _register(client)
        resp = _generate_and_verify(client, headers)
        body = resp.get_json()
        assert resp.status_code == 200, body
        assert body['success'] is True
        assert body['data']['channel_type'] == 'whatsapp'

    def test_repairing_same_channel_does_not_500(self, client):
        """Bug 2: verifying a second pairing code for the same
        (channel_type, sender_id) — e.g. the user reconnecting
        WhatsApp after their token expired — must update the existing
        binding, not hit the unique constraint and 500."""
        headers = _register(client)

        first = _generate_and_verify(client, headers)
        assert first.status_code == 200, first.get_json()

        second = _generate_and_verify(client, headers)
        body = second.get_json()
        assert second.status_code == 200, body
        assert body['success'] is True
        assert body['data']['channel_type'] == 'whatsapp'
        assert body['data']['is_active'] is True

    def test_invalid_code_still_rejected(self, client):
        """Fix shouldn't loosen validation — a bogus code must still 400."""
        headers = _register(client)
        resp = client.post('/api/social/channels/pair/verify', headers=headers, json={
            'code': 'NOPE00-0000', 'channel': 'whatsapp', 'sender_id': '',
        })
        body = resp.get_json()
        assert resp.status_code == 400
        assert body['success'] is False


@pytest.fixture
def own_data_folder(monkeypatch, tmp_path):
    """This test's own data folder: no pairing file from another test."""
    from core import platform_paths
    monkeypatch.setattr(platform_paths, '_cached_data_dir', str(tmp_path / 'data'))


class TestACodeOnAnInstalledDesktop:
    """#290, read on the installed desktop 14 Dec 2026: the default store was
    <install>/agent_data/pairing_data.json.  On Windows that folder is under
    Program Files, where BUILTIN\\Users has read and execute only, and Nunba
    runs non-elevated, so _save_state failed ("Failed to save pairing state")
    and /pair/verify never saw the code /pair/generate made."""

    def test_a_code_is_verified_when_the_install_folder_takes_no_writes(
            self, client, own_data_folder, monkeypatch, tmp_path):
        from integrations.channels import security
        install = tmp_path / 'install'
        install.mkdir()
        # A file where the install's agent_data folder would go: nothing can
        # be saved under it, as on a read-only Program Files folder.
        (install / 'agent_data').write_text('not a folder', encoding='utf-8')
        monkeypatch.setattr(
            security, '__file__',
            str(install / 'integrations' / 'channels' / 'security.py'))
        headers = _register(client)
        resp = _generate_and_verify(client, headers)
        assert resp.status_code == 200, resp.get_json()

    def test_codes_and_pairings_live_in_the_data_folder(self, own_data_folder):
        from core.platform_paths import get_agent_data_dir
        from integrations.channels.security import PairingManager
        code = PairingManager().generate_pairing_code(user_id='u1', prompt_id=0)
        saved = os.path.join(get_agent_data_dir(), 'pairing_data.json')
        assert os.path.exists(saved)
        assert PairingManager().verify_pairing('mobile', 's1', code) is not None

    def test_pairings_saved_in_the_install_folder_before_are_kept(
            self, own_data_folder, monkeypatch, tmp_path):
        """A dev tree that could write its install folder kept its pairings
        there: they are read once from it, so no pairing is lost."""
        import json as _json
        from integrations.channels import security
        install = tmp_path / 'install'
        (install / 'agent_data').mkdir(parents=True)
        old = security.PairedSession(channel='telegram', sender_id='t1',
                                     user_id='u1', prompt_id=0)
        (install / 'agent_data' / 'pairing_data.json').write_text(_json.dumps(
            {'sessions': [old.to_dict()], 'pending_codes': []}), encoding='utf-8')
        monkeypatch.setattr(
            security, '__file__',
            str(install / 'integrations' / 'channels' / 'security.py'))
        assert security.PairingManager().is_paired('telegram', 't1')

    def test_an_unpaired_channel_is_not_paired_again_from_the_old_file(
            self, own_data_folder, monkeypatch, tmp_path):
        """rv_4f30 A-F1: the old file is carried over once.  Unpair a channel,
        delete the data-folder file, start again: the install folder's old
        file must not pair it again."""
        import json as _json
        from core.platform_paths import get_agent_data_dir
        from integrations.channels import security
        install = tmp_path / 'install'
        (install / 'agent_data').mkdir(parents=True)
        old = security.PairedSession(channel='telegram', sender_id='t1',
                                     user_id='u1', prompt_id=0)
        (install / 'agent_data' / 'pairing_data.json').write_text(_json.dumps(
            {'sessions': [old.to_dict()], 'pending_codes': []}), encoding='utf-8')
        monkeypatch.setattr(
            security, '__file__',
            str(install / 'integrations' / 'channels' / 'security.py'))
        first = security.PairingManager()
        assert first.is_paired('telegram', 't1')
        assert first.unpair('telegram', 't1')
        os.remove(os.path.join(get_agent_data_dir(), 'pairing_data.json'))
        assert not security.PairingManager().is_paired('telegram', 't1')
