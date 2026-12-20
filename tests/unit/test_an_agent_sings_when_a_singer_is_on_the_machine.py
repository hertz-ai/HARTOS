"""An agent sings when a singer is on the machine (#30).

Owner 2026-12-03 ~21:20 IST: "Rumi shd sing".  Measured 12-03: no agent sang on ANY node.  A <sing> part
goes Nunba _synth_sing_segment -> generate_media('audio_music') -> _generate_audio_music, which first asks
whether a music model is DOWNLOADED (_node_has_any, the catalog's flag).  Nothing ever set that flag on an
audio_gen row: ModelOrchestrator._scan_downloaded asked only a loader registered for the row's type (or an
'api'/'pip' source), and no loader is registered for audio_gen.  So every sung part was refused in ~15 ms
as "not downloaded" and spoken, beside 5+2 GB of singers on this box.

The fix extends the rule rows without a loader already follow (_load_generic / _unload_generic: the tool is
the row id minus '<model_type>-', when RuntimeToolManager knows it) to the downloaded flag, and nothing else
(review ad12b914 rejected a new loader as a parallel path):
- _scan_downloaded: such a row reads model_storage.is_downloaded(tool);
- RuntimeToolManager._sync_catalog: a row it marks loaded is downloaded too (a setup done mid-session);
- singing asks for a model that can make music (only AceStep has music_gen), so a machine with only
  DiffRhythm gets the consent card, never an unasked AceStep fetch;
- a sung part waits for AceStep's start at most SING_START_WAIT_S; past it the start goes on and the
  words are spoken now (the reply that used to answer in ~1.5 s is not held for a cold start);
- the reason a music request was not made is logged where it is decided.
Nothing here reaches a real composer, port, model or catalog file.
"""
import json
import logging
import os
import sys
import time
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
os.environ.setdefault('HEVOLVE_DB_PATH', ':memory:')

import integrations.service_tools.media_agent as ma  # noqa: E402
from integrations.service_tools import runtime_manager as rm  # noqa: E402
from integrations.service_tools.model_orchestrator import (  # noqa: E402
    ModelLoader, ModelOrchestrator,
)
from integrations.service_tools.model_storage import model_storage as store  # noqa: E402


class _Catalog:
    def __init__(self, rows):
        self._rows = rows

    def list_all(self):
        return list(self._rows)

    def list_by_type(self, model_type):
        return [r for r in self._rows if r.model_type == model_type]


def _row(row_id, model_type, downloaded=False, source='huggingface', caps=None):
    return SimpleNamespace(id=row_id, model_type=model_type, source=source, downloaded=downloaded,
                           files={}, repo_id='', capabilities=caps or {})


@pytest.fixture
def on_disk(monkeypatch):
    """model_storage.is_downloaded answers from a set the test fills; no download receipts."""
    tools = set()
    monkeypatch.setattr(store, 'is_downloaded', lambda tool: tool in tools)
    monkeypatch.setattr(store, 'get_manifest', lambda: {})
    return tools


class TestTheCatalogKnowsWhatIsOnDisk:
    def test_a_sidecar_row_reads_its_tools_download(self, on_disk):
        on_disk.update({'acestep', 'ltx2'})
        ace = _row('audio_gen-acestep', 'audio_gen')
        diff = _row('audio_gen-diffrhythm', 'audio_gen')
        ltx = _row('video_gen-ltx2', 'video_gen')
        ModelOrchestrator(catalog=_Catalog([ace, diff, ltx]))
        assert (ace.downloaded, diff.downloaded, ltx.downloaded) == (True, False, True)

    def test_a_row_no_runtime_tool_names_is_left_as_it_was(self, on_disk):
        on_disk.add('foo')
        foo = _row('audio_gen-foo', 'audio_gen')
        ModelOrchestrator(catalog=_Catalog([foo]))
        assert foo.downloaded is False

    def test_a_row_with_a_loader_is_still_its_loaders(self, on_disk):
        on_disk.add('acestep')

        class _No(ModelLoader):
            def load(self, entry, run_mode):
                return False

            def unload(self, entry):
                pass

            def is_downloaded(self, entry):
                return False
        ace = _row('audio_gen-acestep', 'audio_gen')
        orch = ModelOrchestrator(catalog=_Catalog([ace]))
        orch.register_loader('audio_gen', _No())
        assert ace.downloaded is False


