"""Shared fakes for the server tests. Standard library plus aiohttp only."""
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))

# server.py imports mss at module level; screen capture is never exercised here.
if "mss" not in sys.modules:
    try:
        import mss  # noqa: F401
    except ImportError:
        sys.modules["mss"] = types.ModuleType("mss")

import server as S  # noqa: E402


class FakeController:
    """Records input calls instead of driving a real mouse or keyboard."""

    available = True

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def record(*args, **kwargs):
            self.calls.append((name, args))

        return record


def make_config(**overrides):
    base = dict(host="127.0.0.1", port=0, pin=None, quality=70, fps=15, width=1280,
                monitor=1, chrome="chrome", terminal="wt", claude="claude", presets_path=None,
                clipboard_read=False)
    base.update(overrides)
    return S.Config(**base)


def make_app(ctl=None, log_tail=None, file_pull=None, event_rules=None, usage_insights=None, **cfg_overrides):
    """Build the real app with a fake controller. Capture is stubbed so no screen is needed."""
    S._grab_frame = lambda i: (_ for _ in ()).throw(RuntimeError("capture disabled in tests"))
    return S.build_app(make_config(**cfg_overrides), ctl or FakeController(),
                       custom_presets=None, log_tail=log_tail, file_pull=file_pull,
                       event_rules=event_rules, usage_insights=usage_insights)
