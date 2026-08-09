"""Local Claude Code / multi-agent usage analytics - tool-layer primitives.

Purely local. No upload, no dashboard (unlike a usage ingester this
is modelled on). Two independent data sources:

* **Daily token/cost** comes from ``ccusage``, which aggregates *all* agents it
  can find on the machine - Claude, codex (gpt-5.x), gemini, and the local Qwen.
  So :func:`summarize_daily` totals are cross-agent on purpose; the ``agent``
  argument narrows them by classifying each model name.
* **Per-session detail** is parsed straight from ``~/.claude/projects/*/*.jsonl``.
  Those files only ever contain Claude Code conversations, so that view is
  Claude-only by nature, and token totals are summed from each assistant
  message's ``message.usage`` block with **no ccusage dependency**.

The ccusage JSON schema drifts across releases (current 20.0.5 keys each day on
``period`` rather than the older ``date``), so the runner is pinned and the
daily payload is validated up front - see :func:`resolve_ccusage` and
:func:`validate_daily_schema`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

CLAUDE_PROJECTS_DIR = Path.home() / ".claude" / "projects"

# Pin the ccusage version we have validated against. The on-disk JSON schema
# changes between major releases, and this is a routine read-only command, so we
# never want it to silently pull an unreviewed ``@latest`` off npm.
CCUSAGE_PINNED = "20.0.5"

# Records that represent an actual conversational turn. Everything else in a
# session JSONL (attachment / system / queue-operation / ai-title / pr-link /
# file-history-snapshot / ...) is metadata and must NOT influence timing.
TURN_TYPES = frozenset({"user", "assistant"})

_VERSION_RE = re.compile(r"(\d+\.\d+\.\d+)")


# ── ccusage runner (drift-controlled) ──────────────────────────────────────


def _probe_version(cmd: list[str]) -> str | None:
    """Return the X.Y.Z version a ccusage runner reports, or None."""
    try:
        result = subprocess.run([*cmd, "--version"], capture_output=True, text=True, timeout=20)
    except subprocess.TimeoutExpired, OSError:
        return None
    if result.returncode != 0:
        return None
    match = _VERSION_RE.search(result.stdout) or _VERSION_RE.search(result.stderr)
    return match.group(1) if match else None


def resolve_ccusage() -> list[str]:
    """Resolve the command prefix used to invoke ccusage.

    The pinned version is authoritative - ``PATH`` cannot silently hijack the
    command with a stale or differently-behaving global install. Resolution:

    1. ``$SDDC_CCUSAGE`` (space-split) - the only free override, for a power user
       who explicitly opts out of the pin. Used verbatim, no version check.
    2. A ``PATH`` ``ccusage`` is used only if it reports exactly
       :data:`CCUSAGE_PINNED` (fast path that skips the npx download).
    3. Otherwise ``bunx`` / ``npx`` running ``ccusage@<pinned>``.

    Raises:
        RuntimeError: if no usable runner can be found.
    """
    override = os.environ.get("SDDC_CCUSAGE")
    if override:
        return override.split()

    on_path = shutil.which("ccusage")
    if on_path and _probe_version([on_path]) == CCUSAGE_PINNED:
        return [on_path]

    pinned = f"ccusage@{CCUSAGE_PINNED}"
    if shutil.which("bunx"):
        return ["bunx", pinned]
    if shutil.which("npx"):
        return ["npx", "--yes", pinned]

    raise RuntimeError(
        "ccusage is not available. Install Node.js (provides npx) or bun (bunx), "
        f"or set $SDDC_CCUSAGE to a ccusage command. Pinned version: {CCUSAGE_PINNED}."
    )


def run_ccusage_daily(prefix: list[str], since: str, until: str) -> dict[str, Any]:
    """Run ``ccusage daily --json`` for the YYYYMMDD range and parse it.

    Raises:
        RuntimeError: on non-zero exit, timeout, unreadable output, or bad JSON.
    """
    cmd = [*prefix, "daily", "--json", "--since", since, "--until", until]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"ccusage timed out after 180s: {' '.join(cmd)}") from e
    except OSError as e:
        raise RuntimeError(f"failed to run ccusage: {e}") from e

    if result.returncode != 0:
        raise RuntimeError(f"ccusage failed ({result.returncode}): {result.stderr.strip()}")

    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"could not parse ccusage output: {e}") from e


_REQUIRED_DAY_TOKEN_KEYS = (
    "inputTokens",
    "outputTokens",
    "cacheCreationTokens",
    "cacheReadTokens",
    "totalTokens",
    "totalCost",
    "modelsUsed",
    "modelBreakdowns",
)


def validate_daily_schema(data: dict[str, Any]) -> None:
    """Fail loudly if the ccusage payload is not the shape we summarize.

    Better an explicit error naming the missing keys than a silently wrong
    summary when an unexpected ccusage version is in play.

    Raises:
        RuntimeError: when the top-level or per-day shape is unexpected.
    """
    pin_hint = (
        f"expected ccusage {CCUSAGE_PINNED} schema (override via $SDDC_CCUSAGE={os.environ.get('SDDC_CCUSAGE', '')!r})"
    )
    if not isinstance(data.get("daily"), list):
        raise RuntimeError(f"unexpected ccusage output: missing 'daily' array - {pin_hint}")
    if not isinstance(data.get("totals"), dict):
        raise RuntimeError(f"unexpected ccusage output: missing 'totals' object - {pin_hint}")

    for i, day in enumerate(data["daily"]):
        if not isinstance(day, dict):
            raise RuntimeError(f"unexpected ccusage output: daily[{i}] is not an object - {pin_hint}")
        if "period" not in day and "date" not in day:
            raise RuntimeError(f"unexpected ccusage output: daily[{i}] missing 'period'/'date' - {pin_hint}")
        missing = [k for k in _REQUIRED_DAY_TOKEN_KEYS if k not in day]
        if missing:
            raise RuntimeError(f"unexpected ccusage output: daily[{i}] missing {missing} - {pin_hint}")


def _day_date(day: dict[str, Any]) -> str:
    """Normalize a day's date label across ccusage schema versions."""
    return day.get("period") or day.get("date") or ""