class TestOnlyACompleteDownloadCounts:
    """hevolve-66e6 12-04: LTX2 on this box is 5.15 GB of a 26.45 GB download.  "Any file" would
    call it installed, so a video request would answer "installed but cannot run right now" and
    the setup that repairs it would never be offered.  A download with a receipt counts only while its
    bytes are there (model_storage.hf_download_is_complete); one placed by another path, with no
    receipt (AvatarForcing here), counts by its files, as before.  A real model store in tmp."""

    def test_an_incomplete_download_reads_not_downloaded(self, tmp_path, monkeypatch):
        # The module itself: the package exports the INSTANCE under the module's name.
        import importlib
        msm = importlib.import_module('integrations.service_tools.model_storage')
        mgr = msm.ModelStorageManager(base_dir=tmp_path)
        for tool in ('ltx2', 'acestep', 'avatarforcing'):
            folder = mgr.get_tool_dir(tool)
            folder.mkdir(parents=True, exist_ok=True)
            (folder / 'weights.bin').write_bytes(b'x' * 10)
        mgr.manifest_file.write_text(json.dumps({'tools': {
            'ltx2': {'source_url': 'hf://x/ltx', 'size_bytes': 1000},   # 1% of it here
            'acestep': {'source_url': 'https://x/acestep', 'size_bytes': 10},
        }}))
        monkeypatch.setattr(msm, 'model_storage', mgr)
        rows = [_row('video_gen-ltx2', 'video_gen'), _row('audio_gen-acestep', 'audio_gen'),
                _row('video_gen-avatarforcing', 'video_gen')]
        ModelOrchestrator(catalog=_Catalog(rows))
        assert [r.downloaded for r in rows] == [False, True, True]

    def test_a_repaired_download_under_its_filter_reads_downloaded(self, tmp_path, monkeypatch):
        """The repair (setup_tool -> download_hf_model) writes a receipt that records the tool's
        hf_allow_patterns; the scan must ask under the same filter or it reads a complete
        download as missing for ever (review ad12b914)."""
        import importlib
        msm = importlib.import_module('integrations.service_tools.model_storage')
        mgr = msm.ModelStorageManager(base_dir=tmp_path)
        folder = mgr.get_tool_dir('ltx2')
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'weights.bin').write_bytes(b'x' * 100)
        mgr.manifest_file.write_text(json.dumps({'tools': {'ltx2': {
            'source_url': 'hf://x/ltx', 'size_bytes': 100,
            'patterns': sorted(rm.TOOL_CONFIGS['ltx2']['hf_allow_patterns'])}}}))
        monkeypatch.setattr(msm, 'model_storage', mgr)
        ltx = _row('video_gen-ltx2', 'video_gen')
        ModelOrchestrator(catalog=_Catalog([ltx]))
        assert ltx.downloaded is True

    def test_a_git_checkout_is_never_walked_file_by_file(self, tmp_path, monkeypatch):
        """A git tool's receipt is written at clone time; sizing its tree (27,158 files for
        acestep, 2-5 s at boot) says nothing, so it counts by its files (review ad12b914)."""
        import importlib
        msm = importlib.import_module('integrations.service_tools.model_storage')
        mgr = msm.ModelStorageManager(base_dir=tmp_path)
        folder = mgr.get_tool_dir('acestep')
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'cli.py').write_bytes(b'x')
        mgr.manifest_file.write_text(json.dumps({'tools': {'acestep': {
            'source_url': 'https://x/acestep', 'size_bytes': 10 ** 9}}}))
        monkeypatch.setattr(mgr, 'get_tool_size',
                            lambda tool: pytest.fail('a git checkout was sized file by file'))
        monkeypatch.setattr(msm, 'model_storage', mgr)
        ace = _row('audio_gen-acestep', 'audio_gen')
        ModelOrchestrator(catalog=_Catalog([ace]))
        assert ace.downloaded is True


