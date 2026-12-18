"""The face setup's start mark for test stand-ins (#305, rv_jvface F1).

One copy, imported by the face tests whose stand-in RuntimeToolManager needs a
``vram`` (rv_305h m5; the precedent is tests/unit/loading_engine.py).
"""
import importlib
import types


def start_marks(**more):
    """The face setup's start mark on a real VRAMManager and nothing else of it
    (``more``: any other answer this stand-in gives), one per stand-in so no
    mark outlives it."""
    vm = importlib.import_module('integrations.service_tools.vram_manager').VRAMManager()
    return types.SimpleNamespace(start_began=vm.start_began, start_ended=vm.start_ended,
                                 start_under_way=vm.start_under_way, **more)
