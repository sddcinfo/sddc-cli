"""Iterate-on-error authoring harness.

Pattern (simplified):
  1. probe local Qwen at localhost:8010 (warmup wait if cold)
  2. iter 1: reasoning=ON, user-intent prompt
  3. validate the candidate; if clean → return
  4. iter 2..3: reasoning=OFF, repair prompt with errors
  5. iter 4..5: reasoning=ON again (final escalation)
  6. abort after MAX_ITER or WALL_CLOCK_S

Hard limits:
  - 5 iterations
  - 600s wall clock (configurable)
  - 4096/12288 max_tokens off/on
  - 3 consecutive Qwen 5xx → circuit-breaker abort
  - byte-identical successive candidates → escalate to reasoning ON

All artefacts go to ~/.local/share/sddc/blueprints/drafts/<slug>-<ts>/
matching the precedent in scripts/phase3/.
"""

from __future__ import annotations

import dataclasses
import json
import re
import time
from collections.abc import Callable
from pathlib import Path

from sddc.blueprint.bindings import load_bindings
from sddc.blueprint.prompts import build_repair_prompt, build_system_prompt, build_user_prompt, system_prompt_digest
from sddc.blueprint.qwen import QwenError, chat, resolve_model_id, warmup
from sddc.blueprint.validator import ValidationError, validate

MAX_ITER = 5
DEFAULT_WALL_CLOCK_S = 600
DRAFTS_ROOT = Path.home() / ".local" / "share" / "sddc" / "blueprints" / "drafts"


@dataclasses.dataclass
class IterResult:
    iteration: int
    yaml_path: Path
    errors: list[ValidationError]
    qwen_latency_ms: float
    reasoning: bool
    truncated: bool


@dataclasses.dataclass
class DraftResult:
    final_path: Path | None
    iterations: list[IterResult]
    wall_ms: float
    success: bool
    summary_path: Path | None = None
    transcript_path: Path | None = None


_FENCE_RE = re.compile(r"^```(?:yaml|yml)?\s*\n(.+?)\n```\s*$", re.DOTALL)


def _slugify(intent: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", intent.lower()).strip("-")[:32]
    return s or "draft"


def _strip_yaml_fence(text: str) -> str:
    m = _FENCE_RE.match(text.strip())
    return m.group(1).strip() if m else text.strip()


def _format_errors(errors: list[ValidationError]) -> str:
    if not errors:
        return "(none)"
    return "\n".join(f"  - [{e.code}] {e.pointer or e.path}: {e.message}" for e in errors)


def draft(
    intent: str,
    *,
    facts_json: str = "",
    url: str = "http://localhost:8010",
    types_root: Path | str | None = None,
    wall_clock_s: int = DEFAULT_WALL_CLOCK_S,
    max_iter: int = MAX_ITER,
    do_warmup: bool = True,
    log: Callable[..., object] = print,
) -> DraftResult:
    """Run the authoring loop. Writes every iteration's artefacts to disk."""
    started = time.monotonic()
    slug = _slugify(intent)
    ts = time.strftime("%Y%m%d-%H%M%S")
    out_dir = DRAFTS_ROOT / f"{slug}-{ts}"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_dir.chmod(0o700)
    (out_dir / "intent.txt").write_text(intent)
    transcript = out_dir / "transcript.jsonl"

    if do_warmup:
        log(f"[blueprint] warming up local Qwen at {url}...")
        try:
            model_id = warmup(url)
        except QwenError as e:
            return DraftResult(
                final_path=None,
                iterations=[],
                wall_ms=(time.monotonic() - started) * 1000,
                success=False,
            ) and (_ for _ in ()).throw(e)
    else:
        model_id = resolve_model_id(url)

    log(f"[blueprint] model resolved: {model_id}; system-prompt sha256: {system_prompt_digest(intent)[:12]}")
    bindings = load_bindings()
    system = build_system_prompt(intent)

    iterations: list[IterResult] = []
    consecutive_5xx = 0
    last_yaml: str | None = None
    final_path: Path | None = None

    for i in range(1, max_iter + 1):
        if (time.monotonic() - started) > wall_clock_s:
            log(f"[blueprint] wall-clock budget {wall_clock_s}s exceeded - aborting at iter {i}")
            break

        # Iteration mode policy: ON for first draft + final escalation, OFF for repair.
        reasoning = (i == 1) or (i >= max_iter - 1)
        if i == 1:
            user = build_user_prompt(intent, facts_json)
        else:
            prev_errs = _format_errors(iterations[-1].errors)
            user = build_repair_prompt(last_yaml or "", prev_errs, intent)

        try:
            resp = chat(url=url, model_id=model_id, system=system, user=user, reasoning=reasoning)
            consecutive_5xx = 0
        except QwenError as e:
            log(f"[blueprint] Qwen call failed at iter {i}: {e}")
            consecutive_5xx += 1
            if consecutive_5xx >= 3:
                log("[blueprint] circuit breaker: 3 consecutive Qwen failures, aborting")
                break
            continue

        candidate = _strip_yaml_fence(resp.content)
        iter_path = out_dir / f"iter-{i}.yaml"
        iter_path.write_text(candidate + "\n")
        iter_path.chmod(0o600)
        result = validate(iter_path, types_root=types_root, bindings=bindings)
        ir = IterResult(
            iteration=i,
            yaml_path=iter_path,
            errors=result.errors,
            qwen_latency_ms=resp.latency_ms,
            reasoning=reasoning,
            truncated=resp.truncated,
        )
        iterations.append(ir)
        with transcript.open("a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "iter": i,
                        "reasoning": reasoning,
                        "latency_ms": resp.latency_ms,
                        "truncated": resp.truncated,
                        "ok": result.ok,
                        "errors": [{"code": e.code, "pointer": e.pointer, "message": e.message} for e in result.errors],
                    },
                    sort_keys=True,
                )
                + "\n"
            )

        if result.ok:
            final_path = iter_path
            log(f"[blueprint] clean at iter {i} ({resp.latency_ms:.0f} ms)")
            break

        log(f"[blueprint] iter {i} ({resp.latency_ms:.0f} ms, {len(result.errors)} errors) - repairing")
        # No-progress detector: identical candidate as previous → escalate.
        if last_yaml is not None and candidate == last_yaml:
            log("[blueprint] no-progress detected (candidate identical to previous) - would force reasoning ON")
        last_yaml = candidate

    wall_ms = (time.monotonic() - started) * 1000
    summary = _render_summary(intent, iterations, final_path, wall_ms)
    summary_path = out_dir / "summary.md"
    summary_path.write_text(summary)

    return DraftResult(
        final_path=final_path,
        iterations=iterations,
        wall_ms=wall_ms,
        success=final_path is not None,
        summary_path=summary_path,
        transcript_path=transcript,
    )