class TestOneRuleNamesARowsTool:
    """The row -> RuntimeToolManager tool rule lives in ONE helper, read by the generic load, the
    generic unload and the downloaded scan (review rv_f8e0: a third copy is a reusable duplicate).
    Same rule as before: the row id minus '<model_type>-', only when it names a TOOL_CONFIGS tool
    (NOT TOOL_CONFIGS[...]['catalog_id']: that would let a HARTOS node without Nunba start
    vlm-minicpm-v2's multi-GB download unasked)."""

    @pytest.mark.parametrize('row_id, model_type, tool', [
        ('audio_gen-acestep', 'audio_gen', 'acestep'),
        ('audio_gen-diffrhythm', 'audio_gen', 'diffrhythm'),
        ('video_gen-ltx2', 'video_gen', 'ltx2'),
        ('video_gen-avatarforcing', 'video_gen', 'avatarforcing'),
        ('audio_gen-foo', 'audio_gen', None),
        ('vlm-minicpm-v2', 'vlm', None),
    ])
    def test_the_tool_a_row_names(self, row_id, model_type, tool):
        assert ModelOrchestrator._runtime_tool_name(_row(row_id, model_type)) == tool

    def test_a_load_of_a_row_no_tool_names_starts_nothing(self, monkeypatch):
        monkeypatch.setattr(rm.runtime_tool_manager, 'setup_tool_async',
                            lambda tool: pytest.fail(f'started {tool}'))
        orch = ModelOrchestrator(catalog=_Catalog([]))
        assert orch._load_generic(_row('audio_gen-foo', 'audio_gen'), 'cpu') is False


class TestASetupMidSessionCounts:
    def test_a_row_the_runtime_marks_loaded_is_downloaded_too(self, monkeypatch):
        entry = SimpleNamespace(id='audio_gen-acestep', loaded=False, downloaded=False)
        marked = []
        cat = SimpleNamespace(get=lambda cid: entry,
                              mark_loaded=lambda cid, device='gpu': marked.append(('loaded', cid)),
                              mark_downloaded=lambda cid: marked.append(('downloaded', cid)))
        orch = SimpleNamespace(_catalog=cat, _register_vram=lambda e, d: None,
                               _register_lifecycle=lambda e: None,
                               _register_service_tool=lambda e: None)
        import integrations.service_tools.model_orchestrator as mo
        monkeypatch.setattr(mo, 'get_orchestrator', lambda: orch)
        rm.runtime_tool_manager._sync_catalog('acestep')
        assert ('downloaded', 'audio_gen-acestep') in marked


class TestOnlyAMusicMakerCountsForSinging:
    def test_diffrhythm_alone_starts_nothing(self, monkeypatch):
        """DiffRhythm on disk, AceStep not: the answer is 'not downloaded' (the consent card), and
        AceStep is not started (its first start would fetch ~8.5 GB unasked)."""
        rows = [_row('audio_gen-diffrhythm', 'audio_gen', downloaded=True,
                     caps={'singing_voice': True}),
                _row('audio_gen-acestep', 'audio_gen', caps={'music_gen': True})]
        import integrations.service_tools.model_catalog as mc
        monkeypatch.setattr(mc, 'get_catalog', lambda: _Catalog(rows))
        started = []
        monkeypatch.setattr(ma, '_start_tool', lambda *a, **k: started.append(a) or {'running': True})
        got = ma._generate_audio_music('', 'Singing: la la la', 20, '')
        assert started == []
        assert got['status'] == 'error' and 'not downloaded' in got['error']


