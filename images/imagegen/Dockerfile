# imagegen image: ComfyUI on the GB10's proven SM121 torch.
#
# This box is k3s-only (docker daemon masked), so the image is built daemonless
# with `sudo buildah bud` and imported into k3s containerd via `k3s ctr images
# import`. We base on the vLLM image already running on the box because it ships
# torch 2.11.0+cu130 + torchvision 0.26.0+cu130 that are PROVEN to run on this
# GB10 Blackwell (SM121) GPU - reusing them avoids the usual "stock image ships a
# torch without sm_121 kernels" failure and needs no torch reinstall.
FROM docker.io/vllm/vllm-openai:latest

USER root

# git to fetch ComfyUI; clean apt lists to keep the layer small.
RUN apt-get update \
 && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*

RUN git clone --depth=1 https://github.com/comfyanonymous/ComfyUI /opt/ComfyUI
WORKDIR /opt/ComfyUI

# Strip the torch family from ComfyUI's requirements so pip cannot replace the
# proven sm_121 torch/torchvision with a generic build, then install the rest.
RUN sed -i -E '/^(torch|torchvision|torchaudio)([=<>! ].*)?$/d' requirements.txt \
 && python3 -m pip install --no-cache-dir -r requirements.txt

# The pod runs as the operator uid (not root, no matching /etc/passwd entry), so
# ComfyUI's in-tree writable dirs must be world-writable. /models + /output come
# from chart hostPaths; user/temp/input live under /opt/ComfyUI.
RUN mkdir -p /opt/ComfyUI/user /opt/ComfyUI/temp /opt/ComfyUI/input \
 && chmod -R 0777 /opt/ComfyUI/user /opt/ComfyUI/temp /opt/ComfyUI/input

# Map ComfyUI's model + output dirs onto the chart hostPaths (/models, /output).
COPY extra_model_paths.yaml /opt/ComfyUI/extra_model_paths.yaml

# The vLLM image sets an ENTRYPOINT; clear it so our CMD is the process.
ENTRYPOINT []
EXPOSE 7801
CMD ["python3", "main.py", \
     "--listen", "0.0.0.0", "--port", "7801", \
     "--output-directory", "/output", \
     "--extra-model-paths-config", "/opt/ComfyUI/extra_model_paths.yaml"]
