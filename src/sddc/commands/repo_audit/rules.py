"""Deterministic regex tier for the repo audit.

Reuses :class:`sddc.commands.precommit.Rule` (id / severity / pattern), but with
its own catalog tuned for *publication professionalism* rather than secret
leakage:

* **plan-content** - references to internal AI plans / phases / plan slugs.
* **migration-commentary** - "migrated from", "no longer", "legacy shim", etc.
* **past-tense** - changelog-style narrative ("Added X", "We switched ...").
* **one-off-script** - file *names* that mark throwaway migration / dated scripts.
* **em-dash** - any em-dash, which our house style disallows in prose.
* **ai-speak** - LLM stock phrases, hype/marketing adjectives, explanatory
  openers ("Here's ..."), and emoji.
* **transitional** - filler connectives (Furthermore, Moreover, "That said").
* **standards** - house conventions: SSH git URLs (we use HTTPS), docker-compose
  / docker-run (we are k3s only), and ollama references (we are vLLM only).
* **debug-artifact** - leftover TODO/FIXME/HACK markers and debug prints.
* **software-version** - stale stack-version claims: pre-3.14 Python pins,
  classifiers, and base images, plus superseded Qwen model references.
* **noise-comment** - full-line comments that narrate the next statement
  ("# Build the payload") instead of documenting a why the code cannot show.
* **suppression** - blanket or unexplained linter/checker suppressions (a bare
  ``# noqa`` / ``# type: ignore`` with no error code, a whole-file
  ``eslint-disable`` / ``@ts-nocheck``, or a ``# nosec`` / coverage exclude).
  These mask findings rather than document them; the Qwen tier judges whether
  each is justified (carries a reason, suppresses a benign rule) or masking.

Rule ids are namespaced ``<kind>.<detail>`` so the finding ``kind`` is the part
before the first dot. The Qwen tier (fed each repo's own standards docs plus the
house conventions) refines and adds the semantic judgments regex cannot make.

This file defines the detection patterns themselves (prose-hygiene: allow).
"""

from __future__ import annotations

import hashlib
import re

from sddc.commands.precommit import Rule

# noise-comment: full-line comments that merely narrate the next statement
# ("# Build the payload") instead of saying why. Precision constraints: the
# comment marker is REQUIRED so prose never fires; a '#' must be indented,
# because an unindented '# Verb object' is exactly the shape of a Markdown
# heading and scan_text has no filename context; the verb must be Capitalized
# and its object lowercase (Title-Case section titles and wrapped-comment
# continuation lines stay); '(?!of\b)' skips noun uses ("Set of allowed
# kinds"); the lookahead skips comments that carry why-content (because /
# so that / a colon'd explanation / CAPS emphasis / negation / a second
# sentence), which are the comments we keep; and scan_text() additionally
# skips lines inside a multi-line comment block (narration is a lone
# one-liner; a wrapped block is an explanation whose first line merely
# starts with a verb, and deleting it would orphan the continuation).
_NARRATION_VERBS = (
    "Build|Check|Create|Get|Set|Setup|Load|Parse|Run|Start|Stop|Read|Write|Add|"
    "Extract|Send|Make|Fetch|Find|Update|Initiali[sz]e|Init|Compute|Convert|"
    "Generate|Prepare|Process|Validate|Verify|Remove|Delete|Save|Store|Print|Log|"
    "Wait|Loop|Iterate|Return|Call|Open|Close|Clean|Clear|Reset|Show|Display|"
    "Handle|Apply|Filter|Sort|Merge|Split|Copy|Move|Determine|Collect|Register|"
    "Install|Import|Define|Try|Attempt|Ensure|Combine|Join|Retrieve|Query|Launch|"
    "Spawn|Execute|Invoke|Emit|Schedule|Retry|Refresh|Reload|Restore|Map|Match|"
    "Compare|Select|Pick|Sleep|Pause|Resume|Kill|Terminate|Format|Render|Encode|"
    "Decode|Strip|Append|Insert|Search|Skip|Mark|Count|Fill|Populate|Assign|"
    "Attach|Bind|Connect|Enumerate|Scan|Walk|Grab|Pull|Push|Use"
)
_NARRATION_WHY = (
    r"\bbecause\b|\bso that\b|\bso the\b|\bso we\b|\bso it\b|\bsince\b|"
    r"\botherwise\b|\bregardless\b|\byet\b|"
    r"\bavoid|\bprevent|\bmust\b|\bnever\b|\bnot\b|\bdon'?t\b|\bonly\b|\beven\b|"
    r"\bcrucial|\bworkaround\b|\bgotcha\b|\bdeliberat|\bintentional|\binstead\b|"
    r"\brather than\b|"
    r"\b(?:NOT|NEVER|ONLY|MUST|ALWAYS|BEFORE|AFTER|WHY)\b|"
    r"[:;?()]|\.\s*$|\s-\s|\. "
)