class TestASungPartDoesNotWaitForAColdStart:
    def test_a_start_past_the_budget_answers_now_and_keeps_going(self, monkeypatch):
        never = Future()
        asked = []
        monkeypatch.setattr(rm.runtime_tool_manager, 'get_tool_status',
                            lambda tool: {'running': False})
        monkeypatch.setattr(rm.runtime_tool_manager, 'setup_tool_async',
                            lambda tool: asked.append(tool) or never)
        monkeypatch.setattr(rm.runtime_tool_manager, 'setup_tool',
                            lambda tool: pytest.fail('a sung part never blocks on setup_tool'))
        t0 = time.monotonic()
        got = ma._start_tool('acestep', wait_s=0.2)
        assert time.monotonic() - t0 < 2.0
        assert asked == ['acestep'] and got['running'] is False and got.get('error')
        assert not never.cancelled(), 'the start goes on in the background'

    def test_the_sung_part_says_installed_but_cannot_run_right_now(self, monkeypatch):
        monkeypatch.setattr(ma, '_node_has_any', lambda *a, **k: True)
        seen = []

        def start(tool, wait_s=None):
            seen.append((tool, wait_s))
            return {'running': False, 'error': 'still starting'}
        monkeypatch.setattr(ma, '_start_tool', start)
        got = ma._generate_audio_music('', 'Singing: la la la', 20, '')
        assert seen == [('acestep', ma.SING_START_WAIT_S)]
        # Sized to a refusal (it answers at once); a real start always takes far longer, so a
        # bigger budget only holds the reply (review ad12b914).
        assert 0 < ma.SING_START_WAIT_S <= 2
        assert 'installed but cannot run right now' in got['error']

    def test_every_caller_joins_a_start_already_running(self, monkeypatch):
        """No budget (video, game music): it waits for the start as before, but through the
        runtime's per-tool setup, so a start a sung part left running is joined, never raced by
        a second AceStep (review ad12b914; the face's two-server race, rv_36c0)."""
        done = Future()
        done.set_result({'running': True})
        monkeypatch.setattr(rm.runtime_tool_manager, 'get_tool_status',
                            lambda tool: {'running': False})
        monkeypatch.setattr(rm.runtime_tool_manager, 'setup_tool_async', lambda tool: done)
        monkeypatch.setattr(rm.runtime_tool_manager, 'setup_tool',
                            lambda tool: pytest.fail('a plain setup_tool races a running start'))
        assert ma._start_tool('ltx2') == {'running': True}

    def test_a_start_that_fails_after_the_budget_is_still_logged(self, monkeypatch, caplog):
        """The sung part has moved on; the start it left running still says why it failed."""
        later = Future()
        monkeypatch.setattr(rm.runtime_tool_manager, 'get_tool_status',
                            lambda tool: {'running': False})
        monkeypatch.setattr(rm.runtime_tool_manager, 'setup_tool_async', lambda tool: later)
        with caplog.at_level(logging.WARNING, logger=ma.logger.name):
            ma._start_tool('acestep', wait_s=0.05)
            later.set_result({'running': False, 'error': 'no port within 180 s'})
        assert any('Auto-start of acestep refused: no port within 180 s' in r.getMessage()
                   for r in caplog.records), [r.getMessage() for r in caplog.records]


class _Composer:
    """AceStep at the HTTP edge (core.http_pool.pooled_post): every submit's url and read timeout
    are kept, and it answers as the real one does.  'silent': the connection is accepted and no
    answer comes inside the read timeout (requests' own error and wording).  'answers': the 200
    envelope /release_task sends for a job it queued."""

    def __init__(self, monkeypatch, does):
        self.does, self.submits = does, []
        import core.http_pool as pool
        monkeypatch.setattr(pool, 'pooled_post', self._post)
        monkeypatch.setattr(ma, '_node_has_any', lambda *a, **k: True)
        # Live 2026-12-18 12:42:09: the sidecar's process exists, so the runtime says running,
        # 2 min 20 s before it serves and 5 min before its models are loaded.
        monkeypatch.setattr(ma, '_start_tool', lambda tool, wait_s=None: {'running': True})
        monkeypatch.setattr(ma, '_get_tool_base_url', lambda tool: 'http://127.0.0.1:1')

    def _post(self, url, timeout=None, **kwargs):
        self.submits.append((url, timeout))
        if self.does == 'silent':
            import requests
            raise requests.exceptions.ReadTimeout(
                "HTTPConnectionPool(host='127.0.0.1', port=1): Read timed out. "
                f"(read timeout={timeout})")
        return SimpleNamespace(
            status_code=200,
            json=lambda: {'data': {'task_id': 't1', 'status': 'queued'}, 'code': 200})


