"""B03-03: the simulated control endpoint, promoted to ``repo/tests``.

The implementation lives in :mod:`tests.b03_simulation.fake_action_server`, which is
standard-library only and imports no product module. This package exists so the files
are part of the repository test tree (not a delivery-only prototype) and so a plain
``python -m unittest`` / ``pytest`` run can find them.
"""
from __future__ import annotations

__all__ = ["fake_action_server"]