# ── Agent classification ────────────────────────────────────────────────────


def agent_of(model_name: str) -> str:
    """Classify a model name into the agent/provider that served it."""
    name = (model_name or "").lower()
    if name.startswith("claude"):
        return "claude"
    if name.startswith(("gpt", "o1", "o3", "o4", "codex")):
        return "codex"
    if name.startswith("gemini"):
        return "gemini"
    if "qwen" in name:
        return "qwen"
    return "other"


_TOKEN_KINDS = ("inputTokens", "outputTokens", "cacheCreationTokens", "cacheReadTokens")


def _empty_totals() -> dict[str, Any]:
    return {k: 0 for k in (*_TOKEN_KINDS, "totalTokens")} | {"totalCost": 0.0}


def _add_breakdown(acc: dict[str, Any], mb: dict[str, Any]) -> None:
    """Accumulate one modelBreakdown entry's tokens + cost into ``acc``."""
    for k in _TOKEN_KINDS:
        acc[k] += mb.get(k, 0)
    acc["cost"] = acc.get("cost", 0.0) + mb.get("cost", 0.0)


# ── Daily summarizers ───────────────────────────────────────────────────────


def summarize_daily(data: dict[str, Any], agent: str = "all") -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Per-day token/cost rows + a totals dict, optionally filtered by agent."""
    rows: list[dict[str, Any]] = []

    if agent == "all":
        for day in data["daily"]:
            rows.append(
                {
                    "date": _day_date(day),
                    **{k: day.get(k, 0) for k in _TOKEN_KINDS},
                    "totalTokens": day.get("totalTokens", 0),
                    "cost": day.get("totalCost", 0.0),
                    "models": list(day.get("modelsUsed", [])),
                }
            )
        t = data["totals"]
        totals = {
            **{k: t.get(k, 0) for k in _TOKEN_KINDS},
            "totalTokens": t.get("totalTokens", 0),
            "cost": t.get("totalCost", 0.0),
        }
        return rows, totals

    totals = {**{k: 0 for k in _TOKEN_KINDS}, "totalTokens": 0, "cost": 0.0}
    for day in data["daily"]:
        acc = {k: 0 for k in _TOKEN_KINDS} | {"cost": 0.0}
        models: list[str] = []
        for mb in day.get("modelBreakdowns", []):
            if agent_of(mb.get("modelName", "")) != agent:
                continue
            _add_breakdown(acc, mb)
            models.append(mb.get("modelName", ""))
        total_tokens = sum(acc[k] for k in _TOKEN_KINDS)
        if total_tokens == 0 and acc["cost"] == 0.0:
            continue
        rows.append(
            {
                "date": _day_date(day),
                **{k: acc[k] for k in _TOKEN_KINDS},
                "totalTokens": total_tokens,
                "cost": acc["cost"],
                "models": models,
            }
        )
        for k in _TOKEN_KINDS:
            totals[k] += acc[k]
        totals["totalTokens"] += total_tokens
        totals["cost"] += acc["cost"]
    return rows, totals


def summarize_by_model(data: dict[str, Any], agent: str = "all") -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Aggregate all modelBreakdowns across the range, one row per model.

    Rows are sorted by cost descending. ``agent != "all"`` keeps only models
    classified to that agent.
    """
    by_model: dict[str, dict[str, Any]] = {}
    for day in data["daily"]:
        for mb in day.get("modelBreakdowns", []):
            model = mb.get("modelName", "")
            if agent != "all" and agent_of(model) != agent:
                continue
            acc = by_model.setdefault(model, {k: 0 for k in _TOKEN_KINDS} | {"cost": 0.0})
            _add_breakdown(acc, mb)

    rows: list[dict[str, Any]] = []
    totals = {**{k: 0 for k in _TOKEN_KINDS}, "totalTokens": 0, "cost": 0.0}
    for model, acc in by_model.items():
        total_tokens = sum(acc[k] for k in _TOKEN_KINDS)
        rows.append(
            {
                "model": model,
                "agent": agent_of(model),
                **{k: acc[k] for k in _TOKEN_KINDS},
                "totalTokens": total_tokens,
                "cost": acc["cost"],
            }
        )
        for k in _TOKEN_KINDS:
            totals[k] += acc[k]
        totals["totalTokens"] += total_tokens
        totals["cost"] += acc["cost"]

    rows.sort(key=lambda r: r["cost"], reverse=True)
    return rows, totals


