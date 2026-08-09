"""Codex as the sole external judge - it validates, it never authors.

Two roles, both ported from autoswe's ``deploy/codex-rubric.py`` invocation
(``codex exec --skip-git-repo-check --model <_MODEL> -c
model_reasoning_effort=xhigh`` with stdin fed the prompt, so codex never blocks
on an interactive prompt):

1. :func:`validate_record` - judge one non-``keep`` recommendation against a
   rubric. Only ``agree:true`` makes a finding apply-eligible.
2. :func:`repo_sweep` - an independent per-repo pass over the structured
   inventory to catch false-deletes (load-bearing files marked for removal) and
   missed cleanup. The second opinion against single-model blind spots.

All payloads are built by :mod:`redact` first: structured/normalized, never raw
file text (unless an explicit ``allow_raw`` override is passed through).
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import shutil
import subprocess

from . import redact
from .store import CodexVerdict

TIMEOUT_S = 420
# The judge deliberately runs the flagship codex tier (now gpt-5.6-sol,
# previously gpt-5.5), not the faster gpt-5.3-codex-spark tier. The A/B
# (scripts/compare_codex_models.py, run against gpt-5.5) showed spark is
# systematically more permissive on the apply-critical path: it approved a
# delete the flagship vetoed, and it inconsistently caught a load-bearing
# file the flagship reliably flags. For a gate that exists to PREVENT wrong
# deletions before a public release, the ~1 min it saves is not worth it.
# The real speedup is the concurrency fan-out below, not the model.
_MODEL = "gpt-5.6-sol"
# Per-record judgements are independent IO-bound subprocesses (codex waits on
# the API), so they fan out across a bounded pool rather than running serially.
# A large repo can carry hundreds of clean/delete findings (meetingscribe ~200),
# so serial would run ~20 min; a wide pool collapses that to a couple of minutes.
# Bounded so the box can't spawn an unbounded swarm of codex node processes.
_MAX_WORKERS = 16

RUBRIC_DELETE = (
    "You are validating a proposal to DELETE a file from a repo before it is "
    "published publicly. You are given only structured metadata (no file "
    "contents). A delete is correct only if the file is genuinely obsolete AND "
    "structurally unreachable. If entrypoint_signals is non-empty, the file is "
    "reachable and the delete is WRONG. Answer JSON: "
    '{"agree": bool, "reason_code": "kebab-slug", "reason": "one sentence"}.'
)
RUBRIC_CLEAN = (
    "You are validating a proposal to STRIP flagged lines from a file before "
    "public release. You are given rule ids and NORMALIZED line renderings "
    "(private specifics replaced by typed placeholders). Agree if the rendered "
    "lines genuinely read as: past-tense changelog narrative, migration "
    "commentary, internal project/plan references, or noise-comment narration. "
    "House style bans narration comments: a full-line comment that merely "
    "restates the statement below it ('# Create the profile', '# Check if the "
    "process is alive') is noise and SHOULD be stripped; findings with rule id "
    "noise-comment.narration were matched by a precision-tuned detector and "
    "deserve agreement unless the rendered line clearly documents a WHY "
    "(constraint, invariant, gotcha, rationale). Do NOT agree for legitimate "
    "why-documentation. Answer "
    'JSON: {"agree": bool, "reason_code": "kebab-slug", "reason": "one sentence"}.'
)
RUBRIC_SWEEP = (
    "You are a release reviewer. Given a structured inventory (path, path_class, "
    "classification, proposed action, entrypoint_signals) of an automated audit, "
    "identify (a) false_delete: paths proposed for deletion that look "
    "load-bearing (entrypoints, packaging, CI, docs-linked), and (b) missed: "
    "paths proposed keep that look like obvious one-off/migration/dead artifacts. "
    'Answer JSON: {"false_delete": [paths], "missed": [paths], "reason": "..."}.'
)


def rubric_hash() -> str:
    h = hashlib.sha256()
    for t in (RUBRIC_DELETE, RUBRIC_CLEAN, RUBRIC_SWEEP, _MODEL):
        h.update(t.encode())
    return h.hexdigest()


def codex_available() -> bool:
    return shutil.which("codex") is not None


def _extract_section(raw: str) -> str:
    """codex exec delimits sections with bare 'codex' / 'tokens used' lines."""
    out: list[str] = []
    in_codex = False
    for ln in raw.splitlines():
        s = ln.strip()
        if s == "codex":
            in_codex, out = True, []
            continue
        if s == "tokens used":
            if in_codex:
                return "\n".join(out).strip()
            in_codex = False
            continue
        if in_codex:
            out.append(ln)
    return "\n".join(out).strip() if out else raw.strip()


def _run_codex(prompt: str, model: str | None = None) -> str:
    """One non-interactive codex call. Returns "" on failure.

    The prompt is fed on STDIN (``codex exec -``), not as an argv element - a
    repo-sweep payload for a large repo (1000+ records) overflows ARG_MAX and
    raises ``OSError: Argument list too long`` if passed on the command line.

    ``model`` overrides the module default per call; concurrent callers that
    need different models must pass it here rather than mutating ``_MODEL``
    (a thread pool racing on the global attributes verdicts to the wrong
    model).
    """
    try:
        proc = subprocess.run(
            [
                "codex",
                "exec",
                "--skip-git-repo-check",
                "--model",
                model or _MODEL,
                "-c",
                "model_reasoning_effort=xhigh",
                "-",
            ],
            input=prompt,
            text=True,
            capture_output=True,
            timeout=TIMEOUT_S,
        )
    except subprocess.TimeoutExpired, FileNotFoundError, OSError:
        return ""
    if proc.returncode != 0 and not proc.stdout.strip():
        return ""
    return _extract_section(proc.stdout)


def _parse_obj(raw: str) -> dict | None:
    raw = raw.strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end == -1:
        return None
    try:
        obj = json.loads(raw[start : end + 1])
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def validate_record(record, *, allow_raw: bool = False, model: str | None = None) -> CodexVerdict:
    """Validate one record's non-``keep`` recommendation. Returns a verdict.

    ``agree=None`` means the judgement could not be obtained (codex absent /
    failed); the apply gate treats that as "not validated" → not eligible.
    ``model`` selects the codex model for this call (default ``_MODEL``).
    """
    action = record.recommendation.action
    if action == "keep":
        return CodexVerdict(agree=None, reason_code="not-applicable")
    if action == "delete":
        payload = redact.build_delete_payload(record)
        rubric = RUBRIC_DELETE
    else:  # clean
        payload = redact.build_clean_payload(record, allow_raw=allow_raw)
        rubric = RUBRIC_CLEAN
    prompt = f"{rubric}\n\nINPUT:\n{json.dumps(payload, indent=2)}"
    obj = _parse_obj(_run_codex(prompt, model=model))
    if obj is None:
        return CodexVerdict(agree=None, reason_code="codex-unavailable")
    return CodexVerdict(
        agree=bool(obj.get("agree")),
        reason_code=str(obj.get("reason_code", "")),
        reason=str(obj.get("reason", "")),
    )


def validate_and_sweep(records, targets, *, allow_raw: bool = False) -> tuple[int, dict]:
    """Judge every in-``targets`` record and run the repo sweep, all concurrent.

    The serial alternative ran one ~6s codex call per finding plus the sweep
    back-to-back, so a handful of findings stacked into minutes. These calls are
    independent, so they fan out across a bounded thread pool (the sweep rides
    the same pool). Records are mutated in place with their verdicts; returns
    ``(n_validated, sweep_dict)``. Wall time collapses to roughly the slowest
    single call instead of the sum.
    """
    to_judge = [r for r in records if r.recommendation.action in targets]
    with concurrent.futures.ThreadPoolExecutor(max_workers=_MAX_WORKERS) as ex:
        fut_sweep = ex.submit(repo_sweep, records)
        fut_recs = {ex.submit(validate_record, r, allow_raw=allow_raw): r for r in to_judge}
        for fut, rec in fut_recs.items():
            rec.codex_verdict = fut.result()
        sweep = fut_sweep.result()
    return len(to_judge), sweep


def repo_sweep(records, *, model: str | None = None) -> dict:
    """Independent per-repo adversarial pass. Returns false_delete/missed paths.

    ``model`` overrides the module default for this call; concurrent callers
    that need different models must pass it here rather than mutating ``_MODEL``
    (a thread pool racing on the global attributes the sweep to the wrong model).
    """
    inventory = [
        {
            "path": r.path,
            "path_class": redact.path_class(r.path),
            "classification": r.classification,
            "action": r.recommendation.action,
            "entrypoint_signals": sorted(r.entrypoint_signals),
        }
        for r in records
    ]
    prompt = f"{RUBRIC_SWEEP}\n\nINVENTORY:\n{json.dumps(inventory, indent=2)}"
    obj = _parse_obj(_run_codex(prompt, model=model)) or {}
    valid = {r.path for r in records}
    return {
        "false_delete": [p for p in obj.get("false_delete", []) if p in valid],
        "missed": [p for p in obj.get("missed", []) if p in valid],
        "reason": str(obj.get("reason", "")),
    }
