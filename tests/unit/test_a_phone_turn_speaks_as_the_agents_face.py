"""A phone's turn to an agent with its own face speaks as that face (owner goal 2026-12-01: Rumi on
the Pad, Einstein on the desktop).

The phone names, on every custom-agent turn, the account's selected teacher as teacher_avatar_id
(Android CustomBotsActivity: the VirtualTeacher item), and the desktop speaks a reply's live face
as the turn's avatar.  So an agent whose record carries its own face (stamped from its creation
turn, hart_intelligence_entry._stamp_agent_face) still spoke with the account's teacher when the
Pad talked to it.  Now core.phone_chat.custom_gpt_turn names the agent's own face on a turn that
is not a creation turn; a creation turn keeps the avatar the phone names (that is the one the
record is stamped with), and an agent with no face of its own keeps the phone's, as before.
"""
import json

import pytest

from core import phone_chat, platform_paths


@pytest.fixture
def records(tmp_path, monkeypatch):
    monkeypatch.setattr(platform_paths, 'get_recipe_prompts_dir', lambda: str(tmp_path))
    return tmp_path


def _turn_avatar(data):
    seen = {}

    def run_turn(turn):
        seen.update(turn)
        return {'text': 'ok'}, 200
    phone_chat.custom_gpt_turn(dict({'text': 'hi', 'user_id': 'u1'}, **data), 'r1', run_turn)
    return seen.get('teacher_avatar_id')


def test_a_turn_to_an_agent_with_its_own_face_speaks_as_it(records):
    (records / '368.json').write_text(json.dumps({'name': 'Rumi', 'teacher_avatar_id': 1000000029}),
                                      encoding='utf-8')
    assert _turn_avatar({'prompt_id': 368, 'teacher_avatar_id': 1802}) == 1000000029


def test_a_creation_turn_keeps_the_avatar_the_phone_names(records):
    (records / '368.json').write_text(json.dumps({'name': 'Rumi', 'teacher_avatar_id': 1802}),
                                      encoding='utf-8')
    assert _turn_avatar({'prompt_id': 368, 'teacher_avatar_id': 1000000029,
                         'create_agent': True}) == 1000000029


def test_an_agent_with_no_face_of_its_own_keeps_the_phones(records):
    (records / '369.json').write_text(json.dumps({'name': 'Voice'}), encoding='utf-8')
    assert _turn_avatar({'prompt_id': 369, 'teacher_avatar_id': 1802}) == 1802
    assert _turn_avatar({'prompt_id': 370, 'teacher_avatar_id': 1802}) == 1802  # no record here
    (records / '371.json').write_text('not json', encoding='utf-8')
    assert _turn_avatar({'prompt_id': 371, 'teacher_avatar_id': 1802}) == 1802