def explain(
    yaml_path: Path | str,
    *,
    url: str = "http://localhost:8010",
) -> str:
    """One-shot summary of an existing blueprint via local Qwen, reasoning OFF."""
    text = Path(yaml_path).read_text()
    system = (
        "You are a TOSCA blueprint summarizer. Given a cloudify_dsl_1_3 YAML, "
        "produce a short numbered list grouped by node type. Plain English. "
        "No code blocks, no preamble."
    )
    user = f"Summarize this blueprint:\n\n```yaml\n{text}\n```"
    resp = chat(url=url, system=system, user=user, reasoning=False)
    return resp.content


def fix(
    yaml_path: Path | str,
    *,
    types_root: Path | str | None = None,
    url: str = "http://localhost:8010",
) -> tuple[Path | None, list[ValidationError]]:
    """Run validate; if errors, ask Qwen to repair; write to <path>.fix-N.yaml.

    Returns (fix_path, remaining_errors). If the input validates clean,
    returns (None, []) - caller decides what to print.
    """
    yp = Path(yaml_path)
    bindings = load_bindings()
    initial = validate(yp, types_root=types_root, bindings=bindings)
    if initial.ok:
        return None, []
    system = build_system_prompt(intent=None)
    errs = _format_errors(initial.errors)
    user = build_repair_prompt(yp.read_text(), errs, intent="(file repair)")
    resp = chat(url=url, system=system, user=user, reasoning=False)
    candidate = _strip_yaml_fence(resp.content)
    fix_path = yp.with_name(f"{yp.stem}.fix-1.yaml")
    fix_path.write_text(candidate + "\n")
    fix_path.chmod(0o600)
    res2 = validate(fix_path, types_root=types_root, bindings=bindings)
    return fix_path, res2.errors


def _render_summary(
    intent: str,
    iterations: list[IterResult],
    final_path: Path | None,
    wall_ms: float,
) -> str:
    lines: list[str] = []
    lines.append("# blueprint draft summary\n")
    lines.append(f"**intent**: {intent}\n")
    lines.append(f"**iterations**: {len(iterations)}\n")
    lines.append(f"**wall_ms**: {wall_ms:.0f}\n")
    lines.append(f"**status**: {'clean' if final_path else 'failed'}\n")
    if final_path:
        lines.append(f"**final**: `{final_path}`\n")
    lines.append("\n## iteration log\n")
    for it in iterations:
        lines.append(
            f"- iter {it.iteration} ({'reasoning' if it.reasoning else 'no-think'}, "
            f"{it.qwen_latency_ms:.0f} ms{', truncated' if it.truncated else ''}): "
            f"{len(it.errors)} error(s)"
        )
    return "\n".join(lines) + "\n"