class TestASungPartDoesNotWaitForASingerThatDoesNotAnswer:
    """Live 2026-12-18, installed build, user 10202 agent 361: the singer's process was up and its
    models were loading on the CPU.  The start budget was passed over (the runtime said running)
    and the submit waited its 120 s read timeout on the one speech worker: 120.07 s on one sung
    sentence, 219 s on another, and the next replies started 90, 160, 164 and 44 s late."""

    def test_the_submit_of_a_sung_part_waits_only_the_sung_parts_budget(self, monkeypatch, caplog):
        composer = _Composer(monkeypatch, 'silent')
        with caplog.at_level(logging.INFO, logger=ma.logger.name):
            got = ma._generate_audio_music('', 'Singing: la la la', 20, '')
        assert composer.submits == [('http://127.0.0.1:1/release_task', ma.SING_START_WAIT_S)], (
            'a sung part is spoken on the speech worker: its submit waits the sung part\'s '
            f'budget, not the music callers\' read timeout; sent {composer.submits}')
        # What Nunba reads (_synth_media_segment): no task to poll, so the words are spoken now.
        assert got['status'] == 'warming_up' and not got.get('task_id')
        assert any('sung part' in r.getMessage() and 'did not answer' in r.getMessage()
                   for r in caplog.records if r.name == ma.logger.name), (
            'the log says the sung part stopped waiting', [r.getMessage() for r in caplog.records])

    def test_a_music_request_without_words_keeps_its_long_submit(self, monkeypatch):
        """Game sounds, kids background music, the agent's music tool: their callers poll, and a
        cold first request needs the long read so its task id is not lost."""
        composer = _Composer(monkeypatch, 'silent')
        got = ma._generate_audio_music('', 'a calm piano tune', 20, '')
        assert composer.submits == [('http://127.0.0.1:1/release_task', 120)]
        assert got['status'] == 'warming_up'

    def test_a_singer_that_answers_in_time_is_still_given_the_part(self, monkeypatch):
        composer = _Composer(monkeypatch, 'answers')
        got = ma._generate_audio_music('', 'Singing: la la la', 20, '')
        assert len(composer.submits) == 1
        assert got['status'] == 'pending' and got['task_id'] == 'acestep_t1'


class TestAStatusReadWaitsNoLongerThanItsCaller:
    """rv_sing F1: the first job after a singer starts is answered only once AceStep has loaded its
    models on its own event loop, so the status read waited its full 30 s past a sung part's
    deadline.  A 15 s part held the speech worker 32 s (probe); live on build #56 a job accepted
    at 08:40:01.675 had its words spoken at 08:40:38.243.  The caller's own time bounds the read."""

    def test_a_status_read_waits_no_longer_than_the_caller_gives_it(self, monkeypatch):
        composer = _Composer(monkeypatch, 'silent')
        got = json.loads(ma.read_media_status('acestep_t1', timeout=13.0))
        assert composer.submits == [('http://127.0.0.1:1/query_result', 13.0)], (
            f'the read must end when the caller stops waiting; sent {composer.submits}')
        # The answer every reader already takes for "never reached the composer".
        assert got['status'] in ma.MEDIA_FAILED_STATUSES and got['unreachable'] is True
        assert ma._reads_as_still_waking(got['error'])

    def test_a_caller_with_more_time_than_a_read_still_waits_no_longer_than_a_read(self, monkeypatch):
        """rv_sing2 R1: a 120 s part's first read on a loading singer was handed all 120 s and
        held the speech worker 122.4 s; before F1 that read gave up at 30 s.  The caller's time
        can only shorten a read, never lengthen it."""
        composer = _Composer(monkeypatch, 'silent')
        ma.read_media_status('acestep_t1', timeout=120.0)
        assert composer.submits == [('http://127.0.0.1:1/query_result', ma.STATUS_READ_TIMEOUT_S)], (
            f'a read waits no longer than its own limit; sent {composer.submits}')

    def test_a_caller_that_names_no_time_still_waits_30_s(self, monkeypatch):
        """Game sounds, kids music and the agent's own poll are unchanged."""
        composer = _Composer(monkeypatch, 'silent')
        ma.check_media_status('acestep_t1')
        ma.read_media_status('acestep_t1')
        assert composer.submits == [('http://127.0.0.1:1/query_result', 30)] * 2

    def test_the_agents_tool_still_takes_only_the_task_id(self):
        """check_media_status is an LLM tool (register_media_tools): its signature is the schema
        the model sees, so the read's time is not offered to the model."""
        import inspect
        assert list(inspect.signature(ma.check_media_status).parameters) == ['task_id']


class TestTheRefusalIsLogged:
    def test_why_a_music_request_was_not_made_is_in_the_log(self, monkeypatch, caplog):
        monkeypatch.setattr(ma, '_node_has_any', lambda *a, **k: False)
        with caplog.at_level(logging.INFO, logger=ma.logger.name):
            ma._generate_audio_music('', 'Singing: la la la', 20, '')
        assert any('not downloaded' in r.getMessage() for r in caplog.records
                   if r.name == ma.logger.name), [r.getMessage() for r in caplog.records]
