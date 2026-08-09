"""Tests for the publish preflight link/slug gate."""

from __future__ import annotations

from sddc.commands import repo_preflight as pf


def test_scan_links_flags_stale_slug_and_broken_internal(tmp_path):
    (tmp_path / "README.md").write_text(
        "clone https://github.com/sddcinfo/meeting-scribe.git\n"
        "pages <https://sddcinfo.github.io/auto-sre/>\n"
        "doc [missing](docs/missing.md)\n"
        "doc [present](real.md)\n"
        "ok [valid](https://github.com/sddcinfo/meetingscribe)\n"
    )
    (tmp_path / "real.md").write_text("x")
    out = pf._scan_links(tmp_path, ["README.md", "real.md"])
    texts = " ".join(v["text"] for v in out)
    rules = {v["rule"] for v in out}

    assert "stale-repo-slug" in rules
    assert "broken-internal-link" in rules
    assert "sddcinfo/meeting-scribe is not a public repo" in texts
    assert "sddcinfo/auto-sre is not a public repo" in texts
    assert "docs/missing.md" in texts
    # The canonical slug and the existing internal link must NOT be flagged.
    assert "sddcinfo/meetingscribe is not" not in texts
    assert "missing target: real.md" not in texts


def test_scan_links_clean_repo_passes(tmp_path):
    (tmp_path / "README.md").write_text(
        "[wiki](https://sddcinfo.github.io/meetingscribe/) and [code](https://github.com/sddcinfo/sddc-cli)\n"
        "[local](real.md)\n"
    )
    (tmp_path / "real.md").write_text("y")
    assert pf._scan_links(tmp_path, ["README.md"]) == []


def test_scan_content_flags_bare_company_codename(tmp_path):
    # Bare codename + a .<codename>/ runtime path, not just the .co.jp domain.
    (tmp_path / "doc.md").write_text("runs under BMAT control, state in ~/.bmat/runtime\n")
    out = pf._scan_content(tmp_path, ["doc.md"])
    rules = {v["rule"] for v in out}
    assert "company-name" in rules


def test_scan_links_ignores_anchors_and_external(tmp_path):
    (tmp_path / "README.md").write_text("[jump](#section) and [ext](https://example.com/x) and [mail](mailto:a@b.co)\n")
    assert pf._scan_links(tmp_path, ["README.md"]) == []
