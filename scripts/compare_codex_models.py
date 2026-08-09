"""A/B the codex judge across two models on identical audit inputs.

Quality check for swapping the repo-audit judge model: run the *apply-critical*
verdicts (every ``delete`` finding, plus the repo sweep's false-delete
detection) through both models on the same sanitized payloads and report
agreement. Deletes are what actually remove files, so that is the verdict whose
quality must not regress; ``clean`` verdicts only strip comment lines and are
rule-pre-gated, so they are sampled, not exhaustively compared.

Usage:
    python scripts/compare_codex_models.py <repo-name> [baseline-model] [candidate-model]

Defaults: baseline gpt-5.6-sol, candidate gpt-5.3-codex-spark.
"""

from __future__ import annotations

import concurrent.futures
import sys

from sddc.commands.repo_audit import codex, store

BASELINE = sys.argv[2] if len(sys.argv) > 2 else "gpt-5.6-sol"
CANDIDATE = sys.argv[3] if len(sys.argv) > 3 else "gpt-5.3-codex-spark"
CLEAN_SAMPLE = 20  # cap the lower-stakes clean comparison


def judge(model: str, rec) -> tuple[bool | None, str]:
    """One verdict under an explicit model, passed per call.

    Never mutate ``codex._MODEL`` here: judge() runs across a thread pool,
    and a racing global swap attributes verdicts to the wrong model.
    """
    v = codex.validate_record(rec, model=model)
    return v.agree, v.reason_code


def both(rec) -> dict:
    a_agree, a_code = judge(BASELINE, rec)
    b_agree, b_code = judge(CANDIDATE, rec)
    return {
        "path": rec.path,
        "action": rec.recommendation.action,
        "base": a_agree,
        "cand": b_agree,
        "base_code": a_code,
        "cand_code": b_code,
        "match": a_agree == b_agree,
    }


def main() -> int:
    repo = sys.argv[1]
    records = list(store.load(repo).values())
    deletes = [r for r in records if r.recommendation.action == "delete"]
    cleans = [r for r in records if r.recommendation.action == "clean"][:CLEAN_SAMPLE]
    subjects = deletes + cleans
    print(f"repo={repo}  deletes={len(deletes)}  clean-sample={len(cleans)}")
    print(f"baseline={BASELINE}  candidate={CANDIDATE}\n")

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        rows = list(ex.map(both, subjects))
        fut_base_sweep = ex.submit(lambda: judge_sweep(BASELINE, records))
        fut_cand_sweep = ex.submit(lambda: judge_sweep(CANDIDATE, records))
        base_sweep, cand_sweep = fut_base_sweep.result(), fut_cand_sweep.result()

    del_rows = [r for r in rows if r["action"] == "delete"]
    clean_rows = [r for r in rows if r["action"] == "clean"]
    _report("DELETE (apply-critical)", del_rows)
    _report("CLEAN (sampled, lower-stakes)", clean_rows)

    print("\n=== sweep false_delete (load-bearing files wrongly marked delete) ===")
    print(f"  {BASELINE}: {sorted(base_sweep)}")
    print(f"  {CANDIDATE}: {sorted(cand_sweep)}")
    print(f"  shared: {sorted(base_sweep & cand_sweep)}")
    only_base = base_sweep - cand_sweep
    only_cand = cand_sweep - base_sweep
    if only_base:
        print(f"  ONLY {BASELINE} caught: {sorted(only_base)}")
    if only_cand:
        print(f"  ONLY {CANDIDATE} caught: {sorted(only_cand)}")
    return 0


def judge_sweep(model: str, records) -> set[str]:
    # Pass the model per call; never mutate codex._MODEL here. Both sweeps run
    # concurrently in the thread pool, so a racing global swap would attribute
    # one model's verdict to the other.
    return set(codex.repo_sweep(records, model=model).get("false_delete", []))


def _report(title: str, rows: list[dict]) -> None:
    if not rows:
        return
    agree = sum(1 for r in rows if r["match"])
    print(f"=== {title}: {agree}/{len(rows)} verdicts agree ===")
    for r in rows:
        flag = "  ok " if r["match"] else "DIFF"
        print(f"  [{flag}] base={str(r['base']):5} cand={str(r['cand']):5}  {r['path']}")


if __name__ == "__main__":
    raise SystemExit(main())
