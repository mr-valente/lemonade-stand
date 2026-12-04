#!/usr/bin/env python3
"""Zest: a small web UI for upscaling images through Lemonade.

Lemonade upscales one base64 PNG per request and its own web UI only offers
that as a step after generating an image. Zest takes an uploaded image in any
common format, runs it through one or more of the installed upscaling models,
and serves a page for comparing and exporting the results.

    zest                 serve on ZEST_HOST:ZEST_PORT (default 13306)
    zest --analyze FILE  print what the model picker makes of an image

Settings come from the environment; see docs/zest.md.
"""
from __future__ import annotations

import base64
import glob
import hashlib
import io
import json
import math
import os
import queue
import re
import secrets
import shutil
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np
from PIL import Image, ImageCms, ImageDraw, ImageFilter, ImageOps

HERE = Path(__file__).resolve().parent


# ----------------------------------------------------------------- settings

def _lemonade_config() -> dict:
    try:
        return json.loads(Path.home().joinpath(".cache/lemonade/config.json").read_text())
    except (OSError, ValueError):
        return {}


def _env_number(name: str, default: float) -> float:
    try:
        return float(os.environ[name])
    except (KeyError, ValueError):
        return default


class Settings:
    def __init__(self) -> None:
        env, config = os.environ, _lemonade_config()
        lemonade_port = env.get("LEMONADE_PORT") or config.get("port") or 13305
        lemonade_host = env.get("LEMONADE_HOST") or config.get("host") or "127.0.0.1"
        # Listen where Lemonade listens, and reach it over loopback unless it
        # is bound to one particular address.
        self.host = env.get("ZEST_HOST") or lemonade_host
        self.port = int(_env_number("ZEST_PORT", 13306))
        if lemonade_host in ("0.0.0.0", "::", "localhost"):
            lemonade_host = "127.0.0.1"
        if ":" in lemonade_host:
            lemonade_host = f"[{lemonade_host}]"
        self.lemonade = (env.get("ZEST_LEMONADE_URL") or f"http://{lemonade_host}:{lemonade_port}").rstrip("/")
        self.api_key = env.get("LEMONADE_API_KEY", "")
        self.data = Path(env.get("ZEST_DATA") or "/var/tmp/zest")
        self.max_upload = int(_env_number("ZEST_MAX_UPLOAD_MB", 64) * 2**20)
        self.max_output_px = int(_env_number("ZEST_MAX_OUTPUT_MP", 200) * 1e6)
        self.keep_seconds = _env_number("ZEST_KEEP_HOURS", 24) * 3600
        self.keep_bytes = _env_number("ZEST_KEEP_GB", 8) * 2**30
        # Lemonade gives one upscale call 300 s. A chunk this size takes about
        # 40 s on a Strix Halo, so larger inputs are split and stitched here.
        self.chunk = int(_env_number("ZEST_CHUNK_PX", 1536))
        # Models for restoring details; found among the downloaded ones when unset.
        self.detail_finder = env.get("ZEST_DETAIL_FINDER", "")
        self.detail_painter = env.get("ZEST_DETAIL_PAINTER", "")
        # Redraws made of each thing, of which the most faithful is kept.
        self.detail_tries = min(max(int(_env_number("ZEST_DETAIL_TRIES", 3)), 1), 8)
        # How much of a redraw is let in: gentle, normal or strong.
        strength = env.get("ZEST_DETAIL_STRENGTH", "").strip().lower()
        self.detail_strength = strength if strength in ("gentle", "normal", "strong") else "normal"


# Pixels of input shared by neighbouring chunks, cross-faded in the output.
OVERLAP = 32
# The page is given compact copies to look at, because a full-size PNG of a
# large result is tens of megabytes and slow for a browser to take in. Exports
# are always made from the exact PNG.
VIEW_MAX_PX = 40e6  # the detailed copy is reduced beyond this many pixels
FIT_PX = 3e6        # results over twice this also get a quick copy this size
MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
DETAILS = ".details"  # ends the name of a result whose vague parts were redrawn
SHARP = ".sharp"      # and of one redrawn in focus as a whole
# A second and later run on the same result is numbered: Model.details.2
DETAIL_NAME = re.compile(r"^(?P<base>.+?)\.(?P<kind>details|sharp)(?:\.(?P<run>[2-9]|[1-9]\d))?$")
# What follows a result's name and a dot in the names of the files it is kept in.
RESULT_FILE = re.compile(r"^(png|tmp|(view|fit)\.(jpg|webp|png|new)|thing\d+(\.try\d+)?\.(png|jpg))$")
JOB_ID = re.compile(r"^[0-9a-f]{12}$")
# A download is built once and kept as a file for this long, so that a browser
# can fetch it at its own pace and pick it up again if the line drops.
EXPORT_KEEP = 3600


class UserError(Exception):
    """A problem to report to the person using the page."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


# ------------------------------------------------------- reading the upload

def read_image(data: bytes, max_input_px: float) -> tuple[Image.Image, dict]:
    """Decode an upload into 8-bit RGB or RGBA, upright, with what was learned."""
    try:
        im = Image.open(io.BytesIO(data))
        fmt, size = im.format or "?", im.size
    except Exception:
        raise UserError("That file is not an image this server can read.") from None
    if size[0] * size[1] > max_input_px:
        raise UserError(
            f"{size[0]}×{size[1]} is too large to upscale here "
            f"(the output would pass {max_input_px * 16 / 1e6:.0f} megapixels)."
        )
    jpeg_quality = _jpeg_quality(im) if fmt in ("JPEG", "MPO") else None
    try:
        im.load()
        im = ImageOps.exif_transpose(im)
    except Exception:
        raise UserError("That image is damaged and could not be decoded.") from None

    icc = im.info.get("icc_profile")
    gray = im.mode in ("1", "L", "LA", "I", "I;16", "I;16L", "I;16B", "F")
    if im.mode.startswith("I") or im.mode == "F":
        im = _to_8bit(im)
    if im.mode == "CMYK":
        im, icc = _cmyk_to_rgb(im, icc), None
    has_alpha = im.mode in ("RGBA", "LA", "PA", "La", "RGBa") or "transparency" in im.info
    im = im.convert("RGBA" if has_alpha else "RGB")
    if has_alpha and im.getchannel("A").getextrema()[0] == 255:
        im, has_alpha = im.convert("RGB"), False
    return im, {
        "width": im.width, "height": im.height, "format": fmt, "gray": gray,
        "alpha": has_alpha, "icc": bool(icc), "jpeg_quality": jpeg_quality, "_icc": icc,
        "lossy": fmt in ("AVIF", "HEIF") or (fmt == "WEBP" and _lossy_webp(data)),
    }


def _to_8bit(im: Image.Image) -> Image.Image:
    """Scale a 16-bit, 32-bit or float greyscale image to 8 bits.

    Pillow's own conversion clips these instead of scaling them.
    """
    a = np.asarray(im).astype(np.float64)
    top = 65535.0 if im.mode.startswith("I;16") else float(a.max() or 1.0)
    if im.mode == "I" and top > 65535:
        top = float(2**31 - 1)
    elif im.mode == "I" and top > 255:
        top = 65535.0
    elif im.mode == "I":
        top = 255.0
    return Image.fromarray(np.clip(a / top * 255.0 + 0.5, 0, 255).astype(np.uint8))


def _cmyk_to_rgb(im: Image.Image, icc: bytes | None) -> Image.Image:
    if icc:
        try:
            source = ImageCms.ImageCmsProfile(io.BytesIO(icc))
            return ImageCms.profileToProfile(im, source, ImageCms.createProfile("sRGB"), outputMode="RGB")
        except Exception:
            pass
    return im.convert("RGB")


# The luminance table of the JPEG standard, which libjpeg scales by quality.
_STD_LUMA = (16, 11, 10, 16, 24, 40, 51, 61, 12, 12, 14, 19, 26, 58, 60, 55, 14, 13, 16, 24, 40,
             57, 69, 56, 14, 17, 22, 29, 51, 87, 80, 62, 18, 22, 37, 56, 68, 109, 103, 77, 24, 35,
             55, 64, 81, 104, 113, 92, 49, 64, 78, 87, 103, 121, 120, 101, 72, 92, 95, 98, 112,
             100, 103, 99)


def _jpeg_quality(im: Image.Image) -> int | None:
    """Estimate the libjpeg quality setting from the file's quantisation table."""
    try:
        table = im.quantization[0]
        scale = 100.0 * sum(table) / sum(_STD_LUMA)
    except Exception:
        return None
    quality = (200 - scale) / 2 if scale <= 100 else 5000 / scale
    return int(min(100, max(1, round(quality))))


# ----------------------------------------------------- judging the input

# Conditions an input can be in, mildest first, and the thresholds between
# them. These come from a sweep of JPEG qualities and noise levels over
# reference photos, scoring every model's output against the original with
# LPIPS and DISTS; docs/zest.md has the numbers.
CONDITIONS = ("clean", "compressed", "crushed", "grainy", "noisy")
QUALITY_CLEAN = 97     # a JPEG saved at this quality or better counts as clean
QUALITY_CRUSHED = 70   # below this, compression is the dominant damage
NOISE_GRAINY = 1.0     # grey levels of noise in the flattest part of the image
NOISE_NOISY = 2.2
COMB_FOUND = 0.4       # how regular the DCT coefficients must be to call it a JPEG


