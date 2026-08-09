# Repo wiki (`sddc repo wiki`)

An LLM-generated, line-cited code wiki for each repo, rendered as an Astro
Starlight site and published to that repo's own GitHub Pages. A private
`--combined` view aggregates every repo's wiki inside the monorepo.

It is grounded on the `sddc repo audit` tier1/tier2 scans (so it reuses the
per-file understanding we already compute) and on a lean per-file
architectural-summary pass. Every claim on every page ends in a citation that is
re-derived from the source tree at build time, so a fabricated or drifted claim
fails the build rather than shipping.

## Commands

```
sddc repo wiki build [PATH]      # ground -> plan -> synth -> validate -> render
sddc repo wiki build --combined  # private monorepo aggregate (never published)
sddc repo wiki serve [PATH]      # local preview (astro dev, binds 0.0.0.0)
sddc repo wiki serve --combined  # preview the fleet aggregate
sddc repo wiki status [PATH]     # page count + audit-scan freshness
sddc repo wiki scaffold [PATH]   # refresh the Astro scaffold/CSS only (no LLM)
sddc repo wiki ensure-tools      # install the pinned d2 diagram CLI (idempotent)
sddc repo wiki regen [REPO]      # rebuild dirty repo(s) + republish the fleet site
sddc repo wiki regen --all       # mark every repo dirty (full fleet rebuild)
sddc repo wiki deploy            # one-shot: build + k3s chart + commit hooks
```

Build flags: `--full` (re-summarize every file), `--no-ai` (deterministic plan),
`--base` (Pages base path), `--name` (canonical name for temp clones),
`--no-write` (generate + validate only).

## How it works

1. **Ground** (`ground.py`): file roster (`repo_audit.walk`), tier1/tier2
   classification + reachability signals, and a lean `{role, summary}` per-file
   pass cached at `~/.sddc/repo-audit/<repo>.wiki.jsonl` (gitignored scratch;
   the committed audit store stays prose-free).
2. **Plan** (`plan.py`): the LLM proposes numbered sections; a degenerate plan
   (too few sections for a multi-directory repo) falls back to deterministic
   directory grouping.
3. **Synthesize** (`synth.py`): one LLM call per section, fed the assigned files
   windowed into citation anchors; sections run concurrently.
4. **Validate** (`validate.py`): re-derive every citation's line-range hash from
   the tree (P0 on mismatch) and secret-scan each page body (`redact`,
   fail-closed).
5. **Render** (`render.py`): write markdown to `wiki-site/src/content/docs/`
   (native Starlight location), transform citations into hover chips
   (`footnotes.py`), render `d2` diagrams to isolated `<img>` SVGs
   (`diagrams.py`), and copy the pinned Astro scaffold.

Generated paths (`wiki-site/`) are excluded from the audit inventory so a rebuild
never invalidates freshness or feeds its own prose back in.

## Diagrams (D2)

Sections author diagrams as ` ```d2 ` blocks. At build the `d2` CLI renders each
to SVG, embedded as a self-contained `data:` `<img>` (inline SVG leaks d2's
standalone styles and renders as a black box). A diagram that fails to parse is
dropped, never shipped as an error. CSS caps oversized diagrams to the viewport.
`d2` (pinned `v0.7.1`) is installed on demand by `ensure_d2` / `ensure-tools`.

## Merging existing Pages content (`wiki-merge.toml`)

GitHub Pages allows one deployment per repo. A repo that already publishes static
pages (e.g. meetingscribe's editorial site) declares a repo-root
`wiki-merge.toml`; the wiki then folds those pages + assets into its own Pages
deployment (served from `public/`, added as a "Guides" sidebar group) and removes
the old standalone workflow, so there is exactly one Pages site. Top-level keys
(`replaces_workflow`, `assets`) must precede the `[[pages]]` tables.

## Publishing

Per-repo: `wiki-site/` + `.github/workflows/wiki-pages.yml` are committed; the
workflow builds Starlight and deploys to the repo's GitHub Pages. The
two-repo release flow also regenerates + secret-scans the wiki before the orphan
commit, so the published tree always carries a fresh, gated wiki.

The `--combined` view writes to the monorepo's `wiki-site/` with a per-repo
grouped sidebar and no Pages workflow; it is private and served locally only.

## Always-on fleet wiki (k3s on the GB10)

`sddc repo wiki deploy` stands up the combined fleet wiki as a continuously
running k3s workload, regenerated whenever a commit changes files (not a timer).

- **Serving**: an `nginx:1.27-alpine` Deployment (chart `helm/repo-wiki/`, bundled
  in this repo) mounts the PARENT serve dir `/data/repo-wiki` read-only and roots
  at the `current` symlink inside it. Exposed on **host port 4321** via a container
  `hostPort` (the CNI portmap plugin allows any port; a NodePort would be capped to
  k3s's 30000-32767 range). Deployed by `sddc k3s deploy --stack repo-wiki`, which
  imports the nginx image first.
- **Publish**: `regen` builds each dirty repo from its committed HEAD in a throwaway
  `git worktree` (no working-tree WIP leak), stages the render, re-aggregates +
  Astro-builds the combined site into `site-<sha>`, then swaps `current` with a
  single `rename(2)` so nginx (mounting the parent) serves the new tree with no pod
  restart. Old `site-*` dirs are pruned after the swap. Layout under
  `/data/repo-wiki`: `build/` (Astro workdir), `staging/<repo>` (persistent render),
  `site-<sha>`, `current` -> `site-<sha>`.
- **Triggers**: a `post-commit` hook in each repo's `core.hooksPath` marks the repo
  dirty and nudges a singleton worker (flock + persisted dirty-set under
  `~/.sddc/repo-wiki/`). `sddc gb10 upgrade` runs `regen --all` after its
  fetch/reset (git hooks do not fire on reset). The hooks are appliance/dev-local
  activation installed by `deploy`; they are NOT committed into the product repos
  (the hook script + installer live here in `repo_wiki/hooks/` + `worker.py`).
- **Good-neighbor backoff**: the wiki LLM tier is priority-10 (deferable). If
  another workload is using the shared vLLM (`llm.has_slack()` is false), a regen
  DEFERS the whole run, leaving the dirty markers and releasing the lock to retry on
  the next trigger, rather than blocking the worker on long priority-10 deferrals.
  A down backend degrades to cached summaries instead of deferring.
