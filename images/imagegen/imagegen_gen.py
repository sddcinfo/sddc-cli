#!/usr/bin/env python3
"""Drive ComfyUI to generate one image for a named model, on the GB10 GPU.

Per-model workflows (different loaders / samplers / shift) are encoded in MODELS.
Filenames + the CLIPLoader type are resolved from /object_info so the Comfy-Org
split_files layout is matched without hard-coding dropdown strings that drift.

Usage:
    python3 imagegen_gen.py <base_url> <model> "<prompt>" [width] [height]
    model in: z-image | qwen-image | sd35 | flux2-klein
"""

from __future__ import annotations

import json
import sys
import time
import urllib.request

BASE = sys.argv[1].rstrip("/")
MODEL = sys.argv[2]
PROMPT = sys.argv[3]
WIDTH = int(sys.argv[4]) if len(sys.argv) > 4 else 1024
HEIGHT = int(sys.argv[5]) if len(sys.argv) > 5 else 1024

NEG = "blurry, low quality, distorted, watermark, text, plastic, artificial, oversaturated"

# Per-model recipe. needles pick the highest-quality file available (first match
# wins, so list best-precision first). shift!=None inserts ModelSamplingAuraFlow.
MODELS = {
    # Needles are scoped by the model's own directory prefix so picks stay correct
    # once multiple models are present (e.g. z-image's ae.safetensors vs Qwen's
    # qwen_image_vae.safetensors, both of which contain the substring "ae").
    "z-image": {
        "unet": ["z-image-turbo/split_files/diffusion_models/z_image_turbo_bf16"],
        "clip": ["z-image-turbo/split_files/text_encoders/qwen_3_4b.safetensors"],
        "clip_type": ["z_image", "qwen_image", "qwen"],
        "vae": ["z-image-turbo/split_files/vae/ae.safetensors"],
        "steps": 8,
        "cfg": 1.0,
        "sampler": "euler",
        "scheduler": "simple",
        "shift": None,
    },
    "qwen-image": {
        "unet": [
            "qwen-image/split_files/diffusion_models/qwen_image_2512_bf16",
            "qwen-image/split_files/diffusion_models/qwen_image_bf16",
            "qwen-image/split_files/diffusion_models/qwen_image_2512_fp8",
            "qwen-image/split_files/diffusion_models/qwen_image_fp8",
        ],
        "clip": [
            "qwen-image/split_files/text_encoders/qwen_2.5_vl_7b_fp16",
            "qwen-image/split_files/text_encoders/qwen_2.5_vl_7b_fp8_scaled",
            "qwen-image/split_files/text_encoders/qwen_2.5_vl_7b",
        ],
        "clip_type": ["qwen_image", "qwen"],
        "vae": ["qwen-image/split_files/vae/qwen_image_vae"],
        "steps": 20,
        "cfg": 2.5,
        "sampler": "euler",
        "scheduler": "simple",
        "shift": 3.1,
    },
}


def _get(path):
    with urllib.request.urlopen(f"{BASE}{path}", timeout=60) as r:  # noqa: S310
        return json.load(r)


def _post(path, payload):
    req = urllib.request.Request(
        f"{BASE}{path}", data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=60) as r:  # noqa: S310
        return json.load(r)


def _enum(info, node, field):
    return info[node]["input"]["required"][field][0]


def _pick(options, needles, what):
    for n in needles:
        for o in options:
            if n in o:
                return o
    raise SystemExit(f"no {what} matching {needles} in {options}")


def main():
    if MODEL not in MODELS:
        raise SystemExit(f"unknown model {MODEL}; have {list(MODELS)}")
    r = MODELS[MODEL]
    info = _get("/object_info")

    unet = _pick(_enum(info, "UNETLoader", "unet_name"), r["unet"], "unet")
    clip = _pick(_enum(info, "CLIPLoader", "clip_name"), r["clip"], "clip")
    types = _enum(info, "CLIPLoader", "type")
    ctype = next((t for t in r["clip_type"] if t in types), types[0])
    vae = _pick(_enum(info, "VAELoader", "vae_name"), r["vae"], "vae")
    latent_node = "EmptySD3LatentImage" if "EmptySD3LatentImage" in info else "EmptyLatentImage"
    print(f"model={MODEL} unet={unet}\n  clip={clip} type={ctype}\n  vae={vae} {WIDTH}x{HEIGHT}", flush=True)

    g = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": unet, "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": clip, "type": ctype}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": vae}},
        "4": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["2", 0], "text": PROMPT}},
        "5": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["2", 0], "text": NEG}},
        "6": {"class_type": latent_node, "inputs": {"width": WIDTH, "height": HEIGHT, "batch_size": 1}},
        "7": {
            "class_type": "KSampler",
            "inputs": {
                "model": ["1", 0],
                "positive": ["4", 0],
                "negative": ["5", 0],
                "latent_image": ["6", 0],
                "seed": 42,
                "steps": r["steps"],
                "cfg": r["cfg"],
                "sampler_name": r["sampler"],
                "scheduler": r["scheduler"],
                "denoise": 1.0,
            },
        },
        "8": {"class_type": "VAEDecode", "inputs": {"samples": ["7", 0], "vae": ["3", 0]}},
        "9": {"class_type": "SaveImage", "inputs": {"images": ["8", 0], "filename_prefix": f"gen_{MODEL}"}},
    }
    # Optional AuraFlow sampling shift between the model and the sampler.
    if r["shift"] is not None and "ModelSamplingAuraFlow" in info:
        g["10"] = {"class_type": "ModelSamplingAuraFlow", "inputs": {"model": ["1", 0], "shift": r["shift"]}}
        g["7"]["inputs"]["model"] = ["10", 0]

    pid = _post("/prompt", {"prompt": g, "client_id": f"gen-{MODEL}"})["prompt_id"]
    print(f"submitted {pid}", flush=True)
    t0 = time.time()
    while time.time() - t0 < 900:
        hist = _get(f"/history/{pid}")
        if pid in hist:
            entry = hist[pid]
            imgs = [i for v in entry.get("outputs", {}).values() for i in v.get("images", [])]
            if imgs:
                for im in imgs:
                    print(f"GENERATED: {im['subfolder']}/{im['filename']} in {time.time() - t0:.0f}s", flush=True)
                print("OK", flush=True)
                return 0
            if entry.get("status", {}).get("status_str") == "error":
                print("ERROR:", json.dumps(entry.get("status", {}))[:800], flush=True)
                return 2
        time.sleep(3)
    print("TIMEOUT", flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