def analyze(im: Image.Image, jpeg_quality: int | None = None, lossy: bool = False) -> dict:
    """Work out what is wrong with an input, to choose a model for it.

    The models differ mostly in the damage they expect. One trained on
    pristine images redraws compression blocks and noise in sharp detail; one
    trained on damaged images smooths a clean photo. Which is right depends on
    the input, and both kinds of damage can be measured.

    `jpeg_quality` is what the file's own tables say, when it is a JPEG.
    `lossy` marks formats that compress lossily without saying how hard.
    """
    luma = np.asarray(im.convert("L"), dtype=np.float32)
    if luma.shape[0] > 2048 or luma.shape[1] > 2048:  # the middle is plenty
        top = max(0, (luma.shape[0] - 2048) // 16 * 8)  # multiples of 8 keep
        left = max(0, (luma.shape[1] - 2048) // 16 * 8)  # the JPEG grid aligned
        luma = luma[top:top + 2048, left:left + 2048]
    noise = round(_noise(luma), 2)
    found = None
    if jpeg_quality is None:  # perhaps a JPEG re-saved as something lossless
        found = _jpeg_traces(luma)
    quality = jpeg_quality if jpeg_quality is not None else found

    if noise >= NOISE_NOISY:
        condition, summary = "noisy", "Noisy"
    elif quality is not None and quality < QUALITY_CRUSHED:
        condition, summary = "crushed", f"Heavily compressed (JPEG quality about {quality})"
    elif noise >= NOISE_GRAINY:
        condition, summary = "grainy", "Slightly noisy or grainy"
    elif quality is not None and quality < QUALITY_CLEAN:
        condition, summary = "compressed", f"Compressed (JPEG quality about {quality})"
    elif lossy:
        condition, summary = "compressed", "Compressed"
    else:
        condition, summary = "clean", "Clean: no compression or noise found"
    if found is not None and condition in ("crushed", "compressed"):
        summary += ", found in the pixels"
    return {"condition": condition, "summary": summary, "noise": noise, "jpeg_quality": quality,
            "blur": round(_blur(luma), 2)}


SOFT = 0.9  # blur, in pixels, from which a picture counts as soft: a sharp one measures about 0.5


def _blur(luma: np.ndarray) -> float:
    """How blurred a picture's sharpest edges are, as the radius in pixels of the blur that would do it.

    Blurring an edge a little more weakens a sharp one a lot and an already
    soft one hardly at all, so how much the strongest edges weaken under a
    blur of one pixel tells how blurred they were. Grain and JPEG blocks
    leave it alone, because they are not where the strongest edges are. A
    picture in focus measures about 0.5, and one blurred by a radius of 1, 2
    or 3 pixels measures 1.1, 2.1 and 3.5.
    """
    if min(luma.shape) < 16:
        return 0.5
    again = np.asarray(Image.fromarray(np.clip(luma, 0, 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(1.0)),
                       dtype=np.float32)
    slope = lambda v: np.hypot(v[1:-1, 2:] - v[1:-1, :-2], v[2:, 1:-1] - v[:-2, 1:-1])
    before, after = slope(luma), slope(again)
    strongest = np.quantile(before, 0.995)
    if strongest < 6:  # nothing in it has an edge to measure
        return 0.5
    ratio = np.maximum(before[before >= strongest] / np.maximum(after[before >= strongest], 1e-3), 1.0001)
    return float(min(np.median(1.0 / np.sqrt(ratio * ratio - 1)), 8.0))


_K = np.arange(8)
_DCT = np.sqrt(2 / 8) * np.cos((2 * _K[None, :] + 1) * _K[:, None] * np.pi / 16)
_DCT[0] /= np.sqrt(2)
# The average and the lowest frequencies of a block: where a photo has
# coefficients large enough to show a pattern.
_COMB_AT = ((0, 0), (0, 1), (1, 0), (1, 1), (0, 2), (2, 0), (1, 2), (2, 1))
_STEPS = np.arange(2, 41, dtype=np.float32)


def _comb(luma: np.ndarray, top: int, left: int, positions=_COMB_AT) -> list[float]:
    """Look for JPEG's quantisation grid in the 8x8 block transform of an image.

    JPEG stores each transform coefficient as a multiple of a step size, so a
    decoded JPEG's coefficients cluster on multiples of that step, while any
    other image's spread evenly. For each of `positions` this returns the step
    found there as a percentage of the standard table's (libjpeg's quality
    scale), or 0 where the coefficients show no step.
    """
    rows, cols = (luma.shape[0] - top) // 8, (luma.shape[1] - left) // 8
    blocks = luma[top:top + rows * 8, left:left + cols * 8].reshape(rows, 8, cols, 8).transpose(0, 2, 1, 3)
    found = []
    for a, b in positions:
        c = np.einsum("i,rcij,j->rc", _DCT[a], blocks - 128.0, _DCT[b]).ravel()
        # For each candidate step, take the coefficients that would not have
        # rounded to zero and ask how closely they sit on its multiples: 1 if
        # exactly, about 0 if scattered, negative if they sit between them.
        counted = np.abs(c)[None, :] > 0.5 * _STEPS[:, None]
        total = counted.sum(1)
        score = (np.cos(2 * np.pi * c[None, :] / _STEPS[:, None]) * counted).sum(1) / np.maximum(total, 1)
        score[total < 40] = 0.0
        step = best = 0.0
        for index in np.argsort(-score):  # best first; divisors of the true step also fit
            if score[index] < COMB_FOUND or (step and score[index] < 0.9 * best):
                break
            # One repeated value fits any step that divides it, as in a plain
            # gradient. A real grid is populated at several multiples.
            teeth = np.unique(np.rint(c[counted[index]] / _STEPS[index]), return_counts=True)[1]
            if (teeth >= max(3, 0.03 * total[index])).sum() >= 3:
                if not step:
                    best = score[index]
                step = max(step, float(_STEPS[index]))
        found.append(step / _STD_LUMA[a * 8 + b] * 100)
    return found


def _agreed(found: list[float]) -> float | None:
    """The quality scale that enough positions agree on, or None."""
    need = max(2, math.ceil(len(found) * 0.375))
    steps = [f for f in found if f]
    if len(steps) < need:
        return None
    middle = float(np.median(steps))
    close = [f for f in steps if middle / 1.6 <= f <= middle * 1.6]
    return float(np.median(close)) if len(close) >= need else None


def _jpeg_traces(luma: np.ndarray) -> int | None:
    """The quality of the JPEG these pixels once were, or None if they never were.

    Finds compression down to about quality 90, which is as far as it matters,
    including in an image cropped off the 8-pixel grid. It cannot see through
    resizing, which smears the grid; resizing also hides most of the damage.
    """
    if min(luma.shape) < 80:
        return None
    coarse = _agreed(_comb(luma, 0, 0))
    if coarse is None:
        # Look for a shifted grid in the middle of the image, cheaply, and
        # confirm a candidate on the whole of it.
        y, x = max(0, (luma.shape[0] - 400) // 16 * 8), max(0, (luma.shape[1] - 400) // 16 * 8)
        middle = luma[y:y + 400, x:x + 400]
        for dy, dx in ((dy, dx) for dy in range(8) for dx in range(8) if dy or dx):
            if _agreed(_comb(middle, dy, dx, _COMB_AT[:3])) is not None:
                coarse = _agreed(_comb(luma, dy, dx))
                break
        if coarse is None:
            return None
    quality = (200 - coarse) / 2 if coarse <= 100 else 5000 / coarse
    return int(min(100, max(1, round(quality))))


def _noise(luma: np.ndarray) -> float:
    """Noise level in grey levels, read from the flattest spots in the image.

    Immerkær's estimator: a Laplacian-difference filter cancels smooth image
    structure and leaves noise. Texture passes it as well, so only the
    quietest hundredth of 8-pixel blocks is trusted: noise is everywhere,
    texture is not.
    """
    if min(luma.shape) < 48:
        return 0.0
    c = luma
    response = np.abs(
        c[:-2, :-2] - 2 * c[:-2, 1:-1] + c[:-2, 2:] - 2 * c[1:-1, :-2] + 4 * c[1:-1, 1:-1]
        - 2 * c[1:-1, 2:] + c[2:, :-2] - 2 * c[2:, 1:-1] + c[2:, 2:]
    )
    rows, cols = response.shape[0] // 8, response.shape[1] // 8
    blocks = response[:rows * 8, :cols * 8].reshape(rows, 8, cols, 8).mean(axis=(1, 3))
    return float(math.sqrt(math.pi / 2) / 6 * np.percentile(blocks, 1))


def _lossy_webp(data: bytes) -> bool:
    """Whether a WebP file holds a lossy image (a 'VP8 ' chunk, not 'VP8L')."""
    at = 12
    while at + 8 <= len(data):
        kind, size = data[at:at + 4], int.from_bytes(data[at + 4:at + 8], "little")
        if kind in (b"VP8 ", b"VP8L"):
            return kind == b"VP8 "
        at += 8 + size + (size & 1)
    return False


# ------------------------------------------------------------ the models

# Substring of the model name, short label, what it is good at, and its rank
# for an input in each of CONDITIONS (lower is better).
# The vision model is asked a dozen or more questions in one run, so its
# speed counts. The same Qwen model answers fastest through Gufo, then through
# llama.cpp; FastFlowLM runs it on the NPU, about seven times slower.
FINDER_RECIPES = {"gufo": 0, "llamacpp": 1, "flm": 3}  # any other recipe ranks 2

PROFILES = (
    ("anime", "Real-ESRGAN Anime", "Flat-shaded illustration and anime.", (9, 9, 9, 9, 9)),
    ("lsdir", "LSDIR", "Sharpest natural detail on a clean image. It redraws JPEG blocks and noise "
     "just as sharply, so it is the wrong choice for a damaged one.", (0, 3, 3, 3, 3)),
    ("siax", "NMKD Siax", "Crisp detail, and copes with JPEG compression. Amplifies noise.", (1, 0, 1, 2, 2)),
    ("remacri", "Remacri", "A blend of several models: balanced, and steady on light noise or grain.",
     (2, 2, 2, 0, 1)),
    ("esrgan", "Real-ESRGAN", "Removes heavy JPEG damage, noise and blur. Smoother, sometimes "
     "painterly, on a clean image.", (3, 1, 0, 1, 0)),
)


def detail_base(name: str) -> str | None:
    """The result a details result was made from; None for a plain result."""
    found = DETAIL_NAME.match(name)
    return found["base"] if found else None


def describe(name: str) -> dict:
    found = DETAIL_NAME.match(name)
    if found:
        base = describe(found["base"])
        run = f" {found['run']}" if found["run"] else ""
        kind = "sharpen" if found["kind"] == "sharp" else "details"
        return {**base, "name": name, "label": f"{base['label']} + {kind}{run}"}
    flat = name.lower().replace("-", "").replace("_", "")
    for key, label, blurb, rank in PROFILES:
        if key in flat:
            return {"name": name, "label": label, "blurb": blurb, "rank": rank}
    return {"name": name, "label": name, "blurb": "", "rank": (8, 8, 8, 8, 8)}


def recommend(models: list[dict], condition: str) -> str | None:
    column = CONDITIONS.index(condition)
    return min(models, key=lambda m: m["rank"][column])["name"] if models else None


# ------------------------------------------------------------- Lemonade

class Lemonade:
    def __init__(self, settings: Settings) -> None:
        self.url, self.key = settings.lemonade, settings.api_key
        self.chosen = {"finder": getattr(settings, "detail_finder", ""),
                       "painter": getattr(settings, "detail_painter", "")}
        self._models: tuple[float, list[dict], str] = (0.0, [], "")
        self._helpers: dict = {"finder": "", "painter": "", "painters": []}
        self._lock = threading.Lock()

    def _request(self, path: str, body: dict | bytes | None, timeout: float,
                 content: str = "application/json") -> dict:
        headers = {"Content-Type": content}
        if self.key:
            headers["Authorization"] = f"Bearer {self.key}"
        data = body if isinstance(body, bytes) or body is None else json.dumps(body).encode()
        request = urllib.request.Request(f"{self.url}/api/v1/{path}", data=data, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            try:
                detail = json.load(error)["error"]
                detail = detail["message"] if isinstance(detail, dict) else str(detail)
            except Exception:
                detail = error.reason
            raise UserError(f"Lemonade answered {error.code}: {detail}", 502) from None
        except (urllib.error.URLError, OSError, ValueError) as error:
            reason = getattr(error, "reason", error)
            raise UserError(f"Lemonade at {self.url} did not answer: {reason}", 502) from None

    def models(self) -> tuple[list[dict], str]:
        """Downloaded upscaling models, and why the list is empty if it is."""
        with self._lock:
            stamp, models, problem = self._models
            if time.monotonic() - stamp < 10:
                return models, problem
            try:
                seen, models, problem = set(), [], ""
                finders, painters = [], []
                for entry in self._request("models", None, 10).get("data", []):
                    name, checkpoint = str(entry.get("id", "")), str(entry.get("checkpoint", ""))
                    labels, recipe = entry.get("labels") or [], str(entry.get("recipe", ""))
                    # An alias lists with the same checkpoint and recipe as its
                    # model, and the upscale route does not resolve aliases. The
                    # same weights served by two recipes are two choices.
                    if not MODEL_NAME.match(name) or (checkpoint, recipe) in seen:
                        continue
                    seen.add((checkpoint, recipe))
                    size = float(entry.get("size") or 0)
                    if "upscaling" in labels:
                        if checkpoint not in {m.get("checkpoint") for m in models}:
                            models.append({**describe(name), "checkpoint": checkpoint})
                    elif "edit" in labels:
                        painters.append(("qwen" not in name.lower(), size, name))
                    elif "vision" in labels and "qwen" in name.lower():
                        # Qwen's vision models are trained to point at things.
                        finders.append((FINDER_RECIPES.get(recipe, 2), size, name))
                for model in models:
                    model.pop("checkpoint", None)
                if not models:
                    problem = "No upscaling model is downloaded. In the shell: pull RealESRGAN-4xplus-TheNoise"
                # Of the editing models, Qwen-Image stays closest to what it is
                # shown. Of the vision models, the one that answers soonest,
                # and then the smallest: some of these hold 110 GB.
                painters.sort()
                finders.sort()
                self._helpers = {"finder": self.chosen["finder"] or (finders[0][2] if finders else ""),
                                 "painter": self.chosen["painter"] or (painters[0][2] if painters else ""),
                                 "painters": [name for _, _, name in painters]}
            except UserError as error:
                models, problem = [], str(error)
            self._models = (time.monotonic(), models, problem)
            return models, problem

    def helpers(self) -> dict:
        """The models that find and redraw vague details, and what is missing if either is."""
        self.models()
        found, missing = dict(self._helpers), []
        if found["painter"] and found["painter"] not in found["painters"]:
            found["painters"] = [found["painter"], *found["painters"]]
        if not found["finder"]:
            missing.append("a Qwen vision model to find them (or name any vision model in ZEST_DETAIL_FINDER)")
        if not found["painter"]:
            missing.append("an image editing model such as Qwen-Image-2.1-Turbo-INT8 to redraw them")
        found["problem"] = "Restoring details needs " + " and ".join(missing) + "." if missing else ""
        return found

    def find_things(self, im: Image.Image, model: str, notes: str = "") -> tuple[str, list]:
        """Ask a vision model what a picture shows, and what is in it and where; boxes as fractions of the image.

        `notes` is what the person at the page says about the picture, for the model to go by.
        """
        small = im.convert("RGB")
        small.thumbnail((1536, 1536))
        buffer = io.BytesIO()
        small.save(buffer, "JPEG", quality=92)
        picture = "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode()
        asked = FIND_THINGS.format(notes=FIND_NOTES.format(notes=notes) if notes else "")
        reply = self._request("chat/completions", {
            "model": model, "temperature": 0, "max_tokens": 12000,
            "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": picture}},
                                                      {"type": "text", "text": asked}]}]}, 900)
        try:
            text = reply["choices"][0]["message"].get("content") or ""
        except (KeyError, IndexError, TypeError, AttributeError):
            raise UserError(f"{model} gave no answer when asked what is in the picture.", 502) from None
        return parse_scene(text), parse_things(text, small.size)

    def went_wrong(self, im: Image.Image, what: str, model: str) -> bool:
        """Ask a vision model whether the upscale of one thing, shown close up, went visibly wrong.

        It is asked to answer straight away first, which takes a second or
        two, and to think it over only if that answer is that nothing went
        wrong. Each way catches damage the other misses, and neither took
        a thing cut from a true photograph for damaged (see CHECKING).
        """
        buffer = io.BytesIO()
        im.convert("RGB").resize((448, 448), Image.LANCZOS).save(buffer, "JPEG", quality=92)
        picture = "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode()
        for think in (False, True):
            reply = self._request("chat/completions", {
                # Thinking, it needs room: an answer cut short reads as "nothing wrong". The
                # switch goes to the model's chat template, and a model without it ignores it.
                "model": model, "temperature": 0, "max_tokens": 4000 if think else 16,
                "chat_template_kwargs": {"enable_thinking": think},
                "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": picture}},
                                                          {"type": "text", "text": WENT_WRONG.format(what=what)}]}]},
                900)
            try:
                text = reply["choices"][0]["message"].get("content") or ""
            except (KeyError, IndexError, TypeError, AttributeError):
                text = ""
            if "DAMAGED" in text.upper():
                return True
        return False  # no clear answer leaves the thing as it is

    def paint(self, im: Image.Image, prompt: str, model: str) -> Image.Image:
        """Have an image editing model redraw `im` as the prompt says, at the same size."""
        buffer = io.BytesIO()
        im.save(buffer, "PNG", compress_level=1)
        mark = secrets.token_hex(16)
        fields = {"model": model, "prompt": prompt, "size": f"{im.width}x{im.height}", "response_format": "b64_json"}
        body = b"".join(f'--{mark}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
                        for key, value in fields.items())
        body += (f'--{mark}\r\nContent-Disposition: form-data; name="image"; filename="detail.png"\r\n'
                 "Content-Type: image/png\r\n\r\n").encode() + buffer.getvalue() + f"\r\n--{mark}--\r\n".encode()
        # The first request may have to load the model, which can take minutes.
        reply = self._request("images/edits", body, 1800, f"multipart/form-data; boundary={mark}")
        try:
            out = Image.open(io.BytesIO(base64.b64decode(reply["data"][0]["b64_json"])))
            out.load()
        except Exception:
            raise UserError("Lemonade returned no usable image for a detail.", 502) from None
        return out.convert("RGB")

    def upscale(self, im: Image.Image, model: str) -> Image.Image:
        buffer = io.BytesIO()
        im.save(buffer, "PNG", compress_level=1)
        body = {"image": base64.b64encode(buffer.getvalue()).decode(), "model": model}
        reply = self._request("images/upscale", body, 330)
        try:
            out = Image.open(io.BytesIO(base64.b64decode(reply["data"][0]["b64_json"])))
            out.load()
        except Exception:
            raise UserError("Lemonade returned no usable image.", 502) from None
        return out.convert("RGB")


# ------------------------------------------------------------ upscaling

def chunk_starts(length: int, chunk: int) -> list[int]:
    """Where chunks begin along one axis: evenly spread, overlapping by OVERLAP."""
    if length <= chunk + chunk // 3:  # a little over is cheaper as one call
        return [0]
    count = math.ceil((length - OVERLAP) / (chunk - OVERLAP))
    return [round(i * (length - chunk) / (count - 1)) for i in range(count)]


def upscale(im: Image.Image, call, chunk: int, progress=lambda done, total: None,
            cancelled=lambda: False) -> Image.Image:
    """Upscale RGB or RGBA `im` with `call(rgb) -> rgb`, in chunks if it is large.

    The model sees colour only. Transparency is resampled separately, because
    these models are trained on opaque images.
    """
    rgb = im.convert("RGB")
    xs, ys = chunk_starts(rgb.width, chunk), chunk_starts(rgb.height, chunk)
    width, height = min(chunk, rgb.width) if len(xs) > 1 else rgb.width, \
        min(chunk, rgb.height) if len(ys) > 1 else rgb.height
    canvas, scale, done = None, 0, 0
    for y in ys:
        for x in xs:
            if cancelled():
                raise UserError("Cancelled.")
            piece = rgb.crop((x, y, x + width, y + height))
            result = call(piece)
            if canvas is None:
                scale = result.width // piece.width
                if scale < 1:
                    raise UserError("The model returned a smaller image than it was given.", 502)
                canvas = Image.new("RGB", (rgb.width * scale, rgb.height * scale))
            if result.size != (piece.width * scale, piece.height * scale):
                raise UserError("The model returned an image of an unexpected size.", 502)
            canvas.paste(result, (x * scale, y * scale), _feather(result.size, x > 0, y > 0, scale))
            done += 1
            progress(done, len(xs) * len(ys))
    if im.mode == "RGBA":
        canvas.putalpha(im.getchannel("A").resize(canvas.size, Image.LANCZOS))
    return canvas


def _feather(size: tuple[int, int], left: bool, top: bool, scale: int) -> Image.Image | None:
    """A paste mask that fades a chunk in over what its left and top neighbours drew."""
    if not (left or top):
        return None
    ramp = np.linspace(0.0, 1.0, OVERLAP * scale + 2, dtype=np.float32)[1:-1]
    across, down = np.ones(size[0], np.float32), np.ones(size[1], np.float32)
    if left:
        across[:ramp.size] = ramp[:size[0]]
    if top:
        down[:ramp.size] = ramp[:size[1]]
    return Image.fromarray((np.outer(down, across) * 255 + 0.5).astype(np.uint8))


