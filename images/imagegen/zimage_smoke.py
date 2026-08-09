#!/usr/bin/env python3
"""Phase 0 generation smoke test: drive ComfyUI to generate one Z-Image-Turbo
image, proving the diffusion pipeline runs end-to-end on the GB10 (SM121) GPU.

Self-adapting: it reads /object_info to discover the exact model filenames and
the valid CLIPLoader type ComfyUI exposes (the Comfy-Org split_files layout is
discovered recursively), so it does not hard-code dropdown values that drift.

Usage:
    python3 zimage_smoke.py http://<comfyui-host>:7801 "a prompt"
"""

from __future__ import annotations

import json
import sys
import time
import urllib.request

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:7801"
PROMPT = (
    sys.argv[2]
    if len(sys.argv) > 2
    else "professional commercial food photograph of a golden flaky meat pie, "
    "glistening crust, steam rising, dark moody studio lighting, shallow depth of field"
)


def _get(path: str) -> dict:
    with urllib.request.urlopen(f"{BASE}{path}", timeout=30) as r:  # noqa: S310
        return json.load(r)


def _post(path: str, payload: dict) -> dict:
    data = json.dumps(payload).encode()
    req = urllib.request.Request(f"{BASE}{path}", data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:  # noqa: S310
        return json.load(r)


def _enum(info: dict, node: str, field: str) -> list:
    return info[node]["input"]["required"][field][0]


def _pick(options: list[str], *needles: str) -> str:
    for n in needles:
        for o in options:
            if n in o:
                return o
    raise SystemExit(f"no option matching {needles} in {options}")


def main() -> int:
    info = _get("/object_info")

    unet = _pick(_enum(info, "UNETLoader", "unet_name"), "z_image_turbo_bf16")
    clip = _pick(_enum(info, "CLIPLoader", "clip_name"), "qwen_3_4b.safetensors", "qwen_3_4b")
    clip_types = _enum(info, "CLIPLoader", "type")
    clip_type = next((t for t in ("z_image", "qwen_image", "qwen") if t in clip_types), clip_types[0])
    vae = _pick(_enum(info, "VAELoader", "vae_name"), "ae.safetensors", "ae")
    latent_node = "EmptySD3LatentImage" if "EmptySD3LatentImage" in info else "EmptyLatentImage"

    print(f"unet={unet}\nclip={clip} type={clip_type}\nvae={vae}\nlatent={latent_node}", flush=True)

    graph = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": unet, "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": clip, "type": clip_type}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": vae}},
        "4": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["2", 0], "text": PROMPT}},
        "5": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["2", 0], "text": ""}},
        "6": {"class_type": latent_node, "inputs": {"width": 1024, "height": 1024, "batch_size": 1}},
        "7": {
            "class_type": "KSampler",
            "inputs": {
                "model": ["1", 0],
                "positive": ["4", 0],
                "negative": ["5", 0],
                "latent_image": ["6", 0],
                "seed": 42,
                "steps": 8,
                "cfg": 1.0,
                "sampler_name": "euler",
                "scheduler": "simple",
                "denoise": 1.0,
            },
        },
        "8": {"class_type": "VAEDecode", "inputs": {"samples": ["7", 0], "vae": ["3", 0]}},
        "9": {
            "class_type": "SaveImage",
            "inputs": {"images": ["8", 0], "filename_prefix": "zimage_smoke"},
        },
    }

    pid = _post("/prompt", {"prompt": graph, "client_id": "zimage-smoke"})["prompt_id"]
    print(f"submitted prompt_id={pid}", flush=True)

    deadline = time.time() + 600
    while time.time() < deadline:
        hist = _get(f"/history/{pid}")
        if pid in hist:
            entry = hist[pid]
            status = entry.get("status", {})
            if status.get("status_str") == "error" or status.get("completed") is False:
                print("STATUS:", json.dumps(status), flush=True)
            outs = entry.get("outputs", {})
            imgs = [i for v in outs.values() for i in v.get("images", [])]
            if imgs:
                for im in imgs:
                    print(f"GENERATED: {im['subfolder']}/{im['filename']} ({im['type']})", flush=True)
                print("SMOKE_OK", flush=True)
                return 0
            if status.get("status_str") == "error":
                print("GENERATION ERROR", flush=True)
                return 2
        time.sleep(3)
    print("TIMEOUT waiting for generation", flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
