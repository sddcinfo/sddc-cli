# imagegen-photo image: ComfyUI + upscale/detail custom nodes on the GB10's
# proven SM121 torch. Same base rationale as images/imagegen/Dockerfile
# (docker.io/vllm/vllm-openai ships torch 2.11.0+cu130 + torchvision
# 0.26.0+cu130, PROVEN on this GB10 Blackwell (SM121) GPU, reused so no torch
# reinstall is ever attempted).
#
# Unlike imagegen, this flavor pins the base by digest instead of :latest, and
# fetches every source (ComfyUI plus four custom nodes, one with a git
# submodule) as a tarball ADD at a pinned commit SHA instead of `git clone`.
# ADD of a URL is fetched by the builder itself, not by anything running
# inside the image, so this build makes no apt call at all: git is never
# installed, and the only tools it relies on (tar to unpack, python3/pip to
# install) already ship in the base image. See README.md for every pin, the
# source-tag scheme, and the build/import commands.
FROM docker.io/vllm/vllm-openai@sha256:953d3a06d5e64ab582985cd7401289d3abf2a2c14ef2158e9a84313daeec77d7

USER root

# comfyanonymous/ComfyUI @ f3a36e74844893f32f77f22d249d08862805d8f4
ADD https://codeload.github.com/comfyanonymous/ComfyUI/tar.gz/f3a36e74844893f32f77f22d249d08862805d8f4 /tmp/src/comfyui.tar.gz
RUN mkdir -p /opt/ComfyUI \
 && tar -xzf /tmp/src/comfyui.tar.gz -C /opt/ComfyUI --strip-components=1 \
 && rm /tmp/src/comfyui.tar.gz

WORKDIR /opt/ComfyUI

# kijai/ComfyUI-SUPIR @ 99d49e912c905ce1aaf7d15898f550b40fb3e6cc
ADD https://codeload.github.com/kijai/ComfyUI-SUPIR/tar.gz/99d49e912c905ce1aaf7d15898f550b40fb3e6cc /tmp/src/supir.tar.gz
RUN mkdir -p custom_nodes/ComfyUI-SUPIR \
 && tar -xzf /tmp/src/supir.tar.gz -C custom_nodes/ComfyUI-SUPIR --strip-components=1 \
 && rm /tmp/src/supir.tar.gz

# ttulttul/ComfyUI-FlowMatching-Upscaler @ 028e51e2a699f546f4b991c2c050f989562f1dfd
ADD https://codeload.github.com/ttulttul/ComfyUI-FlowMatching-Upscaler/tar.gz/028e51e2a699f546f4b991c2c050f989562f1dfd /tmp/src/flowmatching.tar.gz
RUN mkdir -p custom_nodes/ComfyUI-FlowMatching-Upscaler \
 && tar -xzf /tmp/src/flowmatching.tar.gz -C custom_nodes/ComfyUI-FlowMatching-Upscaler --strip-components=1 \
 && rm /tmp/src/flowmatching.tar.gz

# wildminder/ComfyUI-DyPE @ 3fd9149567334b185d81896a744fb04a63169af9
ADD https://codeload.github.com/wildminder/ComfyUI-DyPE/tar.gz/3fd9149567334b185d81896a744fb04a63169af9 /tmp/src/dype.tar.gz
RUN mkdir -p custom_nodes/ComfyUI-DyPE \
 && tar -xzf /tmp/src/dype.tar.gz -C custom_nodes/ComfyUI-DyPE --strip-components=1 \
 && rm /tmp/src/dype.tar.gz

# ssitu/ComfyUI_UltimateSDUpscale @ a5547db9e1d07d3318bb21e9e9c474f4c1e9c8df, plus
# its pinned git submodule at repositories/ultimate_sd_upscale ->
# Coyote-A/ultimate-upscale-for-automatic1111 @ 2322caa480535b1011a1f9c18126d85ea444f146.
# The parent tarball ships that path as an empty directory (a gitlink carries
# no content of its own), so the submodule is a second tarball extracted into
# it after the parent is unpacked.
ADD https://codeload.github.com/ssitu/ComfyUI_UltimateSDUpscale/tar.gz/a5547db9e1d07d3318bb21e9e9c474f4c1e9c8df /tmp/src/usdu.tar.gz
ADD https://codeload.github.com/Coyote-A/ultimate-upscale-for-automatic1111/tar.gz/2322caa480535b1011a1f9c18126d85ea444f146 /tmp/src/usdu-submodule.tar.gz
RUN mkdir -p custom_nodes/ComfyUI_UltimateSDUpscale \
 && tar -xzf /tmp/src/usdu.tar.gz -C custom_nodes/ComfyUI_UltimateSDUpscale --strip-components=1 \
 && mkdir -p custom_nodes/ComfyUI_UltimateSDUpscale/repositories/ultimate_sd_upscale \
 && tar -xzf /tmp/src/usdu-submodule.tar.gz -C custom_nodes/ComfyUI_UltimateSDUpscale/repositories/ultimate_sd_upscale --strip-components=1 \
 && rm /tmp/src/usdu.tar.gz /tmp/src/usdu-submodule.tar.gz

# Hash-locked, torch-stripped install for ComfyUI + all four custom nodes in one
# shot. requirements.lock is the flattened, hash-pinned closure of their
# requirements.txt with torch/torchvision/torchaudio removed before locking
# (see README.md for how it was generated). --no-deps means nothing outside
# this lock can be pulled in, so no later resolver step can swap in a torch
# build lacking sm_121 kernels.
COPY requirements.lock /tmp/requirements.lock
RUN python3 -m pip install --no-cache-dir --require-hashes --no-deps -r /tmp/requirements.lock \
 && rm /tmp/requirements.lock

# The pod runs as the operator uid (not root, no matching /etc/passwd entry), so
# ComfyUI's in-tree writable dirs must be world-writable. /models + /output come
# from chart hostPaths; user/temp/input live under /opt/ComfyUI.
RUN mkdir -p user temp input \
 && chmod -R 0777 user temp input

# Map ComfyUI's model + output dirs onto the chart hostPaths (/models, /output).
COPY extra_model_paths.yaml /opt/ComfyUI/extra_model_paths.yaml

# The vLLM image sets an ENTRYPOINT; clear it so our CMD is the process.
ENTRYPOINT []
EXPOSE 7801
CMD ["python3", "main.py", \
     "--listen", "0.0.0.0", "--port", "7801", \
     "--output-directory", "/output", \
     "--extra-model-paths-config", "/opt/ComfyUI/extra_model_paths.yaml"]
