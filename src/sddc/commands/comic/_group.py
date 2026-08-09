"""The ``comic`` Click command group: build and publish a webcomic site.

Isolated in its own module so the subcommand modules can attach to the group
without importing the package ``__init__`` (avoids a circular import)."""

from __future__ import annotations

import click


@click.group()
def comic() -> None:
    """Build and publish a webcomic site to Cloudflare Pages.

    The comic data (the Astro site + its assets) lives in its own private project
    repo under the state dir (default ``<state>/munted-man``, override with
    ``MUNTED_MAN_DIR``); the reusable panel-generation pipeline lives in the
    separate comic-forge repo. ``publish`` builds the Astro site and deploys it
    to the Cloudflare Pages project on the sddcinfo account.
    """