# ── content rules (matched per line) ───────────────────────────
# Precision over recall: the regex tier is the cheap first pass and the Qwen +
# codex tiers add nuance, so these are tuned to avoid the high-volume false
# positives seen on legitimate public text - generic "Phase 1: Provisioning"
# product/roadmap headings and ordinary uses of "previously"/"no longer".
_CONTENT_RULES: list[Rule] = [
    # plan-content - genuine internal-plan references, not generic "Phase N" prose.
    Rule("plan-content.claude-path", "block", re.compile(r"\.claude/plans/"), "reference to an internal AI plan file"),
    Rule(
        "plan-content.plan-slug",
        "warn",
        re.compile(r"\bplan\s+[`'\"]?[a-z]+-[a-z]+-[a-z]+[`'\"]?", re.IGNORECASE),
        "three-word plan codename reference",
    ),
    Rule(
        "plan-content.subphase",
        "warn",
        # Sub-phases like "Phase 6.B" / "Phase 3-2" / "Phase 4a" are characteristic
        # of internal rollout plans; a bare "Phase 1: Provisioning" heading is not.
        re.compile(r"\bphase\s+\d+(?:[.\-][0-9a-z]+|[a-z])\b", re.IGNORECASE),
        "internal rollout sub-phase reference",
    ),
    Rule(
        "plan-content.plan-context",
        "warn",
        re.compile(
            r"\b(?:per the plan|see the plan|the rollout plan|rollout phase|"
            r"implementation plan|migration plan)\b",
            re.IGNORECASE,
        ),
        "explicit internal-plan reference",
    ),
    # migration-commentary - strong migration verbs, plus comments that OPEN with a
    # past-state narrative (changelog position); bare mid-line "previously" is not.
    Rule(
        "migration-commentary.history",
        "warn",
        re.compile(
            r"\b(migrated from|renamed from|ported from|moved from|extracted from|"
            r"split out (?:of|from)|deprecated in favou?r of|legacy shim|"
            r"for backwards? compat|used to (?:be|live|exist|have|return|call))\b",
            re.IGNORECASE,
        ),
        "migration / history commentary",
    ),
    Rule(
        "migration-commentary.leading-narrative",
        "warn",
        re.compile(
            r"^\s*(?:#|//|\*|<!--|--|;)?\s*(previously|formerly|no longer|originally|in the past)\b",
            re.IGNORECASE,
        ),
        "comment opening with past-state narrative",
    ),
    Rule(
        "migration-commentary.supersede",
        "warn",
        re.compile(r"\b(supersedes?|this replaces|replaces? the old|now uses .* instead)\b", re.IGNORECASE),
        "supersession commentary",
    ),
    # past-tense changelog narrative
    Rule(
        "past-tense.changelog-verb",
        "warn",
        re.compile(
            r"^\s*(?:[#*\-]|//|<!--)?\s*"
            r"(Added|Fixed|Removed|Changed|Updated|Refactored|Renamed|Moved|"
            r"Deleted|Introduced|Replaced|Reworked|Switched|Dropped)\b"
        ),
        "changelog-style past-tense bullet",
    ),
    Rule(
        "past-tense.we-did",
        "warn",
        # Only at a sentence/line/bullet start ("We switched …"), not mid-sentence
        # ("the slide we added"), which is ordinary descriptive prose.
        re.compile(
            r"(?:^|[.!?]\s+|[#*\-]\s+)we\s+"
            r"(added|fixed|removed|migrated|switched|moved|renamed|"
            r"introduced|replaced|reworked|dropped|decided)\b",
            re.IGNORECASE,
        ),
        "first-person past-tense narrative at sentence start",
    ),
    # em-dash: house style disallows it entirely in prose. The pattern uses
    # named unicode escapes (not literal dash characters) so the prose --fix
    # pass cannot corrupt this detector by rewriting its own match characters.
    Rule(
        "em-dash.present",
        "warn",
        re.compile("[\N{EM DASH}\N{EN DASH}\N{HORIZONTAL BAR}\N{FIGURE DASH}]"),
        "em-dash (disallowed in our prose)",
    ),
    # ai-speak: LLM stock phrases, hype, explanatory openers, emoji.
    Rule(
        "ai-speak.stock-phrase",
        "warn",
        re.compile(
            r"\b(delve|leverage|seamless(?:ly)?|cutting[- ]edge|state[- ]of[- ]the[- ]art|"
            r"game[- ]changer|best[- ]in[- ]class|world[- ]class|ever[- ]evolving|"
            r"it'?s worth noting|in conclusion|at the end of the day|when it comes to|"
            r"a testament to|plays? a (?:crucial|vital|key|pivotal) role|navigating the|"
            r"in today'?s|unlock(?:ing)? the|elevate your|harness(?:ing)? the power|"
            r"dive into|embark on|realm of|tapestry|treasure trove|boasts)\b",
            re.IGNORECASE,
        ),
        "AI-speak stock phrase",
    ),
    Rule(
        "ai-speak.hype",
        "warn",
        re.compile(
            r"\b(blazing(?:ly)?[- ]fast|lightning[- ]fast|effortless(?:ly)?|simply put|"
            r"incredibl[ey]|amazing|awesome|magical|supercharge|next[- ]gen(?:eration)?|"
            r"revolutionary|seamlessly integrate)\b",
            re.IGNORECASE,
        ),
        "marketing / hype language",
    ),
    Rule(
        "ai-speak.opener",
        "warn",
        re.compile(
            r"^\s*(?:#|//|\*|<!--)?\s*(here['’]s|let['’]s|now,? let['’]s|first,? we['’]ll|"
            r"in this (?:section|guide|tutorial|article))\b",
            re.IGNORECASE,
        ),
        "explanatory AI comment opener",
    ),
    Rule(
        "ai-speak.emoji",
        "warn",
        re.compile(
            "[\U0001f300-\U0001faff\U00002600-\U000027bf\U0001f1e6-\U0001f1ff\U00002b00-\U00002bff\ufe0f\u200d]"
        ),
        "emoji in source / docs",
    ),
    # transitional: filler connectives, flagged at line/sentence start.
    Rule(
        "transitional.connective",
        "warn",
        re.compile(
            r"^\s*(?:#|//|\*|<!--|-|\d+\.)?\s*"
            r"(furthermore|moreover|additionally|in addition,|that said|on the other hand|"
            r"ultimately,|notably,|importantly,|subsequently,|consequently,|as such,|"
            r"with that in mind|in summary|to summarize)\b",
            re.IGNORECASE,
        ),
        "transitional / filler connective",
    ),
    # standards: house conventions (HTTPS-not-SSH, k3s-only, vLLM-only).
    Rule("standards.ssh-git-url", "block", re.compile(r"git@github\.com:"), "SSH git URL (house standard is HTTPS)"),
    Rule(
        "standards.docker-compose",
        "warn",
        re.compile(r"\bdocker[- ]compose\b|\bdocker\s+run\b", re.IGNORECASE),
        "docker-compose / docker-run (house standard is k3s only)",
    ),
    Rule(
        "standards.ollama",
        "warn",
        re.compile(r"\bollama\b", re.IGNORECASE),
        "ollama reference (house standard is vLLM only)",
    ),
    # software-version: references to superseded versions of our stack. The current
    # baseline is Python 3.14 and Qwen3.6; older declarations are flagged so the
    # public repos do not ship stale version claims. The Qwen tier (fed the live
    # CURRENT STACK from mise.toml) catches inconsistencies regex cannot.
    Rule(
        "software-version.old-python-requires",
        "warn",
        re.compile(r"(?:requires-python|python_requires)\s*=?\s*[\"']?[^\"'\n]*\b3\.(?:[0-9]|1[0-3])\b", re.IGNORECASE),
        "requires-python below the 3.14 baseline",
    ),
    Rule(
        "software-version.old-python-classifier",
        "warn",
        re.compile(r"Programming Language :: Python :: 3\.(?:[0-9]|1[0-3])\b"),
        "trove classifier for a pre-3.14 Python",
    ),
    Rule(
        "software-version.old-python-image",
        "warn",
        re.compile(r"\bpython:3\.(?:[0-9]|1[0-3])\b"),
        "container base image on a pre-3.14 Python",
    ),
    Rule(
        "software-version.old-model",
        "warn",
        re.compile(r"\bQwen2(?:\.\d+)?\b|\bQwen3\.[0-5]\b"),
        "reference to a superseded Qwen model (current is Qwen3.6)",
    ),
    # debug-artifact: leftover dev markers and debug prints.
    Rule("debug-artifact.marker", "warn", re.compile(r"\b(TODO|FIXME|XXX|HACK)\b"), "leftover TODO/FIXME/HACK marker"),
    Rule(
        "debug-artifact.debug-print",
        "warn",
        re.compile(r"\b(?:console\.log|debugger|pdb\.set_trace|breakpoint\(\)|import pdb)"),
        "debug print / breakpoint left in code",
    ),
    # noise-comment: narration of the next statement (see the constants above).
    Rule(
        "noise-comment.narration",
        "warn",
        re.compile(
            rf"^(?:\s+#|\s*//)\s+(?:{_NARRATION_VERBS}) "
            rf"(?!of\b)(?!.*(?:{_NARRATION_WHY}))[a-z].{{0,60}}$"
        ),
        "comment narrating the next action (delete, or replace with a why-comment)",
    ),
    # suppression: blanket or unexplained linter/checker suppressions. Precision
    # over recall - we flag only the BLANKET forms (no error code) plus the
    # security/coverage excludes. Targeted suppressions that name a rule code are
    # legitimate and pass; the Qwen tier judges whether even those are justified.
    Rule(
        "suppression.blanket-noqa",
        "warn",
        re.compile(r"#\s*noqa\b(?!\s*:)", re.IGNORECASE),
        "blanket `# noqa` (suppresses every rule - use `# noqa: <code>`)",
    ),
    Rule(
        "suppression.blanket-type-ignore",
        "warn",
        re.compile(r"type:\s*ignore\b(?!\s*\[)", re.IGNORECASE),
        "blanket `type: ignore` (suppresses every type error - use `type: ignore[<code>]`)",
    ),
    Rule(
        "suppression.broad-ts",
        "warn",
        re.compile(r"@ts-(?:nocheck|ignore)\b"),
        "broad TypeScript suppression (prefer `@ts-expect-error` with a reason)",
    ),
    Rule(
        "suppression.broad-eslint",
        "warn",
        re.compile(r"eslint-disable(?:-(?:next-)?line)?\s*(?:\*/\s*)?$"),
        "whole-scope `eslint-disable` with no rule name",
    ),
    Rule(
        "suppression.security",
        "warn",
        re.compile(r"#\s*nosec\b", re.IGNORECASE),
        "bandit `# nosec` security-check suppression",
    ),
    Rule(
        "suppression.coverage",
        "warn",
        re.compile(r"pragma:\s*no\s*cover|istanbul\s+ignore", re.IGNORECASE),
        "coverage exclusion (hides untested code)",
    ),
]

