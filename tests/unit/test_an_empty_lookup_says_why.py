"""A lookup that comes back empty says why.

Owner rule (07-15): "all errors shd be propagated and thrown and seen in logs"
and "no exceptions shd be gulped silently".  A catch may stay so the work goes
on, but it says why:
- an expected miss logs a debug line;
- an unexpected failure logs a warning that carries the traceback, paced by
  core.failure_log_pace when the step repeats.

hartos-c9's second pass (12-07) over the catches its lane's commits wrote
found these silent:

- integrations.browser_research.driver._read_ports: no port record yet, the
  normal state before the first agent browser starts: debug.
- driver.find_chrome: Chrome's App Paths entry missing from one registry
  hive (Chrome registers under one only): debug, naming the hive.  The
  winreg module missing on Windows, which leaves only the install folders:
  a warning, paced, since find_chrome runs on every look for an agent's
  Chrome (every 0.25 s while a Chrome on the profile has not yet bound its
  debug port).
- driver.agent_browser_state: no Chrome answering on the port, the answer
  the waits poll for: debug, naming the port and the reason.
- core.prompt_files._agent_record: no record of the agent on this node:
  debug.  A record that cannot be read: a warning, paced, because it is then
  read as no record, and so as an agent that is not private (made_private,
  agent_hidden_from); after a good read its next failure is logged in full
  again.

Real: each function.  Faked: the boundary it reaches -- the profiles folder
and the prompts folder (tmp_path), the registry (a stand-in winreg) and the
HTTP probe (urllib.request.urlopen).

    python -m pytest tests/unit/test_an_empty_lookup_says_why.py -q
"""
from __future__ import annotations

import json
import logging
import os
import sys
import urllib.request

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _said(caplog, logger_name, level):
    return [r for r in caplog.records
            if r.name == logger_name and r.levelno == level]


def _messages(caplog):
    return [r.getMessage() for r in caplog.records][-10:]


@pytest.fixture
def fresh_pace(monkeypatch):
    """No failure is being paced when the test starts."""
    from core import failure_log_pace
    monkeypatch.setattr(failure_log_pace, '_failing', {})


@pytest.fixture
def windows_without_chrome_folders(monkeypatch, tmp_path):
    """find_chrome on Windows with no named Chrome and empty install folders."""
    from integrations.browser_research import driver
    monkeypatch.delenv('HEVOLVE_CHROME_PATH', raising=False)
    for var in ('PROGRAMFILES', 'PROGRAMFILES(X86)', 'LOCALAPPDATA'):
        monkeypatch.setenv(var, str(tmp_path / 'empty'))
    monkeypatch.setattr(driver.sys, 'platform', 'win32')


# 1. The agent browser's port record ------------------------------------------

def test_no_port_record_yet_is_said_at_debug_and_reads_as_empty(
        monkeypatch, tmp_path, caplog):
    from integrations.browser_research import driver
    monkeypatch.setattr(driver, 'agent_profiles_root', lambda: str(tmp_path))
    caplog.set_level(logging.DEBUG, logger=driver.logger.name)
    assert driver._read_ports() == {}
    said = _said(caplog, driver.logger.name, logging.DEBUG)
    assert len(said) == 1, _messages(caplog)
    assert os.path.join(str(tmp_path), 'ports.json') in said[0].getMessage()
    assert _said(caplog, driver.logger.name, logging.WARNING) == []


# 2. Finding Chrome -----------------------------------------------------------

class _Key:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _WinregChromeUnderMachineOnly:
    """winreg as it answers where Chrome registered under HKEY_LOCAL_MACHINE
    only: HKEY_CURRENT_USER has no App Paths entry for chrome.exe."""
    HKEY_CURRENT_USER = 'hkcu'
    HKEY_LOCAL_MACHINE = 'hklm'

    def __init__(self, chrome):
        self.chrome = chrome

    def OpenKey(self, hive, path):
        assert path.endswith('chrome.exe'), path
        if hive == self.HKEY_CURRENT_USER:
            raise FileNotFoundError(2, 'The system cannot find the file specified')
        return _Key()

    def QueryValueEx(self, key, name):
        return self.chrome, 1


def test_a_registry_hive_without_chrome_is_said_at_debug_and_chrome_is_still_found(
        monkeypatch, tmp_path, caplog, windows_without_chrome_folders):
    from integrations.browser_research import driver
    chrome = tmp_path / 'chrome.exe'
    chrome.write_bytes(b'')
    monkeypatch.setitem(sys.modules, 'winreg', _WinregChromeUnderMachineOnly(str(chrome)))
    caplog.set_level(logging.DEBUG, logger=driver.logger.name)
    assert driver.find_chrome() == str(chrome)
    said = _said(caplog, driver.logger.name, logging.DEBUG)
    assert len(said) == 1, _messages(caplog)
    line = said[0].getMessage()
    assert 'HKEY_CURRENT_USER' in line and 'FileNotFoundError' in line, line
    assert _said(caplog, driver.logger.name, logging.WARNING) == []


