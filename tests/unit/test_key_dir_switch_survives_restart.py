"""A key dir switch_key_dir moved to is where the next boot starts.

Measured 2026-12-22: the desktop booted on data/ (3b7d21a0), a seed said it
holds the node's id under the agent_data/ key, the node switched 3 minutes in
-- and on every restart again, so a phone that met it under the agent_data/
key took it for a stranger for the first minutes of each run.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..'))

import security.node_integrity as ni  # noqa: E402


def _keys(d):
    os.makedirs(d, exist_ok=True)
    for name in (ni._PRIVATE_KEY_FILE, ni._PUBLIC_KEY_FILE):
        with open(os.path.join(d, name), 'w') as f:
            f.write('k')


@pytest.fixture
def machine(tmp_path, monkeypatch):
    import core.platform_paths as pp
    root = tmp_path / 'Nunba'
    data, agent = str(root / 'data'), str(root / 'agent_data')
    _keys(data)
    _keys(agent)
    monkeypatch.setattr(pp, 'get_identity_data_dir', lambda: str(root))
    monkeypatch.delenv('HEVOLVE_KEY_DIR', raising=False)
    monkeypatch.setenv('HEVOLVE_DB_PATH', os.path.join(data, 'hevolve.db'))
    monkeypatch.setattr(ni, '_KEY_DIR', data)
    monkeypatch.setattr(ni, '_key_dir_override', None)
    monkeypatch.setattr(ni, '_private_key', None)
    monkeypatch.setattr(ni, '_public_key', None)
    monkeypatch.setattr(ni, 'identity_state', None)
    return root, data, agent


def test_a_fresh_machine_still_boots_on_the_db_dir(machine):
    _, data, _ = machine
    assert ni._resolve_key_dir() == data


def test_the_switched_dir_is_where_the_next_boot_starts(machine):
    _, _, agent = machine
    ni.switch_key_dir(agent)
    ni._key_dir_override = None  # a new process: nothing in memory
    assert ni._resolve_key_dir() == os.path.abspath(agent)
    assert ni.resolve_key_dir() == os.path.abspath(agent)


def test_a_recorded_dir_without_keys_is_not_taken(machine, caplog):
    _, data, agent = machine
    ni.switch_key_dir(agent)
    ni._key_dir_override = None
    os.remove(os.path.join(agent, ni._PRIVATE_KEY_FILE))
    assert ni._resolve_key_dir() == data
    assert 'holds no complete keypair' in caplog.text


def test_a_recorded_dir_that_is_not_this_machines_is_not_taken(machine, tmp_path, caplog):
    root, data, _ = machine
    elsewhere = str(tmp_path / 'elsewhere')
    _keys(elsewhere)
    with open(os.path.join(str(root), ni._KEY_DIR_CHOICE_FILE), 'w') as f:
        f.write(elsewhere)
    assert ni._resolve_key_dir() == data
    assert "is not one of this machine's key dirs" in caplog.text


def test_a_record_that_cannot_be_read_is_said(machine, monkeypatch, caplog):
    _, data, agent = machine
    ni.switch_key_dir(agent)
    ni._key_dir_override = None

    def _denied(*a, **k):
        raise PermissionError('denied')
    monkeypatch.setattr(ni, 'open', _denied, raising=False)
    assert ni._resolve_key_dir() == data
    assert 'could not be read' in caplog.text and 'denied' in caplog.text


def test_no_identity_folder_is_said(machine, monkeypatch, caplog):
    import core.platform_paths as pp
    _, data, _ = machine

    def _gone():
        raise RuntimeError('no profile')
    monkeypatch.setattr(pp, 'get_identity_data_dir', _gone)
    assert ni._resolve_key_dir() == data
    assert 'can be neither read nor written' in caplog.text


@pytest.mark.parametrize('content', [b'', b'\xff\xfe\x00bad'])
def test_an_empty_or_damaged_record_never_stops_the_boot(machine, caplog, content):
    root, data, _ = machine
    record = os.path.join(str(root), ni._KEY_DIR_CHOICE_FILE)
    with open(record, 'wb') as f:
        f.write(content)
    assert ni._resolve_key_dir() == data
    assert record in caplog.text


def test_a_fresh_machine_has_nothing_to_report(machine, caplog):
    ni._resolve_key_dir()
    assert caplog.text == ''


def test_a_py_file_whose_time_cannot_be_read_is_named(monkeypatch, caplog):
    class _Gone:
        def stat(self):
            raise OSError('no access')

        def __str__(self):
            return 'locked.py'
    monkeypatch.setattr(ni, '_collect_py_files', lambda d, r: [('locked.py', _Gone())])
    assert ni._no_py_file_newer_than('root', 0) is True
    assert 'locked.py' in caplog.text and 'no access' in caplog.text


def test_an_operators_key_dir_still_wins(machine, monkeypatch, tmp_path):
    _, _, agent = machine
    ni.switch_key_dir(agent)
    ni._key_dir_override = None
    monkeypatch.setenv('HEVOLVE_KEY_DIR', str(tmp_path / 'ops'))
    assert ni._resolve_key_dir() == str(tmp_path / 'ops')
