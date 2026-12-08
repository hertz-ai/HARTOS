"""The outreach store lives in the node's agent-data folder (#386).

The prospect store's folder was built by hand from the module's own place
('..', '..', 'agent_data'), a third agent-data resolver beside
core.cache_loaders.AGENT_DATA_DIR, the node's agent-data folder that the
ledgers use (b48cd6693).  On an installed desktop that hand-built folder is
the program folder, which a reinstall replaces: b48cd6693 records the
ledgers lost that way on 11-11.  On NixOS it is the read-only /nix/store.
The store now lives in AGENT_DATA_DIR, and the held drafts stay beside it.
On central and a dev checkout that is the folder it was already in.

Each case runs a fresh interpreter, because AGENT_DATA_DIR and the store's
path are fixed when the modules are first imported.  The child saves only
when both paths are under the case's scratch folder, so a run on a tree
whose store is still in the code folder writes nothing there.
"""
import json
import os
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

#: The child: import the real module, report where the store, the held
#: drafts and the node's agent-data folder are, and save one made-up
#: prospect and one made-up draft through the module's own writers when
#: both paths are inside the scratch folder given as argv[1].
_CHILD = r'''
import json, os, sys
root = os.path.normcase(os.path.abspath(sys.argv[1]))
from integrations.agent_engine import outreach_crm_tools as tools
from core.cache_loaders import AGENT_DATA_DIR
store = os.path.abspath(tools._PROSPECT_FILE)
held = os.path.abspath(tools._held_file())
inside = all(os.path.normcase(p).startswith(root + os.sep) for p in (store, held))
if inside:
    tools._save_prospects({'prospects': {'p1': {'company': 'Made Up Ltd'}},
                           'sequences': {}, 'sent_log': []})
    with tools._held_drafts() as drafts:
        drafts['d1'] = {'subject': 'made up'}
print(json.dumps({'store': store, 'held': held, 'saved': inside,
                  'agent_data_dir': os.path.abspath(AGENT_DATA_DIR)}))
'''


def _run_child(tmp_path, **env_changes):
    """Run _CHILD in a fresh interpreter from the repo root with the node
    kind's environment; every data root and the home folder point into
    tmp_path.  Returns the child's report."""
    env = dict(os.environ)
    for name in ('NUNBA_BUNDLED', 'HEVOLVE_DB_PATH', 'HARTOS_DATA_DIR'):
        env.pop(name, None)
    home = tmp_path / 'home'
    home.mkdir()
    env.update({'NUNBA_DATA_DIR': str(tmp_path / 'data_root'),
                'HOME': str(home), 'USERPROFILE': str(home)})
    env.update(env_changes)
    done = subprocess.run([sys.executable, '-c', _CHILD, str(tmp_path)],
                          cwd=REPO, env=env, capture_output=True, text=True,
                          timeout=180)
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


def _same(a, b):
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(
        os.path.abspath(b))


def _assert_kept_in(report, folder):
    store = os.path.join(folder, 'outreach_prospects.json')
    held = os.path.join(folder, 'outreach_held_drafts.json')
    assert _same(report['store'], store), report
    assert _same(report['held'], held), report
    assert _same(report['agent_data_dir'], folder), report
    assert report['saved'] is True
    with open(store, encoding='utf-8') as f:
        assert list(json.load(f)['prospects']) == ['p1']
    with open(held, encoding='utf-8') as f:
        assert list(json.load(f)['drafts']) == ['d1']


def test_a_node_with_a_database_path_keeps_the_store_in_the_agent_data_beside_it(tmp_path):
    """NixOS sets an absolute HEVOLVE_DB_PATH (nixos/modules/hart-backend.nix);
    the store and the held drafts are saved in the agent_data beside that
    database, where the node's ledgers are, never in the code folder."""
    db = tmp_path / 'db' / 'hevolve_database.db'
    report = _run_child(tmp_path, HEVOLVE_DB_PATH=str(db))
    _assert_kept_in(report, str(tmp_path / 'db' / 'agent_data'))


def test_an_installed_desktop_keeps_the_store_in_its_data_folder(tmp_path):
    """A bundled Nunba keeps the store and the held drafts in its data
    folder's agent_data, never in the program folder a reinstall replaces."""
    report = _run_child(tmp_path, NUNBA_BUNDLED='1')
    _assert_kept_in(report,
                    str(tmp_path / 'data_root' / 'data' / 'agent_data'))


def test_central_and_a_dev_checkout_keep_the_store_where_it_was(tmp_path):
    """Central sets NUNBA_DATA_DIR but no database path, and is not bundled
    (deploy/deepbox_deploy.sh binds /app/agent_data), so the store stays in
    the code folder's agent_data beside the ledgers: no move and no copy.
    That folder is real, so this case saves nothing."""
    report = _run_child(tmp_path)
    folder = os.path.join(REPO, 'agent_data')
    assert _same(report['store'], os.path.join(folder, 'outreach_prospects.json'))
    assert _same(report['held'], os.path.join(folder, 'outreach_held_drafts.json'))
    assert _same(report['agent_data_dir'], folder)
    assert report['saved'] is False
