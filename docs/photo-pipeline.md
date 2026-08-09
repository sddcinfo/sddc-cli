# Photo pipeline (`sddc photo`)

The full copy-paste flow for the photo-forge still-photo pipeline on the GB10.
`sddc photo` is a thin front over the photo-forge engine (a separate private repo)
and the imagegen GPU mode; the creative work lives in the engine, the GPU/k3s
lifecycle lives here.

## The two resolutions

Every verb needs to know where the engine is and which project to run against.

- **Engine repo**: `$PHOTO_FORGE_DIR`, else `<state>/repos/photo-forge`.
- **Project data repo**: `--project <dir>`, else `$PHOTO_PROJECT_DIR`. A project
  is its own private repo holding `project.yaml` + `items.yaml`. Set it once:

```bash
export PHOTO_PROJECT_DIR=$HOME/repos/photo-forge/examples/smoke
```

The examples/smoke project (one generic item, cheapest recipe) is the live
verification path used below.

## 1. Models (one time per box)

The photo flavor's weights (SUPIR, the flow-matching upscaler, DyPE, the base
diffusion model) are pulled by the imagegen model command, not the engine:

```bash
sddc imagegen models pull
sddc imagegen status               # the models block shows each weight present
```

## 2. Image build + import (one time, and after any image change)

The photo image flavor is a locally-built k3s containerd image (pullPolicy
Never), tagged by a content hash of its build context so a rebuild forces a
redeploy. The authoritative build steps are in
`images/imagegen-photo/README.md`; the shape is:

```bash
cd <sddc-cli checkout>
TAG="$(mise exec python -- python3 images/imagegen-photo/context_hash.py)"   # localhost/imagegen-photo:src-<hash>
sudo buildah bud -t "$TAG" images/imagegen-photo/
sudo buildah push "$TAG" "docker-archive:/tmp/imagegen-photo.tar:$TAG"
sudo k3s ctr images import /tmp/imagegen-photo.tar && rm /tmp/imagegen-photo.tar
```

After a rebuild, update `images/imagegen-photo/IDENTITY` (one line,
`<source-tag> <config-digest>`) so it names the new tag and the built image's
config digest. `sddc imagegen up --flavor photo` verifies the running pod's
imageID against that digest, so a stale import is caught, not run (and it warns,
rather than fails, when IDENTITY is absent).

## 3. Refine and ground (any GPU mode, no GPU needed)

Refine rewrites each item's prompt against the project style bible; ground
(optional) fetches operator-allowlisted reference material. Neither touches the
GPU, so run them in any mode:

```bash
sddc photo refine --project "$PHOTO_PROJECT_DIR"            # all items
sddc photo refine --project "$PHOTO_PROJECT_DIR" coffee-mug  # one slug
sddc photo ground --project "$PHOTO_PROJECT_DIR"            # optional
sddc photo status --project "$PHOTO_PROJECT_DIR"            # per-item ledger
```

`sddc photo run` refuses any slug with no refined prompt yet and prints the exact
refine command to run, so refine is never silently skipped.

## 4. Bake-off (compare recipes)

Generate a slug x model matrix on the photo flavor. This brings imagegen up and
points the engine at the live SwarmUI ClusterIP for you. The mode is LEFT UP by
default (a bake-off usually precedes a full run); pass `--down` to restore shared:

```bash
sddc photo bakeoff --project "$PHOTO_PROJECT_DIR" \
  --models z-image,flux --slugs coffee-mug --judge
sddc photo bakeoff --project "$PHOTO_PROJECT_DIR" \
  --models z-image --slugs coffee-mug --down    # restore shared after
```

## 5. Run (build + upscale, GPU mode restored after)

The one command that takes the box from refined prompts to a staged, upscaled set
and puts the GPU back the way it found it. It brings imagegen up on the photo
flavor, runs build then upscale, restores the entry mode, and prints the staging
summary:

```bash
sddc photo run --project "$PHOTO_PROJECT_DIR"                 # all items
sddc photo run --project "$PHOTO_PROJECT_DIR" coffee-mug       # one slug
sddc photo run --project "$PHOTO_PROJECT_DIR" --stage generate coffee-mug
sddc photo run --project "$PHOTO_PROJECT_DIR" --keep-up coffee-mug  # leave imagegen up
```

Restore behavior when the run ends:

- entered from **shared**: `sddc imagegen down` restores shared.
- entered with **imagegen already up**: left up.
- entered from **dedicated**: shared is restored and the run prints
  `sddc k3s mode dedicated` for you to re-enter coding mode (a heavy switch is
  the operator's call, not a silent side effect), then exits nonzero to flag it.
- `--keep-up`: the restore is skipped entirely; tear down later with
  `sddc imagegen down`.

The engine's exit code is propagated; a build or upscale failure still restores
the GPU mode (finally) and exits nonzero.

## 6. Review and export

Review the candidates (served gallery or headless accept/reject), then export the
accepted artifacts into the project out dir:

```bash
sddc photo review --project "$PHOTO_PROJECT_DIR" --serve            # gallery on 127.0.0.1
sddc photo review --project "$PHOTO_PROJECT_DIR" --accept coffee-mug  # headless
sddc photo export --project "$PHOTO_PROJECT_DIR"                    # dry view (touches nothing)
sddc photo export --project "$PHOTO_PROJECT_DIR" --apply            # cut the release
```

`export --apply` refuses if any ineligible slug is not waived by name with a
repeatable `--allow SLUG`.

## Smoke (live verification)

The examples/smoke project is a single generic item on the cheapest recipe. End
to end against a live GB10:

```bash
export PHOTO_PROJECT_DIR="$PHOTO_FORGE_DIR/examples/smoke"
sddc photo refine --project "$PHOTO_PROJECT_DIR"
sddc photo run    --project "$PHOTO_PROJECT_DIR" --keep-up
sddc photo review --project "$PHOTO_PROJECT_DIR" --serve
sddc photo export --project "$PHOTO_PROJECT_DIR" --apply
sddc imagegen down                                    # release the GPU when done
```
