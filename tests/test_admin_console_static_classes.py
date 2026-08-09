"""Static-class guard: every CSS class the admin shell + native cards emit must
exist in ``admin.css``.

This pins the regression that shipped the unstyled console: ``app.js`` built
cards with invented classes (``nd-log``, a generic ``cardSection``) that the
stylesheet never defined, so the cards rendered with no styling. The guard scans
``shell.html`` (``class="..."`` attributes) and ``app.js`` (the ``class:`` values
the ``el()`` helper applies, plus any ``className =`` / ``classList.add(...)``)
and asserts the token set is a subset of the classes defined in ``admin.css``.
"""

from __future__ import annotations

import re
from pathlib import Path

_STATIC = Path(__file__).resolve().parent.parent / "src" / "sddc" / "admin_console" / "static"
_CSS = _STATIC / "css" / "admin.css"
# Console-specific rules (the responsive grid + the k3s topology styling) live
# in console.css, loaded after admin.css. Both stylesheets define the class
# universe the shell + native cards may draw from.
_CONSOLE_CSS = _STATIC / "css" / "console.css"
_SHELL = _STATIC / "shell.html"
_SHELL_SOURCE = _STATIC / "shell-source.html"
# The native cards that app.js boot() builds, plus the self-mounting Software
# card (loaded after app.js, reusing its helpers). Hand-authored here, so every
# class they emit must be in admin.css/console.css too.
_APP_JS_FILES = (
    _STATIC / "js" / "app.js",
    _STATIC / "js" / "admin-software-card.js",
    _STATIC / "js" / "admin-mode-panel.js",
    _STATIC / "js" / "modal.js",
    _STATIC / "js" / "admin-wan-card.js",
    _STATIC / "js" / "admin-wan-card-render.js",
)


def _css_classes() -> set[str]:
    text = _CSS.read_text(encoding="utf-8")
    if _CONSOLE_CSS.exists():
        text += "\n" + _CONSOLE_CSS.read_text(encoding="utf-8")
    return set(re.findall(r"\.([A-Za-z_][\w-]*)", text))


def _split(tokens: str) -> set[str]:
    return {t for t in tokens.split() if t}


def _html_classes(path: Path) -> set[str]:
    text = path.read_text(encoding="utf-8")
    out: set[str] = set()
    for value in re.findall(r'class="([^"]*)"', text):
        out |= _split(value)
    return out


def _shell_classes() -> set[str]:
    return _html_classes(_SHELL)


def _app_js_classes() -> set[str]:
    """Extract class tokens the JS assigns.

    The ``el()`` helper applies ``attrs.class``, so capture each ``class:`` value
    expression (bounded by the next top-level comma or closing brace, which is
    safe because a ternary class value holds no comma) and pull its string
    literals. Also catch direct ``className =`` / ``classList.add(...)`` forms.
    """
    text = "\n".join(f.read_text(encoding="utf-8") for f in _APP_JS_FILES)
    out: set[str] = set()
    for m in re.finditer(r"class:\s*", text):
        rest = text[m.end() :]
        end = len(rest)
        for stop in (rest.find(","), rest.find("}")):
            if stop != -1:
                end = min(end, stop)
        expr = rest[:end]
        for lit in re.findall(r'"([^"]*)"', expr):
            out |= _split(lit)
    for lit in re.findall(r'className\s*=\s*"([^"]*)"', text):
        out |= _split(lit)
    for call in re.findall(r"classList\.add\(([^)]*)\)", text):
        for lit in re.findall(r'"([^"]*)"', call):
            out |= _split(lit)
    return out


def test_css_has_baseline_classes() -> None:
    """Sanity: the stylesheet actually parsed and defines the shell anatomy."""
    css = _css_classes()
    for required in (
        "nd-page",
        "settings-section",
        "provision-header",
        "provision-events-log",
        "nd-status-pill",
        "btn-primary",
    ):
        assert required in css, f"admin.css missing baseline class .{required}"


def test_extractor_finds_card_classes() -> None:
    """Guard the guard: the extractor must actually see the native-card classes
    (so a parsing bug can't make the subset check vacuously pass)."""
    app = _app_js_classes()
    for expected in (
        "settings-section",
        "provision-header",
        "provision-events-log",
        "nd-status-pill",
        "wan-add-actions",
        "btn-primary",
        "btn-ghost",
    ):
        assert expected in app, f"extractor did not find .{expected} in app.js"
    # The earlier invented classes must be gone for good.
    assert "nd-log" not in app
    assert "cardSection" not in app


def test_app_js_classes_exist_in_css() -> None:
    """The native cards (app.js) must use ONLY classes defined in admin.css.
    This is the strict guard: app.js is hand-authored here, so an invented class
    (the original ``nd-log`` bug) is a real defect."""
    missing = sorted(_app_js_classes() - _css_classes())
    assert not missing, (
        f"app.js emits classes not defined in admin.css (the unstyled-UI regression class of bug): {missing}"
    )


def test_shell_classes_are_css_or_ported_skeleton() -> None:
    """shell.html may carry ported net-daemon skeleton classes (e.g. the
    provision card's ``provision-pill-server``) that ride on a styled companion
    class. Those are allowed only if they appear in the net-daemon's own
    reference markup (shell-source.html); anything else must be in admin.css."""
    allowed = _css_classes() | _html_classes(_SHELL_SOURCE)
    missing = sorted(_shell_classes() - allowed)
    assert not missing, (
        f"shell.html emits classes neither in admin.css nor in the ported shell-source.html skeleton: {missing}"
    )
