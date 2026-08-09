# imagegen (infrastructure)

This directory holds the **infrastructure** for the image-generation pipeline:

- `Dockerfile` + `extra_model_paths.yaml`: the ComfyUI container image (built with
  buildah, imported into k3s), brought up GPU-exclusively by `sddc imagegen up`.
- `imagegen_gen.py`: multi-model generation driver for the model bake-off
  (z-image / qwen-image / sd35 / flux2-klein).
- `zimage_smoke.py`: end-to-end generation readiness smoke test.

The **creative pipeline** (character-LoRA panel generators, lettering, season
builder, training template, project manifests) was extracted into its own private
repo, **comic-forge** (`sddcinfo/comic-forge`). The Helm chart and the
`sddc imagegen` / `sddc comic` commands stay here as infrastructure; comic-forge
runs against the ComfyUI endpoint they provide.
