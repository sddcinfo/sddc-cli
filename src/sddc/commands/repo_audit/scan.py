"""Scan orchestration: regex + dependency graph + Qwen → per-file findings.

Combines the cheap, always-recomputed tiers (regex content rules + structural
reachability) with the expensive, cached AI tier (Qwen classification). The AI
tier is the only thing keyed on the content hash + policy version; reachability
is recomputed every run so a ``delete`` recommendation can never survive a new
importer/link appearing in another file.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import allowlist as allowlist_mod
from . import codex, depgraph, llm, rules, store, walk
from .store import CodexVerdict, FileRecord, Finding, Recommendation

# Files larger than this are regex-only on the AI tier. The lean per-file schema
# makes the AI answer size-independent (one {file_path,class,reason} object
# regardless of input), so the only cost of a large file is its prefill - which
# the 262K-token backend context absorbs. Default 600KB covers every tracked
# *text* file in the fleet (the largest is a ~488KB vendored xterm.js); genuine
# source code is line-ceiling-capped at ~1000 lines (~40KB), so anything above
# that is vendored / fixtures / generated and classifies trivially. A file that
# still overflows context is rejected by vLLM and recorded as a failure (never a
# silent skip). Override via env.
_MAX_AI_BYTES = max(40_000, int(os.environ.get("SDDC_AUDIT_MAX_AI_BYTES", "600000")))
# Bytes of file content per Qwen batch. Kept small so the JSON answer for the
# whole batch fits inside the token budget; oversized batches truncate
# (finished_reason=length), fail to parse, and force wasteful split-retries.
_BATCH_BYTES = 12_000
_AI_MAX_TOKENS = 12_000
# Hard cap on files per batch. The model reliably returns one JSON entry per file
# only for small batches; with many files it silently omits some from its answer
# ("dropped"). 6 keeps every file accounted for. Bytes + this cap, whichever first.
_BATCH_MAX_FILES = 6
# Batches dispatched concurrently to the Qwen tier. Default 8, matching
# llm.MAX_NUM_SEQS: that is the MacBook oMLX backend's proven envelope, and
# overloading it has wedged Metal (a physical reboot to clear). The old 16 came
# from the GB10 vLLM measurements (4->16 wide roughly doubled aggregate decode
# throughput, 16->32 added only ~33%); raise it back via env only when pointed at
# a backend that wide. Each in-flight call still self-throttles via
# llm.wait_until_idle where the backend reports metrics, so this is a ceiling.
_AI_CONCURRENCY = max(1, int(os.environ.get("SDDC_AUDIT_AI_CONCURRENCY", "8")))
# How many times to re-attempt a single (unsplittable) batch whose call succeeded
# but returned an unparseable/empty body. The model is stochastic at temperature>0,
# so a big lone file that fails to parse usually classifies on a retry. Bounds the
# retry loop so a deterministically-bad file still terminates as a recorded failure.
_UNPARSEABLE_RETRIES = max(1, int(os.environ.get("SDDC_AUDIT_UNPARSEABLE_RETRIES", "3")))

_OBSOLETE = {"dead", "one-off", "migration", "stale", "generated"}
# Line-level finding kinds that mean "revise before publish" (a clean action).
_REVISION_KINDS = store.REVISION_KINDS

# Classification-ONLY schema. The model reliably returns one entry per file with
# this lean shape; the previous 8-key + nested-findings schema overloaded it and it
# silently dropped or timed out on a third of files (validated 2026-06-04). The
# professionalism / language findings now come entirely from the deterministic regex
# tier (rules.py), which covers the same kinds; the AI tier's unique job is the
# obsolescence judgment regex cannot make.
PROMPT_HEADER = """You are auditing files from a private repository about to be published as a \
public open-source project. For EACH file below, classify whether it should survive \
publication, judging only from its content and apparent purpose:

- keep: a normal, current source / doc / config / test file that belongs in the project.
- dead: code with no remaining purpose (unused, fully superseded, commented-out wholesale).
- one-off: a throwaway migration / backfill / one-time script never meant to ship.
- migration: a transitional shim kept only for an already-completed migration.
- stale: an artifact whose purpose no longer exists (an old plan, a retired experiment).
- generated: machine-generated output checked into git.

