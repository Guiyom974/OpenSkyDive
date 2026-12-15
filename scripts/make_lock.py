"""Generate ``models.lock.json``: pinned revision, size and SHA-256 for every file OpenSkyDive downloads.

Run by a maintainer when changing models, never at runtime. Hashes come from the Hugging Face LFS metadata and
from GitHub's release-asset digests, so a later download can be verified without trusting the transport.

Usage: uv run --no-project --with httpx --with truststore python scripts/make_lock.py
"""

from __future__ import annotations

import json
import ssl
import sys
from pathlib import Path

import httpx
import truststore

APP_DIR = Path(__file__).resolve().parents[1]
LOCK_PATH = APP_DIR / "models.lock.json"

# component -> (repo, {remote file: local file}, licence)
HF_COMPONENTS: dict[str, tuple[str, dict[str, str], str]] = {
    "decider": (
        "LiquidAI/d1-2B-GGUF",
        {
            "d1-2B-Q8_0.gguf": "decider/d1-2B-Q8_0.gguf",
            "mmproj-d1-2B-F16.gguf": "decider/mmproj-d1-2B-F16.gguf",
        },
        "LFM Open License v1.0",
    ),
    "holo": (
        "prithivMLmods/Holo-3.1-4B-GGUF",
        {
            "Holo-3.1-4B.Q5_K_M.gguf": "holo/Holo-3.1-4B.Q5_K_M.gguf",
            "Holo-3.1-4B.mmproj-f16.gguf": "holo/Holo-3.1-4B.mmproj-f16.gguf",
        },
        "Apache-2.0",
    ),
    "stt": (
        "istupakov/parakeet-tdt-0.6b-v3-onnx",
        {
            "encoder-model.int8.onnx": "stt/encoder-model.int8.onnx",
            "decoder_joint-model.int8.onnx": "stt/decoder_joint-model.int8.onnx",
            "nemo128.onnx": "stt/nemo128.onnx",
            "vocab.txt": "stt/vocab.txt",
            "config.json": "stt/config.json",
        },
        "CC-BY-4.0",
    ),
    "vad": (
        "istupakov/silero-vad-onnx",
        {"silero_vad.onnx": "vad/silero_vad.onnx"},
        "MIT",
    ),
}

# component -> (repo, tag, {asset: local path}, licence)
GITHUB_COMPONENTS: dict[str, tuple[str, str, dict[str, str], str]] = {
    "engine": (
        "ggml-org/llama.cpp",
        "b13327",
        {
            "llama-b13327-bin-win-cuda-13.5-x64.zip": "engine/llama-cuda.zip",
            "cudart-llama-bin-win-cuda-13.5-x64.zip": "engine/cudart.zip",
        },
        "MIT",
    ),
    "tts": (
        "thewh1teagle/kokoro-onnx",
        "model-files-v1.0",
        {
            "kokoro-v1.0.int8.onnx": "tts/kokoro-v1.0.int8.onnx",
            "voices-v1.0.bin": "tts/voices-v1.0.bin",
        },
        "Apache-2.0 (weights), MIT (runtime)",
    ),
}


def hf_entries(client: httpx.Client) -> list[dict]:
    """Resolve each Hugging Face component to a pinned commit and its file hashes."""
    entries = []
    for component, (repo, files, licence) in HF_COMPONENTS.items():
        revision = client.get(f"https://huggingface.co/api/models/{repo}").raise_for_status().json()["sha"]
        tree = client.get(f"https://huggingface.co/api/models/{repo}/tree/{revision}").raise_for_status().json()
        by_path = {item["path"]: item for item in tree}
        for remote, local in files.items():
            if remote not in by_path:
                raise SystemExit(f"{repo}: {remote} not found; available: {sorted(by_path)}")
            item = by_path[remote]
            entries.append(
                {
                    "component": component,
                    "url": f"https://huggingface.co/{repo}/resolve/{revision}/{remote}",
                    "path": local,
                    "size": item["size"],
                    # Small non-LFS files have no SHA-256 in the API; size plus the pinned commit covers them.
                    "sha256": (item.get("lfs") or {}).get("oid"),
                    "licence": licence,
                    "source": f"{repo}@{revision[:12]}",
                }
            )
    return entries


def github_entries(client: httpx.Client) -> list[dict]:
    """Resolve GitHub release assets; GitHub publishes a ``sha256:`` digest per asset for newer releases."""
    entries = []
    for component, (repo, tag, assets, licence) in GITHUB_COMPONENTS.items():
        release = client.get(f"https://api.github.com/repos/{repo}/releases/tags/{tag}").raise_for_status().json()
        by_name = {asset["name"]: asset for asset in release["assets"]}
        for name, local in assets.items():
            if name not in by_name:
                raise SystemExit(f"{repo}@{tag}: {name} not found; available: {sorted(by_name)}")
            asset = by_name[name]
            digest = asset.get("digest") or ""
            entries.append(
                {
                    "component": component,
                    "url": asset["browser_download_url"],
                    "path": local,
                    "size": asset["size"],
                    "sha256": digest.removeprefix("sha256:") or None,
                    "licence": licence,
                    "source": f"{repo}@{tag}",
                }
            )
    return entries


def main() -> None:
    """Write the lock file and print a short summary."""
    sys.stdout.reconfigure(encoding="utf-8")
    # The system trust store is required on networks that inspect TLS.
    context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    with httpx.Client(verify=context, follow_redirects=True, timeout=60) as client:
        files = hf_entries(client) + github_entries(client)
    LOCK_PATH.write_text(json.dumps({"version": 1, "files": files}, indent=2) + "\n", encoding="utf-8")
    for f in files:
        print(f"{f['component']:<9} {f['size'] / 1e6:>9.1f} MB  sha256={'yes' if f['sha256'] else 'NO '}  {f['path']}")
    print(f"total {sum(f['size'] for f in files) / 1e9:.2f} GB -> {LOCK_PATH}")


if __name__ == "__main__":
    main()