def test_a_missing_winreg_warns_once_with_its_traceback_and_the_folders_are_still_checked(
        monkeypatch, tmp_path, caplog, fresh_pace, windows_without_chrome_folders):
    from integrations.browser_research import driver
    chrome = tmp_path / 'Google' / 'Chrome' / 'Application' / 'chrome.exe'
    chrome.parent.mkdir(parents=True)
    chrome.write_bytes(b'')
    monkeypatch.setenv('PROGRAMFILES', str(tmp_path))
    # None in sys.modules: `import winreg` raises ModuleNotFoundError.
    monkeypatch.setitem(sys.modules, 'winreg', None)
    with caplog.at_level(logging.WARNING, logger=driver.logger.name):
        assert driver.find_chrome() == str(chrome)
        assert driver.find_chrome() == str(chrome)
    said = _said(caplog, driver.logger.name, logging.WARNING)
    assert len(said) == 1, _messages(caplog)
    assert 'winreg' in said[0].getMessage()
    assert said[0].exc_info


# 3. Asking a port for its Chrome ---------------------------------------------

def test_a_port_no_chrome_answers_on_is_said_at_debug_and_reads_as_none(
        monkeypatch, caplog):
    from integrations.browser_research import driver

    def refused(url, timeout=None):
        raise ConnectionRefusedError(10061, 'No connection could be made')

    monkeypatch.setattr(urllib.request, 'urlopen', refused)
    caplog.set_level(logging.DEBUG, logger=driver.logger.name)
    assert driver.agent_browser_state(9317) is None
    said = _said(caplog, driver.logger.name, logging.DEBUG)
    assert len(said) == 1, _messages(caplog)
    line = said[0].getMessage()
    assert '9317' in line and 'ConnectionRefusedError' in line, line
    assert _said(caplog, driver.logger.name, logging.WARNING) == []


# 4. An agent's record --------------------------------------------------------

def test_an_agent_record_this_node_does_not_hold_is_said_at_debug_and_hides_nothing(
        tmp_path, caplog, fresh_pace):
    from core import prompt_files
    caplog.set_level(logging.DEBUG, logger=prompt_files.logger.name)
    assert prompt_files.made_private(str(tmp_path), '1234') is False
    assert prompt_files.agent_hidden_from(str(tmp_path), '1234', 'u7') is False
    said = _said(caplog, prompt_files.logger.name, logging.DEBUG)
    assert len(said) == 2, _messages(caplog)
    assert all('1234' in r.getMessage() for r in said), _messages(caplog)
    assert _said(caplog, prompt_files.logger.name, logging.WARNING) == []


def test_an_unreadable_agent_record_warns_once_with_its_traceback_and_reads_as_not_private(
        tmp_path, caplog, fresh_pace):
    from core import prompt_files
    record = tmp_path / '1235.json'
    record.write_text('{broken', encoding='utf-8')
    with caplog.at_level(logging.WARNING, logger=prompt_files.logger.name):
        assert prompt_files.made_private(str(tmp_path), '1235') is False
        assert prompt_files.made_private(str(tmp_path), '1235') is False
    said = _said(caplog, prompt_files.logger.name, logging.WARNING)
    assert len(said) == 1, _messages(caplog)
    line = said[0].getMessage()
    assert str(record) in line and 'JSONDecodeError' in line, line
    assert 'so as an agent that is not private' in line, line
    assert said[0].exc_info


def test_an_agent_record_that_reads_again_is_warned_in_full_at_its_next_failure(
        tmp_path, caplog, fresh_pace):
    from core import prompt_files
    record = tmp_path / '1236.json'
    record.write_text('{broken', encoding='utf-8')
    with caplog.at_level(logging.WARNING, logger=prompt_files.logger.name):
        assert prompt_files.made_private(str(tmp_path), '1236') is False
        record.write_text(json.dumps({'is_public': False}), encoding='utf-8')
        assert prompt_files.made_private(str(tmp_path), '1236') is True
        record.write_text('{broken again', encoding='utf-8')
        assert prompt_files.made_private(str(tmp_path), '1236') is False
    said = _said(caplog, prompt_files.logger.name, logging.WARNING)
    assert len(said) == 2, _messages(caplog)
    assert all(r.exc_info for r in said), _messages(caplog)
