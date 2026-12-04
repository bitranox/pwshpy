"""The environment a started child gets: the caller's mapping plus what Windows needs to start.

A child started on Windows with an environment that lacks ``SYSTEMROOT`` dies before its first
line runs, so every place that hands ``env=`` to ``subprocess`` passes it through here.

Contents:
    * :func:`child_environment` - ``env`` as the child's whole environment, plus the caller's
      ``SYSTEMROOT`` on Windows when the mapping has none.

The process runner (:mod:`.process_exec`) and the Windows job tree (:mod:`.process_tree_windows`)
both import it; it imports nothing of pwshpy, so neither import closes a cycle through
:mod:`.process_tree`. The tree reaper (:mod:`._tree_reaper`) keeps its own copy: it runs
stdlib-only under ``-I`` and cannot import pwshpy. ``tests/test_process_exec.py`` runs both.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping

#: The variables no Windows program starts without: lacking SYSTEMROOT, Winsock fails to load
#: (WinError 10106) and Python stops at 'failed to get random numbers', before the first line runs.
_WINDOWS_START_VARIABLES = ("SYSTEMROOT",)


def child_environment(env: Mapping[str, str] | None) -> dict[str, str] | None:
    """``env`` as the child's whole environment, plus the caller's SYSTEMROOT on Windows when it has none.

    None stays None: the child inherits the caller's environment.

    Args:
        env: The child's whole environment, or None to inherit the caller's.

    Returns:
        A new mapping (the caller's ``env`` is not changed), or None.

    Example:
        >>> child_environment(None) is None
        True
        >>> sys.platform == "win32" or child_environment({"A": "1"}) == {"A": "1"}
        True
    """
    if env is None:
        return None
    given = dict(env)
    carried = {name: os.environ[name] for name in _WINDOWS_START_VARIABLES if _lacks_on_windows(given, name)}
    return {**carried, **given}


def _lacks_on_windows(env: Mapping[str, str], name: str) -> bool:
    """Whether a Windows child would start without ``name`` though the caller has it (names compare case-blind)."""
    return sys.platform == "win32" and name in os.environ and all(key.upper() != name for key in env)


__all__ = ["child_environment"]