Prefer "keep" unless the file is genuinely obsolete.

Return ONLY a JSON array with one object for EVERY file, each with EXACTLY these keys:
[{"file_path": "<relative path exactly as given>", "class": "keep|dead|one-off|migration|stale|generated", "reason": "<short kebab-slug>"}]
No prose, no markdown fence.

FILES:
"""


def prompt_hash() -> str:
    """Hash the classification prompt so any change to it re-keys the cache."""
    return hashlib.sha256(PROMPT_HEADER.encode()).hexdigest()


def build_policy(root: Path, repo_inventory_hash: str) -> dict:
    return {
        "rules_hash": rules.rules_hash(),
        "prompt_hash": prompt_hash(),
        "rubric_hash": codex.rubric_hash(),
        "model_id": llm.model_id() if llm.backend_available() else llm._FALLBACK_MODEL,
        "repo_inventory_hash": repo_inventory_hash,
    }


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ── documentation accuracy / cross-doc consistency ─────────────
_DOC_BYTES_CAP = 40_000

DOC_PROMPT = """You are auditing a project's documentation for accuracy and consistency \
before public release.

PROJECT FACTS (ground truth derived from the repo's manifests and layout):
{facts}

Below are the project's documentation files. Flag any statement that:
- misrepresents the project: a command, flag, install step, path, port, or feature \
that does not match the PROJECT FACTS or that the project does not actually provide;
- is inconsistent across documents: a version, name, port, command, or instruction \
stated one way in one file and differently in another;
- is stale: describes removed or renamed functionality.

Return ONLY a JSON array: [{{"file": "<relative path exactly as given>", "line": <int>, \
"issue": "<one sentence>"}}]. Return [] if the docs are accurate and consistent. No \
prose, no markdown fence.

DOCS:
"""


def _project_facts(root: Path) -> str:
    facts: list[str] = []
    pj = walk.read_text(root, "pyproject.toml")
    if pj:
        try:
            data = tomllib.loads(pj)
            proj = data.get("project", {})
            if proj.get("name"):
                facts.append(f"python package name: {proj['name']}")
            if proj.get("version"):
                facts.append(f"version: {proj['version']}")
            if proj.get("requires-python"):
                facts.append(f"requires-python: {proj['requires-python']}")
            scripts = list((proj.get("scripts") or {}).keys())
            if scripts:
                facts.append(f"console scripts: {', '.join(scripts)}")
        except tomllib.TOMLDecodeError, AttributeError:
            pass
    npm = walk.read_text(root, "package.json")
    if npm:
        try:
            data = json.loads(npm)
            if data.get("name"):
                facts.append(f"npm package name: {data['name']}")
            if data.get("version"):
                facts.append(f"npm version: {data['version']}")
            scripts = list((data.get("scripts") or {}).keys())
            if scripts:
                facts.append(f"npm scripts: {', '.join(scripts)}")
        except json.JSONDecodeError:
            pass
    top = sorted({Path(f).parts[0] for f in walk.auditable_files(root) if "/" in f})
    if top:
        facts.append(f"top-level directories: {', '.join(top)}")
    return "\n".join(f"- {f}" for f in facts) or "- (no manifest facts found)"


def _doc_consistency_pass(root: Path, chat_fn) -> list[dict]:
    """One whole-repo Qwen call over all docs; returns [{file, line, issue}]."""
    docs = [f for f in walk.auditable_files(root) if f.lower().endswith(".md")]
    # READMEs first, then the rest, accumulating up to the byte cap.
    docs.sort(key=lambda f: (0 if "readme" in f.lower() else 1, f))
    body, used = [], 0
    for rel in docs:
        text = walk.read_text(root, rel)
        if not text:
            continue
        numbered = "\n".join(f"{i}: {ln}" for i, ln in enumerate(text.splitlines(), 1))
        chunk = f"\n### FILE: {rel}\n{numbered}"
        if used + len(chunk) > _DOC_BYTES_CAP:
            break
        used += len(chunk)
        body.append(chunk)
    if not body:
        return []
    prompt = DOC_PROMPT.format(facts=_project_facts(root)) + "".join(body)
    try:
        raw = chat_fn(prompt, max_tokens=_AI_MAX_TOKENS)
    except Exception:
        return []
    data = _parse_array(raw)
    if not data:
        return []
    return [d for d in data if isinstance(d, dict) and d.get("file")]


# ── per-file architectural summary (LLM-wiki grounding) ────────
# A SEPARATE lean pass. The cleanup classification schema above is deliberately
# kept to three keys because adding columns made Qwen silently drop ~1/3 of files
# (validated 2026-06-04). The wiki needs a different per-file fact - an
# architectural role + a one/two-sentence summary - so it runs as its own pass
# with its own lean schema, its own prompt hash, and its own gitignored cache
# (``store.wiki_summary_path``). It NEVER touches the committed prose-free store.
WIKI_SUMMARY_HEADER = """You are documenting a software repository for a code wiki. For EACH file \
below, describe what it is, judging only from its content. Be concrete and factual; name the \
key responsibility, not generic filler.

Return ONLY a JSON array with one object for EVERY file, each with EXACTLY these keys:
[{"file_path": "<relative path exactly as given>", "role": "<2-6 word role, e.g. 'HTTP route handlers' or 'CLI entrypoint'>", "summary": "<one or two plain sentences: what this file does and how it fits the system>"}]
No prose, no markdown fence.

FILES:
"""


def wiki_prompt_hash() -> str:
    """Hash the wiki-summary prompt so any change to it re-keys the wiki cache."""
    return hashlib.sha256(WIKI_SUMMARY_HEADER.encode()).hexdigest()


def _load_wiki_summaries(repo: str) -> dict[str, dict]:
    fp = store.wiki_summary_path(repo)
    if not fp.exists():
        return {}
    out: dict[str, dict] = {}
    for line in fp.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict) and rec.get("path"):
            out[rec["path"]] = rec
    return out


def _write_wiki_summaries(repo: str, summaries: dict[str, dict]) -> None:
    fp = store.wiki_summary_path(repo)
    fp.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(summaries[p], sort_keys=True) for p in sorted(summaries)]
    fp.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def wiki_summary_scan(root, name: str, *, full: bool = False, persist: bool = True) -> dict:
    """Build/refresh per-file architectural summaries for the wiki (cached).

    Mirrors :func:`scan_repo`'s freshness model but on its own cache keyed by
    ``sha256 + wiki_prompt_hash + model_id``. ``persist=False`` (used on temporary
    release clones, together with an explicit canonical ``name``) computes without
    writing the cache file. Returns ``{summaries, ...counts}``; ``summaries`` maps
    ``rel -> {path, role, summary, ...}`` for every file we could summarize.
    """
    per_file, _ = walk.inventory(root)
    wph = wiki_prompt_hash()
    model = llm.model_id() if llm.backend_available() else llm._FALLBACK_MODEL
    prior = _load_wiki_summaries(name)

    def _fresh(rel: str, sha: str) -> bool:
        c = prior.get(rel)
        return bool(c and c.get("sha256") == sha and c.get("prompt_hash") == wph and c.get("model_id") == model)

    need_ai: list[tuple[str, str]] = []
    for rel, sha in per_file.items():
        if not full and _fresh(rel, sha):
            continue
        text = walk.read_text(root, rel)
        if text is not None and len(text.encode("utf-8", "ignore")) <= _MAX_AI_BYTES:
            need_ai.append((rel, text))

    results: dict[str, dict] = {}
    failures: dict[str, str] = {}
    ai_up = llm.backend_available()
    if ai_up and need_ai:
        results, failures = _ai_classify(need_ai, llm.chat, WIKI_SUMMARY_HEADER)

    summaries: dict[str, dict] = {}
    for rel, sha in per_file.items():
        if rel in results:
            r = results[rel]
            summaries[rel] = {
                "path": rel,
                "sha256": sha,
                "role": str(r.get("role", ""))[:80],
                "summary": str(r.get("summary", ""))[:600],
                "prompt_hash": wph,
                "model_id": model,
            }
        elif rel in prior and prior[rel].get("sha256") == sha:
            summaries[rel] = prior[rel]  # carry forward fresh cached summary

    if persist:
        _write_wiki_summaries(name, summaries)

    fail_breakdown: dict[str, int] = {}
    for reason in failures.values():
        fail_breakdown[reason] = fail_breakdown.get(reason, 0) + 1
    return {
        "repo": name,
        "backend_up": ai_up,
        "total": len(per_file),
        "summarized": len(summaries),
        "ai_failures": fail_breakdown,
        "summaries": summaries,
    }


def _make_batches(items: list[tuple[str, str]]) -> list[list[tuple[str, str]]]:
    batches: list[list[tuple[str, str]]] = []
    cur: list[tuple[str, str]] = []
    size = 0
    for rel, text in items:
        b = len(text.encode("utf-8", "ignore"))
        if cur and (size + b > _BATCH_BYTES or len(cur) >= _BATCH_MAX_FILES):
            batches.append(cur)
            cur, size = [], 0
        cur.append((rel, text))
        size += b
    if cur:
        batches.append(cur)
    return batches


def _parse_array(raw: str) -> list[dict] | None:
    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0]
    start, end = raw.find("["), raw.rfind("]")
    if start != -1 and end != -1 and end > start:
        try:
            data = json.loads(raw[start : end + 1])
        except json.JSONDecodeError:
            data = None
        if isinstance(data, list):
            return data
    # Single-file batches: the model reliably DROPS the array wrapper and returns
    # a bare {object} ("Return ONLY a JSON array" notwithstanding). This is
    # deterministic, so retrying never fixes it - accept the lone object and wrap
    # it. (Large files always batch alone, so this accounted for the full
    # persistent-"unparseable" cohort.)
    ostart, oend = raw.find("{"), raw.rfind("}")
    if ostart != -1 and oend != -1 and oend > ostart:
        try:
            obj = json.loads(raw[ostart : oend + 1])
        except json.JSONDecodeError:
            return None
        if isinstance(obj, dict):
            return [obj]
    return None


def _ai_classify(items: list[tuple[str, str]], chat_fn, prompt_header: str) -> tuple[dict[str, dict], dict[str, str]]:
    """Run the Qwen tier over a list of (rel, text); return (results, failures).

    Mirrors autoswe's half-split retry: a batch that fails to parse is split and
    each half retried once. ``failures`` maps each unrecoverable file to WHY it
    failed (a raised error type like ``TimeoutError``, ``empty-response``, or
    ``unparseable``) so the caller can report it instead of a silent ``pending``."""
    out: dict[str, dict] = {}
    failures: dict[str, str] = {}
    lock = threading.Lock()

    def run(batch: list[tuple[str, str]], depth: int) -> None:
        if not batch:
            return
        body = prompt_header + "\n".join(f"\n### FILE: {rel}\n{text}" for rel, text in batch)
        err = ""
        try:
            raw = chat_fn(body, max_tokens=_AI_MAX_TOKENS)
        except Exception as e:
            raw, err = "", type(e).__name__
        data = _parse_array(raw)
        if data is None:
            if len(batch) > 1 and depth < 3:
                mid = len(batch) // 2
                run(batch[:mid], depth + 1)
                run(batch[mid:], depth + 1)
                return
            # Single (or split-exhausted) batch that won't parse. When the call
            # SUCCEEDED but the body was unparseable/empty, the model was just
            # stochastic (temperature>0) - a big lone file classifies cleanly on
            # a re-attempt (verified by probe). Retry the same batch a couple of
            # times before giving up. We do NOT retry on a raised exception (a
            # genuine timeout would burn the budget N×); wait_until_idle already
            # absorbs GPU-busy deferral.
            if not err and depth < _UNPARSEABLE_RETRIES:
                run(batch, depth + 1)
                return
            # Leaf failure: record WHY per file - a raised error (e.g. a timeout),
            # an empty body, or a non-empty-but-unparseable body (truncation).
            reason = err or ("unparseable" if raw.strip() else "empty-response")
            with lock:
                for rel, _ in batch:
                    if rel not in out:
                        failures[rel] = reason
            return
        # Distinct batches own disjoint files, but guard the shared dict anyway.
        with lock:
            for entry in data:
                if isinstance(entry, dict) and entry.get("file_path"):
                    out[entry["file_path"]] = entry
                    failures.pop(entry["file_path"], None)
            missing = [b for b in batch if b[0] not in out]
        # Files the model omitted from a parse-able answer: retry them individually
        # while we have split budget; otherwise record them as "dropped" so the
        # reason is counted rather than silently lost.
        if missing:
            if len(missing) < len(batch) and depth < 3:
                for one in missing:
                    run([one], depth + 1)
            else:
                with lock:
                    for rel, _ in missing:
                        failures.setdefault(rel, "dropped")

    batches = _make_batches(items)
    workers = max(1, min(_AI_CONCURRENCY, len(batches)))
    if workers == 1:
        for batch in batches:
            run(batch, 0)
    else:
        # Dispatch batches concurrently; each worker's chat call still self-throttles
        # via llm.wait_until_idle, so we fill the backend's free seqs without piling on.
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ai-scan") as ex:
            list(ex.map(lambda b: run(b, 0), batches))
    return out, failures


def _derive(
    classification: str, findings: list[Finding], signals: list[str], confidence: float, reason_code: str
) -> Recommendation:
    obsolete = classification in _OBSOLETE
    reachable = depgraph.has_entrypoint(signals)
    needs_revision = any(f.kind in _REVISION_KINDS for f in findings)
    if obsolete and not reachable:
        return Recommendation("delete", confidence, reason_code or classification)
    if obsolete and reachable:
        return Recommendation("keep", confidence, f"reachable-{classification}")
    if needs_revision:
        return Recommendation("clean", confidence or 0.5, reason_code or "needs-revision")
    return Recommendation("keep", confidence, reason_code or "no-issues")


def scan_repo(root, name: str, *, ai: bool = True, full: bool = False) -> dict:
    """Build/refresh the metadata DB for one repo. Returns a summary dict."""
    per_file, inv_hash = walk.inventory(root)
    policy = build_policy(root, inv_hash)
    prompt_header = PROMPT_HEADER
    prior = store.load(name)
    graph = depgraph.RepoGraph(root)
    allow = allowlist_mod.load_allowlist(Path(root))  # committed .repo-audit-allowlist.yaml

    ai_up = ai and llm.backend_available()
    # Files needing the AI tier this run (changed/new or policy-bumped).
    need_ai: list[tuple[str, str]] = []
    texts: dict[str, str] = {}
    for rel in per_file:
        text = walk.read_text(root, rel)
        if text is not None:
            texts[rel] = text
        cached = prior.get(rel)
        fresh = cached is not None and cached.language_fresh(per_file[rel], policy)
        # --full forces a re-AI of every file regardless of cache freshness;
        # otherwise only changed/new/policy-bumped files are (re)queued.
        if full or not fresh:
            if text is not None and len(text.encode("utf-8", "ignore")) <= _MAX_AI_BYTES:
                need_ai.append((rel, text))

    ai_results: dict[str, dict] = {}
    ai_failures: dict[str, str] = {}
    if ai_up and need_ai:
        ai_results, ai_failures = _ai_classify(need_ai, llm.chat, prompt_header)

    records: list[FileRecord] = []
    counts = {
        "total": 0,
        "cached": 0,
        "ai_scanned": 0,
        "ai_pending": 0,
        "delete": 0,
        "clean": 0,
        "keep": 0,
        "waived": 0,
    }
    for rel, sha in sorted(per_file.items()):
        counts["total"] += 1
        cached = prior.get(rel)
        signals = graph.signals(rel)  # always recomputed (dependency freshness)
        lang = walk.lang_of(rel)
        text = texts.get(rel, "")
        # Scanner/redactor/hygiene files legitimately contain the patterns - they
        # are classified for dead/one-off but never flagged for their own strings.
        det = rules.is_detection_file(rel)

        # regex tier (cheap, always current)
        regex_hits = [] if det else rules.scan_filename(rel)
        if text and not det:
            regex_hits += rules.scan_text(text)
        findings = [
            Finding(h["kind"], h["line"], h["rule_id"], h["source"], h["severity"], h.get("text", ""))
            for h in regex_hits
        ]
        # Oversized-file flag for hand-authored CODE only (generated lockfiles,
        # data, fixtures and binaries are skipped by walk or excluded by lang):
        # tracked for a break-down plan, not a clean/delete action.
        n_lines = len(text.splitlines())
        if lang in walk.CODE_LANGS and n_lines > store.MAX_FILE_LINES:
            findings.append(
                Finding("oversized-file", n_lines, "oversized-file.over-limit", "size", "warn", f"{n_lines} lines")
            )

        classification = "keep"
        ai_state = "pending"
        confidence = 0.0
        reason_code = ""
        rationale = ""

        if rel in ai_results:
            r = ai_results[rel]
            # A fresh AI result computed THIS run wins over any cached value (so a
            # --full re-run actually replaces an otherwise-fresh classification).
            # Lean classification schema: {file_path, class, reason}. The regex tier
            # owns the line-level language findings, so the AI returns no findings.
            classification = r.get("class", r.get("classification", "keep"))
            if classification not in store.CLASSIFICATIONS:
                classification = "keep"
            ai_state = "ok"
            confidence = 0.8  # uniform; codex validation is the real delete gate
            reason_code = r.get("reason", r.get("reason_code", ""))
            rationale = reason_code
            counts["ai_scanned"] += 1
            verdict = CodexVerdict()  # needs (re)validation
        elif cached and cached.language_fresh(sha, policy):
            # reuse expensive AI tier verbatim
            classification = cached.classification
            ai_state = "ok"
            confidence = cached.recommendation.confidence
            reason_code = cached.recommendation.reason_code
            rationale = cached.recommendation.rationale
            # Keep cached AI-sourced findings, but drop cached doc-accuracy when
            # the doc pass is about to regenerate it this run (avoids duplicates).
            findings += [f for f in cached.findings if f.source == "qwen" and (f.kind != "doc-accuracy" or not ai_up)]
            counts["cached"] += 1
            verdict = cached.codex_verdict
        else:
            # AI unavailable, file too large, or the AI call failed this run.
            if cached:
                classification = cached.classification
                rationale = cached.recommendation.rationale
            if rel in ai_failures:
                ai_state = "failed"
                rationale = f"ai-failure: {ai_failures[rel]}"
            elif rel in need_ai and ai_up:
                ai_state = "failed"  # attempted but dropped with no captured reason
                rationale = "ai-failure: no-result"
            else:
                ai_state = "pending"  # backend down, or file too large / not due
            counts["ai_pending"] += 1
            verdict = cached.codex_verdict if cached else CodexVerdict()

        # Drop findings waived by the committed allowlist (external SDK pins, the
        # audit's own rule self-matches, deliberate test fixtures) so they don't
        # count toward the gate. The allowlist file is the documented record.
        if allow:
            kept = [f for f in findings if allow.waiver_for(f.rule_id, rel) is None]
            counts["waived"] += len(findings) - len(kept)
            findings = kept

        rec = _derive(classification, findings, signals, confidence, reason_code)
        rec.rationale = rationale
        counts[rec.action] = counts.get(rec.action, 0) + 1

        records.append(
            FileRecord(
                path=rel,
                sha256=sha,
                size=len((text or "").encode("utf-8", "ignore")),
                lang=lang,
                scanned_at=_now(),
                policy=policy,
                ai_state=ai_state,
                entrypoint_signals=signals,
                classification=classification,
                findings=findings,
                recommendation=rec,
                codex_verdict=verdict,
            )
        )

    # Whole-repo documentation accuracy / cross-doc consistency pass (one call).
    doc_findings = 0
    if ai_up:
        by_path = {r.path: r for r in records}
        for di in _doc_consistency_pass(root, llm.chat):
            target = by_path.get(di["file"])
            if target is not None:
                target.findings.append(
                    Finding(
                        "doc-accuracy",
                        int(di.get("line", 0) or 0),
                        "doc-accuracy.qwen",
                        "qwen",
                        "warn",
                        str(di.get("issue", ""))[:200],
                    )
                )
                doc_findings += 1

    # Why did AI classification fail? (timeout / unparseable / empty / error type)
    fail_breakdown: dict[str, int] = {}
    for reason in ai_failures.values():
        fail_breakdown[reason] = fail_breakdown.get(reason, 0) + 1

    store.save(name, records)
    return {
        "repo": name,
        "backend_up": ai_up,
        "ai_requested": ai,
        "repo_inventory_hash": inv_hash,
        "doc_findings": doc_findings,
        "ai_failures": fail_breakdown,
        **counts,
    }
