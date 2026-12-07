"""Parallel-path fix (data integrity): create_recipe.py wrote agent/recipe
configs with a non-atomic ``with open(path, 'w'): json.dump(...)`` — a crash or
power-loss mid-write left a truncated/corrupt config that ``get_prompt_config_json``
then KeyError-crashed on (the exact "flows" corruption class). The config-save
sites now route through the canonical ``core.file_cache.atomic_json_write``
(temp file -> fsync -> os.replace).
"""
import json
import os
from pathlib import Path
from types import SimpleNamespace

from core.file_cache import atomic_json_write


def test_atomic_write_produces_valid_readable_json(tmp_path):
    p = tmp_path / 'cfg.json'
    data = {'flows': [{'x': 1}], 'name': 'héllo', 'n': 42}
    atomic_json_write(str(p), data, indent=4)
    assert json.loads(p.read_text(encoding='utf-8')) == data


def test_create_recipe_config_saves_are_atomic(tmp_path, monkeypatch):
    """The flow end's writes into each saved action file, driven for real:
    09431c2a1 moved them into _write_action_dependencies.  Each file that
    lacks its dependencies is rewritten through the canonical atomic write,
    and the raw write is gone from the module.  The model's answer is the
    one thing faked; the files are real, in a temp prompts folder."""
    from flask import Flask
    import hartos.create_recipe as cr
    monkeypatch.setattr(cr.helper_fun, 'PROMPTS_DIR', str(tmp_path))
    for num in (1, 2):
        (tmp_path / f'p7_0_{num}.json').write_text(
            json.dumps({'action_id': num}), encoding='utf-8')
    monkeypatch.setattr(cr, '_ask_action_dependencies',
                        lambda actions, nums: {1: [], 2: [1]})
    writes = []
    real_write = cr.atomic_json_write

    def spy(path, data, **kw):
        writes.append((os.path.basename(path), kw))
        return real_write(path, data, **kw)
    monkeypatch.setattr(cr, 'atomic_json_write', spy)
    monkeypatch.setitem(cr.user_tasks, 'u1_p7',
                        SimpleNamespace(actions=['step one', 'step two']))

    with Flask(__name__).app_context():
        cr._write_action_dependencies('p7', 0, 'u1_p7')

    assert writes == [('p7_0_1.json', {'indent': 4}), ('p7_0_2.json', {'indent': 4})], \
        "recipe config saves must use the canonical atomic write"
    saved = {num: json.loads((tmp_path / f'p7_0_{num}.json').read_text(encoding='utf-8'))
             for num in (1, 2)}
    assert saved == {1: {'action_id': 1, 'actions_this_action_depends_on': []},
                     2: {'action_id': 2, 'actions_this_action_depends_on': [1]}}
    src = (Path(__file__).resolve().parents[2] / 'hartos/create_recipe.py').read_text(encoding='utf-8')
    assert "with open(file_path, 'w') as f:" not in src, \
        "the raw non-atomic config write must be gone (crash = corrupt config)"