# ── Session scanning (local JSONL) ──────────────────────────────────────────


@dataclass
class SessionSummary:
    project: str
    conversation_id: str
    started: str  # local date YYYY-MM-DD
    last_active: str  # local date YYYY-MM-DD
    duration_mins: int
    active_mins: int
    messages: int
    tool_calls: int
    tokens: int
    top_model: str | None


_USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)


def _parse_ts(ts: str) -> datetime | None:
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError, TypeError, AttributeError:
        return None


def _local_date(dt: datetime) -> str:
    return dt.astimezone().strftime("%Y-%m-%d")


def project_name_from_dir(project_dir: str) -> str:
    """Derive a short project name from a ~/.claude/projects dir name.

    Dir names are the absolute project path with separators flattened to ``-``,
    e.g. ``-home-delladmin-sddcinfo`` -> ``sddcinfo``.
    """
    clean = project_dir.lstrip("-")
    parts = [p for p in clean.split("-") if p]
    return parts[-1] if parts else project_dir


def _scan_one(path: Path, idle_minutes: int) -> SessionSummary | None:
    """Build a SessionSummary from a single JSONL file, or None to skip it.

    Timing (start/end/active) is derived **only** from user/assistant turn
    timestamps; non-conversation records are ignored. Files with no turns
    (e.g. summary-only) are skipped entirely.
    """
    turn_ts: list[datetime] = []
    messages = 0
    tool_calls = 0
    tokens = 0
    models: Counter[str] = Counter()

    try:
        with path.open() as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue

                etype = entry.get("type")
                if etype not in TURN_TYPES:
                    continue

                messages += 1
                dt = _parse_ts(entry.get("timestamp", ""))
                if dt is not None:
                    turn_ts.append(dt)

                if etype != "assistant":
                    continue
                msg = entry.get("message")
                if not isinstance(msg, dict):
                    continue
                model = msg.get("model")
                if model:
                    models[model] += 1
                usage = msg.get("usage")
                if isinstance(usage, dict):
                    tokens += sum(usage.get(k, 0) or 0 for k in _USAGE_KEYS)
                content = msg.get("content")
                if isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "tool_use":
                            tool_calls += 1
    except OSError:
        return None

    if not turn_ts:
        return None

    turn_ts.sort()
    first, last = turn_ts[0], turn_ts[-1]
    duration_mins = max(int((last - first).total_seconds() // 60), 0)

    idle_cap = idle_minutes * 60
    active_secs = 0.0
    for a, b in zip(turn_ts, turn_ts[1:], strict=False):
        gap = (b - a).total_seconds()
        if 0 < gap <= idle_cap:
            active_secs += gap
    active_mins = int(active_secs // 60)

    return SessionSummary(
        project=project_name_from_dir(path.parent.name),
        conversation_id=path.stem,
        started=_local_date(first),
        last_active=_local_date(last),
        duration_mins=duration_mins,
        active_mins=active_mins,
        messages=messages,
        tool_calls=tool_calls,
        tokens=tokens,
        top_model=models.most_common(1)[0][0] if models else None,
    )


def scan_sessions(
    projects_dir: Path,
    since_date: str,
    until_date: str,
    project_filter: str | None = None,
    idle_minutes: int = 5,
) -> list[SessionSummary]:
    """Scan local Claude Code session JSONL for sessions active in a date range.

    ``since_date`` / ``until_date`` are local ``YYYY-MM-DD`` strings (inclusive).
    Only files whose mtime is at/after the start of ``since_date`` are opened, so
    we never read the whole project tree.
    """
    if not projects_dir.exists():
        return []

    try:
        since_start_ts = datetime.fromisoformat(f"{since_date}T00:00:00").astimezone().timestamp()
    except ValueError:
        since_start_ts = 0.0

    out: list[SessionSummary] = []
    for project_dir in sorted(projects_dir.iterdir()):
        if not project_dir.is_dir():
            continue
        if project_filter and project_filter.lower() not in project_name_from_dir(project_dir.name).lower():
            continue
        for jsonl_file in project_dir.glob("*.jsonl"):
            try:
                if jsonl_file.stat().st_mtime < since_start_ts:
                    continue
            except OSError:
                continue
            summary = _scan_one(jsonl_file, idle_minutes)
            if summary is None:
                continue
            # Overlaps the window: active on/after `since` AND started on/before `until`.
            if summary.last_active >= since_date and summary.started <= until_date:
                out.append(summary)
    return out


# ── Formatters ──────────────────────────────────────────────────────────────


def fmt_tokens(n: int | float) -> str:
    n = float(n)
    if abs(n) >= 1_000_000_000:
        return f"{n / 1_000_000_000:.1f}B"
    if abs(n) >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if abs(n) >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(int(n))


def fmt_cost(c: int | float) -> str:
    return f"${c:,.2f}"


def fmt_duration(mins: int) -> str:
    mins = max(int(mins), 0)
    h, m = divmod(mins, 60)
    return f"{h}h {m}m" if h else f"{m}m"
