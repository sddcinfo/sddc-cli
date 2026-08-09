"""``sddc repo dependabot`` - GitHub-side Dependabot lifecycle across an owner's repos.

Maintains Dependabot config, PRs, and alerts on GitHub (the counterpart to
``sddc repo audit deps``, which audits local pins for being behind latest).

Two facts drive the design:

* Every generated config targets ``dev``. The private repos are the source of
  truth and ``main`` is a release alias rewritten from ``dev`` on publish, so a
  Dependabot PR opened against ``main`` is auto-closed unmerged.
* Alert acceptance lives in the committed security baselines
  (``.repo-audit/<project>.security.baseline.json``). The GitHub alert state is
  derived from that file (accepted GHSAs are dismissed as tolerable risk); it is
  never hand-edited on GitHub, so a wipe-and-republish can always re-derive it.

Implementation is split across :mod:`._core` (GitHub I/O + orchestration; the
single ``gh`` monkeypatch seam) and :mod:`._rules` (pure drift-rule + generator
logic) to stay under the repo's hard file-size limit.
"""

from __future__ import annotations

from .cli import dependabot

__all__ = ["dependabot"]
