"""The Windows remote installer upgrades pip with ``python -m pip``.

deploy/remote/install_remote.py ran ``C:\\hart\\venv\\Scripts\\pip install
--upgrade pip`` on the remote host.  On Windows pip.exe refuses to replace
itself ("To modify pip, please run the following command: ...python.exe -m
pip install --upgrade pip"), so the upgrade failed on every Windows install
and the installer only logged a "Pip issue" warning.  Split out of HARTOS #168
(review of 29 Nov), without the pip cap #168 carried.

The real WindowsInstaller.install runs against an SSH stand-in that records
each command; only the code-bundle upload (a tar of the whole repo) and the
final wait are stubbed.
"""
import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
INSTALLER = REPO / 'deploy' / 'remote' / 'install_remote.py'


@pytest.fixture(scope='module')
def install_remote():
    spec = importlib.util.spec_from_file_location('hart_install_remote', INSTALLER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _RecordingSSH:
    """Answers the preflight like a capable Windows host and records the rest."""
    host = '192.0.2.10'

    def __init__(self):
        self.commands = []

    def exec(self, cmd, timeout=120):
        self.commands.append(cmd)
        if cmd == 'ver':
            return 0, 'Microsoft Windows [Version 10.0.19045]', ''
        if 'TotalPhysicalMemory' in cmd:
            return 0, '16', ''
        if 'Get-PSDrive' in cmd:
            return 0, '100', ''
        if cmd.startswith('python --version'):
            return 0, 'Python 3.12.1', ''
        if cmd.startswith('sc query'):
            return 0, 'STATE : 4 RUNNING', ''
        return 0, '', ''

    def upload(self, local_path, remote_path):
        return True


def _install(install_remote, monkeypatch):
    ssh = _RecordingSSH()
    installer = install_remote.WindowsInstaller(ssh)
    monkeypatch.setattr(installer, '_upload_code_bundle', lambda: True)
    monkeypatch.setattr(install_remote.time, 'sleep', lambda s: None)
    result = installer.install()
    return result, ssh.commands


def test_the_pip_upgrade_runs_through_python_m_pip(install_remote, monkeypatch):
    result, commands = _install(install_remote, monkeypatch)
    assert ('install_deps', True) in result['steps']
    upgrades = [c for c in commands if 'install --upgrade pip' in c]
    assert upgrades == ['C:\\hart\\venv\\Scripts\\python -m pip install --upgrade pip -q']


def test_pip_exe_never_upgrades_itself(install_remote, monkeypatch):
    _, commands = _install(install_remote, monkeypatch)
    assert not any('Scripts\\pip install --upgrade pip' in c for c in commands)


def test_the_requirements_still_install_with_the_venv_pip(install_remote, monkeypatch):
    """pip.exe installing other packages is fine; only its self-upgrade is
    refused, so that line is unchanged."""
    _, commands = _install(install_remote, monkeypatch)
    assert 'C:\\hart\\venv\\Scripts\\pip install -r C:\\hart\\app\\requirements.txt -q' in commands
