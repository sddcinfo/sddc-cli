"""``sddc comic`` - build and publish a webcomic site to Cloudflare Pages."""

from __future__ import annotations

# Side-effect imports: attach subcommands to the group.
from sddc.commands.comic import publish  # noqa: F401
from sddc.commands.comic._group import comic

__all__ = ["comic"]