# -- llm-cliche block start (patterns adapted from Simon Willison's
#    llm-cliche-highlighter; parity-checked against the vendored prose gate) --
# The chain BODY/SEP mirror the upstream JS source. Every dash and the ellipsis
# is a named `\N{...}` escape (never a literal glyph) so the prose --fix pass
# cannot rewrite this detector's own match characters and silently disarm it;
# curly quote/apostrophe members stay literal, as the existing openers do. The
# GATE tier is byte-mirrored in the vendored check_prose_hygiene template and
# guarded by test_cliche_block_parity; the AUDIT tier lives only here.
_CHAIN_BODY = r"[^,.;:!?\n\N{EN DASH}\N{EM DASH}\N{HORIZONTAL ELLIPSIS}]*"
_CHAIN_SEP = (
    r"(?:\s*,\s*(?:and\s+|or\s+)?|\s+(?:and|or)\s+|"
    r"\s*[;&\N{EN DASH}\N{EM DASH}]\s*(?:and\s+|or\s+)?|\s+-{1,2}\s+)"
)
_NO_HEAD = r"no[-\s]"
_DIDNOT_HEAD = r"(?:did\s+not|didn['’]t)\s"

# (rule_id, pattern, flags, tier, description). tier "gate" mirrors into the
# vendored template; "audit" is central-only. no-chain requires 3+ items (the
# upstream 2+ over-fires on legitimate technical prose), so its group repeats
# {2,} where the others keep the upstream +.
_LLM_CLICHE_RULES: list[tuple[str, str, int, str, str]] = [
    (
        "ai-speak.no-chain",
        rf"\b{_NO_HEAD}{_CHAIN_BODY}(?:{_CHAIN_SEP}{_NO_HEAD}{_CHAIN_BODY}){{2,}}",
        re.IGNORECASE,
        "gate",
        'three or more "no X, no Y" list items (LLM cliche chain)',
    ),
    (
        "ai-speak.did-not-chain",
        rf"\b{_DIDNOT_HEAD}{_CHAIN_BODY}(?:{_CHAIN_SEP}{_DIDNOT_HEAD}{_CHAIN_BODY})+",
        re.IGNORECASE,
        "gate",
        'two or more "did not X" list items (LLM cliche chain)',
    ),
    (
        "ai-speak.dont-verb-it",
        r"\b(?:do\s+not|don['’]t)\s+(?:just\s+|simply\s+|merely\s+)?(\w+)"
        r"(?:\s+(?:of|about|at|on|for|with|to))?\s+it\b[^.!?\n]*?"
        r"[.!?;,:\N{EN DASH}\N{EM DASH}]['\"”’]*\s*(?:just\s+|simply\s+|merely\s+)?"
        r"\1(?:\s+(?:of|about|at|on|for|with|to))?\s+it\b",
        re.IGNORECASE,
        "gate",
        'a negated "verb it" echoed by the same "verb it" (LLM cliche)',
    ),
    (
        "ai-speak.whole-point",
        r"\b(?:that|this)(?:['’]s|\s+(?:is|was))\s+the\s+whole\b(?:\s+\w+)?",
        re.IGNORECASE,
        "gate",
        "that/this is the whole point/game (LLM cliche)",
    ),
    (
        "ai-speak.punchline",
        r"\bthe\s+punchline(?:\s+(?:is|was|being)\b|\s*[:?])",
        re.IGNORECASE,
        "gate",
        'the "punchline is/:" reveal (LLM cliche)',
    ),
    (
        "ai-speak.sit-with",
        r"\bsit(?:s|ting)?\s+with\s+(?:that|this|it|(?:the|your)\s+"
        r"(?:discomfort|feelings?|tension|weight|uncertainty|ambiguity|grief|silence|unease))"
        r"\b(?:\s+for\s+a\s+\w+)?",
        re.IGNORECASE,
        "gate",
        'the reflective "sit with that/this/it" (LLM cliche)',
    ),
    (
        "ai-speak.already-know",
        r"\byou\s+already\s+knows?\s+(?:the\s+answer|what|how|why|this|that|it|who|where)\b"
        r"|\byou\s+already\s+knows?\b(?![ \t]+\w)",
        re.IGNORECASE,
        "gate",
        'the "you already know" address (LLM cliche)',
    ),
    (
        "ai-speak.worth-naming",
        r"(?:\b(?:is|are|was|were|feels?|felt|seems?|seemed)|['’]s)\s+"
        r"(?:\w+\s+){0,2}?worth\s+naming\b(?!\s+names\b)|\bworth\s+naming\s*:",
        re.IGNORECASE,
        "gate",
        'the therapist-voiced "worth naming" (LLM cliche)',
    ),
    (
        "ai-speak.is-the-entire",
        r"(?:\b(?:is|was|are|were)|['’]s)\s+the\s+entire\b(?:\s+\w+)?",
        re.IGNORECASE,
        "audit",
        "X is the entire point/game (LLM cliche)",
    ),
    (
        "ai-speak.the-entire-is",
        r"\bthe\s+entire\s+[\w'’-]+(?:\s+[\w'’-]+){0,4}?\s+(?:is|was|are|were)\b",
        re.IGNORECASE,
        "audit",
        "the entire X is (LLM cliche, the flipped twin)",
    ),
    (
        "ai-speak.is-real",
        r"\bis\s+(?:(?:the|a)\s+real\b(?![\s-]+(?:estate|time|life|world|quick)\b)"
        r"[^.!?\n]*?\b(?:and|not)\s+it\b|real\b(?![\s-]+(?:estate|time|life|world|quick)\b)"
        r"[^.!?\n]*?\b(?:and|not)\b)",
        re.IGNORECASE,
        "audit",
        'the "is real, and/not" construction (LLM cliche)',
    ),
]

