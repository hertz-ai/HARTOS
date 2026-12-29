"""A server started as ``python hart_intelligence_entry.py`` can push.

The cloud container starts HARTOS that way (Dockerfile CMD), so the entry
module was ``__main__`` only and every lookup by its name missed: on
2026-12-21 the cloud answered a phone's kept message and dropped it
("publish_agent_message: HARTOS publish_async unresolvable; ... not
delivered").  The entry now registers itself under its own name.

The real file is started as a script in its own process and stopped at its
first HARTOS import, so this runs in a second and loads no model, opens no
port and reads no data.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

ENTRY = Path(__file__).resolve().parents[2] / 'hart_intelligence_entry.py'

# Python imports sitecustomize before it runs the script.
STOP_AT_FIRST_HARTOS_IMPORT = '''
import json, os, sys

class Stop:
    def find_spec(self, name, path=None, target=None):
        if name != 'core.event_loop':
            return None
        sys.meta_path.remove(self)
        main = sys.modules['__main__']
        main.publish_async = 'the running server'
        from core.safe_hartos_attr import hartos_loaded, safe_hartos_attr
        import hart_intelligence_entry
        print(json.dumps({
            'loaded': hartos_loaded(),
            'push': safe_hartos_attr('publish_async'),
            'same_module': hart_intelligence_entry is main,
        }), flush=True)
        os._exit(0)

sys.meta_path.insert(0, Stop())
'''


def test_the_entry_run_as_a_script_is_found_by_its_own_name(tmp_path):
    (tmp_path / 'sitecustomize.py').write_text(STOP_AT_FIRST_HARTOS_IMPORT)
    env = {**os.environ, 'PYTHONPATH': str(tmp_path)}
    done = subprocess.run([sys.executable, str(ENTRY)], cwd=ENTRY.parent, env=env,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr[-2000:]
    assert json.loads(done.stdout.strip().splitlines()[-1]) == {
        'loaded': True, 'push': 'the running server', 'same_module': True}
