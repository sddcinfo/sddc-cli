# imagegen-photo

A photo-upscale/detail flavor of the `imagegen` ComfyUI image: same proven
SM121 torch base, plus four custom nodes for upscaling and detail work
(SUPIR, a flow-matching upscaler, DyPE, and Ultimate SD Upscale). Everything
is pinned (base by digest, every source by commit SHA, python deps by hash),
and nothing is fetched with git or apt, so a rebuild from this directory
always reproduces the same bytes.

Status: authored, not yet built. `sudo buildah bud` and the `k3s ctr images
import` step below are the on-box spike; the operator runs and validates them,
then commits this directory.

## Pins

- Base: `docker.io/vllm/vllm-openai@sha256:953d3a06d5e64ab582985cd7401289d3abf2a2c14ef2158e9a84313daeec77d7`
  (arm64 manifest resolves to `vllm/vllm-openai:v0.22.1`, CUDA 13.0.2, Python 3.12,
  torch 2.11.0+cu130 / torchvision 0.26.0+cu130, the same build `imagegen`'s
  `:latest` pull was proven against on this GB10's SM121 GPU).
- `comfyanonymous/ComfyUI` @ `f3a36e74844893f32f77f22d249d08862805d8f4`
  (tag `f3a36e748448`)
  `https://codeload.github.com/comfyanonymous/ComfyUI/tar.gz/f3a36e74844893f32f77f22d249d08862805d8f4`
- `kijai/ComfyUI-SUPIR` @ `99d49e912c905ce1aaf7d15898f550b40fb3e6cc`
  (tag `99d49e912c90`)
  `https://codeload.github.com/kijai/ComfyUI-SUPIR/tar.gz/99d49e912c905ce1aaf7d15898f550b40fb3e6cc`
- `ttulttul/ComfyUI-FlowMatching-Upscaler` @ `028e51e2a699f546f4b991c2c050f989562f1dfd`
  (tag `028e51e2a699`)
  `https://codeload.github.com/ttulttul/ComfyUI-FlowMatching-Upscaler/tar.gz/028e51e2a699f546f4b991c2c050f989562f1dfd`
- `wildminder/ComfyUI-DyPE` @ `3fd9149567334b185d81896a744fb04a63169af9`
  (tag `3fd914956733`)
  `https://codeload.github.com/wildminder/ComfyUI-DyPE/tar.gz/3fd9149567334b185d81896a744fb04a63169af9`
- `ssitu/ComfyUI_UltimateSDUpscale` @ `a5547db9e1d07d3318bb21e9e9c474f4c1e9c8df`
  (tag `a5547db9e1d0`)
  `https://codeload.github.com/ssitu/ComfyUI_UltimateSDUpscale/tar.gz/a5547db9e1d07d3318bb21e9e9c474f4c1e9c8df`
  - its git submodule at `repositories/ultimate_sd_upscale`,
    `Coyote-A/ultimate-upscale-for-automatic1111` @ `2322caa480535b1011a1f9c18126d85ea444f146`
    `https://codeload.github.com/Coyote-A/ultimate-upscale-for-automatic1111/tar.gz/2322caa480535b1011a1f9c18126d85ea444f146`
    (found via `gh api repos/ssitu/ComfyUI_UltimateSDUpscale/contents/repositories?ref=<sha>`
    and the git trees API: `repositories/ultimate_sd_upscale` is mode `160000`,
    a gitlink, so the parent tarball ships that path as an empty directory and
    the submodule content is fetched as its own tarball, layered in after)

Every SHA above is the full 40-char commit hash, resolved with
`gh api repos/<owner>/<repo>/commits/<short-ref> --jq .sha` and hardcoded into
the Dockerfile. `ADD <url> <dest>` in a Dockerfile is fetched by the builder,
never by anything inside the image, so none of this needs git or curl in the
container: the only tools the build relies on inside the image are `tar` (to
unpack each fetch) and `python3`/`pip` (already present for vLLM itself), both
already in the base per the digest inspected above. No apt step exists in
this Dockerfile at all.

## Python dependencies

`requirements.lock` is a hash-locked, flattened install of ComfyUI's
`requirements.txt` plus the three custom nodes that ship one (SUPIR,
FlowMatching-Upscaler, DyPE), each fetched at its pinned SHA from
`raw.githubusercontent.com` and stripped of `torch`/`torchvision`/`torchaudio`
lines first (same guard `imagegen`'s Dockerfile applies, just done once at
lock-generation time instead of as a Dockerfile `sed` step). `requirements.in`
is the concatenated, torch-stripped input; regenerate the lock with:

```
uv pip compile requirements.in --generate-hashes --python-version 3.12 \
  --python-platform aarch64-manylinux_2_35 -o requirements.lock
```

(3.12 and aarch64/manylinux_2_35 match the base image's Python and glibc,
confirmed by inspecting the pinned digest's config blob on the registry.)

`uv pip compile` succeeded on this box: `requirements.lock` resolves and hash-
locks all **112** packages (direct plus transitive) for aarch64/py3.12. No
fallback was needed.

`ComfyUI_UltimateSDUpscale` has no `requirements.txt` of its own (confirmed:
`raw.githubusercontent.com/.../requirements.txt` 404s at the pinned SHA),
and neither does its submodule, so nothing from it is in the lock.

The Dockerfile installs the lock in one shot:
`pip install --require-hashes --no-deps -r requirements.lock`. `--no-deps`
means the installer can never reach outside the lock for anything, including
a transitive pull of a generic torch build that lacks sm_121 kernels.

## Source tag and build

The build-context tag is `localhost/imagegen-photo:src-<hash>`, where `<hash>`
is the first 12 hex characters of a sha256 over every file in this directory
(sorted by relative path, each file's own sha256 concatenated with its
relative path). `context_hash.py` computes it deterministically, stdlib only.

Compute the tag and build in one step:

```
TAG="$(mise exec python -- python3 images/imagegen-photo/context_hash.py)"
sudo buildah bud -t "$TAG" images/imagegen-photo/
```

(equivalent to `sudo buildah bud -t localhost/imagegen-photo:src-<hash>
images/imagegen-photo/` with `<hash>` filled in by the command above).

## Import into k3s

`imagegen-photo` is a locally-built image with no registry behind it, so it
is imported the same way `src/sddc/commands/k3s/import_images.py` imports any
local-built custom that `sddc k3s import-images` doesn't manage as a registry
pull (see its `_buildah_export_to_k3s` helper and the module's documented
`buildah push docker-archive | k3s ctr images import` flow):

```
sudo buildah push "$TAG" "docker-archive:/tmp/imagegen-photo.tar:$TAG"
sudo k3s ctr images import /tmp/imagegen-photo.tar
rm /tmp/imagegen-photo.tar
```

`imagegen-photo` is not wired into `import_images.py`'s `_IMAGES` /
`_LOCAL_BUILT_IMAGES` lists or any Helm chart; that wiring is out of scope
here and left for after the on-box spike validates the build.
