"""Source adapters for the attention sweep (`sweep.py`).

An adapter is one module exposing:
  NAME, LABEL, HELP           — its key in `data/sweep.json`, display name, one-line help
  normalize(opts) -> dict     — its OWN options cleaned for storage (never "enabled")
  collect(opts, cursor) -> (items, new_cursor) | None
      items: [{"ref", "ts", "title", "text", "link"?}]; `source` is filled in here.
      None = the read FAILED: the sweep keeps that source's cursor, so nothing is skipped.
      `cursor` is opaque to the core: whatever the adapter returned last time (None at first).

Adapters READ only. Adding one = a module here + a line in `_ADAPTERS`; nothing in the core
names a vendor. Listed explicitly (no directory scan), so a stray file can never become one.
"""
from ui import trace

from . import github_notifications, slack_channels

_ADAPTERS = {m.NAME: m for m in (github_notifications, slack_channels)}


def get(name):
    return _ADAPTERS.get(name)


def label(name):
    m = _ADAPTERS.get(name)
    return m.LABEL if m else name


def catalog():
    return [{"name": m.NAME, "label": m.LABEL, "help": m.HELP} for m in _ADAPTERS.values()]


def collect(name, opts, cursor):
    m = _ADAPTERS.get(name)
    if not m:
        return None
    try:
        got = m.collect(opts, cursor)
    except Exception as e:  # noqa: BLE001 - one broken adapter must not stop the sweep
        trace("SWEEP", f"{name}: collect raised ({str(e)[:120]})")
        return None
    if got is None:
        return None
    items, cur = got
    return [{**i, "source": name} for i in items], cur
