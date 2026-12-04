#!/usr/bin/env python
"""Vision provider capability test.

Purpose: prove or disprove that a candidate model actually reads image content.
Method: render an image with a RANDOM token, three random geometric shapes in random
colours and random positions, and an asymmetric layout. A model that truly sees the image
can report the token, the shapes, their colours and rough positions. A text-only model
cannot guess a 12-character random token.

Nothing here analyses research media; this is a capability probe only.
"""

from __future__ import annotations

import argparse
import json
import random
import secrets
import string
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

PROJECT_ROOT = Path(__file__).resolve().parents[2]
OUT = PROJECT_ROOT / "logs" / "vision-capability"
OPENCODE_BIN = Path.home() / "AppData" / "Roaming" / "npm" / "opencode.cmd"


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_probe(seed: int) -> tuple[Path, dict]:
    rng = random.Random(seed)
    # Exclude visually ambiguous glyphs (O/0, I/1, S/5) so a single read verifies or fails cleanly.
    alphabet = "ABCDEFGHJKLMNPQRTUVWXY2346789"
    token = "-".join(
        "".join(rng.choice(alphabet) for _ in range(4)) for _ in range(3)
    )
    bg = tuple(rng.randrange(40, 220) for _ in range(3))
    img = Image.new("RGB", (900, 900), bg)
    d = ImageDraw.Draw(img)
    shapes = []
    for name in ("circle", "square", "triangle"):
        colour = tuple(rng.randrange(0, 256) for _ in range(3))
        while abs(colour[0] - bg[0]) + abs(colour[1] - bg[1]) + abs(colour[2] - bg[2]) < 260:
            colour = tuple(rng.randrange(0, 256) for _ in range(3))
        x = rng.randrange(60, 700)
        y = rng.randrange(60, 700)
        s = rng.randrange(90, 170)
        if name == "circle":
            d.ellipse([x, y, x + s, y + s], fill=colour)
            pos = "left" if x < 300 else ("centre" if x < 540 else "right")
        elif name == "square":
            d.rectangle([x, y, x + s, y + s], fill=colour)
            pos = "left" if x < 300 else ("centre" if x < 540 else "right")
        else:
            d.polygon([(x + s // 2, y), (x, y + s), (x + s, y + s)], fill=colour)
            pos = "left" if x < 300 else ("centre" if x < 540 else "right")
        shapes.append({"shape": name, "rgb": colour, "approx_horizontal": pos})

    try:
        font = ImageFont.truetype("consola.ttf", 64)
    except OSError:
        font = ImageFont.load_default()
    d.rectangle([40, 330, 860, 420], fill=(255, 255, 255))
    d.text((60, 345), token, fill=(0, 0, 0), font=font)

    fib = "".join(rng.choice(string.ascii_lowercase) for _ in range(0))  # placeholder
    path = OUT / f"probe-{seed}.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path)
    truth = {"token": token, "background_rgb": bg, "shapes": shapes, "seed": seed, "expect_no_fib": fib}
    return path, truth


def run_provider(model: str, image: Path, prompt: str, timeout: int = 240) -> dict:
    cmd = [
        str(OPENCODE_BIN), "run",
        "--model", model,
        "--file", str(image),
        "--format", "json",
        "--archived",
        "--auto",
        prompt,
    ]
    t0 = __import__("time").time()
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, shell=False)
    return {
        "returncode": proc.returncode,
        "stdout": proc.stdout[-20000:],
        "stderr": proc.stderr[-4000:],
        "seconds": round(__import__("time").time() - t0, 2),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="opencode/nemotron-3.5-super-vl-free")
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    seed = args.seed if args.seed is not None else secrets.randbelow(10**6)
    image, truth = make_probe(seed)
    prompt = (
        "You are being given one image. Report ONLY what is visibly present, in strict JSON with "
        "these keys: {\"token_text\": string, \"background_colour\": string, \"shapes\": "
        "[{\"shape\": string, \"colour\": string, \"position\": string}], \"confidence\": number}. "
        "If you cannot actually see the image, set token_text to \"CANNOT_SEE_IMAGE\" and explain "
        "nothing else. Do not guess."
    )
    print(f"[probe] model={args.model} image={image.name} seed={seed}")
    res = run_provider(args.model, image, prompt)
    print(f"[probe] rc={res['returncode']} in {res['seconds']}s")
    print(res["stdout"][:4000])
    if res["stderr"].strip():
        print("[stderr]", res["stderr"][:1500])

    record = {
        "generated_at_utc": now_utc(),
        "model": args.model,
        "image": str(image),
        "truth": truth,
        "provider_result": res,
        "verified": None,
        "verification_note": "set by the caller after inspecting the returned token against 'truth'",
    }
    out = Path(args.out) if args.out else OUT / f"probe-{seed}.result.json"
    out.write_text(json.dumps(record, indent=2), encoding="utf-8")
    print(f"[probe] wrote {out}")


if __name__ == "__main__":
    sys.exit(main())