# -------------------------------------------------------------- details
#
# An upscaling model sharpens what is there. Something that covers a few dozen
# pixels has too little there: a face comes out as a smooth mask, a dog as a
# plush toy, a bicycle wheel as a grey disc. Restoring those takes a model
# that knows what things look like. A vision model lists what is in the
# picture and where; an image editing model redraws each thing from a
# close-up; and each is blended back over the upscaled image. What gets drawn
# is plausible detail that fits the pixels, not detail recovered from them.
#
# It is held back four ways, because redrawing what was already fine only
# swaps a faithful rendering for an invented one. The vision model looks at
# each thing close up and only those whose upscale visibly went wrong are
# redrawn. Each of those is redrawn a few times, since the editing model
# gives a different drawing every time, and the one that best matches the
# original's pixels is kept. A redraw contributes only detail finer than the
# original's pixels; everything coarser stays as the photograph recorded it.
# And a redraw that comes back with less detail than it went in with is
# discarded.
#
# Sharpening is for a picture that is soft all over, such as a scan of an old
# print, or so small that nearly everything in it is a small thing. Redrawing
# its things alone would leave them crisp among smeared surroundings. So the
# whole picture is redrawn first (see "the whole picture" below). After that
# a thing is looked at again only if that redraw had too few pixels for it,
# and redrawn close up only if it still came out wrong: a close-up of a thing
# that was drawn well already has nothing to add and only draws it
# differently, which shows as a patch. "Finer than the original recorded" is
# measured by how blurred the original is, not only by its pixels. A thing
# too large to redraw at the size of the result is redrawn smaller and
# enlarged by the upscaling model, which is at its best on exactly such a
# clean, sharp picture.
#
# What a blur hides can be drawn many ways: a face of a dozen pixels does not
# say who it belongs to. The vision model therefore also says what the whole
# photograph shows, reading any writing in it, and is given whatever the
# person at the page knows about it. It describes each thing with that in
# mind, and the redraw of the whole picture is told the whole of it.

FIND_THINGS = (
    "This photograph was enlarged from a small, blurry original, so fine detail in it is smeared or missing. "
    "{notes}"
    "First say in a sentence or two what the photograph shows: who or what, where and when, as far as can be "
    "told. Read any writing in it and use what it says. "
    "Then list every distinct thing in it that a viewer would look at closely: each person, face, animal, vehicle, "
    "sign or piece of lettering, and each other separate object. Give a person's face its own entry, apart from "
    "the person. Leave out the setting itself: walls, road, pavement, sky, buildings as a whole. Describe each "
    "thing in a few words, as it would look in a sharp photograph and not as the blur shows it: for a person or a "
    "face, their sex, rough age and ethnic appearance, going by the scene where the blur hides them. Name only "
    "what can be made out. "
    'Reply with only JSON: {{"scene": "what the photograph shows", "things": [{{"left": .., "top": .., '
    '"right": .., "bottom": .., "what": "a few words describing it"}}]}}, with left, top, right and bottom in '
    "thousandths of the image width or height, from 0 to 1000."
)
# What the person at the page wrote about the picture goes to the model that
# sees all of it. That model works it into its account of the scene, which
# the redraw of the whole picture is told, and into the description of each
# thing it is about, which is all that a close-up of that thing is told.
FIND_NOTES = (
    'The owner of the photograph says this about it, and it is to be taken as true: "{notes}" Work what they say '
    "into the account of what the photograph shows and into the description of each thing it applies to. "
)
NOTES_LENGTH = 600   # characters of notes taken
SCENE_LENGTH = 500   # and of what the vision model says the photograph shows
REDRAW = (
    "This close-up of {what} was enlarged from a tiny, blurry photograph. Re-photograph the same scene with a "
    "sharp professional camera, everything in focus: give every surface the true fine detail and natural texture "
    "it would have, such as skin, hair, fur, fabric, metal, glass, wood and crisp lettering. Keep the composition, "
    "shapes, positions, pose, colours and lighting exactly the same."
)
REDRAW_WHOLE = (
    "This photograph was enlarged from a tiny, blurry original. {scene}Re-photograph the same scene with a sharp "
    "professional camera, everything in focus: give every surface the true fine detail and natural texture it "
    "would have, such as skin, hair, fabric, wood, stone, foliage and crisp lettering. Keep the composition, "
    "shapes, positions, poses, colours and lighting exactly the same."
)
REDRAW_SCENE = "It shows: {scene} "
# CHECKING: 73 things in six small test photos, each cut from the plain
# upscale (mostly gone wrong: a face of a dozen pixels comes out as a mask)
# and from the true photograph at the same size (fine by construction). Asked
# with thinking, the vision model called 39 of the upscales damaged, 14 of 33
# faces, in 32 s a check; asked to answer straight away, 42 and 18 of 33, in
# 1.2 s. Quick first and thinking after a "natural": 49, and 22 of 33 faces,
# in 13 s.
# None of the 73 cut from the true photographs was called damaged, either way.
WENT_WRONG = (
    "This close-up shows {what}, cut from a photograph that was enlarged from a small, blurry original. Did the "
    "enlargement go visibly wrong here? Signs of that: a face that looks melted or masklike, or has smeared or "
    "missing eyes; fur, hair or surfaces that look like wax, plastic or paint; wheels, spokes, fingers or thin "
    "parts that are fused or missing; shapes that are hard to recognise. Softness or blur alone is not a sign. "
    "Reply with one word: DAMAGED or NATURAL."
)
DETAIL_CANVAS = 768     # pixels a side for the close-up the editing model redraws
DETAIL_CONTEXT = 1.6    # the close-up's side, in sizes of the thing: enough around it to place it
DETAIL_SMALLEST = 20    # size in upscaled pixels below which there is nothing to go on
DETAIL_LARGEST = 640    # and above which the upscaling model had enough to work with
DETAIL_LIMIT = 40       # things considered in one image, smallest first
DETAIL_FILL = 1.3       # when sharpening, the redraw supplies what is finer than this many blur radii
DETAIL_ENOUGH = 56      # pixels across at which the editing model draws a thing well as part of a larger picture
# The editing model has no setting that makes it invent less: fewer or more
# steps, or more guidance, all take it further from what it is shown. What can
# be chosen is how much of its redraw is let in. A redraw supplies the detail
# finer than a certain size and the upscale everything coarser; these scale
# that size. Smaller keeps more of the photograph and repairs less.
STRENGTH = {"gentle": 0.55, "normal": 1.0, "strong": 1.8}


def clean_notes(text: str) -> str:
    """What someone wrote about a picture, made fit to quote to a model: one line, no quotation marks."""
    text = "".join(c if c.isprintable() else " " for c in str(text or "")).replace('"', "'")
    return " ".join(text.split())[:NOTES_LENGTH]


def parse_scene(text: str) -> str:
    """What a vision model's reply says the photograph shows: a sentence or two, or nothing."""
    found = re.search(r'"scene"\s*:\s*"((?:[^"\\]|\\.)*)"', text)
    if not found:
        return ""
    try:
        scene = str(json.loads(f'"{found.group(1)}"'))
    except ValueError:
        scene = found.group(1)
    scene = " ".join("".join(c if c.isprintable() else " " for c in scene).split())
    if len(scene) > SCENE_LENGTH:  # stop at the end of a sentence if there is one
        scene = scene[:SCENE_LENGTH]
        scene = scene[:scene.rfind(". ") + 1] or scene
    return scene if not scene or scene[-1] in ".!?" else scene + "."


def redraw_prompt(what: str, scene: str = "") -> str:
    """What the editing model is told when shown a close-up of a thing, the whole picture (`what` is WHOLE),
    or, with no `what`, a stretch of it. `scene` is what the whole photograph shows, and is told only with
    the whole picture. Told what the photograph shows while shown part of it, the editing model draws all of
    it there: eleven faces in a close-up of one face from a group of eleven, and four people in a stretch
    of curtain beside a group of four."""
    if what == WHOLE:
        return REDRAW_WHOLE.format(scene=REDRAW_SCENE.format(scene=scene) if scene else "")
    if what:
        return REDRAW.format(what=what)
    return REDRAW_WHOLE.format(scene="")


def parse_things(text: str, size: tuple[int, int]) -> list[tuple[tuple[float, float, float, float], str]]:
    """Read boxes and descriptions out of a vision model's reply; boxes as fractions of the image."""
    found = []
    for match in re.finditer(r"\{[^{}]*\}", text):
        try:
            item = json.loads(match.group(0))
            if "left" in item:
                box = [float(item[key]) for key in ("left", "top", "right", "bottom")]
            else:  # the form Qwen models use unprompted
                box = [float(value) for value in item["bbox_2d"]]
                assert len(box) == 4
        except (ValueError, KeyError, TypeError, AssertionError):
            continue
        what = re.sub(r"[^\w ,.'()-]", " ", str(item.get("what") or item.get("label") or "")).strip()[:120]
        found.append((box, what or "part of the scene"))
    if not found:
        return []
    # Thousandths were asked for; a model that answers in pixels gives itself away.
    pixels = max(max(box) for box, _ in found) > 1000
    across, down = (float(size[0]), float(size[1])) if pixels else (1000.0, 1000.0)
    things = []
    for (left, top, right, bottom), what in found:
        left, right = sorted((min(max(left / across, 0.0), 1.0), min(max(right / across, 0.0), 1.0)))
        top, bottom = sorted((min(max(top / down, 0.0), 1.0), min(max(bottom / down, 0.0), 1.0)))
        if right > left and bottom > top:
            things.append(((left, top, right, bottom), what))
    return things


