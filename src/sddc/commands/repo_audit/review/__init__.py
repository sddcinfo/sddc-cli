"""Deep-review findings tier: agent-detected, adversarially verified, baselined.

Third committed artifact class alongside the language and security tiers:

* committed ``.repo-audit/<repo>.review.json`` (enumerated, prose-free)
* gitignored ``~/.sddc/repo-audit/<repo>.review.full.json`` (adds prose)
* committed ``.repo-audit/<repo>.review.baseline.json`` (accepted identities)

Produced by the deep-review Claude Code workflow (state repo,
``.claude/workflows/deep-review.js``) via ``sddc repo audit review ingest``.
"""

from . import baseline, cli, model, report, schema, store, worklist

__all__ = ["baseline", "cli", "model", "report", "schema", "store", "worklist"]
