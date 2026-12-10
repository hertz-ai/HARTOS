"""The owner's agent with no face takes the face its central copy here has, on the sync pass (#219).

Owner, 10 Dec: "sync not syncing avatar and idle video?", and on which face wins: "what shd override
what shd be badsed on owner of the agent , whether the user overridden it or the owner updated the
avatar and is enforcing it recency".  This is the case with no conflict, for the agents of the
account signed in here: an agent made on this desktop (DESKTOP_ID) is listed by central under a
row of its own (CENTRAL_COPY, recorded by sync, core.recipe_sync.recorded_central_ids), and that
row, pulled back, sits beside the original.  On 6 Dec the faces were put on ten such copies; the
list shows the original (sync_engine.one_card_per_agent, #346), which had none, with the stock
face.  The sync pass (sync_engine.resend_unsettled_agents) now puts the copy's face on an original
that has none, through the one writer of a face onto an agent's record already here
(hart_intelligence_entry._restamp_agent_face).  A face the original has is never replaced here:
which face wins when both have one waits for the owner's answer (face change time, override,
enforced).

hart_intelligence_entry is not imported (it starts the whole backend): the REAL _stamp_agent_face
and _restamp_agent_face are taken from its source by AST, bound to the test's prompts folder, as
tests/unit/test_an_agent_made_with_a_face_keeps_it.py does, and reached the way the pass reaches
them (core.safe_hartos_attr, sys.modules).
"""
import ast
import io
import json
import os
import sys
import tempfile
import types

os.environ.setdefault('HEVOLVE_DB_PATH', ':memory:')
os.environ.setdefault('HEVOLVE_CACHE_DIR', tempfile.mkdtemp())

import pytest  # noqa: E402

from core import recipe_sync  # noqa: E402
from integrations.social import sync_engine  # noqa: E402

_HIE = os.path.join(os.path.dirname(__file__), '..', '..', 'hart_intelligence_entry.py')
OWNER = '10202'
DESKTOP_ID = '1793372451267'   # 'Spoken English Coach - Cafe Flow', made on the desktop
CENTRAL_COPY = 344             # central's row for it
FACE = 1000000058              # the face given to the copy on 6 Dec


def _face_writer(prompts_dir):
    """A module holding the REAL _stamp_agent_face and _restamp_agent_face over ``prompts_dir``."""
    tree = ast.parse(io.open(_HIE, encoding='utf-8', errors='replace').read())
    fns = [n for n in tree.body if isinstance(n, ast.FunctionDef)
           and n.name in ('_stamp_agent_face', '_restamp_agent_face')]
    assert len(fns) == 2
    module = types.ModuleType('hart_intelligence_entry')
    module.__dict__.update({'os': os, 'json': json, 'PROMPTS_DIR': str(prompts_dir)})
    exec(compile(ast.fix_missing_locations(ast.Module(body=fns, type_ignores=[])), _HIE, 'exec'),
         module.__dict__)
    return module


def _record(pid, **extra):
    return dict({'status': 'completed', 'name': 'Spoken English Coach - Cafe Flow',
                 'creator_user_id': OWNER, 'user_id': OWNER, 'prompt_id': pid, 'flows': []},
                **extra)


@pytest.fixture
def desk(tmp_path, monkeypatch):
    """This desktop: the original and its pulled central copy (with the face), the push cache that
    records the copy as the original's, the face writer loaded, and nothing sent anywhere."""
    prompts = tmp_path / 'prompts'
    prompts.mkdir()
    (prompts / f'{DESKTOP_ID}.json').write_text(json.dumps(_record(DESKTOP_ID, image_url='')),
                                                encoding='utf-8')
    (prompts / f'{CENTRAL_COPY}.json').write_text(
        json.dumps(_record(str(CENTRAL_COPY), image_url='', teacher_avatar_id=FACE)),
        encoding='utf-8')
    monkeypatch.setattr(recipe_sync, '_PUSH_CACHE_FILE', str(tmp_path / 'push-cache.json'))
    recipe_sync._store_push_cache({DESKTOP_ID: {'checksum': 'x', 'central_id': str(CENTRAL_COPY)}})
    assert recipe_sync.recorded_central_ids() == {DESKTOP_ID: str(CENTRAL_COPY)}
    monkeypatch.delitem(sys.modules, 'hart_intelligence', raising=False)
    monkeypatch.setitem(sys.modules, 'hart_intelligence_entry', _face_writer(prompts))
    monkeypatch.setattr(sync_engine, 'sync_agent_to_parent',
                        lambda d, pid, record, force=False: True)
    return prompts


def _face_of(prompts, pid):
    with open(prompts / f'{pid}.json', encoding='utf-8') as f:
        return json.load(f).get('teacher_avatar_id')


def test_the_owners_faceless_original_takes_its_copys_face(desk):
    sync_engine.resend_unsettled_agents(str(desk), OWNER)
    assert _face_of(desk, DESKTOP_ID) == FACE
    assert _face_of(desk, CENTRAL_COPY) == FACE


def test_a_face_the_original_has_is_kept(desk):
    record = _record(DESKTOP_ID, teacher_avatar_id=1000000051)
    (desk / f'{DESKTOP_ID}.json').write_text(json.dumps(record), encoding='utf-8')
    sync_engine.resend_unsettled_agents(str(desk), OWNER)
    assert _face_of(desk, DESKTOP_ID) == 1000000051


def test_another_accounts_agent_is_not_given_a_face(desk):
    sync_engine.resend_unsettled_agents(str(desk), 'another-account')
    assert _face_of(desk, DESKTOP_ID) is None