def _soft_box(size: tuple[int, int], cx: float, cy: float, w: float, h: float, grow: float) -> Image.Image:
    """A mask over a box a little larger than w by h, fading out at its edge."""
    pad, mask = max(w, h) * grow, Image.new("L", size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((cx - w / 2 - pad, cy - h / 2 - pad, cx + w / 2 + pad, cy + h / 2 + pad),
                                           radius=max(pad, 2) * 2, fill=255)
    return mask.filter(ImageFilter.GaussianBlur(max(max(w, h) * 0.05, 1.5)))


def detail_spots(things: list, size: tuple[int, int], every: bool = False) -> list[dict]:
    """The things to take a closer look at, in the order to draw them.

    Those small enough for the upscale to have gone wrong on them; or, with
    `every`, the large ones as well, for a picture that is soft throughout.
    """
    width, height = size
    spots = []
    for (left, top, right, bottom), what in things:
        longest = max((right - left) * width, (bottom - top) * height)
        if DETAIL_SMALLEST <= longest and (every or longest <= DETAIL_LARGEST):
            spots.append({"what": what, "box": (left, top, right, bottom)})
    # The smallest things need it most, unless the whole picture is soft, when
    # the largest are what is looked at. Draw the larger first, so that a face
    # is drawn over its person and not the other way round.
    area = lambda spot: (spot["box"][2] - spot["box"][0]) * (spot["box"][3] - spot["box"][1])
    return sorted(sorted(spots, key=area, reverse=every)[:DETAIL_LIMIT], key=area, reverse=True)


def had_enough(spot: dict, size: tuple[int, int], scale: float) -> bool:
    """Whether a redraw of the whole picture had pixels enough to draw a thing well.

    `scale` is how many pixels the editing model was given for each pixel of
    the result. A close-up of a thing that was drawn well already has nothing
    to add to it, and can only draw it differently.
    """
    left, top, right, bottom = spot["box"]
    return max((right - left) * size[0], (bottom - top) * size[1]) * scale >= DETAIL_ENOUGH


def _frame(spot: dict, size: tuple[int, int]) -> tuple:
    """A thing's close-up: its corner and size in the image, then the thing's centre and size within it.

    A small thing gets a square with plenty around it to place it by. A large
    one gets a close-up of its own shape, as there is no room for more.
    """
    width, height = size
    left, top, right, bottom = spot["box"]
    w, h = (right - left) * width, (bottom - top) * height
    cx, cy = (left + right) / 2 * width, (top + bottom) / 2 * height
    if max(w, h) <= DETAIL_LARGEST:
        side = int(min(max(max(w, h) * DETAIL_CONTEXT, 160), width, height))
        x, y = int(min(max(cx - side / 2, 0), width - side)), int(min(max(cy - side / 2, 0), height - side))
        return x, y, side, side, cx - x, cy - y, w, h
    margin = max(w, h) * 0.25  # room for the redraw to fade out in
    across, down = w + 2 * margin, h + 2 * margin
    across, down = max(across, down / 2), max(down, across / 2)  # the editing model is not shown a sliver
    x, y = int(max(cx - across / 2, 0)), int(max(cy - down / 2, 0))
    return x, y, int(min(cx + across / 2, width)) - x, int(min(cy + down / 2, height)) - y, cx - x, cy - y, w, h


def _canvas(across: int, down: int) -> tuple[int, int]:
    """The size at which the editing model is shown a close-up of this size."""
    longest = DETAIL_CANVAS if max(across, down) <= DETAIL_CANVAS * 1.5 else 1024
    if across == down:
        return longest, longest
    scale = longest / max(across, down)
    return max(round(across * scale / 16) * 16, 256), max(round(down * scale / 16) * 16, 256)


def _patch(kept: Image.Image, cx: float, cy: float, w: float, h: float) -> tuple[Image.Image, tuple[int, int]]:
    """Cut a thing out of a redraw: a little more than its box, fading out at the edge; and where it was cut."""
    mask = _soft_box(kept.size, cx, cy, w, h, 0.08)
    box = mask.getbbox() or (0, 0, *kept.size)
    patch = kept.crop(box).convert("RGBA")
    patch.putalpha(mask.crop(box))
    return patch, (box[0], box[1])


def redraw_thing(result: Image.Image, colour: Image.Image, blurry: Image.Image, spot: dict, paint, tries: int = 1,
                 cancelled=lambda: False, attempt=lambda number: None, soft: float = 1.0,
                 enlarge=None, like: Image.Image | None = None,
                 choices: dict | None = None) -> tuple[Image.Image, tuple[int, int]] | None:
    """Redraw one thing; return the patch to lay over the result and where, or None if no redraw was usable.

    `result` is the picture so far, `colour` the plain upscale and `blurry`
    the original. The thing is painted `tries` times and the redraw closest to
    the original's pixels is kept. `soft` is how blurred the original is, in
    its own pixels: the redraw supplies only what is finer than that.
    `enlarge(image)` returns an image four times the size; with it, a thing
    too large to paint at the size of the result is painted smaller and
    enlarged. `attempt` is told the number of each try, and -1 before
    enlarging. `like` is a redraw of the whole picture, when the thing goes on
    top of one: the thing is then left no sharper than that redraw is.

    `choices`, when given, is filled with the patch of every usable try under
    "tries", in the order they were painted, and the number of the one kept
    under "auto". A thing painted small and enlarged has only the kept one,
    as enlarging the others would take a model call each.
    """
    x, y, across, down, cx, cy, w, h = _frame(spot, colour.size)
    grain = colour.width / blurry.width  # upscaled pixels to one pixel of the original
    upscaled = colour.crop((x, y, x + across, y + down))
    thing = tuple(int(v) for v in (max(cx - w / 2, 0), max(cy - h / 2, 0),
                                   min(cx + w / 2, across), min(cy + h / 2, down)))
    # Show the editing model the thing as the blurry original, set in its
    # upscaled surroundings. Given the upscaled thing, it takes the waxy
    # rendering for the truth and hands it back; given a blurry close-up
    # alone, it softens the surroundings too.
    close_up = result.crop((x, y, x + across, y + down)).convert("RGB")
    original = blurry.crop((round(x / grain), round(y / grain), round((x + across) / grain),
                            round((y + down) / grain)))
    close_up.paste(original.resize((across, down), Image.BICUBIC), (0, 0),
                   _soft_box((across, down), cx, cy, w, h, 0.06))
    canvas = _canvas(across, down)
    close_up = close_up.resize(canvas, Image.LANCZOS)
    # Painted well below the size of the result, a redraw is judged as painted
    # and only the one that is kept is brought up to size.
    reduced = enlarge is not None and across > canvas[0] * 1.3
    shown = tuple(round(v * canvas[0] / across) for v in thing)
    # The editing model draws something different each time, some of it
    # closer to what was there. Keep the redraw the original bears out best.
    usable = []
    for number in range(max(tries, 1)):
        if cancelled():
            raise UserError("Cancelled.")
        attempt(number)
        painted = register(paint(close_up, spot["what"]), close_up)
        if strayed(painted, close_up):
            continue  # it drew something else
        if reduced:
            drawn, kept, was, now = painted, painted, close_up.crop(shown), painted.crop(shown)
        else:
            drawn = painted.resize((across, down), Image.LANCZOS)
            kept = _keep_structure(drawn, upscaled, grain * soft)
            was, now = upscaled.crop(thing), kept.crop(thing)
        if _fine_detail(now) < DETAIL_GAIN * _fine_detail(was):
            continue  # it came back blurrier than it went in: the redraw failed
        usable.append((_departure(drawn, original, shown if reduced else thing), kept))
    if not usable:
        return None
    best = min(range(len(usable)), key=lambda k: usable[k][0])

    def finish(kept: Image.Image) -> tuple[Image.Image, tuple[int, int]]:
        if like is not None:
            kept = _level(kept, like.crop((x, y, x + across, y + down)))
        patch, (left, top) = _patch(kept, cx, cy, w, h)
        return patch, (x + left, y + top)

    if reduced:
        if cancelled():
            raise UserError("Cancelled.")
        attempt(-1)
        usable = [(0.0, _keep_structure(enlarge(usable[best][1]).resize((across, down), Image.LANCZOS),
                                        upscaled, grain * soft))]
        best = 0
    patches = [finish(kept) for _, kept in usable]
    if choices is not None:
        choices.update(tries=[patch for patch, _ in patches], auto=best)
    return patches[best]


def lay(result: Image.Image, patch: Image.Image, at: tuple[int, int]) -> None:
    """Blend a redrawn patch into the picture; its transparency is how far it fades at its edge."""
    result.paste(patch.convert("RGB"), tuple(at), patch.getchannel("A") if patch.mode == "RGBA" else None)


def restore_details(base: Image.Image, source: Image.Image, things: list, paint, needs=None,
                    progress=lambda done, total, what: None, cancelled=lambda: False, tries: int = 1,
                    watch=lambda index, state, detail=None: None, every: bool = False, soft: float = 1.0,
                    enlarge=None, under: Image.Image | None = None,
                    skip=frozenset()) -> tuple[Image.Image, list[str], list[str]]:
    """Redraw the small things in `base`, an upscale of `source`, that need it.

    `paint(close_up, what)` returns the close-up redrawn. `needs(close_up,
    what)`, when given, says whether the upscale of a thing went wrong; one
    that came out well is left alone. Each thing is painted `tries` times and
    the redraw closest to the original's pixels is kept. Returns the image,
    what was redrawn, and what was looked at and left as it was.

    `watch` hears what becomes of each of `detail_spots(things, base.size)`:
    "drawing" with the number of the try (-1 while a redraw is enlarged),
    "redrawn" with the patch, its place and the patches of all usable tries
    (as `redraw_thing` gives them), "left" when it had come out well,
    "failed" when no redraw was usable.

    With `every`, for a picture that is soft throughout, things of every size
    are redrawn. `soft` and `enlarge` are as `redraw_thing` has them. `under`
    is a redraw of the whole picture for the things to go on top of; it is
    then what `needs` is shown, as each thing has been redrawn once already,
    and no thing is left sharper than it. `skip` numbers the spots that are
    neither asked about nor redrawn; `progress` counts the others.
    """
    spots = detail_spots(things, base.size, every)
    colour, blurry = base.convert("RGB"), source.convert("RGB")
    result = (under if under is not None else base).copy()
    seen = under.convert("RGB") if under is not None else colour
    drawn_things, left_alone = [], [spots[index]["what"] for index in sorted(skip) if index < len(spots)]
    looked = [index for index in range(len(spots)) if index not in skip]
    for place, index in enumerate(looked):
        if cancelled():
            raise UserError("Cancelled.")
        spot = spots[index]
        what = spot["what"]
        progress(place, len(looked), what)
        if needs is not None:
            x, y, across, down, cx, cy, w, h = _frame(spot, base.size)
            pad = max(w, h) * 0.25
            around = (int(x + max(cx - w / 2 - pad, 0)), int(y + max(cy - h / 2 - pad, 0)),
                      int(x + min(cx + w / 2 + pad, across)), int(y + min(cy + h / 2 + pad, down)))
            if not needs(seen.crop(around), what):
                left_alone.append(what)
                watch(index, "left")
                continue
        made: dict = {}
        patch = redraw_thing(result, colour, blurry, spot, paint, tries, cancelled,
                             lambda number: watch(index, "drawing", number), soft, enlarge, under, made)
        if patch is None:
            left_alone.append(what)
            watch(index, "failed")
            continue
        lay(result, *patch)
        drawn_things.append(what)
        watch(index, "redrawn", (*patch, made))
    progress(len(looked), len(looked), "")
    return result, drawn_things, left_alone


DETAIL_GAIN = 0.75  # a redraw with less fine detail than this share of the upscale's is thrown away
THUMB_PX = 80       # pixels a side of the small pictures of each try of a thing
THUMB_SPAN = 200    # pixels of the result a small picture takes in at most


def _most_different(patches: list, span: int, at: tuple[int, int]) -> tuple[float, float]:
    """Where, in pixels of the result, a square of `span` holds the most difference between the tries of a thing."""
    luma = np.stack([np.asarray(p.convert("L"), dtype=np.float32) for p in patches])
    weight = np.asarray(patches[0].getchannel("A"), dtype=np.float32) / 255
    differ = luma.std(axis=0) * weight
    reach = min(span, differ.shape[0], differ.shape[1])
    summed = np.pad(differ.cumsum(0).cumsum(1), ((1, 0), (1, 0)))
    windows = summed[reach:, reach:] - summed[:-reach, reach:] - summed[reach:, :-reach] + summed[:-reach, :-reach]
    top, left = np.unravel_index(int(np.argmax(windows)), windows.shape)
    return at[0] + left + reach / 2, at[1] + top + reach / 2


# ------------------------------------------------------- the whole picture
#
# Redrawn things set among upscaled surroundings do not look like one
# photograph: the faces are crisp and the jackets, walls and ground around
# them stay smeared. So a sharpening first redraws the whole picture, and the
# things are then redrawn on top of that. The editing model is shown the
# original, blurry as it is and not the upscale of it, because it takes what
# an upscaling model made of a small face for the truth and hands it back.
# Seeing all of a small picture at once, it also gives every part of it the
# same look, which redraws made one thing at a time cannot.
#
# A picture too large to redraw in one go is redrawn in overlapping stretches.
# How much of it a stretch takes in follows from how much the original holds:
# the editing model gets FRAME_FINE pixels for each pixel of the original, or
# for each pixel of its blur if it is soft, which is room enough to draw what
# the original was too coarse to record. A stretch drawn well below the size
# of the result is brought up to it by the upscaling model.

WHOLE = "The whole picture"  # heads the list of things in a sharpening
FRAME_CANVAS = 1024  # pixels along the longer side of what the editing model redraws at once
FRAME_FINE = 2.0     # pixels it is given for each pixel of the original, or of its blur
FRAME_PIECES = 48    # stretches at most; a picture that would need more gets larger ones
FRAME_LAP = 1 / 6    # of a stretch, at least, is shared with its neighbour
FRAME_JOIN = 1 / 8   # of what two stretches share is where one fades into the other


def frame_pieces(size: tuple[int, int], reach: float) -> list[tuple[int, int, int, int, int, int]]:
    """Stretches that cover a picture, each about `reach` pixels a side.

    Each is its corner, its size, and how far it runs over the stretch to its
    left and the one above it.
    """
    def along(length: int, reach: float) -> list[tuple[int, int, int]]:
        if length <= reach * 1.3:  # a little over is better as one
            return [(0, length, 0)]
        side = int(reach)
        count = math.ceil((length - side * FRAME_LAP) / (side * (1 - FRAME_LAP)))
        starts = [round(i * (length - side) / (count - 1)) for i in range(count)]
        return [(start, side, starts[i - 1] + side - start if i else 0) for i, start in enumerate(starts)]

    reach = max(reach, 256.0)
    while True:
        across, down = along(size[0], reach), along(size[1], reach)
        if len(across) * len(down) <= FRAME_PIECES:
            return [(x, y, w, h, lap_x, lap_y) for y, h, lap_y in down for x, w, lap_x in across]
        reach *= 1.15


def frame_reach(grain: float, blur: float) -> float:
    """How many pixels of the result a stretch takes in each way, for an original this blurred."""
    return FRAME_CANVAS / FRAME_FINE * grain * max(blur, 1.0)


def frame_scale(size: tuple[int, int], reach: float) -> float:
    """Pixels the editing model is given for each pixel of the result when the whole picture is redrawn."""
    across, down = frame_pieces(size, reach)[0][2:4]
    return FRAME_CANVAS / max(across, down)


# The editing model does not keep a picture exactly where it was: a redraw can
# come back moved by several pixels, or very slightly larger or smaller. Its
# fine detail laid over the photograph's own shapes then shows as a ghost
# beside every edge. So a redraw is first lined up with what was shown.

REGISTER_REACH = 48   # pixels a redraw may have moved and still be put back
REGISTER_BLOCKS = 4   # the redraw is compared with what was shown in this many blocks each way


def _moved(shown: np.ndarray, drawn: np.ndarray, reach: int) -> tuple[int, int, float]:
    """How far `drawn` lies from `shown`, right and down in whole pixels, and how clearly it shows.

    By phase correlation, which goes by where edges are and not by how
    strong they are, so a blurry picture and a sharp redraw of it compare.
    """
    window = np.outer(np.hanning(shown.shape[0]), np.hanning(shown.shape[1])).astype(np.float32)
    a, b = np.fft.rfft2((shown - shown.mean()) * window), np.fft.rfft2((drawn - drawn.mean()) * window)
    cross = b * np.conj(a)
    peaks = np.fft.irfft2(cross / (np.abs(cross) + 1e-3), s=shown.shape)
    reach = max(min(reach, shown.shape[0] // 2 - 1, shown.shape[1] // 2 - 1), 1)
    near = np.concatenate([np.concatenate([peaks[-reach:, -reach:], peaks[-reach:, :reach + 1]], axis=1),
                           np.concatenate([peaks[:reach + 1, -reach:], peaks[:reach + 1, :reach + 1]], axis=1)])
    down, right = np.unravel_index(int(np.argmax(near)), near.shape)
    return int(right) - reach, int(down) - reach, float(near.max() / (np.abs(near).mean() + 1e-9))


def register(drawn: Image.Image, shown: Image.Image) -> Image.Image:
    """Put a redraw back where the picture it was made from is: moved, and scaled or sheared a little.

    Where it was moved from, at an edge, what was shown fills the gap.
    """
    drawn = drawn.convert("RGB").resize(shown.size, Image.LANCZOS)
    luma = lambda im: np.asarray(im.convert("L").filter(ImageFilter.GaussianBlur(1.5)), dtype=np.float32)
    a, b = luma(shown), luma(drawn)
    if min(a.shape) < 4 * REGISTER_REACH:
        return drawn
    if a.std() < 1 or b.std() < 1:  # nothing in the picture to go by
        return drawn
    right, down, _ = _moved(a, b, REGISTER_REACH)
    # The same again block by block, to see whether it also grew or leaned.
    points, moves = [], []
    high, wide = a.shape[0] // REGISTER_BLOCKS, a.shape[1] // REGISTER_BLOCKS
    if min(high, wide) >= 96:
        for row in range(REGISTER_BLOCKS):
            for column in range(REGISTER_BLOCKS):
                top, left = row * high, column * wide
                there = np.s_[top:top + high, left:left + wide]
                here = np.s_[min(max(top + down, 0), a.shape[0] - high):, min(max(left + right, 0), a.shape[1] - wide):]
                block = b[here][:high, :wide]
                more_right, more_down, sure = _moved(a[there], block, 12)
                if sure >= 4 and a[there].std() > 4:
                    off_down, off_right = here[0].start - top, here[1].start - left
                    points.append((left + wide / 2, top + high / 2, 1.0))
                    moves.append((off_right + more_right, off_down + more_down))
    moved = np.array([[0.0, 0.0, right], [0.0, 0.0, down]])  # the move at (x, y) is this @ (x, y, 1)
    fits = [moved]
    points, moves = np.array(points, dtype=np.float64), np.array(moves, dtype=np.float64)
    for _ in range(2):  # a second time without the blocks that disagree with the rest
        if len(points) < 6:
            break
        solved = np.linalg.lstsq(points, moves, rcond=None)[0].T
        agree = np.abs(points @ solved.T - moves).max(axis=1) <= 3
        if agree.all():
            if np.abs(solved[:, :2]).max() <= 0.03:  # more than that is not a redraw of the same picture
                fits.append(solved)
            break
        points, moves = points[agree], moves[agree]

    def put_back(fit: np.ndarray) -> Image.Image:
        how = (1 + fit[0, 0], fit[0, 1], fit[0, 2], fit[1, 0], 1 + fit[1, 1], fit[1, 2])
        there = Image.new("L", drawn.size, 255).transform(drawn.size, Image.AFFINE, how, Image.NEAREST)
        return Image.composite(drawn.transform(drawn.size, Image.AFFINE, how, Image.BICUBIC), shown.convert("RGB"), there)

    def alike(other: Image.Image) -> float:
        """How well a picture's broad shapes follow those of what was shown, whatever its contrast."""
        edge = REGISTER_REACH
        one, two = a[edge:-edge, edge:-edge], luma(other)[edge:-edge, edge:-edge]
        return float(np.corrcoef(one.ravel(), two.ravel())[0, 1]) if one.std() > 1e-3 and two.std() > 1e-3 else 0.0

    # Whichever lies best on what was shown is used, and the redraw as it came unless another clearly does.
    best, score = drawn, alike(drawn) + 0.01
    for fit in fits:
        if np.abs(fit[:, 2]).max() >= 0.25 or np.abs(fit[:, :2]).max() * max(drawn.size) >= 0.5:
            back = put_back(fit)
            if alike(back) > score:
                best, score = back, alike(back)
    return best


# A redraw can also be of something else. Told what the whole photograph
# showed while shown a stretch of it, the editing model drew all of it again
# there, small, and the fine detail of those strangers, laid over the
# photograph, showed through as faces and hands where there were none. By
# their broad shapes, 79 good redraws of things and pictures followed what
# they were shown at 0.80 or more (a blurry life ring drawn as a clear one;
# all others 0.95 or more), and six of a whole scene drawn into a stretch at
# 0.20 to 0.51.

STRAY = 0.65         # a redraw that follows what it was shown less closely than this drew something else
STRAY_SHAPES = 64    # broad shapes are what is left of a picture blurred by this share of its longer side
STRAY_CONTRAST = 8   # grey levels of broad light and dark below which a redraw shows nothing to be taken for anything


def strayed(drawn: Image.Image, shown: Image.Image) -> bool:
    """Whether a redraw, lined up with what it was shown, has broad shapes of its own: is of something else."""
    radius = max(shown.size) / STRAY_SHAPES
    luma = lambda im: np.asarray(im.convert("L").filter(ImageFilter.GaussianBlur(radius)), dtype=np.float32)
    a, b = luma(shown), luma(drawn.resize(shown.size, Image.LANCZOS))
    if b.std() < STRAY_CONTRAST:
        return False  # too even to show anything: if it is no redraw at all, that is found otherwise
    if a.std() < 1e-3:
        return True
    return float(np.corrcoef(a.ravel(), b.ravel())[0, 1]) < STRAY


def _fade(size: tuple[int, int], left: int, top: int) -> Image.Image | None:
    """A paste mask that joins a stretch to those already there, which it runs `left` and `top` pixels over.

    Two redraws of the same ground agree in their shapes and differ in their
    fine detail, so fading from one to the other over all they share would
    leave a band where both show faintly. The join is made in the middle of
    what they share and is short, FRAME_JOIN of it.
    """
    if not (left or top):
        return None

    def along(length: int, lap: int) -> np.ndarray:
        weights = np.ones(length, np.float32)
        if lap:
            width = min(max(round(lap * FRAME_JOIN), 32), lap)
            start = (lap - width) // 2
            weights[:start] = 0.0
            weights[start:start + width] = np.linspace(0.0, 1.0, width + 2, dtype=np.float32)[1:-1]
        return weights

    return Image.fromarray((np.outer(along(size[1], top), along(size[0], left)) * 255 + 0.5).astype(np.uint8))


def _owner(pieces: list, box: tuple[float, float, float, float]) -> int | None:
    """Which stretch holds a thing (`box` in pixels of the result) whole and farthest from its edges, if any does."""
    left, top, right, bottom = box
    held = [(min(left - x, top - y, x + across - right, y + down - bottom), index)
            for index, (x, y, across, down, _, _) in enumerate(pieces)]
    margin, index = max(held)
    return index if margin >= 0 else None


def redraw_whole(base: Image.Image, source: Image.Image, paint, tries: int = 1, cancelled=lambda: False,
                 attempt=lambda piece, pieces, number: None, soft: float = 1.0,
                 enlarge=None, blur: float | None = None, spots=(), choices: dict | None = None) -> Image.Image | None:
    """Redraw all of `base`, an upscale of `source`, as one photograph; None if no redraw was usable.

    `paint(close_up, what)` returns a stretch of the picture redrawn; `what`
    is WHOLE when the stretch is all of the picture, which alone may be told
    what the picture shows, and empty when it is part of it. Each
    stretch is painted `tries` times and the redraw closest to the original's
    pixels is kept. As with a thing, a redraw supplies only what is finer than
    the original recorded (`soft` is its blur, in its own pixels) and the
    upscale everything coarser. `blur` is the size, in pixels of the original,
    of the finest thing it shows, which decides how much a stretch takes in;
    it is `soft` unless given. `enlarge(image)` returns an image four times
    the size. `attempt` is told the stretch, how many there are and the number
    of the try, -1 while a redraw is enlarged.

    `spots` are the things in the picture, as `detail_spots` gives them.
    `choices`, when given, is filled with what each try made of each spot, by
    the spot's number: {"tries": [patch, ...], "at": (x, y), "auto": number of
    the one used}, so another can be chosen afterwards. Only for spots that
    one stretch holds whole, painted at the size of the result: enlarging
    every try would take a model call each.
    """
    colour, blurry = base.convert("RGB"), source.convert("RGB")
    grain = colour.width / blurry.width  # upscaled pixels to one pixel of the original
    pieces = frame_pieces(colour.size, frame_reach(grain, soft if blur is None else blur))
    held: dict[int, list] = {}
    for number, spot in enumerate(spots):
        left, top, right, bottom = spot["box"]
        box = (left * colour.width, top * colour.height, right * colour.width, bottom * colour.height)
        piece = _owner(pieces, box)
        if piece is not None:
            held.setdefault(piece, []).append((number, box))
    result, used = colour.copy(), 0
    for index, (x, y, across, down, lap_x, lap_y) in enumerate(pieces):
        scale = FRAME_CANVAS / max(across, down)
        canvas = tuple(min(max(round(v * scale / 16) * 16, 256), FRAME_CANVAS) for v in (across, down))
        upscaled = colour.crop((x, y, x + across, y + down))
        there = (x / grain, y / grain, (x + across) / grain, (y + down) / grain)
        original = blurry.crop((int(there[0]), int(there[1]), math.ceil(there[2]), math.ceil(there[3])))
        close_up = blurry.resize(canvas, Image.BICUBIC, box=there)
        small, fine = upscaled.resize(canvas, Image.LANCZOS), grain * soft * canvas[0] / across
        usable = []
        for number in range(max(tries, 1)):
            if cancelled():
                raise UserError("Cancelled.")
            attempt(index, len(pieces), number)
            painted = register(paint(close_up, WHOLE if len(pieces) == 1 else ""), close_up)
            if strayed(painted, close_up):
                continue  # it drew something else
            if _fine_detail(_keep_structure(painted, small, fine)) < DETAIL_GAIN * _fine_detail(small):
                continue  # it came back blurrier than the upscale: the redraw failed
            usable.append((_departure(painted, original, (0, 0, *canvas)), painted))
        if not usable:
            continue
        # Taking each thing from the try closest to the original over that thing
        # alone was tried, on the faces of a group photo among others: by a
        # thing's few pixels, no try is reliably closer, and it came out no
        # nearer the true photographs.
        best = min(range(len(usable)), key=lambda k: usable[k][0])
        painted = usable[best][1]
        enlarged = enlarge is not None and max(across, down) > FRAME_CANVAS * 1.3
        if enlarged:
            if cancelled():
                raise UserError("Cancelled.")
            attempt(index, len(pieces), -1)
            painted = enlarge(painted)
        kept = _keep_structure(painted.resize((across, down), Image.LANCZOS), upscaled, grain * soft)
        result.paste(kept, (x, y), _fade((across, down), lap_x, lap_y))
        used += 1
        if choices is not None and not enlarged and len(usable) > 1 and held.get(index):
            each = [_keep_structure(try_.resize((across, down), Image.LANCZOS), upscaled, grain * soft)
                    for _, try_ in usable]
            for number, (left, top, right, bottom) in held[index]:
                cut = [_patch(one, (left + right) / 2 - x, (top + bottom) / 2 - y, right - left, bottom - top)
                       for one in each]
                choices[number] = {"tries": [patch for patch, _ in cut], "auto": best,
                                   "at": (x + cut[0][1][0], y + cut[0][1][1])}
    return result if used else None


def _fine_detail(im: Image.Image) -> float:
    """How much pixel-to-pixel detail an image has."""
    luma = np.asarray(im.convert("L"), dtype=np.float32)
    if min(luma.shape) < 3:
        return 0.0
    return float(np.abs(np.diff(luma, 2, axis=0)).mean() + np.abs(np.diff(luma, 2, axis=1)).mean())


def _departure(drawn: Image.Image, original: Image.Image, thing: tuple) -> float:
    """How far a redrawn close-up, shrunk back to the original's size, is from the original over the thing.

    Overall brightness is left out of it: that is taken from the upscale anyway.
    """
    scale = original.width / drawn.width
    left, top = int(thing[0] * scale), int(thing[1] * scale)
    box = (left, top, max(round(thing[2] * scale), left + 1), max(round(thing[3] * scale), top + 1))
    shrunk = np.asarray(drawn.convert("RGB").resize(original.size, Image.BICUBIC).crop(box), dtype=np.float32)
    there = np.asarray(original.convert("RGB").crop(box), dtype=np.float32)
    return float(((shrunk - shrunk.mean() - there + there.mean()) ** 2).mean())


LEVEL = 1.15  # a thing redrawn close up may be this much sharper than the whole picture's redraw around it


def _level(kept: Image.Image, like: Image.Image) -> Image.Image:
    """Soften a close-up redraw until its edges are about as sharp as the whole picture's redraw has them there.

    A thing redrawn from a close-up of its own comes out crisper than the
    picture around it, which was redrawn all at once, and shows as a patch.
    `like` is the same stretch of the whole-picture redraw.
    """
    luma = lambda im: np.asarray(im.convert("L"), dtype=np.float32)
    aim = _blur(luma(like)) / LEVEL
    if _blur(luma(kept)) >= aim:
        return kept
    low, high = 0.0, 3.0  # blur radii: too little, enough
    for _ in range(6):
        middle = (low + high) / 2
        sharper = _blur(luma(kept.filter(ImageFilter.GaussianBlur(middle)))) < aim
        low, high = (middle, high) if sharper else (low, middle)
    return kept.filter(ImageFilter.GaussianBlur(high))


def _keep_structure(drawn: Image.Image, upscaled: Image.Image, grain: float) -> Image.Image:
    """Let a redrawn close-up add only what the original was too coarse to record.

    Everything as large as a pixel of the original (`grain` upscaled pixels)
    or larger is taken from the upscale: shapes, shading, brightness and tint.
    The redraw contributes only the finer detail on top. That keeps it from
    moving or reshaping anything the photograph actually shows, and from
    showing as a patch. A black and white original stays black and white.
    """
    a, b = np.asarray(upscaled, dtype=np.float32), np.asarray(drawn, dtype=np.float32)
    if np.abs(a - a.mean(axis=2, keepdims=True)).mean() < 1.5:
        b = np.repeat((b @ np.array([0.299, 0.587, 0.114], dtype=np.float32))[..., None], 3, axis=2)
    smooth = lambda values: np.asarray(
        Image.fromarray(np.clip(values, 0, 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(max(grain, 1.0))),
        dtype=np.float32)
    return Image.fromarray(np.clip(b + smooth(a) - smooth(b), 0, 255).astype(np.uint8))


def save_view(im: Image.Image, stem: str, max_px: float, quality: int) -> tuple[str, int, int]:
    """Write a compact copy of `im` for the browser at `stem` plus a suffix.

    JPEG at a quality where its error is a grey level or two, with full colour
    resolution; WebP where there is transparency to keep. Returns the suffix
    and the copy's size.
    """
    if im.width * im.height > max_px:
        shrink = math.sqrt(max_px / (im.width * im.height))
        im = im.resize((max(1, int(im.width * shrink)), max(1, int(im.height * shrink))), Image.LANCZOS,
                       reducing_gap=2.0)
    # Written beside the old copy and then put in its place whole: a copy on
    # its way to a browser over a slow line is never half rewritten.
    scratch = f"{stem}.new"
    if im.mode != "RGBA":
        kind = "jpg"
        im.convert("RGB").save(scratch, "JPEG", quality=quality, subsampling=0)
    elif max(im.size) <= 16383:
        kind = "webp"
        im.save(scratch, "WEBP", quality=quality, method=2)
    else:
        kind = "png"
        im.save(scratch, "PNG", compress_level=1)
    os.replace(scratch, f"{stem}.{kind}")
    return kind, im.width, im.height


MIME = {"jpg": "image/jpeg", "webp": "image/webp", "png": "image/png"}


def export(first: Image.Image, second: Image.Image | None, mix: float, size: tuple[int, int] | None,
           fmt: str, quality: int, icc: bytes | None) -> tuple[bytes, str]:
    """Encode a result, optionally blended with a second one and resized."""
    im = first
    if second is not None and 0 < mix:
        if second.size != im.size:
            raise UserError("Those two results are different sizes and cannot be mixed.")
        if second.mode != im.mode:
            second = second.convert(im.mode)
        im = Image.blend(im, second, min(1.0, mix))
    if size and size != im.size:
        im = im.resize(size, Image.LANCZOS)
    buffer, extra = io.BytesIO(), {"icc_profile": icc} if icc else {}
    if fmt == "jpeg":
        if im.mode in ("RGBA", "LA"):  # JPEG has no transparency: put it on white
            flat = Image.new("RGB", im.size, "white")
            flat.paste(im, mask=im.getchannel("A"))
            im = flat
        im.save(buffer, "JPEG", quality=quality, subsampling=0 if quality >= 90 else 2,
                optimize=True, **extra)
        return buffer.getvalue(), "image/jpeg"
    if fmt == "webp":
        if max(im.size) > 16383:
            raise UserError("WebP cannot hold an image wider or taller than 16383 pixels. Use PNG or JPEG.")
        im.save(buffer, "WEBP", quality=quality, method=4, **extra)
        return buffer.getvalue(), "image/webp"
    im.save(buffer, "PNG", compress_level=6, **extra)
    return buffer.getvalue(), "image/png"


# ----------------------------------------------------------------- jobs

class Jobs:
    """Uploaded images and their results, on disk, worked through one at a time."""

    def __init__(self, settings: Settings, lemonade: Lemonade) -> None:
        self.settings, self.lemonade = settings, lemonade
        self.lock = threading.RLock()
        self.jobs: dict[str, dict] = {}
        # What to do next: a result to make, or (with a number) one thing in
        # a finished details result to redraw again.
        self.queue: queue.Queue[tuple[str, str, int | None]] = queue.Queue()
        self.working = False
        self.exports = threading.BoundedSemaphore(2)
        self.downloads: dict[str, dict] = {}  # built downloads waiting to be fetched, by token
        self.composing = threading.Lock()  # one details result is rebuilt at a time
        settings.data.mkdir(parents=True, exist_ok=True)
        for meta in settings.data.glob("*/job.json"):
            try:
                job = json.loads(meta.read_text())
                assert JOB_ID.match(job["id"]) and meta.parent.name == job["id"]
            except Exception:
                continue
            for stray in meta.parent.glob("export.*"):  # downloads built before the restart
                stray.unlink(missing_ok=True)
            for variant in job["variants"].values():  # nothing survives a restart mid-run
                if variant["state"] in ("queued", "running"):
                    variant.update(state="error", error="Interrupted by a restart.")
                self._untask(variant)
                for key in ("cancel", "stage"):
                    variant.pop(key, None)
            self.jobs[job["id"]] = job
        self.prune()
        threading.Thread(target=self._work, daemon=True).start()

    # -- storage

    def dir(self, job_id: str) -> Path:
        return self.settings.data / job_id

    def _save(self, job: dict) -> None:
        path = self.dir(job["id"]) / "job.json"
        scratch = path.with_suffix(".tmp")
        scratch.write_text(json.dumps(job))
        scratch.replace(path)

    def get(self, job_id: str) -> dict:
        with self.lock:
            job = self.jobs.get(job_id) if JOB_ID.match(job_id) else None
            if job is None:
                raise UserError("That image is no longer here.", 404)
            return job

    @staticmethod
    def _busy(variant: dict) -> bool:
        """Being made, or finished and having one of its things redrawn again."""
        return (variant["state"] in ("queued", "running")
                or (variant.get("task") or {}).get("state") in ("queued", "running"))

    def _active(self, job: dict) -> bool:
        return any(self._busy(v) for v in job["variants"].values())

    def prune(self) -> None:
        """Drop results past their age limit, then the oldest beyond the size limit."""
        with self.lock:
            self._forget()
            idle = sorted((j for j in self.jobs.values() if not self._active(j)), key=lambda j: j["created"])
            used = sum(j.get("bytes", 0) for j in self.jobs.values())
            for job in idle:
                if time.time() - job["created"] > self.settings.keep_seconds or used > self.settings.keep_bytes:
                    used -= job.get("bytes", 0)
                    self._remove(job["id"])
            for stray in self.settings.data.iterdir():  # a deletion cut short
                if stray.is_dir() and JOB_ID.match(stray.name) and stray.name not in self.jobs:
                    shutil.rmtree(stray, ignore_errors=True)

    def _forget(self) -> None:
        """Drop the built downloads nobody will come back for."""
        with self.lock:
            for token, entry in list(self.downloads.items()):
                if time.time() - entry["made"] > EXPORT_KEEP or entry["job"] not in self.jobs:
                    entry["path"].unlink(missing_ok=True)
                    del self.downloads[token]

    def _remove(self, job_id: str) -> None:
        self.jobs.pop(job_id, None)
        shutil.rmtree(self.dir(job_id), ignore_errors=True)

    def _measure(self, job: dict) -> None:
        job["bytes"] = sum(f.stat().st_size for f in self.dir(job["id"]).iterdir()
                           if f.is_file() and not f.name.startswith("export."))

    # -- requests

    def create(self, data: bytes, name: str, wanted: str) -> dict:
        models, problem = self.lemonade.models()
        if not models:
            raise UserError(problem, 503)
        im, info = read_image(data, self.settings.max_output_px / 16)
        icc = info.pop("_icc")
        analysis = analyze(im, info["jpeg_quality"], info["lossy"])
        job_id = secrets.token_hex(6)
        folder = self.dir(job_id)
        stem = re.sub(r"[^\w .()+-]", "_", Path(name).stem).strip(" .")[:80] or "image"
        job = {"id": job_id, "name": stem, "created": time.time(), "input": info, "analysis": analysis,
               "recommended": recommend(models, analysis["condition"]), "variants": {}}
        with self.lock:  # known before its folder exists, or prune() would take it for a stray
            self.jobs[job_id] = job
            folder.mkdir()
        im.save(folder / "input.png", compress_level=1)
        if icc:
            (folder / "input.icc").write_bytes(icc)
        if im.width * im.height > 1e6:
            info["view"] = save_view(im, str(folder / "input.view"), VIEW_MAX_PX, 95)[0]
        thumb = im.copy()
        thumb.thumbnail((160, 160))
        thumb.save(folder / "thumb.png")
        with self.lock:
            self._measure(job)
            self.add(job_id, wanted)
        self.prune()
        return job

    def add(self, job_id: str, wanted: str) -> dict:
        """Queue models for a job: 'auto', 'all', or names separated by commas."""
        models, problem = self.lemonade.models()
        known = [m["name"] for m in models]
        with self.lock:
            job = self.get(job_id)
            if wanted == "auto":
                names = [recommend(models, job["analysis"]["condition"])] if models else []
            elif wanted == "all":
                names = known
            else:
                names = [n for n in wanted.split(",") if n]
                unknown = [n for n in names if (detail_base(n) or n) not in known]
                if unknown:
                    raise UserError(problem or f"No upscaling model named {unknown[0]} is downloaded.")
            if not names:
                raise UserError(problem or "Choose a model.", 503)
            for name in names:
                if detail_base(name):
                    if job["variants"].get(name, {}).get("state") not in ("queued", "running", "done"):
                        self.detail(job_id, detail_base(name), {}, name)
                    continue
                current = job["variants"].get(name, {}).get("state")
                if current in ("queued", "running", "done"):
                    continue
                job["variants"][name] = {"state": "queued", "progress": 0.0}
                self.queue.put((job_id, name, None))
            self._save(job)
            return job

    def detail(self, job_id: str, base: str, wanted: dict, name: str = "") -> dict:
        """Queue a details result on `base`. Each run gets a name of its own, so runs can be compared.

        `wanted` may give "scope" ("wrong": redraw only what the upscale got
        wrong; "all": every small thing; "sharp": the whole picture and then
        what still looks wrong in it, for one that is soft or small
        throughout), "tries", "painter", "strength"
        (gentle, normal or strong: how much of each redraw is let in) and
        "notes": what the person knows about the picture, for the models to go by.
        """
        helpers = self.lemonade.helpers()
        if helpers["problem"]:
            raise UserError(helpers["problem"], 409)
        if base not in [m["name"] for m in self.lemonade.models()[0]]:
            raise UserError(f"No upscaling model named {base} is downloaded.")
        scope, painter = wanted.get("scope") or "wrong", wanted.get("painter") or helpers["painter"]
        if name:  # asked for by name: Model.sharp is a sharpening
            scope = "sharp" if DETAIL_NAME.match(name)["kind"] == "sharp" else scope
        if scope not in ("wrong", "all", "sharp"):
            raise UserError("Scope must be wrong, all or sharp.")
        if painter not in helpers["painters"]:
            raise UserError(f"No image editing model named {painter} is downloaded.")
        strength = wanted.get("strength") or self.settings.detail_strength
        if strength not in STRENGTH:
            raise UserError("Strength must be gentle, normal or strong.")
        try:
            tries = min(max(int(wanted.get("tries") or self.settings.detail_tries), 1), 8)
        except ValueError:
            raise UserError("Tries must be a number.") from None
        with self.lock:
            job = self.get(job_id)
            taken = lambda n: job["variants"].get(n, {}).get("state") in ("queued", "running", "done")
            if not name:
                kind = SHARP if scope == "sharp" else DETAILS
                name = next(n for n in (base + kind + (f".{run}" if run > 1 else "") for run in range(1, 100))
                            if not taken(n))
            if job["variants"].get(base, {}).get("state") not in ("queued", "running", "done"):
                job["variants"][base] = {"state": "queued", "progress": 0.0}  # there must be a result to work on
                self.queue.put((job_id, base, None))
            options = {"scope": scope, "tries": tries, "painter": painter, "finder": helpers["finder"],
                       "strength": strength}
            notes = clean_notes(wanted.get("notes"))
            if notes:
                options["notes"] = notes
            if "notes" in wanted:  # kept with the picture, for the next run on it
                job["notes"] = notes
            if scope == "sharp":
                options["blur"] = self._softness(job)
            job["variants"][name] = {"state": "queued", "progress": 0.0, "base": base, "options": options}
            self.queue.put((job_id, name, None))
            self._save(job)
            return job

    def _softness(self, job: dict) -> float:
        """How blurred a job's original is, in its own pixels; measured now if it was uploaded before that was."""
        if "blur" not in job["analysis"]:
            with Image.open(self.dir(job["id"]) / "input.png") as im:
                job["analysis"]["blur"] = analyze(im)["blur"]
        return job["analysis"]["blur"]

    def cancel(self, job_id: str, only: str = "") -> dict:
        """Stop a job's unfinished work, or that of one of its results."""
        with self.lock:
            job = self.get(job_id)
            for name, variant in job["variants"].items():
                if only and name != only:
                    continue
                task = variant.get("task") or {}
                if variant["state"] == "queued":
                    variant.update(state="cancelled")
                elif task.get("state") == "queued":
                    self._untask(variant)
                elif variant["state"] == "running" or task.get("state") == "running":
                    variant["cancel"] = True  # honoured between one step and the next
            self._save(job)
            return job

    def delete(self, job_id: str) -> None:
        with self.lock:
            self.cancel(job_id)
            self._remove(job_id)

    def discard(self, job_id: str, name: str) -> dict:
        """Remove one result, and any details results made from it."""
        with self.lock:
            job = self.get(job_id)
            names = [n for n in job["variants"] if n == name or detail_base(n) == name]
            if name not in job["variants"]:
                raise UserError("That result is not here.", 404)
            if any(self._busy(job["variants"][n]) for n in names):
                raise UserError("That result is still being worked on. Cancel it first.", 409)
            for gone in names:
                del job["variants"][gone]
                for file in self.dir(job_id).glob(glob.escape(gone) + ".*"):
                    # Model.view.jpg is this result's; Model.details.png is another's.
                    if RESULT_FILE.match(file.name[len(gone) + 1:]):
                        file.unlink(missing_ok=True)
            self._measure(job)
            self._save(job)
            return job

    # -- the things in a details result

    def _things(self, job_id: str, name: str) -> tuple[dict, dict]:
        job = self.get(job_id)
        variant = job["variants"].get(name) or {}
        if variant.get("state") != "done" or not variant.get("things") or "base" not in variant:
            raise UserError("That result has no list of things to change.", 404)
        if (variant.get("task") or {}).get("state") in ("queued", "running"):
            raise UserError("Wait for the redraw in progress to finish.", 409)
        return job, variant

    @staticmethod
    def _untask(variant: dict) -> None:
        """Forget a redraw that will not happen, and put its thing back as it was."""
        task = variant.pop("task", None) or {}
        if "was" in task and task.get("index", -1) < len(variant.get("things") or []):
            variant["things"][task["index"]]["state"] = task["was"]

    def switch(self, job_id: str, name: str, off: set[int]) -> dict:
        """Choose which redraws a details result uses: those numbered in `off` go back to the plain upscale."""
        with self.composing:
            with self.lock:
                job, variant = self._things(job_id, name)
                changed = False
                for index, thing in enumerate(variant["things"]):
                    want = "off" if index in off else "redrawn"
                    if thing["state"] in ("redrawn", "off") and thing["state"] != want:
                        thing["state"], changed = want, True
                variant.pop("task", None)  # a note about an earlier redraw that failed
            if changed:
                self._store(job_id, name, self._compose(job_id, name, variant), variant)
            with self.lock:
                if job_id in self.jobs:
                    self._measure(job)
                    self._save(job)
            return job

    def pick(self, job_id: str, name: str, index: int, number: int) -> dict:
        """Use another of the tries kept for one thing of a details result."""
        with self.composing:
            with self.lock:
                job, variant = self._things(job_id, name)
                things = variant["things"]
                if not 0 <= index < len(things) or not 0 <= number < (things[index].get("tries") or 0):
                    raise UserError("That thing has no such try.", 404)
                thing, folder = things[index], self.dir(job_id)
                chosen, used = folder / f"{name}.thing{index}.try{number}.png", folder / f"{name}.thing{index}.png"
                try:
                    if thing["layer"] == "whole" and number == thing["auto"]:
                        used.unlink(missing_ok=True)  # the whole picture has it already
                    else:
                        shutil.copyfile(chosen, used)
                except OSError:
                    raise UserError("That try is no longer here.", 404) from None
                thing["pick"] = number
                if thing["layer"] == "own":
                    thing["state"] = "redrawn"  # choosing one switches it on
                variant.pop("task", None)  # a note about an earlier redraw that failed
            self._store(job_id, name, self._compose(job_id, name, variant), variant)
            with self.lock:
                if job_id in self.jobs:
                    self._measure(job)
                    self._save(job)
            return job

    def redo(self, job_id: str, name: str, index: int) -> dict:
        """Queue one thing in a details result to be redrawn again, or for the first time."""
        with self.lock:
            job, variant = self._things(job_id, name)
            if not 0 <= index < len(variant["things"]):
                raise UserError("That thing is not in this result.", 404)
            missing = self.lemonade.helpers()["problem"]
            if missing:
                raise UserError(missing, 409)
            variant["task"] = {"state": "queued", "index": index, "was": variant["things"][index]["state"]}
            self.queue.put((job_id, name, index))
            self._save(job)
            return job

    # -- the worker

    def _work(self) -> None:
        while True:
            job_id, model, redo = self.queue.get()
            with self.lock:
                variant = self.jobs.get(job_id, {}).get("variants", {}).get(model)
                task = (variant or {}).get("task") or {}
                if redo is None and variant and variant["state"] == "queued":
                    variant.update(state="running", started=time.time(), updated=time.time())
                elif redo is not None and variant and variant["state"] == "done" and task.get("state") == "queued":
                    task.update(state="running", started=time.time(), updated=time.time())
                else:
                    continue  # cancelled or removed while it waited
                self.working = True
            try:
                if redo is None:
                    self._run(job_id, model, variant)
                else:
                    self._redo(job_id, model, variant, redo)
            except Exception as error:  # the worker must outlive any one image
                message = str(error) if isinstance(error, UserError) else f"Unexpected error: {error!r}"
                with self.lock:
                    cancelled = variant.pop("cancel", False)
                    if redo is None:
                        variant.update(state="cancelled" if cancelled else "error", error=message)
                        if variant["state"] == "cancelled":
                            variant.pop("things", None)
                    else:
                        self._untask(variant)
                        if not cancelled:  # said beside the thing until something else is done to it
                            variant["task"] = {"state": "error", "index": redo, "error": message}
            with self.lock:
                self.working = False
                for key in ("cancel", "stage", "eta"):
                    variant.pop(key, None)
                if job_id in self.jobs:
                    if redo is None:
                        variant["seconds"] = round(time.time() - variant.pop("started"), 1)
                    self._measure(self.jobs[job_id])
                    self._save(self.jobs[job_id])
            self.prune()

    @staticmethod
    def _stage(doing: dict, text: str, progress: float | None = None) -> None:
        """Say what a result (or the redraw of one thing) is at; the time shows the page it is alive."""
        doing.update(stage=text, updated=time.time())
        if progress is not None:
            doing["progress"] = round(min(max(progress, 0.0), 1.0), 4)

    def _run(self, job_id: str, model: str, variant: dict) -> None:
        with Image.open(self.dir(job_id) / "input.png") as source:
            source.load()

        def progress(done: int, total: int) -> None:
            self._stage(variant, f"Piece {min(done + 1, total)} of {total}" if total > 1 else "", done / total)

        stopped = lambda: variant.get("cancel", False) or job_id not in self.jobs
        if detail_base(model):
            result = self._details(job_id, model, source, variant, stopped)
        else:
            result = upscale(source, lambda piece: self.lemonade.upscale(piece, model), self.settings.chunk,
                             progress, stopped)
        self._stage(variant, "Saving", 1.0)
        self._store(job_id, model, result, variant)

    def _store(self, job_id: str, model: str, result: Image.Image, variant: dict) -> None:
        """Keep a result: the exact image for downloads and compact copies for the page."""
        folder, job = self.dir(job_id), self.jobs.get(job_id) or {}
        if job.get("input", {}).get("gray"):
            alpha = result.getchannel("A") if result.mode == "RGBA" else None
            result = result.convert("L").convert("RGB")  # the models can tint a grey image
            if alpha:
                result.putalpha(alpha)
        scratch = folder / f"{model}.tmp"
        try:
            result.save(scratch, "PNG", compress_level=1)
            pixels = result.width * result.height
            looks = {"view": save_view(result, str(folder / f"{model}.view"), VIEW_MAX_PX, 95)[0]}
            if pixels > 2 * FIT_PX:
                kind, width, height = save_view(result, str(folder / f"{model}.fit"), FIT_PX, 90)
                looks.update(fit=kind, fit_width=width)
        except OSError:
            if job_id not in self.jobs:
                return  # removed while this was being written
            raise
        with self.lock:
            if job_id not in self.jobs:
                return
            scratch.replace(folder / f"{model}.png")
            # The page fetches a result again when this number changes.
            stamp = max(int(time.time()), variant.get("finished", 0) + 1)
            variant.update(state="done", progress=1.0, width=result.width, height=result.height,
                           scale=result.width // job["input"]["width"], finished=stamp,
                           reduced=pixels > VIEW_MAX_PX, **looks)
            if variant.get("things"):
                variant["details"] = {
                    "redrawn": [t["what"] for t in variant["things"] if t["state"] == "redrawn"],
                    "left": [t["what"] for t in variant["things"] if t["state"] != "redrawn"]}

    def _painter(self, variant: dict) -> tuple:
        """What a details result is made with: the model that finds things, the call that redraws a
        close-up, whether things of every size are redrawn, how much of a redraw is let in, for a
        sharpening the call that enlarges a redraw, and how blurred the original is."""
        helpers = self.lemonade.helpers()
        if helpers["problem"]:
            raise UserError(helpers["problem"])
        options = variant.get("options") or {}
        painter = options["painter"] if options.get("painter") in helpers["painters"] else helpers["painter"]
        # What the picture shows is learnt when it is looked at, after this.
        paint = lambda close_up, what: self.lemonade.paint(
            close_up, redraw_prompt(what, variant.get("scene", "")), painter)
        # The size, in pixels of the original, below which the redraw supplies the detail.
        soft = STRENGTH.get(options.get("strength"), 1.0)
        if options.get("scope") != "sharp":
            return helpers["finder"], paint, False, soft, None, 1.0
        # For a soft original that size follows its blur. For a sharp one it
        # is what it would be for details, and so there is little to add.
        blur = min(max(DETAIL_FILL * options.get("blur", 0.0), 1.0), 8.0)
        soft = min(max(DETAIL_FILL * options.get("blur", 0.0) * soft, soft), 8.0)
        return (helpers["finder"], paint, True, soft, lambda image: self.lemonade.upscale(image, variant["base"]),
                blur)

    def _details(self, job_id: str, name: str, source: Image.Image, variant: dict, stopped) -> Image.Image:
        """Redraw what went wrong in a finished result, keeping each redraw so it can be switched off later.

        A sharpening redraws the whole picture first. That redraw heads the
        list of things and is kept and switched like any other.
        """
        folder, base_name = self.dir(job_id), variant.get("base") or detail_base(name)
        options = variant.get("options") or {}
        tries, scope = options.get("tries") or self.settings.detail_tries, options.get("scope", "wrong")
        if self.jobs.get(job_id, {}).get("variants", {}).get(base_name, {}).get("state") != "done":
            raise UserError(f"{describe(base_name)['label']} did not finish, so its details cannot be restored.")
        variant["base"] = base_name
        finder, paint, every, soft, enlarge, blur = self._painter(variant)
        check = scope != "all"  # a sharpening, too, redraws a thing close up only if it still looks wrong
        variant["things"] = []
        variant.pop("scene", None)
        with Image.open(folder / f"{base_name}.png") as base:
            base.load()
        self._stage(variant, "Looking at the picture", 0.0)
        variant["scene"], found = self._look_at(job_id, base_name, base, finder, options.get("notes", ""))
        if stopped():
            raise UserError("Cancelled.")
        spots = detail_spots(found, base.size, every)
        if not spots and not every:
            raise UserError("Everything found in this image is large enough to have upscaled well. "
                            "If the whole picture is soft, Sharpen is the thing to use." if found
                            else "Nothing to restore was found in this image.")
        whole = [{"what": WHOLE, "box": [0, 0, 1, 1], "state": "waiting", "whole": True}] if every else []
        things = variant["things"] = whole + [{"what": spot["what"], "box": [round(v, 4) for v in spot["box"]],
                                               "state": "waiting"} for spot in spots]
        first = len(whole)  # where the things proper begin in the list
        # A sharpening redraws the whole picture, and then looks again only
        # at the things that redraw had too few pixels for.
        scale = frame_scale(base.size, frame_reach(base.width / source.width, blur)) if every else 0.0
        part = {index for index, spot in enumerate(spots) if every and had_enough(spot, base.size, scale)}
        looked = [index for index in range(len(spots)) if index not in part]
        for old in folder.glob(glob.escape(name) + ".thing*"):  # from a run that was cut short
            old.unlink(missing_ok=True)

        # How long is left depends on how many things turn out to need a
        # redraw, which is only known as it goes. Guess from what has been
        # seen so far: the time a check and a redraw have taken, and the share
        # of things that needed one.
        clock = {"began": time.time(), "checks": [], "draws": [], "redrawn": 0, "decided": 0, "whole": 0.0}
        mean = lambda taken, guess: sum(taken) / len(taken) if taken else guess
        # Before any thing has been checked, half are taken to need a redraw;
        # after the whole picture has been redrawn, far fewer do.
        likely = 0.3 if every else 1.0

        def needing() -> float:
            return (clock["redrawn"] + likely) / (clock["decided"] + 2) if check else 1.0

        def a_thing() -> float:
            a_check = mean(clock["checks"], 15.0) if check else 0.0
            return a_check + needing() * mean(clock["draws"], 18.0 * tries)

        def remaining(index: int, drawing: float | None) -> None:
            """Guess the time left when the spot numbered `index` is being checked, or is this far through being drawn."""
            a_check = mean(clock["checks"], 15.0) if check else 0.0
            a_draw = mean(clock["draws"], 18.0 * tries)
            share = needing()
            this = a_draw * (1 - drawing) if drawing is not None else a_check / 2 + share * a_draw
            variant["eta"] = round(this + sum(1 for later in looked if later > index) * a_thing())

        def share_done(of_things: float) -> float:
            """Progress through the whole job, given progress through the things proper."""
            return clock["whole"] + (1 - clock["whole"]) * of_things

        under, in_whole, own = None, {}, {}  # what each try made of each thing, in the whole picture and close up
        if whole:
            began, a_try = time.time(), []

            def attempt(piece: int, pieces: int, number: int) -> None:
                # The whole picture counts for as much of the job as its stretches do among the things.
                clock["whole"] = pieces / (pieces + len(looked))
                where = f" (part {piece + 1} of {pieces})" if pieces > 1 else ""
                done = piece * tries + (number if number >= 0 else tries)
                if done:
                    a_try[:] = [(time.time() - began) / done]
                variant["eta"] = round((pieces * tries - done) * mean(a_try, 20.0) + len(looked) * a_thing())
                step = "bringing it to full size" if number < 0 else f"try {number + 1} of {tries}" if tries > 1 else ""
                self._stage(variant, f"Redrawing the whole picture{where}" + (f" ({step})" if step else ""),
                            clock["whole"] * done / (pieces * tries))

            things[0]["state"] = "drawing"
            under = redraw_whole(base, source, paint, tries, stopped, attempt, soft, enlarge, blur, spots, in_whole)
            if under is None:
                things[0]["state"] = "failed"
                part, looked = set(), list(range(len(spots)))  # so every thing is looked at, as there is no redraw under them
            else:
                under.save(folder / f"{name}.thing0.png", "PNG", compress_level=1)
                things[0].update(state="redrawn", at=[0, 0])
                for index in part:
                    things[first + index]["state"] = "part"

        def progress(done: int, total: int, what: str) -> None:
            if what:
                clock["began"] = time.time()
                things[first + looked[done]]["state"] = "checking" if check else "drawing"
                remaining(looked[done], None if check else 0.0)
                self._stage(variant, f"{'Checking' if check else 'Redrawing'} {done + 1} of {total}: {what}",
                            share_done(done / total))

        def watch(index: int, state: str, detail=None) -> None:
            thing, count, place = things[first + index], len(looked), looked.index(index)
            thing["state"] = state
            if state == "drawing" and detail < 0:
                self._stage(variant, f"Redrawing {place + 1} of {count}: {thing['what']} "
                            "(bringing it to full size)")
            elif state == "drawing":
                if detail == 0:  # the check is over and said this one needs redrawing
                    if check:
                        clock["checks"].append(time.time() - clock["began"])
                    clock.update(began=time.time(), redrawn=clock["redrawn"] + 1, decided=clock["decided"] + 1)
                remaining(index, detail / tries)
                self._stage(variant, f"Redrawing {place + 1} of {count}: {thing['what']}"
                            + (f" (try {detail + 1} of {tries})" if tries > 1 else ""),
                            share_done((place + 0.3 + 0.7 * detail / tries) / count))
            elif state == "left":
                clock["checks"].append(time.time() - clock["began"])
                clock["decided"] += 1
            else:
                clock["draws"].append(time.time() - clock["began"])
            if state == "redrawn":
                patch, at, own[index] = detail
                patch.save(folder / f"{name}.thing{first + index}.png", "PNG", compress_level=1)
                thing["at"] = list(at)

        result, _, _ = restore_details(
            base, source, found, paint,
            (lambda close_up, what: self.lemonade.went_wrong(close_up, what, finder)) if check else None,
            progress, stopped, tries, watch, every, soft, enlarge, under, part)
        for index in range(len(spots)):
            made = own.get(index) if things[first + index]["state"] == "redrawn" else in_whole.get(index)
            if made:
                self._keep_tries(job_id, name, first + index, things[first + index], made,
                                 "own" if index in own else "whole")
        self._thumbs(job_id, name, variant, result)
        return result

    def _keep_tries(self, job_id: str, name: str, index: int, thing: dict, made: dict, layer: str) -> None:
        """Keep what every usable try made of one thing, so that another can be chosen afterwards.

        `layer` is "own" for a thing redrawn close up, whose patch is laid over
        the picture, or "whole" for one drawn with the whole picture, which
        carries the try chosen for it unless another is picked.
        """
        folder = self.dir(job_id)
        for old in folder.glob(glob.escape(f"{name}.thing{index}.try") + "*"):
            old.unlink(missing_ok=True)
        if layer == "whole":
            (folder / f"{name}.thing{index}.png").unlink(missing_ok=True)
            if made.get("at"):
                thing["at"] = list(made["at"])
        for key in ("tries", "auto", "pick", "layer", "tried"):
            thing.pop(key, None)
        if len(made.get("tries") or []) < 2:
            return
        for number, patch in enumerate(made["tries"]):
            patch.save(folder / f"{name}.thing{index}.try{number}.png", "PNG", compress_level=1)
        # The page fetches the small pictures again when this changes.
        thing.update(tries=len(made["tries"]), auto=made["auto"], pick=made["auto"], layer=layer,
                     tried=round(time.time() * 1000))

    def _thumbs(self, job_id: str, name: str, variant: dict, result: Image.Image, only: int | None = None) -> None:
        """Small pictures of each thing as each of its tries draws it, for choosing between them.

        A thing too large to see in one at THUMB_PX is shown where its tries
        differ most: on a caption that is usually a date or a name, on a
        person their face.
        """
        folder, gray = self.dir(job_id), (self.jobs.get(job_id) or {}).get("input", {}).get("gray")
        for index, thing in enumerate(variant.get("things") or []):
            if not thing.get("tries") or (only is not None and index != only):
                continue
            try:
                patches = []
                for number in range(thing["tries"]):
                    with Image.open(folder / f"{name}.thing{index}.try{number}.png") as patch:
                        patch.load()
                        patches.append(patch)
            except OSError:
                continue
            left, top, right, bottom = thing["box"]
            w, h = (right - left) * result.width, (bottom - top) * result.height
            cx, cy = (left + right) / 2 * result.width, (top + bottom) / 2 * result.height
            side = max(w, h) * 1.2
            if side > THUMB_SPAN:
                cx, cy = _most_different(patches, THUMB_SPAN, thing["at"])
                side = THUMB_SPAN
            box = tuple(round(v) for v in (cx - side / 2, cy - side / 2, cx + side / 2, cy + side / 2))
            for number, patch in enumerate(patches):
                view = result.crop(box).convert("RGB")
                lay(view, patch, (thing["at"][0] - box[0], thing["at"][1] - box[1]))
                (view.convert("L") if gray else view).resize((THUMB_PX, THUMB_PX), Image.LANCZOS).save(
                    folder / f"{name}.thing{index}.try{number}.jpg", "JPEG", quality=88)

    def _look_at(self, job_id: str, base_name: str, base: Image.Image, finder: str,
                 notes: str) -> tuple[str, list]:
        """What the vision model makes of a result: what it shows and what is in it.

        It is asked once for each result, vision model and set of notes, and
        the answer kept with the image: asking again takes a minute or more,
        and at temperature 0 it would answer the same. Sharpen and Restore
        details on the same result share it.
        """
        stamp = (self.jobs.get(job_id) or {}).get("variants", {}).get(base_name, {}).get("finished", 0)
        asked = json.dumps([base_name, stamp, finder, notes, FIND_THINGS, FIND_NOTES])
        path = self.dir(job_id) / f"seen.{hashlib.sha256(asked.encode()).hexdigest()[:16]}.json"
        try:
            seen = json.loads(path.read_text())
            return str(seen["scene"]), [(tuple(float(v) for v in box), str(what)) for box, what in seen["things"]]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        scene, found = self.lemonade.find_things(base, finder, notes)
        if found:  # an answer with nothing in it may have been cut short; it is asked again next time
            path.write_text(json.dumps({"scene": scene, "things": found}))
        return scene, found

    def _compose(self, job_id: str, name: str, variant: dict, without: int | None = None) -> Image.Image:
        """A details result rebuilt from the plain result and the redraws that are switched on."""
        folder = self.dir(job_id)
        try:
            with Image.open(folder / f"{variant['base']}.png") as result:
                result.load()
            things = variant["things"]
            whole = things[0].get("whole") and things[0]["state"] == "redrawn"
            for index, thing in enumerate(things):
                picked = whole and thing.get("layer") == "whole" and thing.get("pick") != thing.get("auto")
                if (thing["state"] == "redrawn" or picked) and index != without:
                    with Image.open(folder / f"{name}.thing{index}.png") as patch:
                        lay(result, patch, thing["at"])
        except OSError:
            raise UserError("The plain result this was made from is no longer here.", 404) from None
        return result

    def _whole(self, job_id: str, name: str, variant: dict) -> Image.Image | None:
        """The redraw of the whole picture in a sharpening, if it has one that is in use."""
        first = (variant.get("things") or [{}])[0]
        if not first.get("whole") or first.get("state") != "redrawn":
            return None
        try:
            with Image.open(self.dir(job_id) / f"{name}.thing0.png") as under:
                under.load()
        except OSError:
            return None
        return under

    def _redo(self, job_id: str, name: str, variant: dict, index: int) -> None:
        """Redraw one thing of a finished details result again and put the new redraw in its place.

        Redrawing the whole picture again also gives the things drawn with it
        new tries to choose from.
        """
        folder, task, thing = self.dir(job_id), variant["task"], variant["things"][index]
        tries = (variant.get("options") or {}).get("tries") or self.settings.detail_tries
        _, paint, _, soft, enlarge, blur = self._painter(variant)
        stopped = lambda: variant.get("cancel", False) or job_id not in self.jobs
        with Image.open(folder / "input.png") as source:
            source.load()
        with Image.open(folder / f"{variant['base']}.png") as base:
            base.load()
        thing["state"] = "drawing"

        def attempt(number: int) -> None:
            if number < 0:
                return self._stage(task, f"Redrawing {thing['what']} (bringing it to full size)")
            self._stage(task, f"Redrawing {thing['what']}" + (f" (try {number + 1} of {tries})" if tries > 1 else ""),
                        number / tries)

        made: dict = {}
        if thing.get("whole"):
            def stretch(piece: int, pieces: int, number: int) -> None:
                where = f" (part {piece + 1} of {pieces})" if pieces > 1 else ""
                step = "bringing it to full size" if number < 0 else f"try {number + 1} of {tries}" if tries > 1 else ""
                self._stage(task, f"Redrawing the whole picture{where}" + (f" ({step})" if step else ""),
                            (piece * tries + (number if number >= 0 else tries)) / (pieces * tries))

            spots = [{"what": t["what"], "box": t["box"]} for t in variant["things"][1:]]
            under = redraw_whole(base, source, paint, tries, stopped, stretch, soft, enlarge, blur, spots, made)
            patch = None if under is None else (under, (0, 0))
        else:
            with self.composing:
                around = self._compose(job_id, name, variant, without=index)
                under = self._whole(job_id, name, variant)
            patch = redraw_thing(around, base.convert("RGB"), source.convert("RGB"),
                                 {"what": thing["what"], "box": thing["box"]}, paint, tries, stopped, attempt,
                                 soft, enlarge, under, made)
        if patch is None:
            what = "the whole picture" if thing.get("whole") else thing["what"]
            raise UserError(f"The redraw of {what} came back blurrier than the upscale, so nothing changed.")
        self._stage(task, "Saving", 1.0)
        with self.composing:
            patch[0].save(folder / f"{name}.thing{index}.png", "PNG", compress_level=1)
            thing.update(state="redrawn", at=list(patch[1]))
            if thing.get("whole"):
                # The things drawn with it get the new picture's tries; those redrawn close up keep theirs.
                for number, other in enumerate(variant["things"][1:], start=1):
                    if other.get("layer") != "own" and other["state"] not in ("redrawn", "off"):
                        self._keep_tries(job_id, name, number, other, made.get(number - 1) or {}, "whole")
            else:
                self._keep_tries(job_id, name, index, thing, made, "own")
            result = self._compose(job_id, name, variant)
            self._store(job_id, name, result, variant)
            self._thumbs(job_id, name, variant, result, None if thing.get("whole") else index)
        with self.lock:
            variant.pop("task", None)

    # -- answers

    def public(self, job: dict) -> dict:
        return {k: v for k, v in job.items() if k != "bytes"}

    def state(self) -> dict:
        models, problem = self.lemonade.models()
        helpers = self.lemonade.helpers()
        with self.lock:
            jobs = json.loads(json.dumps([self.public(j) for j in
                                          sorted(self.jobs.values(), key=lambda j: -j["created"])]))
            # How much work stands before each thing that is waiting its turn.
            with self.queue.mutex:
                waiting = list(self.queue.queue)
            ahead = int(self.working)
            by_id = {job["id"]: job for job in jobs}
            for job_id, name, redo in waiting:
                variant = by_id.get(job_id, {}).get("variants", {}).get(name)
                doing = variant if redo is None else (variant or {}).get("task")
                if doing and doing.get("state") == "queued":
                    doing["ahead"] = ahead
                    ahead += 1
            return {
                "now": time.time(),
                "models": [{k: m[k] for k in ("name", "label", "blurb")} for m in models],
                "problem": problem,
                "details": {**helpers, "tries": self.settings.detail_tries,
                            "strength": self.settings.detail_strength},
                "jobs": jobs,
                "limits": {"upload_mb": self.settings.max_upload // 2**20,
                           "input_mp": self.settings.max_output_px / 16e6,
                           "keep_hours": self.settings.keep_seconds / 3600},
            }

    def render(self, job_id: str, query: dict) -> tuple[bytes, str, str]:
        """Build a download: one result, or two mixed, at a chosen size and format."""
        job = self.get(job_id)
        first, second = query.get("a", ""), query.get("b", "")
        fmt = query.get("format", "png")
        if fmt not in ("png", "jpeg", "webp"):
            raise UserError("Format must be png, jpeg or webp.")
        try:
            mix = min(1.0, max(0.0, float(query.get("mix", 0))))
            quality = min(100, max(1, int(query.get("quality", 92))))
            factor = float(query.get("scale", 0))
        except ValueError:
            raise UserError("mix, quality and scale must be numbers.") from None
        if mix >= 1:
            first, second, mix = second, "", 0.0
        elif mix <= 0:
            second = ""
        # "original" is the input itself, resampled to the size of the result
        # it is mixed with: a way to tone a result down.
        results = [n for n in (first, second) if n and n != "original"]
        for name in results:
            if job["variants"].get(name, {}).get("state") != "done":
                raise UserError("That result is not ready.", 404)
        if not results:
            raise UserError("Choose a result to download.")
        variant, folder = job["variants"][results[0]], self.dir(job_id)
        size = None
        if factor > 0:
            if factor > variant["scale"]:
                raise UserError(f"This result is {variant['scale']}× the original; it cannot be exported larger.")
            size = (max(1, round(job["input"]["width"] * factor)), max(1, round(job["input"]["height"] * factor)))
        icc_file = folder / "input.icc"
        with self.exports:
            images = []
            for name in filter(None, (first, second)):
                with Image.open(folder / ("input.png" if name == "original" else f"{name}.png")) as im:
                    im.load()
                if name == "original":
                    im = im.resize((variant["width"], variant["height"]), Image.LANCZOS)
                images.append(im)
            data, mime = export(images[0], images[1] if second else None, mix, size, fmt, quality,
                                icc_file.read_bytes() if icc_file.exists() else None)
        label = lambda name: describe(name)["label"].replace(" ", "-")
        tag = f"{label(first)}+{label(second)}-{round(mix * 100)}" if second else label(first)
        times = f"{factor:g}x" if factor > 0 else f"{variant['scale']}x"
        return data, mime, f"{job['name']}_{tag}_{times}.{'jpg' if fmt == 'jpeg' else fmt}"

    def prepare(self, job_id: str, query: dict) -> dict:
        """Build a download and keep it as a file; answers where to fetch it and how large it is."""
        data, mime, filename = self.render(job_id, query)
        self._forget()
        token = secrets.token_hex(8)
        path = self.dir(job_id) / f"export.{token}"
        try:
            path.write_bytes(data)
        except OSError:
            raise UserError("That image is no longer here.", 404) from None
        with self.lock:
            self.downloads[token] = {"job": job_id, "path": path, "mime": mime, "filename": filename,
                                     "made": time.time()}
        return {"url": f"api/jobs/{job_id}/download/{token}", "filename": filename, "bytes": len(data)}

    def download(self, job_id: str, token: str) -> dict:
        with self.lock:
            entry = self.downloads.get(token)
        if not entry or entry["job"] != job_id or not entry["path"].exists():
            raise UserError("That download is no longer here. Ask for it again.", 404)
        return entry


# ----------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "zest"
    timeout = 120  # seconds a connection may sit silent before it is dropped
    jobs: Jobs
    settings: Settings

    def log_message(self, fmt: str, *args) -> None:
        if os.environ.get("ZEST_LOG") == "debug":
            super().log_message(fmt, *args)

    # A reply goes out in pieces of this many bytes. The timeout above is then
    # for a connection that has gone silent, and not for the whole of a large
    # image on a slow line.
    PIECE = 256 * 1024
    begun = False  # whether part of a reply to this request has gone out

    def _head(self, status: int, mime: str, length: int, headers: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(length))
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.begun = True
        self.end_headers()

    def _send(self, status: int, body: bytes, mime: str, headers: dict | None = None) -> None:
        self._head(status, mime, len(body), headers)
        if self.command != "HEAD":
            view = memoryview(body)
            for start in range(0, len(view), self.PIECE):
                self.wfile.write(view[start:start + self.PIECE])

    def _json(self, value, status: int = 200) -> None:
        self._send(status, json.dumps(value).encode(), "application/json", {"Cache-Control": "no-store"})

    def _file(self, path: Path, mime: str, headers: dict | None = None) -> None:
        """Send a file from disk, or the part of it a browser asks for when it resumes."""
        try:
            source = path.open("rb")
        except OSError:
            raise UserError("That image is no longer here.", 404) from None
        with source:
            size = os.fstat(source.fileno()).st_size
            first, last, status = 0, size - 1, 200
            extra = {"Cache-Control": "private, max-age=86400, immutable", "Accept-Ranges": "bytes", **(headers or {})}
            wanted = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", "").strip())
            if wanted and (wanted[1] or wanted[2]) and size:
                if wanted[1]:
                    first = int(wanted[1])
                    last = min(int(wanted[2]), size - 1) if wanted[2] else size - 1
                else:  # the last so many bytes
                    first = max(0, size - int(wanted[2]))
                if first > last:
                    return self._send(416, b"", mime, {"Content-Range": f"bytes */{size}"})
                status, extra["Content-Range"] = 206, f"bytes {first}-{last}/{size}"
            left = last - first + 1
            self._head(status, mime, left, extra)
            if self.command == "HEAD":
                return
            source.seek(first)
            while left > 0:
                piece = source.read(min(self.PIECE, left))
                if not piece:
                    break
                self.wfile.write(piece)
                left -= len(piece)
            if left:  # the file ended early, so the reply is short and nothing may follow it
                self.close_connection = True

    def _look(self, folder: Path, name: str, which: str, kind: str | None) -> None:
        """Send the copy of an image made for the page, or the image itself if it has none."""
        if kind in MIME:
            return self._file(folder / f"{name}.{which}.{kind}", MIME[kind])
        older = folder / f"{name}.view.png"  # how large results were stored before
        return self._file(older if older.exists() else folder / f"{name}.png", "image/png")

    def handle(self) -> None:
        try:
            super().handle()
        except (ConnectionError, TimeoutError):
            pass  # the browser went away; nothing to report

    def _route(self) -> None:
        url = urllib.parse.urlsplit(self.path)
        parts = [urllib.parse.unquote(p) for p in url.path.split("/") if p]
        query = dict(urllib.parse.parse_qsl(url.query))
        method = "GET" if self.command == "HEAD" else self.command

        if method == "GET" and not parts:
            return self._send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8", {
                "Cache-Control": "no-cache",
                "Content-Security-Policy": "default-src 'self'; img-src 'self' blob: data:; "
                                           "style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                                           "frame-ancestors 'self'"})
        if parts[:1] != ["api"]:
            raise UserError("Not found.", 404)
        if method != "GET" and self.headers.get("X-Zest") != "1":
            # A page on another site cannot set this header without a CORS
            # grant, which this server never gives.
            raise UserError("Requests that change something must come from the Zest page.", 403)
        route = parts[1:]

        if method == "GET" and route == ["state"]:
            return self._json(self.jobs.state())
        if method == "POST" and route == ["jobs"]:
            job = self.jobs.create(self._body(), query.get("name", "image"), query.get("models", "auto"))
            return self._json(self.jobs.public(job), 201)
        if len(route) >= 2 and route[0] == "jobs":
            job_id, rest = route[1], route[2:]
            if method == "DELETE" and not rest:
                self.jobs.delete(job_id)
                return self._json({})
            if method == "POST" and rest == ["variants"]:
                self._body()
                return self._json(self.jobs.public(self.jobs.add(job_id, query.get("models", "auto"))))
            if method == "POST" and rest == ["details"]:
                wanted, sent = dict(query), self._body()
                if sent:  # notes on the picture are text of any kind, so they come in the body
                    try:
                        wanted["notes"] = str(json.loads(sent)["notes"])
                    except (ValueError, KeyError, TypeError):
                        raise UserError("Notes are sent as JSON: {\"notes\": \"...\"}.") from None
                return self._json(self.jobs.public(self.jobs.detail(job_id, query.get("base", ""), wanted)))
            if method == "POST" and rest == ["cancel"]:
                self._body()
                return self._json(self.jobs.public(self.jobs.cancel(job_id, query.get("variant", ""))))
            if method == "DELETE" and len(rest) == 2 and rest[0] == "variants":
                return self._json(self.jobs.public(self.jobs.discard(job_id, rest[1])))
            if method == "POST" and rest == ["pick"]:
                self._body()
                try:
                    index, number = int(query.get("index", "")), int(query.get("try", ""))
                except ValueError:
                    raise UserError("Name the thing and the try by number.") from None
                return self._json(self.jobs.public(self.jobs.pick(job_id, query.get("variant", ""), index, number)))
            if method == "GET" and len(rest) == 4 and rest[0] == "try" and MODEL_NAME.match(rest[1]) \
                    and rest[2].isdigit() and rest[3].isdigit():
                self.jobs.get(job_id)
                return self._file(self.jobs.dir(job_id) / f"{rest[1]}.thing{int(rest[2])}.try{int(rest[3])}.jpg",
                                  "image/jpeg")
            if method == "POST" and rest in (["things"], ["redo"]):
                self._body()
                try:
                    numbers = [int(n) for n in query.get("off" if rest == ["things"] else "index", "").split(",") if n]
                except ValueError:
                    raise UserError("Things are named by number.") from None
                if rest == ["things"]:
                    job = self.jobs.switch(job_id, query.get("variant", ""), set(numbers))
                    return self._json(self.jobs.public(job))
                if len(numbers) != 1:
                    raise UserError("Name one thing to redraw.")
                return self._json(self.jobs.public(self.jobs.redo(job_id, query.get("variant", ""), numbers[0])))
            if method == "GET" and rest == ["thumb"]:
                self.jobs.get(job_id)
                return self._file(self.jobs.dir(job_id) / "thumb.png", "image/png")
            if method == "GET" and rest == ["input"]:
                kind = self.jobs.get(job_id)["input"].get("view")
                return self._look(self.jobs.dir(job_id), "input", "view" if kind else "", kind)
            if method == "GET" and len(rest) == 2 and rest[0] == "view" and MODEL_NAME.match(rest[1]):
                variant = self.jobs.get(job_id)["variants"].get(rest[1], {})
                if variant.get("state") != "done":
                    raise UserError("That result is not ready.", 404)
                which = "fit" if query.get("size") == "fit" and variant.get("fit") else "view"
                return self._look(self.jobs.dir(job_id), rest[1], which, variant.get(which))
            attach = lambda filename: {"Cache-Control": "no-store", "Content-Disposition":
                                       f"attachment; filename*=UTF-8''{urllib.parse.quote(filename)}"}
            if method == "GET" and rest == ["export"]:
                data, mime, filename = self.jobs.render(job_id, query)
                return self._send(200, data, mime, attach(filename))
            # The page asks for a download to be built, then has the browser
            # fetch the file itself: straight to disk, at its own pace.
            if method == "POST" and rest == ["export"]:
                self._body()
                return self._json(self.jobs.prepare(job_id, query))
            if method == "GET" and len(rest) == 2 and rest[0] == "download":
                entry = self.jobs.download(job_id, rest[1])
                return self._file(entry["path"], entry["mime"], attach(entry["filename"]))
        raise UserError("Not found.", 404)

    def _body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self.close_connection = True
            raise UserError("The upload has no length.", 411) from None
        if length > self.settings.max_upload:
            # A browser only shows the reply once its upload has been taken, so
            # read the body and throw it away, unless it is absurdly large.
            self.close_connection = True
            left = length if length <= 2**30 else 0
            while left > 0:
                piece = self.rfile.read(min(left, 2**20))
                if not piece:
                    break
                left -= len(piece)
            raise UserError(f"That file is over the {self.settings.max_upload // 2**20} MB upload limit.", 413)
        return self.rfile.read(length)

    def _handle(self) -> None:
        self.begun = False
        try:
            self._route()
        except UserError as error:
            self._fail(str(error), error.status)
        except (ConnectionError, TimeoutError):
            # The browser went away, or stopped taking what was being sent.
            self.close_connection = True
        except Exception as error:
            print(f"zest: {self.command} {self.path}: {error!r}", file=sys.stderr, flush=True)
            self._fail("Something went wrong on the server; its log has the details.", 500)

    def _fail(self, message: str, status: int) -> None:
        if self.begun:
            # Part of a reply has gone out already. An error written after it
            # would be read as more of that reply, so end the connection: the
            # browser then sees the reply was cut short and can ask again.
            self.close_connection = True
            return
        self._json({"error": message}, status)

    do_GET = do_HEAD = do_POST = do_DELETE = _handle


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64


def serve(settings: Settings) -> Server:
    # A decoded image may be as large as the output limit allows.
    Image.MAX_IMAGE_PIXELS = int(max(settings.max_output_px, 64e6))
    Handler.settings = settings
    Handler.jobs = Jobs(settings, Lemonade(settings))
    if ":" in settings.host:
        Server.address_family = socket.AF_INET6
    return Server((settings.host, settings.port), Handler)


def main(argv: list[str]) -> int:
    if argv[:1] in (["-h"], ["--help"]):
        print(__doc__.strip())
        return 0
    if argv[:1] == ["--analyze"] and len(argv) == 2:
        try:
            im, info = read_image(Path(argv[1]).read_bytes(), 1e9)
        except (OSError, UserError) as error:
            print(f"zest: {argv[1]}: {error}", file=sys.stderr)
            return 1
        print(json.dumps(analyze(im, info["jpeg_quality"], info["lossy"]), indent=2))
        return 0
    if argv:
        print("Usage: zest [--analyze FILE]", file=sys.stderr)
        return 2
    settings = Settings()
    try:
        server = serve(settings)
    except OSError as error:
        print(f"zest: cannot listen on {settings.host}:{settings.port} or use {settings.data}: {error}. "
              "Set ZEST_PORT, or ZEST_PORT=off to do without the upscaling page.", file=sys.stderr, flush=True)
        return 78  # a configuration problem: the entrypoint does not retry it
    print(f"zest: upscaling page at http://{settings.host}:{settings.port} (Lemonade at {settings.lemonade}, "
          f"results in {settings.data})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
