"""Opening an agent with a face loads the face and warms its avatar (#195).

Owner 12-08: "when the video agent is loaded it shd be auto loaded isn;t".  Live 12-08 16:57 IST
(msg_1796729225244_qj2zpw): the face became ready 75 s after the voice began, because only a video
TURN started it.  Opening an agent told HARTOS nothing.

avatarforcing_tool.agent_opened(prompt_id), called from the desktop page's history load when an
agent is opened (Nunba GET /conversation; the Android app never makes that request, so a phone
sends no open): an agent whose record names a face keeps the face (#181's keep) and, running,
warms that avatar; not running, starts the face's setup (whose ready step warms it).  An agent
with no face of its own ends the keep.  An agent with no record here changes nothing (never end a
keep on what is not known).  Real ModelLifecycleManager and agent records on disk; stand-ins for
the sidecar, the setup and the warm session.

    python -m pytest tests/unit/test_opening_a_video_agent_sets_the_face_up.py --noconftest -q
"""
import importlib
import json
import threading
import types

import pytest

af = importlib.import_module('integrations.service_tools.avatarforcing_tool')
ml = importlib.import_module('integrations.service_tools.model_lifecycle')
rm = importlib.import_module('integrations.service_tools.runtime_manager')


@pytest.fixture
def node(tmp_path, monkeypatch):
    """Agent records in a prompts folder, a fresh lifecycle manager with the face tracked, and
    the face tool's own threads joined before the test reads the outcome."""
    prompts = tmp_path / 'prompts'
    prompts.mkdir()
    (prompts / '11.json').write_text(json.dumps({'prompt_id': 11, 'teacher_avatar_id': 7}),
                                     encoding='utf-8')
    (prompts / '12.json').write_text(json.dumps({'prompt_id': 12}), encoding='utf-8')
    monkeypatch.setattr('core.platform_paths.get_recipe_prompts_dir', lambda: str(prompts))
    monkeypatch.setattr(ml, 'LIFECYCLE_STATE_FILE', tmp_path / 'lifecycle_state.json')
    m = ml.ModelLifecycleManager()
    m._models[af.TOOL] = ml.ModelState(name=af.TOOL, model_type='video_gen',
                                       device=ml.ModelDevice.GPU)
    monkeypatch.setattr(ml, 'get_model_lifecycle_manager', lambda: m)
    started = []

    def _thread(*a, **k):
        t = threading.Thread(*a, **k)
        started.append(t)
        return t
    monkeypatch.setattr(af, 'threading', types.SimpleNamespace(Thread=_thread))
    face = tmp_path / 'face.png'
    face.write_bytes(b'png')
    monkeypatch.setattr(af, '_portraits', {})
    monkeypatch.setattr('core.teacher_avatar.image_reference',
                        lambda a: str(face) if a == 7 else None)
    monkeypatch.setattr(rm.runtime_tool_manager, 'tool_enabled', lambda t: True)
    warmed, setups = [], []
    monkeypatch.setattr('integrations.service_tools.avatarforcing_idle.warm_session',
                        lambda aid, port: warmed.append((aid, port)) or True)
    monkeypatch.setattr(af, '_start_setup',
                        lambda rtm, request_id=None, avatar_id=None: setups.append(avatar_id))

    def open_agent(prompt_id):
        af.agent_opened(prompt_id)
        for t in started:
            t.join(timeout=5)
    return types.SimpleNamespace(mlm=m, warmed=warmed, setups=setups, open=open_agent,
                                 # the keep is the face's temporary pin (#220, owner 12-08)
                                 kept=lambda: m._models[af.TOOL].pinned)


def test_a_face_agent_opened_with_the_face_running_keeps_and_warms_it(node, monkeypatch):
    """Red today: agent_opened does not exist (AttributeError)."""
    monkeypatch.setattr(rm.runtime_tool_manager, 'get_tool_port', lambda t: 4321)
    node.mlm._models[af.TOOL].last_access_time = 1.0
    node.open('11')
    assert node.kept()
    assert node.warmed == [(7, 4321)]
    assert node.setups == []
    assert node.mlm._models[af.TOOL].last_access_time > 1.0   # the open counts as a use


def test_a_face_agent_opened_with_the_face_not_running_starts_its_setup(node, monkeypatch):
    """Not running: the face's own setup starts for that avatar (its ready step warms it).
    Red today: agent_opened does not exist."""
    monkeypatch.setattr(rm.runtime_tool_manager, 'get_tool_port', lambda t: None)
    monkeypatch.setattr(af, '_can_run_here', lambda rtm: True)
    node.open('11')
    assert node.kept()
    assert node.setups == [7]
    assert node.warmed == []


def test_a_face_agent_on_a_node_that_cannot_run_the_face_starts_nothing(node, monkeypatch):
    """No CUDA GPU: the same gate a video turn passes (live_session) says no; nothing starts."""
    monkeypatch.setattr(rm.runtime_tool_manager, 'get_tool_port', lambda t: None)
    monkeypatch.setattr(af, '_can_run_here', lambda rtm: False)
    monkeypatch.setattr(af, '_has_cuda', lambda rtm: False)
    monkeypatch.setattr(af, '_gpu_given_up_to', lambda: None)
    node.open('11')
    assert node.setups == [] and node.warmed == []


def test_an_agent_with_no_face_ends_the_keep(node, monkeypatch):
    """Switching to an agent with no face of its own ends the keep a face agent set.
    Red today: agent_opened does not exist."""
    monkeypatch.setattr(rm.runtime_tool_manager, 'get_tool_port', lambda t: 4321)
    node.mlm.set_pinned(af.TOOL, True)
    node.open('12')
    assert not node.kept()
    assert node.warmed == [] and node.setups == []


@pytest.mark.parametrize('prompt_id', ['99', None, ''], ids=['no_record', 'none', 'empty'])
def test_an_agent_this_node_holds_no_record_of_changes_nothing(node, monkeypatch, prompt_id):
    """Unknown is not "no face": the keep stays, nothing starts.  Red today: no agent_opened."""
    monkeypatch.setattr(rm.runtime_tool_manager, 'get_tool_port', lambda t: 4321)
    node.mlm.set_pinned(af.TOOL, True)
    node.open(prompt_id)
    assert node.kept()
    assert node.warmed == [] and node.setups == []
