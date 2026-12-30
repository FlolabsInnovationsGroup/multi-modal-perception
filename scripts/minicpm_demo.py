"""Send one text and one image request to a running service, and show which model answered and how fast.

For the demo once the GPU server exists. The key is read from MULTIMODAL_API_KEY and never printed.

    python scripts/minicpm_demo.py --base-url http://localhost:8000 [--image photo.png] [--text "..."]

Use a synthetic or approved test image only. Exits with 1 if a request fails.
"""
from __future__ import annotations

import argparse
import base64
import os
import struct
import sys
import time
import zlib
from pathlib import Path

import httpx

TYPES = {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg", ".webp": "webp"}


def red_square(size: int = 64) -> bytes:
    """A made-up picture, so that the demo needs no file: a red square as PNG."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = (b"\x00" + b"\xff\x00\x00" * size) * size
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--image", type=Path, help="PNG, JPEG or WebP; without it a red square is sent")
    parser.add_argument("--text", default="What is in this picture? Answer in one sentence.")
    args = parser.parse_args()
    key = os.environ.get("MULTIMODAL_API_KEY", "")
    if not key:
        print("MULTIMODAL_API_KEY is not set.", file=sys.stderr)
        return 1
    if args.image and args.image.suffix.lower() not in TYPES:
        print("The image must be PNG, JPEG or WebP.", file=sys.stderr)
        return 1
    kind = TYPES[args.image.suffix.lower()] if args.image else "png"
    picture = base64.b64encode(args.image.read_bytes() if args.image else red_square()).decode("ascii")
    failed = False
    for name, body in (("text", {"text": "Say hello in one short sentence."}),
                       ("text and image", {"text": args.text, "image_data_url": f"data:image/{kind};base64,{picture}"})):
        started = time.perf_counter()
        try:
            reply = httpx.post(args.base_url.rstrip("/") + "/minicpm/invoke", json=body, timeout=60,
                               headers={"authorization": f"Bearer {key}"})
        except httpx.HTTPError as exc:
            print(f"{name}: no answer ({type(exc).__name__})")
            failed = True
            continue
        print(f"{name}: HTTP {reply.status_code} in {time.perf_counter() - started:.1f} s\n  {reply.text[:600]}")
        failed = failed or reply.status_code != 200
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
