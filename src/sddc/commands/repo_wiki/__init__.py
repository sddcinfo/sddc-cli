"""``sddc repo wiki`` - LLM-generated, line-cited code wiki per repo.

A DeepWiki-style code-architecture wiki, grounded on the existing repo-audit
tier1/tier2 AI scans (``repo_audit``) plus a lean per-file architectural-summary
pass. Every claim on every page ends in a verifiable source citation
(``[src: <path>@<sha12>#L<a>-<b>:<tag>]``) whose tag is re-derived from the repo
tree at build time, so a fabricated or drifted citation fails validation.

Output is committed markdown under ``docs/wiki/`` plus an Astro Starlight
``wiki-site/`` scaffold, published to the repo's own GitHub Pages. A private
``--combined`` view aggregates every repo's wiki inside the monorepo and is never
published. See ``sddc repo wiki``.
"""