for _rid, _pat, _flags, _tier, _desc in _LLM_CLICHE_RULES:
    _CONTENT_RULES.append(Rule(_rid, "warn", re.compile(_pat, _flags), _desc))
# -- llm-cliche block end --

# Files that legitimately CONTAIN these patterns - scanners, redactors, and
# rules-as-tests hygiene files - must not generate findings about their own
# detection strings (mirrors precommit / repo_preflight's detection-file skip).
_DETECTION_MARKERS = (
    "repo_audit",
    "repo_preflight",
    "precommit",
    "prose_hygiene",
    "redact",
    "public_readiness",
    "publication-deny",
    "publication_deny",
    "check_secrets",
    "test_repo_hygiene",
    "test_journey_synth",
    "bash-guard",
)


def is_detection_file(rel: str) -> bool:
    """True for scanner/redactor/hygiene files that contain patterns by design."""
    low = rel.lower()
    return any(m in low for m in _DETECTION_MARKERS)


# ── filename rules (matched on the relative path) ──────────────
_FILENAME_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("one-off-script.migrate", re.compile(r"(^|/)(migrate|migration)[_\-.]|_migration\.", re.IGNORECASE)),
    ("one-off-script.phase", re.compile(r"(^|/)phase[_\-]?\d", re.IGNORECASE)),
    ("one-off-script.dated", re.compile(r"\d{4}-\d{2}-\d{2}")),
    (
        "one-off-script.scratch",
        re.compile(r"(^|/)(scratch|tmp|temp|wip|backfill|oneoff|one-off|throwaway)\b", re.IGNORECASE),
    ),
]


