"""The LLM URL resolver writes ~/.nunba/llama_config.json only with a URL
that a server answered on.

THE DEFECT (measured 2026-11-29, D:\\claude_scratch\\99c39a1e\\nit3\\probe.out)
  core/port_registry.get_local_llm_url takes the first candidate that is
  listening.  On the first resolve in a process it called
  _autocorrect_stale_loopback_config(chosen) to heal stale loopback fields
  in the person's config file.  When NO candidate is listening it returns
  the first candidate as a placeholder, and it healed the file with that
  placeholder too.  A test or probe whose HEVOLVE_LOCAL_LLM_URL points at a
  dead port, run while the app is stopped (every build window), wrote the
  dead port into custom_api_base and external_llm_endpoint.base_url of the
  real ~/.nunba/llama_config.json.

WHAT STAYS
  The heal itself (the 2026-04-29 drift fix): once a server answers, stale
  loopback fields are rewritten to it.  The second test pins that.  The
  third pins the boot order, where the first resolve happens before
  llama-server listens: the heal must still happen at the first resolve
  that finds the server, not be lost because the placeholder was already
  announced.

Every test points HOME/USERPROFILE at tmp_path, so the real config is
never opened, and uses ports this test closed itself, so nothing on the
machine can answer.
"""
import json
import os
import socket

import pytest

from core import port_registry as pr


def _closed_port():
    """A port nothing listens on: bound, read back, closed."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]
    finally:
        s.close()


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    monkeypatch.setenv('HOME', str(tmp_path))
    assert os.path.expanduser('~') == str(tmp_path)
    for name in ('HEVOLVE_LLM_ENDPOINT_URL', 'CUSTOM_LLM_BASE_URL',
                 'LLAMA_CPP_PORT'):
        monkeypatch.delenv(name, raising=False)
    # The registry default (get_port('llm')) is a candidate too; keep it dead.
    monkeypatch.setenv('HART_LLM_PORT', str(_closed_port()))
    monkeypatch.setattr(pr, '_llm_url_cache', '')
    monkeypatch.setattr(pr, '_llm_url_cache_ts', 0.0)
    monkeypatch.setattr(pr, '_llm_url_last_announced', '')
    monkeypatch.setattr(pr, '_llm_probe_cache', {})
    if hasattr(pr, '_llm_url_last_healed'):
        monkeypatch.setattr(pr, '_llm_url_last_healed', '')
    # The change toast publishes on the event bus: a boundary, not under test.
    announced = []
    monkeypatch.setattr(pr, '_emit_llm_url_change_toast', announced.append)
    (tmp_path / '.nunba').mkdir()
    return tmp_path


def _stale_config(home, port):
    cfg = {
        'server_port': port,
        'custom_api_base': f'http://127.0.0.1:{port}',
        'use_external_llm': True,
        'external_llm_endpoint': {
            'base_url': f'http://127.0.0.1:{port}/v1',
            'completions': f'http://127.0.0.1:{port}/v1/chat/completions',
        },
    }
    path = home / '.nunba' / 'llama_config.json'
    path.write_text(json.dumps(cfg), encoding='utf-8')
    return path


def _resolve_again():
    """What 30 s (URL cache) and 10 s (probe cache) of waiting do."""
    pr.invalidate_llm_url()
    pr._llm_probe_cache.clear()


def test_a_dead_url_is_never_written_into_the_config(home, monkeypatch):
    dead = f'http://127.0.0.1:{_closed_port()}/v1'
    monkeypatch.setenv('HEVOLVE_LOCAL_LLM_URL', dead)
    path = _stale_config(home, _closed_port())
    before = path.read_bytes()

    # The placeholder is still what callers get back on a cold boot ...
    assert pr.get_local_llm_url() == dead
    # ... but it is a guess, so the person's file is left as it was.
    assert path.read_bytes() == before


def test_a_live_server_still_heals_stale_loopback_fields(home, monkeypatch):
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        server.bind(('127.0.0.1', 0))
        server.listen(1)
        live = f'http://127.0.0.1:{server.getsockname()[1]}/v1'
        monkeypatch.setenv('HEVOLVE_LOCAL_LLM_URL', live)
        path = _stale_config(home, _closed_port())

        assert pr.get_local_llm_url() == live

        after = json.loads(path.read_text(encoding='utf-8'))
        assert after['custom_api_base'] == live[:-len('/v1')]
        assert after['external_llm_endpoint']['base_url'] == live
        assert (after['external_llm_endpoint']['completions']
                == live + '/chat/completions')
    finally:
        server.close()


def test_the_first_resolve_that_finds_the_server_heals(home, monkeypatch):
    """Boot order: the resolver runs before llama-server listens, then the
    server comes up on the same URL.  The heal waits for it, once."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        server.bind(('127.0.0.1', 0))   # bound, not listening: refused
        url = f'http://127.0.0.1:{server.getsockname()[1]}/v1'
        monkeypatch.setenv('HEVOLVE_LOCAL_LLM_URL', url)
        path = _stale_config(home, _closed_port())
        before = path.read_bytes()

        assert pr.get_local_llm_url() == url
        assert path.read_bytes() == before

        server.listen(1)
        _resolve_again()
        assert pr.get_local_llm_url() == url

        after = json.loads(path.read_text(encoding='utf-8'))
        assert after['custom_api_base'] == url[:-len('/v1')]
        assert after['external_llm_endpoint']['base_url'] == url
    finally:
        server.close()
