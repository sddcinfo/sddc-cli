"""Tests for `sddc repo wiki` - the deterministic engine layers.

The LLM tiers (summary pass, planner, section synthesis) are not exercised here;
the live `sddc repo wiki build` against a real backend is the integration test.
These cover the parts that must be correct regardless of the model: citation
anchoring + verification, the planner's normalization/fallback, the validation
gate, and the renderer.

Fixtures deliberately carry the banned prose tells (prose-hygiene: allow).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from sddc.commands.repo_audit import redact, walk
from sddc.commands.repo_wiki import (
    anchors,
    build,
    combined,
    diagrams,
    footnotes,
    ground,
    hygiene,
    render,
    synth,
    validate,
)
from sddc.commands.repo_wiki import plan as plan_mod
from sddc.commands.repo_wiki.build import WikiError


# ── fixtures ───────────────────────────────────────────────────
def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "demo"
    root.mkdir()
    monkeypatch.setenv("SDDC_REPO_AUDIT_ROOT", str(tmp_path / "mono"))
    monkeypatch.setenv("SDDC_REPO_AUDIT_FULL_DIR", str(tmp_path / "full"))

    def write(rel: str, content: str) -> None:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)

    _git(root, "init", "-q")
    return root, write


def _commit(root: Path) -> None:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "x")


# ── anchors ────────────────────────────────────────────────────
def test_anchors_window_covers_every_line():
    text = "\n".join(f"line{i}" for i in range(1, 251))
    ancs = anchors.anchors_for("a.py", text, window=100)
    assert [(a.start, a.end) for a in ancs] == [(1, 100), (101, 200), (201, 250)]
    # whole file is covered, no gaps/overlaps
    assert ancs[0].start == 1 and ancs[-1].end == 250


def test_line_tag_is_deterministic_and_range_sensitive():
    lines = ["alpha", "beta", "gamma", "delta"]
    assert anchors.line_tag(lines, 1, 2) == anchors.line_tag(lines, 1, 2)
    assert anchors.line_tag(lines, 1, 2) != anchors.line_tag(lines, 1, 3)


def test_expand_rewrites_known_token_and_drops_unknown():
    text = "\n".join(f"l{i}" for i in range(1, 61))
    ancs = anchors.anchors_for("a.py", text, window=30)
    by_token = {a.token: a for a in ancs}
    body = "Claim one [src: a.py:L1-30]. Claim two [src: a.py:L999-1000]."
    out, dropped = anchors.expand(body, "abc123abc123", by_token)
    assert dropped == 1
    assert "[src: a.py@abc123abc123#L1-30:" in out
    assert "L999-1000" not in out  # hallucinated token removed


def test_expand_falls_back_to_containing_window_for_subrange():
    # The model sometimes cites a precise sub-range of the wider window it was
    # actually shown (e.g. L10-12 out of a handed-out L1-30 anchor). The exact
    # token misses, but that anchor still contains the cited range, and it was
    # one of the anchors we handed the model, so it resolves instead of
    # dropping.
    text = "\n".join(f"l{i}" for i in range(1, 61))
    ancs = anchors.anchors_for("a.py", text, window=30)
    by_token = {a.token: a for a in ancs}
    body = "Claim [src: a.py:L10-12]."
    out, dropped = anchors.expand(body, "abc123abc123", by_token)
    assert dropped == 0
    assert "[src: a.py@abc123abc123#L1-30:" in out
    assert "L10-12" not in out


def test_expand_drops_subrange_spanning_two_windows():
    # A range straddling the boundary between two adjacent anchors has no
    # single containing window, so it is still dropped rather than guessed.
    text = "\n".join(f"l{i}" for i in range(1, 61))
    ancs = anchors.anchors_for("a.py", text, window=30)
    by_token = {a.token: a for a in ancs}
    body = "Claim [src: a.py:L28-32]."
    out, dropped = anchors.expand(body, "abc123abc123", by_token)
    assert dropped == 1
    assert "L28-32" not in out


def test_expand_drops_subrange_for_unknown_path():
    # A sub-range for a path with no anchors in by_token at all still drops -
    # the containment fallback never invents an anchor for an unseen file.
    body = "Claim [src: unknown.py:L10-12]."
    out, dropped = anchors.expand(body, "abc123abc123", {})
    assert dropped == 1
    assert "L10-12" not in out


def test_expand_normalizes_comma_joined_ranges():
    # A comma-joined range list is a shape _BARE_RE rejects outright; the
    # normalization pre-pass splits it into one strict bare cite per range
    # before the real match runs, so both still resolve to full citations.
    a1 = anchors.Anchor("p.py", 13, 13, "cafebabe")
    a2 = anchors.Anchor("p.py", 50, 52, "deadbeef")
    by_token = {a1.token: a1, a2.token: a2}
    body = "See [src: p.py:L13, L50-52] for detail."
    out, dropped = anchors.expand(body, "abc123abc123", by_token)
    assert dropped == 0
    assert "[src: p.py@abc123abc123#L13-13:cafebabe]" in out
    assert "[src: p.py@abc123abc123#L50-52:deadbeef]" in out


def test_expand_normalizes_single_line_ref():
    # A dash-less single line number (`L130`) also fails _BARE_RE; the
    # normalization pre-pass widens it to `L130-130` before matching.
    a = anchors.Anchor("q.py", 130, 130, "12ab34cd")
    by_token = {a.token: a}
    body = "Cited [src: q.py:L130] here."
    out, dropped = anchors.expand(body, "abc123abc123", by_token)
    assert dropped == 0
    assert "[src: q.py@abc123abc123#L130-130:12ab34cd]" in out


def test_expand_repairs_doubled_src_prefix_when_path_known():
    # `[src: src: p:...]` is a doubled-prefix typo where the second `src:`
    # should have read `src/`. Repaired only because the fixed-up path
    # ("src/aidp/rag/retrieve.py") is a real, known anchor.
    a = anchors.Anchor("src/aidp/rag/retrieve.py", 13, 13, "aa11bb22")
    by_token = {a.token: a}
    body = "[src: src: aidp/rag/retrieve.py:L13]"
    out, dropped = anchors.expand(body, "abc123abc123", by_token)
    assert dropped == 0
    assert "[src: src/aidp/rag/retrieve.py@abc123abc123#L13-13:aa11bb22]" in out


def test_expand_leaves_doubled_prefix_literal_when_path_unknown():
    # Same doubled-prefix shape, but the repaired path is not a known anchor:
    # never guess, leave the marker untouched so it falls through to the
    # render-time strip instead of being invented.
    body = "[src: src: aidp/rag/unknown.py:L13]"
    out, dropped = anchors.expand(body, "abc123abc123", {})
    assert dropped == 0  # never matched _BARE_RE, so it is not counted dropped either
    assert out == body


def test_verify_accepts_real_range_and_rejects_tamper():
    text = "\n".join(["one", "two", "three", "four"])
    tag = anchors.line_tag(text.split("\n"), 2, 3)
    assert anchors.verify(text, 2, 3, tag) is True
    assert anchors.verify(text, 2, 3, "deadbeef") is False  # wrong tag
    assert anchors.verify(text, 2, 99, tag) is False  # out-of-range


def test_parse_full_extracts_components():
    body = "x [src: src/a.py@a1b2c3d4e5f6#L10-20:9f3a1c20] y"
    got = anchors.parse_full(body)
    assert got == [("src/a.py", "a1b2c3d4e5f6", 10, 20, "9f3a1c20")]


# ── planner ────────────────────────────────────────────────────
def _grounding(root: Path, monkeypatch) -> ground.Grounding:
    # Backend down: the summary pass is skipped, so grounding is deterministic
    # and offline (roster + classification still populate).
    monkeypatch.setattr("sddc.commands.repo_audit.llm.backend_available", lambda: False)
    g, _ = ground.gather(root, "demo", persist=False)
    return g


def test_plan_fallback_numbers_slugs_and_leads_with_architecture(repo, monkeypatch):
    root, write = repo
    write("pkg/a.py", "x = 1\n")
    write("pkg/b.py", "y = 2\n")
    write("docs/guide.md", "# Guide\n")
    _commit(root)
    g = _grounding(root, monkeypatch)
    wplan = plan_mod.make_plan(g, use_llm=False)
    assert wplan.sections[0].slug == "01-architecture"
    assert all(s.slug[:2].isdigit() and s.slug[2] == "-" for s in wplan.sections)


def test_plan_rejects_degenerate_llm_plan(repo, monkeypatch):
    # Multi-directory repo; the LLM returns a lone "architecture" section.
    root, write = repo
    for d in ("scripts", "deploy", "web", "rules"):
        write(f"{d}/a.py", "x = 1\n")
        write(f"{d}/b.py", "y = 2\n")
    _commit(root)
    monkeypatch.setattr("sddc.commands.repo_audit.llm.backend_available", lambda: True)
    monkeypatch.setattr("sddc.commands.repo_audit.llm.model_id", lambda: "test")
    monkeypatch.setattr(
        "sddc.commands.repo_audit.llm.chat",
        lambda *a, **k: (
            '{"project":"demo","overview_focus":"x","sections":[{"title":"Architecture","slug":"architecture","focus":"f","files":[]}]}'
        ),
    )
    g, _ = ground.gather(root, "demo", persist=False)
    wplan = plan_mod.make_plan(g, use_llm=True)
    # degenerate 1-section LLM plan -> richer directory-grouped fallback used
    assert len(wplan.sections) > 1
    assert wplan.sections[0].slug == "01-architecture"


def test_plan_normalize_drops_unknown_files(repo, monkeypatch):
    root, write = repo
    write("a.py", "x = 1\n")
    _commit(root)
    g = _grounding(root, monkeypatch)
    raw = plan_mod.WikiPlan.from_obj(
        {
            "project": "demo",
            "overview_focus": "x",
            "sections": [{"title": "Core", "slug": "core", "focus": "f", "files": ["a.py", "ghost.py"]}],
        }
    )
    out = plan_mod._normalize(raw, g)
    assert out.sections[0].files == ["a.py"]  # ghost.py dropped
    assert out.sections[0].slug == "01-core"


# ── validate ───────────────────────────────────────────────────
def _page(slug: str, body: str) -> synth.Page:
    return synth.Page(slug=slug, title=slug, body=body)


def test_validate_flags_unverifiable_citation(repo):
    root, write = repo
    write("a.py", "one\ntwo\nthree\n")
    _commit(root)
    text = (root / "a.py").read_text()
    good = anchors.line_tag(text.split("\n"), 1, 2)
    body_ok = f"A real claim [src: a.py@abc123abc123#L1-2:{good}]."
    body_bad = "A fake claim [src: a.py@abc123abc123#L1-2:deadbeef]."
    rep = validate.validate_pages(root, "demo", [_page("ok", body_ok), _page("bad", body_bad)])
    by = {p.slug: p for p in rep.pages}
    assert by["ok"].unverifiable == []
    assert by["bad"].unverifiable == ["a.py#L1-2:deadbeef"]
    assert rep.ok is False  # any unverifiable citation fails the gate


def test_validate_secret_gate_fails_closed(repo, monkeypatch):
    root, _ = repo
    monkeypatch.setattr(redact, "has_block_secret", lambda t: "SEEKRIT" in t)
    rep = validate.validate_pages(root, "demo", [_page("p", "contains SEEKRIT material")])
    assert rep.pages[0].has_secret is True
    assert rep.ok is False


# ── renderer ───────────────────────────────────────────────────
def test_write_pages_and_site(repo):
    root, write = repo
    write("a.py", "x = 1\n")
    _commit(root)
    wplan = plan_mod.WikiPlan(
        project="demo",
        overview_focus="what demo is",
        sections=[plan_mod.Section(slug="01-architecture", title="Architecture", focus="f", files=["a.py"])],
    )
    text = (root / "a.py").read_text()
    tag = anchors.line_tag(text.split("\n"), 1, 1)
    pages = [
        _page("index", f"Overview body [src: a.py@abc123abc123#L1-1:{tag}]."),
        _page("01-architecture", "Arch body."),
    ]
    out = render.write_pages(root, "demo", pages, wplan, sha12="abc123abc123")
    assert out == render.content_dir(root)  # wiki-site/src/content/docs (native location)
    assert (out / "index.md").exists() and (out / "01-architecture.md").exists()
    index = (out / "index.md").read_text()
    assert index.startswith("---\ntitle:")
    # No duplicate section TOC (the Starlight sidebar is the nav); citations become
    # hover chips backed by hidden per-source code blocks.
    assert "## Sections" not in index
    assert '<sup class="cite" data-ref="cite-src-1"' in index
    assert '<div class="cite-sources" hidden>' in index and 'id="cite-src-1"' in index

    site_dir = render.write_site(root, "demo", site="https://sddcinfo.github.io", base="/demo")
    gen = json.loads((site_dir / "wiki.gen.json").read_text())
    assert gen["base"] == "/demo"
    assert gen["sidebar"] is None  # Starlight auto-generates the nav from the pages
    assert (site_dir / "astro.config.mjs").exists()
    assert (site_dir / "package.json").exists()
    assert (root / ".github" / "workflows" / "wiki-pages.yml").exists()


def test_write_site_skips_workflow_when_pages_already_deployed(repo):
    root, write = repo
    write("a.py", "x = 1\n")
    _commit(root)
    # No existing Pages workflow -> wiki-pages.yml is written.
    render.write_site(root, "demo", site="https://sddcinfo.github.io", base="/demo")
    assert (root / ".github" / "workflows" / "wiki-pages.yml").exists()
    # An existing marketing Pages workflow -> the wiki must NOT add a second one.
    (root / ".github" / "workflows" / "pages.yml").write_text(
        "jobs:\n  d:\n    steps:\n      - uses: actions/deploy-pages@v4\n"
    )
    render.write_site(root, "demo", site="https://sddcinfo.github.io", base="/demo/wiki")
    assert not (root / ".github" / "workflows" / "wiki-pages.yml").exists()


def test_copy_scaffold_tombstones_removed_template_files(tmp_path):
    # A repo scaffolded before postcss.config.mjs left the template still
    # carries the stale file; re-scaffolding must delete it, not leave it to
    # break the build against a package.json that no longer installs
    # @tailwindcss/postcss.
    dst = tmp_path / "wiki-site"
    dst.mkdir()
    (dst / "postcss.config.mjs").write_text("stale\n")
    # Per-repo content and customizations that the overlay must never touch.
    (dst / "wiki.gen.json").write_text("{}\n")
    (dst / "src" / "content" / "docs").mkdir(parents=True)
    (dst / "src" / "content" / "docs" / "index.md").write_text("generated page\n")

    render._copy_scaffold(dst)

    assert not (dst / "postcss.config.mjs").exists()
    assert (dst / "astro.config.mjs").exists()  # current template file, still copied
    assert (dst / "wiki.gen.json").read_text() == "{}\n"
    assert (dst / "src" / "content" / "docs" / "index.md").read_text() == "generated page\n"


def test_merge_folds_editorial_pages_into_wiki(repo):
    root, write = repo
    # generated wiki content (write_site reads it for the explicit sidebar)
    cd = root / "wiki-site" / "src" / "content" / "docs"
    cd.mkdir(parents=True)
    (cd / "index.md").write_text('---\ntitle: "meetingscribe"\n---\nbody\n')
    (cd / "01-architecture.md").write_text('---\ntitle: "Architecture"\n---\nbody\n')
    # existing editorial page + asset + standalone Pages workflow
    write("static/how-it-works.html", "<html>how it works</html>")
    write("static/css/dist/how-it-works.css", "body{}")
    write(".github/workflows/pages.yml", "jobs:\n  d:\n    steps:\n      - uses: actions/deploy-pages@v4\n")
    write(
        "wiki-merge.toml",
        'replaces_workflow = "pages.yml"\n'
        'assets = ["static/css/dist/how-it-works.css"]\n'
        '[[pages]]\nroute = "how-it-works"\nsrc = "static/how-it-works.html"\nlabel = "How It Works"\n',
    )
    _commit(root)
    site_dir = render.write_site(root, "meetingscribe", site="https://sddcinfo.github.io", base="/meetingscribe")
    # editorial page + asset folded into public/ (asset path preserved)
    assert (site_dir / "public" / "how-it-works" / "index.html").exists()
    assert (site_dir / "public" / "static" / "css" / "dist" / "how-it-works.css").exists()
    # old standalone Pages workflow removed; the wiki workflow is the only one
    assert not (root / ".github" / "workflows" / "pages.yml").exists()
    assert (root / ".github" / "workflows" / "wiki-pages.yml").exists()
    # explicit sidebar: Documentation (wiki pages) + Guides (editorial)
    gen = json.loads((site_dir / "wiki.gen.json").read_text())
    labels = [g["label"] for g in gen["sidebar"]]
    assert labels == ["Documentation", "Guides"]
    guide_links = [i["link"] for i in gen["sidebar"][1]["items"]]
    assert "/how-it-works/" in guide_links


def test_generated_wiki_excluded_from_audit_inventory(repo):
    root, write = repo
    write("a.py", "x = 1\n")
    (root / "docs" / "wiki").mkdir(parents=True)
    (root / "docs" / "wiki" / "index.md").write_text("---\ntitle: x\n---\nbody\n")
    (root / "wiki-site").mkdir()
    (root / "wiki-site" / "package.json").write_text("{}\n")
    _commit(root)
    files = walk.auditable_files(root)
    assert "a.py" in files
    assert not any(f.startswith("docs/wiki/") for f in files)
    assert not any(f.startswith("wiki-site/") for f in files)


# ── build (offline: backend mocked down) ───────────────────────
def test_build_repo_offline_completes(repo, monkeypatch):
    root, write = repo
    write("pkg/a.py", "x = 1\n")
    write("README.md", "# demo\nA demo.\n")
    _commit(root)
    # No backend: summary pass + planner fall back, synth bodies come back empty.
    monkeypatch.setattr("sddc.commands.repo_audit.llm.backend_available", lambda: False)
    monkeypatch.setattr("sddc.commands.repo_audit.llm.chat", lambda *a, **k: "")
    result = build.build_repo(root, "demo", use_llm=False, persist=False, write=True)
    assert result.report.ok  # empty bodies have no unverifiable citations / secrets
    assert (render.content_dir(root) / "index.md").exists()
    assert (root / "wiki-site" / "wiki.gen.json").exists()


# ── footnote transform ─────────────────────────────────────────
def test_footnotes_dedup_and_preview(repo):
    root, write = repo
    write("a.py", "alpha\nbeta\ngamma\n")
    _commit(root)
    text = (root / "a.py").read_text()
    tag = anchors.line_tag(text.split("\n"), 1, 2)
    cite = f"[src: a.py@abc123abc123#L1-2:{tag}]"
    body = f"First {cite}. Second, same source {cite}. Done."
    out, stripped = footnotes.transform(body, root, "abc123abc123")
    assert stripped == 0
    # consecutive citations to the same source collapse to a single chip
    assert out.count('data-ref="cite-src-1"') == 1
    assert "cite-src-2" not in out
    assert '<div class="cite-sources" hidden>' in out
    assert 'id="cite-src-1"' in out
    # Code preview of lines 1-2, kept on one physical line (newlines as &#10;) so
    # a blank source line can't terminate the raw-HTML block and leak following
    # lines as markdown headings.
    assert "alpha&#10;beta" in out
    assert 'data-cite="a.py@abc123abc123#L1-2:' in out  # machine ref retained
    # No external blob link: the local build SHA never exists in the public repo
    # (orphan publish => different refs), so a GitHub link would 404.
    assert "github.com" not in out


def test_footnotes_keep_distinct_sources(repo):
    root, write = repo
    write("a.py", "alpha\nbeta\n")
    write("b.py", "gamma\ndelta\n")
    _commit(root)
    ta = anchors.line_tag((root / "a.py").read_text().split("\n"), 1, 1)
    tb = anchors.line_tag((root / "b.py").read_text().split("\n"), 1, 1)
    body = (
        f"One [src: a.py@abc123abc123#L1-1:{ta}]. "
        f"Two [src: b.py@abc123abc123#L1-1:{tb}]. "
        f"Three [src: a.py@abc123abc123#L1-1:{ta}]."
    )
    out, stripped = footnotes.transform(body, root, "abc123abc123")
    assert stripped == 0
    # a, b, then a again (source changed back) -> all three chips kept, two sources
    assert out.count('data-ref="cite-src-1"') == 2  # a.py at positions 1 and 3
    assert out.count('data-ref="cite-src-2"') == 1  # b.py


def test_footnotes_noop_without_citations(repo):
    root, _ = repo
    assert footnotes.transform("Plain text, no cites.", root, "x") == ("Plain text, no cites.", 0)


def test_footnotes_strips_stray_markers_and_tidies_punctuation(repo):
    # Leftover literal `[src: ...]` markers (unparseable even after anchors'
    # normalization pass) must never reach the published page. The strip also
    # tidies the whitespace a removed marker leaves before punctuation.
    root, _ = repo
    body = "Broken ref [src: src: aidp/x.py:L10-28] , trailing punctuation [src: p.py:L1, L2] ."
    out, stripped = footnotes.transform(body, root, "abc123abc123")
    assert stripped == 2
    assert "[src:" not in out
    assert "  " not in out  # no doubled space left behind
    assert out == "Broken ref, trailing punctuation."


def test_footnotes_strip_skips_fenced_code_blocks(repo):
    # A marker-shaped string quoted verbatim inside a fenced code block is
    # source text, not a parse failure - the strip must walk around it.
    root, _ = repo
    body = "Prose [src: bad:L1] end.\n\n```\nexample [src: bad:L1] literal\n```\n"
    out, stripped = footnotes.transform(body, root, "abc123abc123")
    assert stripped == 1  # only the prose occurrence counted and removed
    assert "example [src: bad:L1] literal" in out  # fenced block left untouched
    assert "Prose end." in out


# ── incremental rebuild ────────────────────────────────────────
def test_incremental_reuses_unchanged_pages(repo, monkeypatch):
    from sddc.commands.repo_wiki import incremental

    root, write = repo
    write("pkg/a.py", "x = 1\n")
    write("pkg/b.py", "y = 2\n")
    write("README.md", "# demo\nA demo.\n")
    _commit(root)
    monkeypatch.setattr("sddc.commands.repo_audit.llm.backend_available", lambda: False)
    monkeypatch.setattr("sddc.commands.repo_audit.llm.chat", lambda *a, **k: "")

    g, _ = ground.gather(root, "demo", persist=False)
    bf, bt = build._anchor_index(g)
    _plan1, pages1, inc1 = incremental.build(g, bf, bt, use_llm=False)
    assert inc1["synthed"] > 0 and inc1["reused"] == 0  # first build synthesizes all

    g2, _ = ground.gather(root, "demo", persist=False)
    bf2, bt2 = build._anchor_index(g2)
    _plan2, pages2, inc2 = incremental.build(g2, bf2, bt2, use_llm=False)
    assert inc2["synthed"] == 0  # nothing changed -> everything reused
    assert inc2["reused"] == len(pages1)


def test_incremental_resynths_only_changed_section(repo, monkeypatch):
    from sddc.commands.repo_wiki import incremental

    root, write = repo
    write("pkg/a.py", "x = 1\n")
    write("docs/guide.md", "# Guide\n")
    _commit(root)
    monkeypatch.setattr("sddc.commands.repo_audit.llm.backend_available", lambda: False)
    monkeypatch.setattr("sddc.commands.repo_audit.llm.chat", lambda *a, **k: "")
    g, _ = ground.gather(root, "demo", persist=False)
    bf, bt = build._anchor_index(g)
    incremental.build(g, bf, bt, use_llm=False)  # prime cache
    # change one file -> only the page(s) whose source shas changed re-synth
    write("pkg/a.py", "x = 2  # changed\n")
    _commit(root)
    g2, _ = ground.gather(root, "demo", persist=False)
    bf2, bt2 = build._anchor_index(g2)
    _p, _pages, inc = incremental.build(g2, bf2, bt2, use_llm=False)
    assert inc["synthed"] >= 1  # the changed file's page(s) re-synth
    assert inc["reused"] >= 1  # unrelated pages reused


# ── publish wiring: fail-closed ────────────────────────────────
def test_build_for_publish_fails_closed_when_stale_and_offline(repo, monkeypatch):
    root, write = repo
    write("a.py", "x = 1\n")
    _commit(root)
    monkeypatch.setattr("sddc.commands.repo_audit.llm.backend_available", lambda: False)
    monkeypatch.setattr(build, "stale_audit_files", lambda r, n: ["a.py"])
    with pytest.raises(WikiError):
        build.build_for_publish(root, "demo")


def test_build_for_publish_refuses_unsafe_page(repo, monkeypatch):
    root, write = repo
    write("a.py", "x = 1\n")
    _commit(root)
    monkeypatch.setattr(build, "ensure_audit_fresh", lambda r, n: None)
    bad = validate.WikiReport(
        repo="demo", pages=[validate.PageReport(slug="p", word_count=5, citations=0, has_secret=True)]
    )
    monkeypatch.setattr(
        build,
        "build_repo",
        lambda *a, **k: build.BuildResult(repo="demo", sha12="x", plan=None, pages=[], report=bad, summary_stats={}),
    )
    with pytest.raises(WikiError):
        build.build_for_publish(root, "demo")


# ── hygiene scrub ──────────────────────────────────────────────
def test_hygiene_scrub_drops_identity_lines_keeps_code():
    md = (
        "This tool stands alone and does its job.\n"
        "It is part of the sddcinfo monorepo and talks to auto-sre.\n"
        "Reach the host at 10.10.4.7 for diagnostics.\n"
        "A delightful, seamless experience awaits ✨\n"
        "A normal line with an em—dash in it.\n"
        '<figure class="diagram"><img src="data:image/svg+xml;base64,c2RkY2luZm8="></figure>\n'
        '<div class="cite-sources" hidden>\n'
        "<pre><code>import sddc  # source code mentioning sddc is preserved</code></pre>\n"
        "</div>\n"
    )
    clean, dropped = hygiene.scrub(md)
    # monorepo/auto-sre, lab-IP, the ai-speak/emoji line, and the sddc code-preview line
    assert dropped == 4
    assert "✨" not in clean  # ai-speak/emoji line dropped
    assert "sddcinfo monorepo" not in clean and "auto-sre" not in clean
    assert "10.10.4.7" not in clean
    assert "import sddc" not in clean  # forbidden token dropped even in a code preview
    assert "em - dash" in clean  # dash normalized, line kept
    assert "stands alone" in clean
    assert "data:image/svg+xml;base64,c2RkY2luZm8=" in clean  # diagram data-URI preserved (base64 intact)


# ── D2 diagrams ────────────────────────────────────────────────
def test_diagrams_render_drops_invalid_keeps_valid():
    md = "Intro.\n\n```d2\na -> b: ok\n```\n\nMiddle.\n\n```d2\nthis is (not valid d2 !!! ->\n```\n\nEnd.\n"
    out, ok, drop = diagrams.render(md)
    assert "```d2" not in out  # all d2 fences consumed
    if diagrams.available():
        assert ok == 1 and drop == 1
        # embedded as an isolated <img> data URI (not inline <svg>, which leaks)
        assert '<figure class="diagram"><img' in out
        assert "data:image/svg+xml;base64," in out
    else:
        # no d2 binary: both blocks dropped, never left as an errored fence
        assert ok == 0 and drop == 2


def test_diagrams_render_noop_without_blocks():
    assert diagrams.render("Just prose, no diagrams.") == ("Just prose, no diagrams.", 0, 0)


# ── combined (private monorepo) wiki ───────────────────────────
def test_combined_aggregates_repo_wikis(tmp_path):
    mono = tmp_path / "mono"
    repos = mono / "repos"
    for name, pages in (("dapcli", ["index", "01-architecture"]), ("auto-sre", ["index"])):
        wd = repos / name / "wiki-site" / "src" / "content" / "docs"
        wd.mkdir(parents=True)
        (wd / "index.md").write_text(f'---\ntitle: "{name}"\ndescription: "the {name} tool"\n---\n\nbody\n')
        for slug in pages:
            if slug != "index":
                (wd / f"{slug}.md").write_text('---\ntitle: "Arch"\n---\n\nbody\n')
    info = combined.build_combined(mono, repos)
    # auto-sre maps to canonical autosre
    assert set(info["repos"]) == {"dapcli", "autosre"}
    out = mono / "wiki-site" / "src" / "content" / "docs"
    assert (out / "index.md").exists()  # fleet landing page
    assert (out / "dapcli" / "01-architecture.md").exists()
    assert (out / "autosre" / "index.md").exists()
    # private: NO Pages workflow, but a servable scaffold exists
    assert not (mono / ".github" / "workflows" / "wiki-pages.yml").exists()
    gen = json.loads((mono / "wiki-site" / "wiki.gen.json").read_text())
    assert gen["base"] == "/"
    labels = [g["label"] for g in gen["sidebar"]]
    assert "Fleet overview" in labels and "dapcli" in labels and "autosre" in labels


def test_helpers_build_wiki_wraps_wikierror(monkeypatch, tmp_path):
    import click

    from sddc.commands.release_two_repo import _helpers

    def _raise(*a, **k):
        raise WikiError("nope")

    monkeypatch.setattr("sddc.commands.repo_wiki.build.build_for_publish", _raise)
    with pytest.raises(click.ClickException):
        _helpers._build_wiki(tmp_path, "demo")


# ── paths resolver ─────────────────────────────────────────────
def test_paths_repos_base_prefers_override_then_dev(tmp_path, monkeypatch):
    from sddc.commands.repo_wiki import paths

    override = tmp_path / "custom-repos"
    override.mkdir()
    monkeypatch.setenv("SDDC_WIKI_REPOS", str(override))
    assert paths.repos_base() == override


def test_paths_serve_dir_override(tmp_path, monkeypatch):
    from sddc.commands.repo_wiki import paths

    monkeypatch.setenv("SDDC_WIKI_SERVE_DIR", str(tmp_path / "srv"))
    assert paths.serve_dir() == tmp_path / "srv"
    assert paths.combined_build_root() == tmp_path / "srv" / "build"


# ── publish helpers ────────────────────────────────────────────
def test_combined_sha_is_order_independent_and_state_sensitive():
    from sddc.commands.repo_wiki import publish

    a = publish._combined_sha({"x": "111", "y": "222"})
    b = publish._combined_sha({"y": "222", "x": "111"})  # same state, different order
    c = publish._combined_sha({"x": "999", "y": "222"})  # one sha changed
    assert a == b
    assert a != c


def test_atomic_swap_repoints_current(tmp_path):
    from sddc.commands.repo_wiki import publish

    serve = tmp_path
    (serve / "site-aaa").mkdir()
    (serve / "site-bbb").mkdir()
    publish._atomic_swap(serve, "site-aaa")
    assert (serve / "current").resolve() == (serve / "site-aaa").resolve()
    publish._atomic_swap(serve, "site-bbb")  # swap over an existing symlink
    assert (serve / "current").resolve() == (serve / "site-bbb").resolve()


def test_prune_old_keeps_only_current(tmp_path):
    from sddc.commands.repo_wiki import publish

    for s in ("site-aaa", "site-bbb", "site-ccc"):
        (tmp_path / s).mkdir()
    publish._prune_old(tmp_path, "site-bbb")
    remaining = {p.name for p in tmp_path.glob("site-*")}
    assert remaining == {"site-bbb"}


def test_astro_build_reconciles_stale_deps(tmp_path, monkeypatch):
    """node_modules existing is not enough: a scaffold dependency bump (missing
    stamp, or a changed package-lock.json) must trigger a fresh `npm install`,
    or a stale install ships without the packages the new scaffold needs."""
    from sddc.commands.repo_wiki import publish

    build_root = tmp_path
    site = build_root / "wiki-site"
    site.mkdir()
    (site / "package.json").write_text('{"name": "wiki-site"}\n')
    (site / "package-lock.json").write_text('{"lockfileVersion": 1}\n')

    calls: list[list[str]] = []

    def fake_run(cmd, cwd, check):
        calls.append(cmd)
        if cmd[1:3] == ["run", "build"]:
            dist = Path(cwd) / "dist"
            dist.mkdir(exist_ok=True)
            (dist / "index.html").write_text("<html></html>")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/npm")

    # (a) node_modules exists but the stamp is missing -> install runs.
    (site / "node_modules").mkdir()
    publish._astro_build(build_root)
    install_calls = [c for c in calls if c[1] == "install"]
    assert len(install_calls) == 1
    stamp = site / "node_modules" / ".sddc-deps-stamp"
    assert stamp.exists()
    stamped = stamp.read_text()
    assert stamped == publish.deps_digest(site)

    # (b) stamp matches the current manifest -> install skipped.
    calls.clear()
    publish._astro_build(build_root)
    assert [c for c in calls if c[1] == "install"] == []

    # (c) package-lock.json content changes -> stale stamp reconciled, install runs again.
    calls.clear()
    (site / "package-lock.json").write_text('{"lockfileVersion": 2, "changed": true}\n')
    publish._astro_build(build_root)
    install_calls = [c for c in calls if c[1] == "install"]
    assert len(install_calls) == 1
    assert stamp.read_text() == publish.deps_digest(site)


# ── worker dirty-set + drain ───────────────────────────────────
def test_worker_marks_lists_and_clears(tmp_path, monkeypatch):
    from sddc.commands.repo_wiki import worker

    monkeypatch.setenv("HOME", str(tmp_path))
    worker.mark_dirty(["dapcli", "autosre"])
    assert worker.list_dirty() == ["autosre", "dapcli"]
    worker._clear(["autosre"])
    assert worker.list_dirty() == ["dapcli"]


def test_worker_drain_consumes_dirty_set(tmp_path, monkeypatch):
    from sddc.commands.repo_wiki import worker

    monkeypatch.setenv("HOME", str(tmp_path))
    calls: list[list[str]] = []

    def _fake_publish(dirty, *, use_llm=True):
        calls.append(sorted(dirty))
        return {"sha": "deadbeef", "built": sorted(dirty)}

    monkeypatch.setattr("sddc.commands.repo_wiki.publish.publish", _fake_publish)
    worker.mark_dirty(["dapcli", "autosre"])
    info = worker.drain(use_llm=False)
    assert info["status"] == "ok"
    assert calls == [["autosre", "dapcli"]]  # one publish drained both
    assert worker.list_dirty() == []  # cleared after a successful publish


def test_worker_clean_git_env_strips_git_vars(monkeypatch):
    from sddc.commands.repo_wiki import worker

    # A post-commit hook exports these for the triggering repo; the spawned worker
    # must not inherit them or its git calls against other repos are poisoned.
    monkeypatch.setenv("GIT_DIR", "/some/repo/.git")
    monkeypatch.setenv("GIT_INDEX_FILE", "/some/repo/.git/index")
    monkeypatch.setenv("GIT_WORK_TREE", "/some/repo")
    monkeypatch.setenv("PATH", "/usr/bin")  # non-git vars survive
    env = worker._clean_git_env()
    assert not any(k.startswith("GIT_") for k in env)
    assert env.get("PATH") == "/usr/bin"


def test_worker_drain_defers_when_backend_busy(tmp_path, monkeypatch):
    from sddc.commands.repo_wiki import worker

    monkeypatch.setenv("HOME", str(tmp_path))
    # Another workload owns the GPU: the wiki tier must NOT start a run (it would
    # block up to 600s/call holding the lock). Defer, keep markers, exit.
    monkeypatch.setattr("sddc.commands.repo_audit.llm.has_slack", lambda: False)
    monkeypatch.setattr(
        "sddc.commands.repo_wiki.publish.publish",
        lambda *a, **k: pytest.fail("publish must not run while the backend is busy"),
    )
    worker.mark_dirty(["dapcli"])
    info = worker.drain(use_llm=True)
    assert info["status"] == "deferred"
    assert worker.list_dirty() == ["dapcli"]  # marker persists for the next trigger


def test_worker_drain_proceeds_when_backend_has_slack(tmp_path, monkeypatch):
    from sddc.commands.repo_wiki import worker

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("sddc.commands.repo_audit.llm.has_slack", lambda: True)
    monkeypatch.setattr("sddc.commands.repo_wiki.publish.publish", lambda d, **k: {"sha": "x", "built": list(d)})
    worker.mark_dirty(["dapcli"])
    info = worker.drain(use_llm=True)
    assert info["status"] == "ok"
    assert worker.list_dirty() == []


def test_worker_drain_skips_slack_check_when_no_llm(tmp_path, monkeypatch):
    from sddc.commands.repo_wiki import worker

    monkeypatch.setenv("HOME", str(tmp_path))
    # use_llm=False (cached/deterministic rebuild) must NOT consult the backend.
    monkeypatch.setattr(
        "sddc.commands.repo_audit.llm.has_slack",
        lambda: pytest.fail("has_slack must not be checked when use_llm=False"),
    )
    monkeypatch.setattr("sddc.commands.repo_wiki.publish.publish", lambda d, **k: {"sha": "x", "built": list(d)})
    worker.mark_dirty(["dapcli"])
    info = worker.drain(use_llm=False)
    assert info["status"] == "ok"


def test_worker_drain_clean_when_nothing_dirty(tmp_path, monkeypatch):
    from sddc.commands.repo_wiki import worker

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        "sddc.commands.repo_wiki.publish.publish",
        lambda *a, **k: pytest.fail("publish must not run with an empty dirty set"),
    )
    info = worker.drain(use_llm=False)
    assert info["status"] == "clean" and info["rounds"] == 0


def test_src_sidecar_roundtrip_anchors_regen(tmp_path):
    """The committed raw-source sidecar round-trips plan + raw bodies, so a
    later build can revise (anchor) instead of regenerating from scratch."""
    from sddc.commands.repo_wiki import build as build_mod
    from sddc.commands.repo_wiki.plan import Section, WikiPlan
    from sddc.commands.repo_wiki.synth import Page

    plan = WikiPlan(
        project="x",
        overview_focus="what x is",
        sections=[Section(slug="01-arch", title="Arch", focus="fa", files=["a.py"])],
    )
    pages = [
        Page(slug="index", title="x", body="raw index [src: a.py:L1-2]", sources=["a.py"]),
        Page(slug="01-arch", title="Arch", body="raw arch body", sources=[]),
    ]
    (tmp_path / "wiki-site").mkdir()
    build_mod._write_src(tmp_path, plan, pages)

    loaded = build_mod._load_src(tmp_path)
    assert loaded is not None
    lplan, bodies = loaded
    assert [s.slug for s in lplan.sections] == ["01-arch"]
    assert lplan.overview_focus == "what x is"
    assert bodies["index"] == "raw index [src: a.py:L1-2]"
    assert bodies["01-arch"] == "raw arch body"
    # Missing sidecar -> None (first build falls back to from-scratch, then writes it).
    assert build_mod._load_src(tmp_path / "nope") is None