def kind_of(rule_id: str) -> str:
    return rule_id.split(".", 1)[0]


def rules_hash() -> str:
    """Stable hash of the whole catalog; bumps invalidate cached language fields."""
    h = hashlib.sha256()
    for r in _CONTENT_RULES:
        h.update(r.id.encode())
        h.update(r.pattern.pattern.encode())
        h.update(r.severity.encode())
    for rid, pat in _FILENAME_RULES:
        h.update(rid.encode())
        h.update(pat.pattern.encode())
    return h.hexdigest()


def scan_filename(rel: str) -> list[dict]:
    """Findings derived purely from the path (line 0)."""
    out: list[dict] = []
    for rid, pat in _FILENAME_RULES:
        if pat.search(rel):
            out.append(
                {
                    "kind": kind_of(rid),
                    "line": 0,
                    "rule_id": rid,
                    "source": "regex",
                    "severity": "warn",
                    "text": rel,
                }
            )
    return out


_COMMENT_BLOCK_RE = re.compile(r"^(\s*)(#|//)")


def _is_wrapped_comment(lines: list[str], i: int) -> bool:
    """True when line ``i`` sits inside a multi-line comment block (a neighbour
    shares its indent + marker). Narration is by nature a lone one-liner; a
    wrapped block is an explanation whose first line merely starts with a verb,
    and removing just the matched line would orphan the continuation."""
    m = _COMMENT_BLOCK_RE.match(lines[i])
    if not m:
        return False
    prefix = m.group(1) + m.group(2)
    return (i > 0 and lines[i - 1].startswith(prefix)) or (i + 1 < len(lines) and lines[i + 1].startswith(prefix))


def scan_text(text: str) -> list[dict]:
    """Per-line content findings for one file."""
    out: list[dict] = []
    lines = text.splitlines()
    for lineno, line in enumerate(lines, 1):
        for r in _CONTENT_RULES:
            if not r.pattern.search(line):
                continue
            if r.id == "noise-comment.narration" and _is_wrapped_comment(lines, lineno - 1):
                continue
            out.append(
                {
                    "kind": kind_of(r.id),
                    "line": lineno,
                    "rule_id": r.id,
                    "source": "regex",
                    "severity": r.severity,
                    "text": line.strip()[:200],
                }
            )
    return out
