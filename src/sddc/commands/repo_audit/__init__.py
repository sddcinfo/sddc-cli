"""``sddc repo audit`` - AI-cached file-metadata audit for public-release prep.

Scans a repo's tracked files, builds a persistent per-file metadata database
(so unchanged files are never re-scanned), flags cleanup opportunities (dead
code, one-off / migration scripts, stale files) and disqualifying content
(past-tense changelog language, migration commentary, project / plan
references), validates findings with codex, and gates an ``apply`` step behind
human approval.

The design ports three proven subsystems:

* autoswe's ``source_index`` - content-hash freshness + a serial, priority-10
  local-Qwen client that defers when the GPU is busy.
* autoswe's ``deploy/codex-rubric.py`` - codex as the sole external judge
  (it validates, it never authors).
* sddc-cli's publish rails (``precommit``/``repo preflight``) - the regex rule
  infrastructure and the leak-scan discipline.

Storage is split into two tiers so the cache itself never re-leaks private
content into committed history (see :mod:`sddc.commands.repo_audit.store`):

* committed, fully-enumerated ``.repo-audit/<repo>.jsonl`` (no free text), and
* gitignored ``~/.sddc/repo-audit/<repo>.full.jsonl`` (prose + excerpts, local).
"""
