#!/usr/bin/env python3
"""Tests for zest, against a stand-in for Lemonade's upscale endpoint.

    python3 tests/test_zest.py

Needs Pillow and NumPy, which the image carries for zest itself.
"""
import base64
import contextlib
import io
import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "zest"))
import zest  # noqa: E402

MODELS = ["RealESRGAN-4xplus-TheNoise", "Remacri-4x-TheNoise", "NMKD-Siax-CX-200k-TheNoise", "LSDIR-4x-TheNoise"]


def photo(width=96, height=64, seed=0) -> Image.Image:
    """A smooth, noiseless picture with some structure in it."""
    y, x = np.mgrid[0:height, 0:width].astype(np.float32)
    rng = np.random.default_rng(seed)
    a, b, c = rng.uniform(0.02, 0.09, 3)
    channels = [127 + 90 * np.sin(x * a + y * b), 127 + 90 * np.cos(x * b - y * c), 127 + 90 * np.sin((x + y) * c)]
    return Image.fromarray(np.stack(channels, -1).astype(np.uint8))


def encoded(im: Image.Image, fmt="PNG", **options) -> bytes:
    buffer = io.BytesIO()
    im.save(buffer, fmt, **options)
    return buffer.getvalue()


def nearest4(im: Image.Image) -> Image.Image:
    return im.resize((im.width * 4, im.height * 4), Image.NEAREST)


class FakeLemonade(BaseHTTPRequestHandler):
    """Lists upscaling models and 'upscales' by repeating each pixel 4x4."""

    calls: list = []
    delay = 0.0
    listed = MODELS

    def log_message(self, *args):
        pass

    def _reply(self, status, value):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    helpers = True
    second_painter = False
    extra: list = []      # more entries for the model list
    varied = False        # redraws come back grainy, different every time
    painted = 0
    two_things = ('[{"left": 300, "top": 200, "right": 500, "bottom": 500, "what": "a small dog"}, '
                  '{"left": 0, "top": 0, "right": 999, "bottom": 999, "what": "a street"}]')
    things = two_things
    verdict = "DAMAGED"  # what the vision model says of each thing shown to it close up
    scene = ""           # what the vision model says the picture shows, when it says
    prompts: list = []
    asked: list = []     # what the vision model was asked when it was shown the whole picture

    def do_GET(self):
        entries = [{"id": name, "labels": ["upscaling", "image"], "checkpoint": f"repo:{name}"} for name in self.listed]
        entries.append({"id": "Chat-Model", "labels": ["chat"], "checkpoint": "repo:chat"})
        if self.helpers:
            entries += [{"id": "Qwen-Huge", "labels": ["chat", "vision"], "checkpoint": "repo:huge", "size": 119.0},
                        {"id": "Qwen-Small", "labels": ["chat", "vision"], "checkpoint": "repo:small", "size": 17.0},
                        {"id": "Other-Vision", "labels": ["chat", "vision"], "checkpoint": "repo:other", "size": 3.0},
                        {"id": "Image-Edit", "labels": ["image", "edit"], "checkpoint": "repo:edit", "size": 16.0}]
            if self.second_painter:
                entries += [{"id": "Qwen-Image-Big", "labels": ["image", "edit"], "checkpoint": "repo:qi", "size": 40.0}]
            entries += self.extra
        entries.append({"id": "pith", "labels": ["upscaling", "image"], "checkpoint": f"repo:{MODELS[0]}"})  # an alias
        self._reply(200, {"data": entries})

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path.endswith("/chat/completions"):
            judging = b"DAMAGED or NATURAL" in raw
            FakeLemonade.calls.append((json.loads(raw)["model"], "judge" if judging else "find"))
            if not judging:
                FakeLemonade.asked.append(json.loads(raw)["messages"][0]["content"][1]["text"])
            found = json.dumps({"scene": self.scene, "things": json.loads(self.things)}) if self.scene else self.things
            answer = self.verdict if judging else f"```json\n{found}\n```"
            return self._reply(200, {"choices": [{"message": {"content": answer}}]})
        if self.path.endswith("/images/edits"):  # "redraws" a close-up as plain white
            fields = dict(re.findall(rb'name="(\w+)"\r\n\r\n([^\r]*)\r\n', raw))
            width, height = map(int, fields[b"size"].split(b"x"))
            FakeLemonade.calls.append((fields[b"model"].decode(), (width, height)))
            FakeLemonade.prompts.append(fields[b"prompt"].decode())
            FakeLemonade.painted += 1
            if self.varied:
                shown = raw[raw.index(b"Content-Type: image/png\r\n\r\n") + 27:raw.rindex(b"\r\n--")]
                drawn = grainy(Image.open(io.BytesIO(shown)).resize((width, height)), 40 + 10 * (FakeLemonade.painted % 3))
            else:
                drawn = Image.new("RGB", (width, height), "white")
            return self._reply(200, {"data": [{"b64_json": base64.b64encode(encoded(drawn)).decode()}]})
        request = json.loads(raw)
        im = Image.open(io.BytesIO(base64.b64decode(request["image"])))
        FakeLemonade.calls.append((request["model"], im.size))
        time.sleep(self.delay)
        if request["model"].startswith("Remacri"):
            return self._reply(500, {"error": {"message": "Upscale failed", "type": "server_error"}})
        self._reply(200, {"data": [{"b64_json": base64.b64encode(encoded(nearest4(im))).decode()}]})


class ReadImage(unittest.TestCase):
    def read(self, data):
        return zest.read_image(data, 1e9)

    def test_exif_rotation_is_applied(self):
        im = photo(96, 64)
        exif = Image.Exif()
        exif[0x0112] = 6  # rotate 90 degrees to display
        out, info = self.read(encoded(im, "JPEG", exif=exif, quality=95))
        self.assertEqual(out.size, (64, 96))
        self.assertEqual(info["format"], "JPEG")

    def test_jpeg_quality_is_estimated(self):
        for quality in (95, 75, 40):
            _, info = self.read(encoded(photo(), "JPEG", quality=quality))
            self.assertAlmostEqual(info["jpeg_quality"], quality, delta=2)

    def test_real_transparency_is_kept_and_opaque_alpha_dropped(self):
        im = photo().convert("RGBA")
        out, info = self.read(encoded(im))
        self.assertEqual((out.mode, info["alpha"]), ("RGB", False))
        im.putalpha(Image.linear_gradient("L").resize(im.size))
        out, info = self.read(encoded(im))
        self.assertEqual((out.mode, info["alpha"]), ("RGBA", True))

    def test_palette_transparency(self):
        im = photo().convert("P", palette=Image.ADAPTIVE, colors=16)
        out, info = self.read(encoded(im, transparency=0))
        self.assertEqual((out.mode, info["alpha"]), ("RGBA", True))

    def test_sixteen_bit_grey_is_scaled_not_clipped(self):
        ramp = np.linspace(0, 65535, 64 * 64).reshape(64, 64).astype(np.uint16)
        out, info = self.read(encoded(Image.fromarray(ramp)))
        values = np.asarray(out.convert("L"))
        self.assertTrue(info["gray"])
        self.assertLess(values.min(), 5)
        self.assertGreater(values.max(), 250)
        self.assertAlmostEqual(float(values.mean()), 127.5, delta=3)

    def test_cmyk_becomes_rgb(self):
        out, _ = self.read(encoded(photo().convert("CMYK"), "JPEG"))
        self.assertEqual(out.mode, "RGB")

    def test_garbage_and_oversize_are_refused_politely(self):
        with self.assertRaises(zest.UserError):
            self.read(b"not an image")
        with self.assertRaises(zest.UserError):
            self.read(encoded(photo())[:200])
        with self.assertRaises(zest.UserError) as caught:
            zest.read_image(encoded(photo(96, 64)), 1000)
        self.assertIn("too large", str(caught.exception))


def grainy(close_up: Image.Image, sigma: float) -> Image.Image:
    """A "redraw" of a close-up: the same picture with fine grain of its own, different every time."""
    return ImageChops.add(close_up.convert("RGB"), Image.merge("RGB", [Image.effect_noise(close_up.size, sigma)] * 3),
                          offset=-128)


def noisy(im: Image.Image, sigma: float, seed=3) -> Image.Image:
    grain = np.random.default_rng(seed).normal(0, sigma, (im.height, im.width, 1))
    return Image.fromarray(np.clip(np.asarray(im) + grain, 0, 255).astype(np.uint8))


def as_jpeg(im: Image.Image, quality: int) -> Image.Image:
    """The pixels of a JPEG, with nothing left to say that they were one."""
    return Image.open(io.BytesIO(encoded(im, "JPEG", quality=quality))).convert("RGB")


class Analyze(unittest.TestCase):
    # Detail for compression to damage, but smooth at the pixel level: not noise.
    _rough = Image.fromarray(np.random.default_rng(9).integers(0, 255, (60, 80, 3), dtype=np.uint8))
    textured = Image.blend(photo(320, 240), _rough.resize((320, 240), Image.BICUBIC), 0.6)

    def test_a_clean_image_is_clean(self):
        result = zest.analyze(photo(256, 256))
        self.assertEqual((result["condition"], result["jpeg_quality"]), ("clean", None), result)

    def test_jpeg_quality_is_recovered_from_pixels_alone(self):
        for quality, condition in ((85, "compressed"), (75, "compressed"), (50, "crushed"), (25, "crushed")):
            result = zest.analyze(as_jpeg(self.textured, quality))
            self.assertEqual(result["condition"], condition, result)
            self.assertAlmostEqual(result["jpeg_quality"], quality, delta=3)

    def test_a_cropped_jpeg_still_shows_its_grid(self):
        result = zest.analyze(as_jpeg(self.textured, 60).crop((3, 5, 300, 230)))
        self.assertEqual(result["condition"], "crushed", result)
        self.assertAlmostEqual(result["jpeg_quality"], 60, delta=3)

    def test_noise_is_not_mistaken_for_compression(self):
        self.assertIsNone(zest.analyze(self.textured)["jpeg_quality"])

    def test_noise_is_measured(self):
        light, strong = zest.analyze(noisy(photo(256, 256), 1.6)), zest.analyze(noisy(photo(256, 256), 6))
        self.assertEqual(light["condition"], "grainy", light)
        self.assertEqual(strong["condition"], "noisy", strong)
        self.assertGreater(strong["noise"], light["noise"] * 2)

    def test_the_file_quality_decides_for_a_real_jpeg(self):
        self.assertEqual(zest.analyze(photo(256, 256), jpeg_quality=60)["condition"], "crushed")
        self.assertEqual(zest.analyze(photo(256, 256), jpeg_quality=92)["condition"], "compressed")
        self.assertEqual(zest.analyze(photo(256, 256), jpeg_quality=99)["condition"], "clean")
        self.assertEqual(zest.analyze(photo(256, 256), lossy=True)["condition"], "compressed")

    def test_lossy_webp_is_told_from_lossless(self):
        _, lossy = zest.read_image(encoded(photo(), "WEBP", quality=80), 1e9)
        _, lossless = zest.read_image(encoded(photo(), "WEBP", lossless=True), 1e9)
        self.assertEqual((lossy["lossy"], lossless["lossy"]), (True, False))

    def test_blur_is_measured_from_the_strongest_edges(self):
        rng = np.random.default_rng(5)
        blocks = np.repeat(np.repeat(rng.integers(40, 220, (30, 40)), 16, axis=0), 16, axis=1).astype(np.uint8)
        sharp = Image.fromarray(np.stack([blocks] * 3, -1))
        self.assertLess(zest.analyze(sharp)["blur"], zest.SOFT)
        for radius in (1.0, 2.0):
            soft = sharp.filter(ImageFilter.GaussianBlur(radius))
            self.assertAlmostEqual(zest.analyze(soft)["blur"], radius, delta=radius * 0.3)
            self.assertAlmostEqual(zest.analyze(noisy(soft, 2))["blur"], radius, delta=radius * 0.4)  # grain or no
        self.assertEqual(zest.analyze(Image.new("RGB", (300, 300), "gray"))["blur"], 0.5)  # no edge to measure

    def test_tiny_images_do_not_crash(self):
        self.assertEqual(zest.analyze(photo(5, 3))["condition"], "clean")


class Recommend(unittest.TestCase):
    def test_each_condition_has_its_model(self):
        models = [zest.describe(name) for name in MODELS]
        picks = {condition: zest.recommend(models, condition).split("-")[0] for condition in zest.CONDITIONS}
        self.assertEqual(picks, {"clean": "LSDIR", "compressed": "NMKD", "crushed": "RealESRGAN",
                                 "grainy": "Remacri", "noisy": "RealESRGAN"})

    def test_falls_back_to_what_is_installed(self):
        models = [zest.describe(name) for name in ("Remacri-4x-TheNoise", "Something-New")]
        self.assertEqual(zest.recommend(models, "clean"), "Remacri-4x-TheNoise")
        self.assertIsNone(zest.recommend([], "clean"))

    def test_the_anime_model_is_never_the_automatic_choice(self):
        models = [zest.describe(name) for name in ("RealESRGAN-x4plus-anime", "RealESRGAN-x4plus")]
        for condition in zest.CONDITIONS:
            self.assertEqual(zest.recommend(models, condition), "RealESRGAN-x4plus")


class Upscale(unittest.TestCase):
    def test_chunks_cover_the_image_and_overlap(self):
        for length in (1, 100, 1536, 2047, 2048, 2049, 3000, 4032, 10000):
            starts = zest.chunk_starts(length, 1536)
            width = min(1536, length) if len(starts) > 1 else length
            self.assertEqual(starts[0], 0)
            self.assertEqual(starts[-1] + width, length)
            for a, b in zip(starts, starts[1:], strict=False):
                self.assertGreaterEqual(a + width - b, zest.OVERLAP, (length, starts))

    def test_chunked_result_matches_whole(self):
        im = photo(300, 210)
        sizes = []

        def call(piece):
            sizes.append(piece.size)
            return nearest4(piece)

        whole = zest.upscale(im, nearest4, 1536)
        steps = []
        stitched = zest.upscale(im, call, 100, lambda done, total: steps.append((done, total)))
        self.assertGreater(len(sizes), 4)
        self.assertTrue(all(w <= 100 and h <= 100 for w, h in sizes))
        self.assertEqual(steps[-1], (len(sizes), len(sizes)))
        self.assertEqual(stitched.size, (1200, 840))
        difference = np.abs(np.asarray(whole).astype(int) - np.asarray(stitched).astype(int)).max()
        self.assertLessEqual(difference, 1)  # only rounding in the cross-fade

    def test_seams_are_cross_faded(self):
        im = Image.new("RGB", (200, 60), "gray")
        shades = iter((0, 255))
        out = zest.upscale(im, lambda piece: Image.new("RGB", (piece.width * 4, piece.height * 4), (next(shades),) * 3), 120)
        row = np.asarray(out)[100, :, 0].astype(int)
        self.assertEqual((row[0], row[-1]), (0, 255))
        self.assertGreater(len(set(row)), 50)  # a ramp, not a step
        self.assertTrue((np.diff(row) >= 0).all())

    def test_transparency_is_carried_through(self):
        im = photo(40, 30).convert("RGBA")
        im.putalpha(Image.linear_gradient("L").resize(im.size))
        seen = []
        out = zest.upscale(im, lambda piece: seen.append(piece.mode) or nearest4(piece), 1536)
        self.assertEqual(seen, ["RGB"])
        self.assertEqual((out.mode, out.size), ("RGBA", (160, 120)))
        self.assertLess(out.getchannel("A").getextrema()[0], 10)

    def test_cancelling_stops_between_chunks(self):
        calls = []
        with self.assertRaises(zest.UserError):
            zest.upscale(photo(300, 100), lambda piece: calls.append(1) or nearest4(piece), 100,
                         cancelled=lambda: len(calls) >= 2)
        self.assertEqual(len(calls), 2)

    def test_a_wrong_sized_reply_is_an_error(self):
        with self.assertRaises(zest.UserError):
            zest.upscale(photo(300, 100), lambda piece: Image.new("RGB", (piece.width * 4, piece.height * 2)), 100)


class Export(unittest.TestCase):
    def test_formats_sizes_and_mixing(self):
        black, white = Image.new("RGB", (64, 48), "black"), Image.new("RGB", (64, 48), "white")
        data, mime = zest.export(black, white, 0.25, (32, 24), "png", 90, None)
        out = Image.open(io.BytesIO(data))
        self.assertEqual((mime, out.size), ("image/png", (32, 24)))
        self.assertAlmostEqual(out.getpixel((5, 5))[0], 64, delta=1)
        for fmt, mime in (("jpeg", "image/jpeg"), ("webp", "image/webp")):
            data, got = zest.export(black, None, 0, None, fmt, 80, None)
            self.assertEqual(got, mime)
            self.assertEqual(Image.open(io.BytesIO(data)).size, (64, 48))

    def test_jpeg_flattens_transparency_onto_white(self):
        clear = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
        data, _ = zest.export(clear, None, 0, None, "jpeg", 95, None)
        self.assertGreater(Image.open(io.BytesIO(data)).getpixel((8, 8))[0], 250)

    def test_mixing_different_sizes_is_refused(self):
        with self.assertRaises(zest.UserError):
            zest.export(Image.new("RGB", (8, 8)), Image.new("RGB", (9, 9)), 0.5, None, "png", 90, None)


class EndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeLemonade)
        threading.Thread(target=cls.fake.serve_forever, daemon=True).start()
        cls.folder = tempfile.TemporaryDirectory()
        os.environ.update(ZEST_HOST="127.0.0.1", ZEST_PORT="0", ZEST_DATA=cls.folder.name, ZEST_CHUNK_PX="64",
                          ZEST_MAX_UPLOAD_MB="1", ZEST_MAX_OUTPUT_MP="8",
                          ZEST_LEMONADE_URL=f"http://127.0.0.1:{cls.fake.server_address[1]}")
        cls.settings = zest.Settings()
        cls.server = zest.serve(cls.settings)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        for server in (cls.server, cls.fake):
            server.shutdown()
            server.server_close()
        cls.folder.cleanup()

    def call(self, method, path, body=None, header=True, headers=None):
        request = urllib.request.Request(self.base + path, data=body, method=method,
                                         headers={**({"X-Zest": "1"} if header else {}), **(headers or {})})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, response.read(), response.headers
        except urllib.error.HTTPError as error:
            return error.code, error.read(), error.headers

    def json(self, method, path, body=None, **kw):
        status, data, _ = self.call(method, path, body, **kw)
        return status, json.loads(data)

    def wait(self, job_id):
        for _ in range(400):
            job = next(j for j in self.json("GET", "/api/state")[1]["jobs"] if j["id"] == job_id)
            if not any(v["state"] in ("queued", "running") or v.get("task", {}).get("state") in ("queued", "running")
                       for v in job["variants"].values()):
                return job
            time.sleep(0.02)
        self.fail("the job never finished")

    def test_page_and_state(self):
        status, body, headers = self.call("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"<title>Zest</title>", body)
        self.assertIn("Content-Security-Policy", headers)
        status, state = self.json("GET", "/api/state")
        self.assertEqual([m["name"] for m in state["models"]], MODELS)  # no chat model, no alias
        self.assertEqual(state["problem"], "")

    def test_the_page_script_only_names_elements_the_page_has(self):
        page = (Path(zest.__file__).parent / "index.html").read_text()
        named = set(re.findall(r'\$\("([A-Za-z]+)"\)', page)) | {"mode" + m for m in ("slider", "side", "blend")}
        there = set(re.findall(r'\bid="([A-Za-z]+)"', page))
        self.assertGreater(len(named), 40)
        self.assertEqual(named - there, set())

    def test_a_clean_image_goes_to_lsdir_and_can_be_exported(self):
        FakeLemonade.calls.clear()
        im = photo(150, 100, seed=4)
        status, job = self.json("POST", "/api/jobs?name=holiday%20snap.png&models=auto", encoded(im))
        self.assertEqual(status, 201)
        self.assertEqual((job["analysis"]["condition"], job["recommended"]), ("clean", "LSDIR-4x-TheNoise"))
        job = self.wait(job["id"])
        variant = job["variants"]["LSDIR-4x-TheNoise"]
        self.assertEqual((variant["state"], variant["width"], variant["height"], variant["scale"]), ("done", 600, 400, 4))
        self.assertGreater(len(FakeLemonade.calls), 1)  # chunked at 64 px
        self.assertTrue(all(model == "LSDIR-4x-TheNoise" for model, _ in FakeLemonade.calls))

        status, body, _ = self.call("GET", f"/api/jobs/{job['id']}/export?a=LSDIR-4x-TheNoise")
        result = Image.open(io.BytesIO(body))
        self.assertEqual((status, result.format, result.size), (200, "PNG", (600, 400)))
        difference = np.abs(np.asarray(result).astype(int) - np.asarray(nearest4(im)).astype(int)).max()
        self.assertLessEqual(difference, 1)

        # The page is shown a compact copy that is close, not exact.
        status, body, headers = self.call("GET", f"/api/jobs/{job['id']}/view/LSDIR-4x-TheNoise")
        shown = Image.open(io.BytesIO(body))
        self.assertEqual((status, shown.format, shown.size, headers["Content-Type"]),
                         (200, "JPEG", (600, 400), "image/jpeg"))
        self.assertLess(np.abs(np.asarray(shown).astype(int) - np.asarray(result).astype(int)).mean(), 2)
        self.assertNotIn("fit", variant)

        status, body, headers = self.call("GET", f"/api/jobs/{job['id']}/export?a=LSDIR-4x-TheNoise&scale=2&format=jpeg")
        self.assertEqual((status, Image.open(io.BytesIO(body)).size), (200, (300, 200)))
        self.assertIn("holiday%20snap_LSDIR_2x.jpg", headers["Content-Disposition"])
        status, body, headers = self.call(
            "GET", f"/api/jobs/{job['id']}/export?a=original&b=LSDIR-4x-TheNoise&mix=0.5&format=webp")
        self.assertEqual((status, Image.open(io.BytesIO(body)).size), (200, (600, 400)))
        self.assertEqual(self.call("GET", f"/api/jobs/{job['id']}/export?a=LSDIR-4x-TheNoise&scale=8")[0], 400)
        self.assertEqual(self.call("GET", f"/api/jobs/{job['id']}/export?a=original")[0], 400)
        self.assertEqual(self.call("GET", f"/api/jobs/{job['id']}/thumb")[0], 200)
        self.assertEqual(self.call("GET", f"/api/jobs/{job['id']}/input")[0], 200)

    def test_a_damaged_jpeg_goes_to_real_esrgan(self):
        status, job = self.json("POST", "/api/jobs?name=meme.jpg", encoded(photo(150, 100), "JPEG", quality=30))
        self.assertEqual((job["analysis"]["condition"], job["recommended"]), ("crushed", "RealESRGAN-4xplus-TheNoise"))
        self.assertEqual(list(self.wait(job["id"])["variants"]), ["RealESRGAN-4xplus-TheNoise"])

    def test_more_models_can_be_added_and_one_failing_spares_the_rest(self):
        _, job = self.json("POST", "/api/jobs?models=LSDIR-4x-TheNoise", encoded(photo(40, 40)))
        self.wait(job["id"])
        status, job = self.json("POST", f"/api/jobs/{job['id']}/variants?models=all")
        self.assertEqual(set(job["variants"]), set(MODELS))
        job = self.wait(job["id"])
        states = {name.split("-")[0]: v["state"] for name, v in job["variants"].items()}
        self.assertEqual(states, {"RealESRGAN": "done", "Remacri": "error", "NMKD": "done", "LSDIR": "done"})
        self.assertIn("Upscale failed", job["variants"]["Remacri-4x-TheNoise"]["error"])
        mixed = f"/api/jobs/{job['id']}/export?a=LSDIR-4x-TheNoise&b=NMKD-Siax-CX-200k-TheNoise&mix=0.3"
        self.assertEqual(self.call("GET", mixed)[0], 200)
        self.assertEqual(self.call("GET", f"/api/jobs/{job['id']}/view/Remacri-4x-TheNoise")[0], 404)
        self.assertEqual(self.json("POST", f"/api/jobs/{job['id']}/variants?models=Nope")[0], 400)

    def test_a_large_result_also_gets_a_quick_copy(self):
        limits = self.settings.chunk, self.settings.max_output_px
        self.settings.chunk, self.settings.max_output_px = 4096, 20e6
        try:
            _, job = self.json("POST", "/api/jobs?models=LSDIR-4x-TheNoise&name=big",
                               encoded(photo(1100, 1000), "JPEG"))
            self.assertEqual(job["input"]["view"], "jpg")  # nothing has run yet, but the input is ready to show
            variant = self.wait(job["id"])["variants"]["LSDIR-4x-TheNoise"]
        finally:
            self.settings.chunk, self.settings.max_output_px = limits
        self.assertEqual((variant["width"], variant["height"], variant["view"], variant["fit"]),
                         (4400, 4000, "jpg", "jpg"))
        sizes = {}
        for which in ("", "?size=fit"):
            status, body, _ = self.call("GET", f"/api/jobs/{job['id']}/view/LSDIR-4x-TheNoise{which}")
            sizes[which] = (status, Image.open(io.BytesIO(body)).size, len(body))
        self.assertEqual(sizes[""][:2], (200, (4400, 4000)))
        self.assertEqual(sizes["?size=fit"][1][0], variant["fit_width"])
        self.assertLessEqual(sizes["?size=fit"][1][0] * sizes["?size=fit"][1][1], zest.FIT_PX)
        self.assertLess(sizes["?size=fit"][2], sizes[""][2] / 2)
        status, body, _ = self.call("GET", f"/api/jobs/{job['id']}/input")
        self.assertEqual((status, Image.open(io.BytesIO(body)).format), (200, "JPEG"))

    def test_results_stored_before_compact_copies_still_show(self):
        _, job = self.json("POST", "/api/jobs?models=LSDIR-4x-TheNoise", encoded(photo(40, 40)))
        self.wait(job["id"])
        stored = self.server.RequestHandlerClass.jobs.jobs[job["id"]]["variants"]["LSDIR-4x-TheNoise"]
        del stored["view"]
        status, body, _ = self.call("GET", f"/api/jobs/{job['id']}/view/LSDIR-4x-TheNoise?size=fit")
        self.assertEqual((status, Image.open(io.BytesIO(body)).format), (200, "PNG"))

    def test_a_new_upload_is_not_pruned_as_a_stray(self):
        jobs = self.server.RequestHandlerClass.jobs
        real, seen = jobs.dir, []

        def dir_then_prune(job_id):  # a result finishing elsewhere at the worst moment
            folder = real(job_id)
            if job_id not in seen:
                seen.append(job_id)
                threading.Timer(0.01, jobs.prune).start()
                time.sleep(0.05)
            return folder

        jobs.dir = dir_then_prune
        try:
            status, job = self.json("POST", "/api/jobs?models=LSDIR-4x-TheNoise", encoded(photo(40, 40)))
        finally:
            jobs.dir = real
        self.assertEqual(status, 201)
        self.assertEqual(self.wait(job["id"])["variants"]["LSDIR-4x-TheNoise"]["state"], "done")

    def test_details_are_found_redrawn_and_blended_in(self):
        FakeLemonade.calls.clear()
        FakeLemonade.prompts.clear()
        self.assertEqual(self.json("GET", "/api/state")[1]["details"],
                         {"finder": "Qwen-Small", "painter": "Image-Edit", "painters": ["Image-Edit"],
                          "problem": "", "tries": 3, "strength": "normal"})
        dark = Image.new("RGB", (200, 200), (20, 20, 20))
        _, job = self.json("POST", "/api/jobs?models=LSDIR-4x-TheNoise.details&name=street", encoded(dark))
        self.assertEqual(list(job["variants"]), ["LSDIR-4x-TheNoise", "LSDIR-4x-TheNoise.details"])
        variant = self.wait(job["id"])["variants"]["LSDIR-4x-TheNoise.details"]
        # The thing covering the whole image was large enough to have upscaled well.
        self.assertEqual((variant["state"], variant["details"], variant["width"]),
                         ("done", {"redrawn": ["a small dog"], "left": []}, 800), variant)
        self.assertNotIn("stage", variant)
        self.assertEqual(FakeLemonade.calls.count(("Qwen-Small", "find")), 1)
        self.assertEqual(FakeLemonade.calls.count(("Qwen-Small", "judge")), 1)  # the street was too large to ask about
        self.assertIn(("Image-Edit", (768, 768)), FakeLemonade.calls)
        self.assertEqual(len(FakeLemonade.prompts), self.settings.detail_tries)  # it is drawn a few times over
        self.assertEqual(self.settings.detail_tries, 3)
        self.assertIn("close-up of a small dog", FakeLemonade.prompts[0])
        _, body, headers = self.call("GET", f"/api/jobs/{job['id']}/export?a=LSDIR-4x-TheNoise.details")
        out = np.asarray(Image.open(io.BytesIO(body)).convert("L")).astype(int)
        self.assertIn("street_LSDIR-%2B-details_4x.png", headers["Content-Disposition"])
        # The dog's box is x 240-400, y 160-400 of 800. The redrawn close-up
        # is white, but takes the broad tone of the dark original, so only its
        # detail could show: the image stays dark, and away from the dog it is
        # untouched.
        self.assertLess(out[280, 320], 60)
        self.assertEqual(int(np.abs(out[520:, :] - 20).max()), 0)
        self.assertEqual(int(np.abs(out[:, 520:] - 20).max()), 0)

    def details(self, job_id, **options):
        _, job = self.json("POST", f"/api/jobs/{job_id}/details?" + urllib.parse.urlencode(options))
        name = list(job["variants"])[-1]
        return name, self.wait(job_id)["variants"][name]

    def test_a_download_is_built_once_then_fetched_as_a_file_that_can_be_resumed(self):
        _, job = self.json("POST", "/api/jobs?name=holiday%20snap.png", encoded(photo(150, 100)))
        self.wait(job["id"])
        export = f"/api/jobs/{job['id']}/export?a=LSDIR-4x-TheNoise&format=jpeg&quality=95"
        whole = self.call("GET", export)[1]
        self.assertEqual(self.call("POST", export, b"", header=False)[0], 403)
        status, made = self.json("POST", export, b"")
        self.assertEqual((status, made["filename"], made["bytes"]), (200, "holiday snap_LSDIR_4x.jpg", len(whole)))

        status, body, headers = self.call("GET", "/" + made["url"])
        self.assertEqual((status, body, headers["Content-Type"]), (200, whole, "image/jpeg"))
        self.assertIn("holiday%20snap_LSDIR_4x.jpg", headers["Content-Disposition"])
        self.assertEqual(headers["Accept-Ranges"], "bytes")
        # A browser picks a dropped download up again by asking for the rest.
        status, body, headers = self.call("GET", "/" + made["url"], headers={"Range": "bytes=100-"})
        self.assertEqual((status, body, headers["Content-Range"]),
                         (206, whole[100:], f"bytes 100-{len(whole) - 1}/{len(whole)}"))
        status, body, _ = self.call("GET", "/" + made["url"], headers={"Range": "bytes=10-19"})
        self.assertEqual((status, body), (206, whole[10:20]))
        self.assertEqual(self.call("GET", "/" + made["url"], headers={"Range": "bytes=-7"})[1], whole[-7:])
        status, _, headers = self.call("GET", "/" + made["url"], headers={"Range": f"bytes={len(whole)}-"})
        self.assertEqual((status, headers["Content-Range"]), (416, f"bytes */{len(whole)}"))

        # It is not a result, is not counted against the space results may use, and goes with its image.
        self.assertEqual(self.call("GET", f"/api/jobs/{job['id']}/download/0000000000000000")[0], 404)
        _, other = self.json("POST", "/api/jobs?name=other.png", encoded(photo(40, 40, seed=5)))
        self.wait(other["id"])
        self.assertEqual(self.call("GET", f"/api/jobs/{other['id']}/download/{made['url'].rsplit('/', 1)[1]}")[0], 404)
        self.call("DELETE", f"/api/jobs/{job['id']}")
        self.assertEqual(self.call("GET", "/" + made["url"])[0], 404)

    def test_a_large_reply_reaches_a_slow_reader_whole(self):
        """The time limit is for a connection gone silent, not for all of a large image on a slow line."""
        _, job = self.json("POST", "/api/jobs?name=big.png", encoded(photo(40, 40, seed=9)))
        self.wait(job["id"])
        view = Path(self.folder.name) / job["id"] / "LSDIR-4x-TheNoise.view.jpg"
        large = np.random.default_rng(1).integers(0, 256, 12 * 2**20, dtype=np.uint8).tobytes()
        view.write_bytes(large)
        before = zest.Handler.timeout
        zest.Handler.timeout = 1.0
        try:
            reader = socket.socket()
            reader.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
            reader.settimeout(10)
            reader.connect(self.server.server_address)
            reader.sendall(f"GET /api/jobs/{job['id']}/view/LSDIR-4x-TheNoise HTTP/1.1\r\nHost: x\r\n"
                           "Connection: close\r\n\r\n".encode())
            got, began = b"", time.time()
            while True:  # about 4 MB a second: three times the limit in all
                piece = reader.recv(200_000)
                if not piece:
                    break
                got += piece
                time.sleep(0.05)
            reader.close()
        finally:
            zest.Handler.timeout = before
        taken = time.time() - began
        head, _, body = got.partition(b"\r\n\r\n")
        self.assertIn(f"Content-Length: {len(large)}".encode(), head)
        self.assertEqual(len(body), len(large))
        self.assertEqual(body, large)
        self.assertGreater(taken, 2.0)  # or this showed nothing: it has to outlast the limit

    def exported(self, job_id, name):
        return self.call("GET", f"/api/jobs/{job_id}/export?a={name}")[1]

    def test_each_run_is_kept_under_its_own_name_with_its_options(self):
        FakeLemonade.calls.clear()
        _, job = self.json("POST", "/api/jobs?models=LSDIR-4x-TheNoise", encoded(Image.new("RGB", (200, 200), "gray")))
        self.wait(job["id"])
        first, one = self.details(job["id"], base="LSDIR-4x-TheNoise", scope="all", tries=2)
        second, two = self.details(job["id"], base="LSDIR-4x-TheNoise")
        self.assertEqual((first, second), ("LSDIR-4x-TheNoise.details", "LSDIR-4x-TheNoise.details.2"))
        self.assertEqual(zest.describe(second)["label"], "LSDIR + details 2")
        self.assertEqual((zest.detail_base(second), zest.detail_base("LSDIR-4x-TheNoise")), ("LSDIR-4x-TheNoise", None))
        self.assertEqual(one["options"], {"scope": "all", "tries": 2, "painter": "Image-Edit", "finder": "Qwen-Small",
                                          "strength": "normal"})
        self.assertEqual((two["options"]["scope"], two["options"]["tries"], two["base"]), ("wrong", 3, "LSDIR-4x-TheNoise"))
        # Asked to redraw everything, it never asks whether a thing went wrong.
        self.assertEqual(FakeLemonade.calls.count(("Qwen-Small", "judge")), 1)
        self.assertEqual(FakeLemonade.calls.count(("Image-Edit", (768, 768))), 2 + 3)
        # Each thing is listed with where it is and what became of it.
        self.assertEqual([(t["what"], t["box"], t["state"]) for t in one["things"]],
                         [("a small dog", [0.3, 0.2, 0.5, 0.5], "redrawn")])
        for bad in ("scope=some", "painter=Nobody", "tries=lots", "base=Nobody", "strength=wild"):
            status, reply = self.json("POST", f"/api/jobs/{job['id']}/details?base=LSDIR-4x-TheNoise&{bad}")
            self.assertEqual(status, 400, reply)

    def test_qwen_image_is_the_painter_of_choice_and_another_can_be_asked_for(self):
        FakeLemonade.second_painter = True
        self.server.RequestHandlerClass.jobs.lemonade._models = (0.0, [], "")  # forget the list it remembers for 10 s
        try:
            helpers = self.json("GET", "/api/state")[1]["details"]
            self.assertEqual((helpers["painter"], helpers["painters"]), ("Qwen-Image-Big", ["Qwen-Image-Big", "Image-Edit"]))
            _, job = self.json("POST", "/api/jobs?models=LSDIR-4x-TheNoise", encoded(photo(200, 200)))
            self.wait(job["id"])
            FakeLemonade.calls.clear()
            _, variant = self.details(job["id"], base="LSDIR-4x-TheNoise", tries=1, painter="Image-Edit")
            self.assertEqual(variant["options"]["painter"], "Image-Edit")
            self.assertIn(("Image-Edit", (768, 768)), FakeLemonade.calls)
            self.assertNotIn(("Qwen-Image-Big", (768, 768)), FakeLemonade.calls)
        finally:
            FakeLemonade.second_painter = False
            self.server.RequestHandlerClass.jobs.lemonade._models = (0.0, [], "")

    def test_sharpen_is_a_result_of_its_own_that_redraws_the_whole_picture(self):
        FakeLemonade.calls.clear()
        _, job = self.json("POST", "/api/jobs?models=LSDIR-4x-TheNoise", encoded(Image.new("RGB", (400, 400), "gray")))
        job = self.wait(job["id"])
        self.assertEqual(job["analysis"]["blur"], 0.5)
        plain = self.exported(job["id"], "LSDIR-4x-TheNoise")
        FakeLemonade.calls.clear()
        FakeLemonade.prompts.clear()
        FakeLemonade.things = FakeLemonade.two_things[:-1] + ', {"left": 400, "top": 400, "right": 450, "bottom": 450, "what": "a face"}]'
        try:
            name, variant = self.details(job["id"], base="LSDIR-4x-TheNoise", scope="sharp", tries=2)
            self.assertEqual((name, zest.describe(name)["label"], zest.detail_base(name)),
                             ("LSDIR-4x-TheNoise.sharp", "LSDIR + sharpen", "LSDIR-4x-TheNoise"))
            self.assertEqual(variant["options"], {"scope": "sharp", "tries": 2, "painter": "Image-Edit",
                                                  "finder": "Qwen-Small", "blur": 0.5, "strength": "normal"})
            # The whole picture is redrawn first, at 1024 pixels, and the try
            # that is kept is enlarged. The street and the dog had pixels
            # enough in that, so only the face is looked at again, and
            # redrawn close up as it looks wrong.
            self.assertEqual([(t["what"], t["state"], t.get("whole", False)) for t in variant["things"]],
                             [("The whole picture", "redrawn", True), ("a street", "part", False),
                              ("a small dog", "part", False), ("a face", "redrawn", False)])
            calls = FakeLemonade.calls
            self.assertEqual(calls[1:], [("Image-Edit", (1024, 1024))] * 2 + [("LSDIR-4x-TheNoise", (1024, 1024)),
                                                                             ("Qwen-Small", "judge")]
                             + [("Image-Edit", (768, 768))] * 2)
            self.assertIn("This photograph was enlarged", FakeLemonade.prompts[0])
            self.assertIn("close-up of a face", FakeLemonade.prompts[-1])
            self.assertEqual(variant["details"], {"redrawn": ["The whole picture", "a face"],
                                                  "left": ["a street", "a small dog"]})
            # Its redraws switch off like any others, the whole picture's too, and a second run has its own name.
            _, job = self.json("POST", f"/api/jobs/{job['id']}/things?variant={name}&off=0,3")
            self.assertEqual([t["state"] for t in job["variants"][name]["things"]], ["off", "part", "part", "off"])
            self.assertEqual(self.exported(job["id"], name), plain)
            _, job = self.json("POST", f"/api/jobs/{job['id']}/things?variant={name}&off=")
            # What still looks right after the whole picture was redrawn is not redrawn again.
            FakeLemonade.verdict = "NATURAL"
            FakeLemonade.calls.clear()
            _, again = self.details(job["id"], base="LSDIR-4x-TheNoise", scope="sharp", tries=1)
            self.assertEqual([t["state"] for t in again["things"]], ["redrawn", "part", "part", "left"])
            self.assertEqual([call for call in FakeLemonade.calls if call[0] == "Image-Edit"], [("Image-Edit", (1024, 1024))])
        finally:
            FakeLemonade.things, FakeLemonade.verdict = FakeLemonade.two_things, "DAMAGED"
        # The whole picture can be redrawn again like any thing, and so can a thing on top of it.
        FakeLemonade.calls.clear()
        status, job = self.json("POST", f"/api/jobs/{job['id']}/redo?variant={name}&index=0")
        after = self.wait(job["id"])["variants"][name]
        self.assertEqual((status, after["things"][0]["state"], "task" in after), (200, "redrawn", False))
        self.assertEqual(FakeLemonade.calls, [("Image-Edit", (1024, 1024))] * 2 + [("LSDIR-4x-TheNoise", (1024, 1024))])
        FakeLemonade.calls.clear()
        self.json("POST", f"/api/jobs/{job['id']}/redo?variant={name}&index=2")   # the dog, though it was drawn well
        self.assertEqual(self.wait(job["id"])["variants"][name]["things"][2]["state"], "redrawn")
        self.assertEqual(FakeLemonade.calls, [("Image-Edit", (768, 768))] * 2)
        _, job = self.json("POST", f"/api/jobs/{job['id']}/variants?models=LSDIR-4x-TheNoise.sharp.2")
        self.assertEqual(self.wait(job["id"])["variants"]["LSDIR-4x-TheNoise.sharp.2"]["options"]["scope"], "sharp")

    def test_notes_reach_the_finder_and_what_it_makes_of_the_picture_reaches_the_whole_redraw(self):
        FakeLemonade.scene = "A dog on a street in Lisbon in 1975"
        try:
            _, job = self.json("POST", "/api/jobs?models=LSDIR-4x-TheNoise", encoded(photo(200, 200)))
            self.wait(job["id"])
            FakeLemonade.asked.clear()
            FakeLemonade.prompts.clear()
            sent = json.dumps({"notes": 'The dog is a "podengo".\nTaken in Lisbon.'}).encode()
            _, job = self.json("POST", f"/api/jobs/{job['id']}/details?base=LSDIR-4x-TheNoise&tries=1", sent)
            name = list(job["variants"])[-1]
            self.assertEqual(job["notes"], "The dog is a 'podengo'. Taken in Lisbon.")       # kept with the picture
            variant = self.wait(job["id"])["variants"][name]
            self.assertEqual((variant["options"]["notes"], variant["scene"]),
                             ("The dog is a 'podengo'. Taken in Lisbon.", "A dog on a street in Lisbon in 1975."))
            self.assertIn("says this about it, and it is to be taken as true: \"The dog is a 'podengo'. Taken in Lisbon.\"",
                          FakeLemonade.asked[0])
            # A close-up is told what the thing is, as the vision model described it, and not the scene.
            self.assertIn("close-up of a small dog", FakeLemonade.prompts[0])
            self.assertNotIn("Lisbon", FakeLemonade.prompts[0])
            # The redraw of the whole picture is told the scene, first time and when it is redrawn again.
            # A run without notes asks without them.
            FakeLemonade.prompts.clear()
            FakeLemonade.asked.clear()
            sharp, variant = self.details(job["id"], base="LSDIR-4x-TheNoise", scope="sharp", tries=1)
            self.assertIn("It shows: A dog on a street in Lisbon in 1975. Re-photograph", FakeLemonade.prompts[0])
            self.assertEqual(len(FakeLemonade.asked), 1)
            self.assertNotIn("says this about it", FakeLemonade.asked[0])
            FakeLemonade.prompts.clear()
            self.json("POST", f"/api/jobs/{job['id']}/redo?variant={sharp}&index=0")
            self.wait(job["id"])
            self.assertIn("It shows: A dog on a street in Lisbon in 1975.", FakeLemonade.prompts[0])
            # The vision model is asked once for each result and set of notes: another run with the
            # same notes, of either kind, goes by its answer. Empty notes clear those kept with the picture.
            FakeLemonade.asked.clear()
            _, job = self.json("POST", f"/api/jobs/{job['id']}/details?base=LSDIR-4x-TheNoise&tries=1", b'{"notes": ""}')
            other = list(job["variants"])[-1]
            self.assertEqual(job["notes"], "")
            done = self.wait(job["id"])["variants"][other]
            self.assertNotIn("notes", done["options"])
            self.assertEqual((FakeLemonade.asked, done["scene"]), ([], "A dog on a street in Lisbon in 1975."))
            self.assertEqual([t["what"] for t in done["things"]], ["a small dog"])
            for bad in (b"notes", b'["notes"]', b'{"note": "x"}'):
                self.assertEqual(self.json("POST", f"/api/jobs/{job['id']}/details?base=LSDIR-4x-TheNoise", bad)[0], 400)
        finally:
            FakeLemonade.scene = ""

    def forget_models(self):
        self.server.RequestHandlerClass.jobs.lemonade._models = (0.0, [], "")  # the list is remembered for 10 s

    def test_the_vision_model_is_the_one_that_answers_soonest(self):
        qwen = lambda name, recipe, size, checkpoint="repo:qwen27": {
            "id": name, "labels": ["chat", "vision"], "checkpoint": checkpoint, "recipe": recipe, "size": size}
        FakeLemonade.extra = [qwen("qwen-27b-FLM", "flm", 16.8, "flm:qwen27"), qwen("Qwen-27B-GGUF", "llamacpp", 17.3),
                              qwen("Qwen-27B-Gufo", "gufo", 18.4), qwen("lemon", "gufo", 18.4)]
        self.forget_models()
        try:
            # Gufo over llama.cpp over the NPU, though the same weights served two ways share a checkpoint
            # and the NPU's copy is the smallest. Qwen-Small lists no recipe, so it ranks after llama.cpp.
            self.assertEqual(self.json("GET", "/api/state")[1]["details"]["finder"], "Qwen-27B-Gufo")
            FakeLemonade.extra = FakeLemonade.extra[:2]
            self.forget_models()
            self.assertEqual(self.json("GET", "/api/state")[1]["details"]["finder"], "Qwen-27B-GGUF")
            FakeLemonade.extra = FakeLemonade.extra[:1]
            self.forget_models()
            self.assertEqual(self.json("GET", "/api/state")[1]["details"]["finder"], "Qwen-Small")
        finally:
            FakeLemonade.extra = []
            self.forget_models()

    def test_another_try_of_a_thing_can_be_chosen(self):
        FakeLemonade.varied = True
        try:
            _, job = self.json("POST", "/api/jobs?models=LSDIR-4x-TheNoise", encoded(photo(200, 200)))
            self.wait(job["id"])
            name, variant = self.details(job["id"], base="LSDIR-4x-TheNoise", tries=3)
        finally:
            FakeLemonade.varied = False
        thing = variant["things"][0]
        self.assertEqual((thing["state"], thing["tries"], thing["layer"], thing["pick"]), ("redrawn", 3, "own", thing["auto"]))
        redrawn = self.exported(job["id"], name)
        status, body, headers = self.call("GET", f"/api/jobs/{job['id']}/try/{name}/0/{thing['auto']}")
        self.assertEqual((status, headers["Content-Type"], Image.open(io.BytesIO(body)).size), (200, "image/jpeg", (80, 80)))
        self.assertEqual(self.call("GET", f"/api/jobs/{job['id']}/try/{name}/0/7")[0], 404)
        other = (thing["auto"] + 1) % 3
        # Choosing another puts it in, and switches a redraw that was off back on.
        self.json("POST", f"/api/jobs/{job['id']}/things?variant={name}&off=0")
        status, job = self.json("POST", f"/api/jobs/{job['id']}/pick?variant={name}&index=0&try={other}")
        after = job["variants"][name]
        self.assertEqual((status, after["things"][0]["pick"], after["things"][0]["state"]), (200, other, "redrawn"))
        self.assertGreater(after["finished"], variant["finished"])
        self.assertNotEqual(self.exported(job["id"], name), redrawn)
        _, job = self.json("POST", f"/api/jobs/{job['id']}/pick?variant={name}&index=0&try={thing['auto']}")
        self.assertEqual(self.exported(job["id"], name), redrawn)              # exactly as it was made
        for bad in ("index=0&try=3", "index=5&try=0", "index=0&try=x"):
            self.assertIn(self.json("POST", f"/api/jobs/{job['id']}/pick?variant={name}&{bad}")[0], (400, 404))
        # They go with the result.
        folder = Path(self.folder.name) / job["id"]
        self.assertEqual(len(list(folder.glob(f"{name}.thing0.try*"))), 6)    # each try and its small picture
        self.json("DELETE", f"/api/jobs/{job['id']}/variants/{name}")
        self.assertEqual(list(folder.glob(f"{name}.*")), [])

    def test_a_thing_drawn_with_the_whole_picture_can_take_another_of_its_tries(self):
        FakeLemonade.varied = True
        try:
            _, job = self.json("POST", "/api/jobs?models=LSDIR-4x-TheNoise", encoded(photo(100, 100)))
            self.wait(job["id"])
            name, variant = self.details(job["id"], base="LSDIR-4x-TheNoise", scope="sharp", tries=3)
            # Small enough to be redrawn whole at its own size, so each try's rendering of each thing is kept.
            whole, street, dog = variant["things"]
            self.assertEqual([t["state"] for t in variant["things"]], ["redrawn", "part", "part"])
            self.assertNotIn("tries", whole)
            self.assertEqual((dog["tries"], dog["layer"], dog["pick"]), (3, "whole", dog["auto"]))
            made = self.exported(job["id"], name)
            other = (dog["auto"] + 1) % 3
            _, job = self.json("POST", f"/api/jobs/{job['id']}/pick?variant={name}&index=2&try={other}")
            self.assertEqual(job["variants"][name]["things"][2]["pick"], other)
            changed = self.exported(job["id"], name)
            self.assertNotEqual(changed, made)
            # Only the dog: a corner far from it is as it was.
            corner = lambda data: np.asarray(Image.open(io.BytesIO(data)).convert("L"))[:40, :40]
            self.assertTrue((corner(changed) == corner(made)).all())
            # With the whole picture switched off, the choice waits; back on, it is there again.
            _, job = self.json("POST", f"/api/jobs/{job['id']}/things?variant={name}&off=0")
            self.assertEqual(self.exported(job["id"], name), self.exported(job["id"], "LSDIR-4x-TheNoise"))
            _, job = self.json("POST", f"/api/jobs/{job['id']}/things?variant={name}&off=")
            self.assertEqual(self.exported(job["id"], name), changed)
            self.json("POST", f"/api/jobs/{job['id']}/pick?variant={name}&index=2&try={dog['auto']}")
            self.assertEqual(self.exported(job["id"], name), made)
            # Redrawing the whole picture again gives the things new tries and puts back the automatic choice.
            self.json("POST", f"/api/jobs/{job['id']}/pick?variant={name}&index=2&try={other}")
            self.json("POST", f"/api/jobs/{job['id']}/redo?variant={name}&index=0")
            after = self.wait(job["id"])["variants"][name]
            self.assertEqual((after["things"][2]["tries"], after["things"][2]["pick"]), (3, after["things"][2]["auto"]))
            self.assertNotIn("task", after)
        finally:
            FakeLemonade.varied = False

    def test_a_redraw_can_be_switched_off_and_on_again(self):
        _, job = self.json("POST", "/api/jobs?models=LSDIR-4x-TheNoise", encoded(photo(200, 200)))
        self.wait(job["id"])
        plain = self.exported(job["id"], "LSDIR-4x-TheNoise")
        name, variant = self.details(job["id"], base="LSDIR-4x-TheNoise", tries=1)
        redrawn = self.exported(job["id"], name)
        self.assertNotEqual(redrawn, plain)
        status, job = self.json("POST", f"/api/jobs/{job['id']}/things?variant={name}&off=0")
        after = job["variants"][name]
        self.assertEqual((status, after["things"][0]["state"], after["details"]),
                         (200, "off", {"redrawn": [], "left": ["a small dog"]}))
        self.assertGreater(after["finished"], variant["finished"])       # so the page fetches it again
        self.assertEqual(self.exported(job["id"], name), plain)          # exactly the plain upscale again
        _, job = self.json("POST", f"/api/jobs/{job['id']}/things?variant={name}&off=")
        self.assertEqual(job["variants"][name]["things"][0]["state"], "redrawn")
        self.assertEqual(self.exported(job["id"], name), redrawn)        # and exactly the redraw again
        self.assertEqual(self.json("POST", f"/api/jobs/{job['id']}/things?variant=LSDIR-4x-TheNoise&off=0")[0], 404)

    def test_one_thing_can_be_redrawn_again_or_for_the_first_time(self):
        FakeLemonade.verdict = "NATURAL"
        try:
            _, job = self.json("POST", "/api/jobs?models=LSDIR-4x-TheNoise", encoded(photo(200, 200)))
            self.wait(job["id"])
            name, variant = self.details(job["id"], base="LSDIR-4x-TheNoise", tries=1)
        finally:
            FakeLemonade.verdict = "DAMAGED"
        self.assertEqual((variant["things"][0]["state"], variant["details"]["redrawn"]), ("left", []))
        plain = self.exported(job["id"], name)
        status, job = self.json("POST", f"/api/jobs/{job['id']}/redo?variant={name}&index=0")
        self.assertEqual((status, job["variants"][name]["task"]["state"], job["variants"][name]["state"]),
                         (200, "queued", "done"))                         # the result stays there to look at meanwhile
        after = self.wait(job["id"])["variants"][name]
        self.assertEqual((after["things"][0]["state"], after["details"]["redrawn"], "task" in after),
                         ("redrawn", ["a small dog"], False))
        self.assertNotEqual(self.exported(job["id"], name), plain)
        self.assertEqual(self.json("POST", f"/api/jobs/{job['id']}/redo?variant={name}&index=7")[0], 404)

    def test_a_result_can_be_removed_and_takes_its_details_with_it(self):
        _, job = self.json("POST", "/api/jobs?models=LSDIR-4x-TheNoise", encoded(photo(200, 200)))
        self.wait(job["id"])
        first, _ = self.details(job["id"], base="LSDIR-4x-TheNoise", tries=1)
        second, _ = self.details(job["id"], base="LSDIR-4x-TheNoise", tries=1)
        folder = Path(self.folder.name) / job["id"]
        files = lambda: sorted(f.name for f in folder.iterdir() if f.name.startswith("LSDIR"))
        self.assertIn(f"{first}.thing0.png", files())
        status, job = self.json("DELETE", f"/api/jobs/{job['id']}/variants/{first}")
        self.assertEqual((status, list(job["variants"])), (200, ["LSDIR-4x-TheNoise", second]))
        self.assertEqual(files(), ["LSDIR-4x-TheNoise.details.2.png", "LSDIR-4x-TheNoise.details.2.thing0.png",
                                   "LSDIR-4x-TheNoise.details.2.view.jpg", "LSDIR-4x-TheNoise.png",
                                   "LSDIR-4x-TheNoise.view.jpg"])
        status, job = self.json("DELETE", f"/api/jobs/{job['id']}/variants/LSDIR-4x-TheNoise")
        self.assertEqual((status, job["variants"], files()), (200, {}, []))
        self.assertEqual(self.json("DELETE", f"/api/jobs/{job['id']}/variants/LSDIR-4x-TheNoise")[0], 404)

    def test_the_page_is_told_what_is_happening_and_what_waits(self):
        FakeLemonade.delay = 0.3
        try:
            _, job = self.json("POST", "/api/jobs?models=all", encoded(photo(40, 40)))
            for _ in range(100):
                state = self.json("GET", "/api/state")[1]
                variants = next(j for j in state["jobs"] if j["id"] == job["id"])["variants"]
                running = [v for v in variants.values() if v["state"] == "running"]
                if running:
                    break
                time.sleep(0.01)
            self.assertAlmostEqual(state["now"], time.time(), delta=5)
            self.assertAlmostEqual(running[0]["updated"], time.time(), delta=5)
            self.assertEqual(sorted(v["ahead"] for v in variants.values() if v["state"] == "queued"),
                             list(range(1, len(variants))))
            # One result can be cancelled and the rest go on.
            waiting = [name for name, v in variants.items() if v["state"] == "queued"]
            self.json("POST", f"/api/jobs/{job['id']}/cancel?variant={waiting[0]}")
            done = self.wait(job["id"])["variants"]
            self.assertEqual((done[waiting[0]]["state"], done[waiting[1]]["state"]), ("cancelled", "done"))
        finally:
            FakeLemonade.delay = 0.0

    def test_what_upscaled_well_is_left_exactly_as_it_was(self):
        FakeLemonade.calls.clear()
        FakeLemonade.verdict = "NATURAL"
        try:
            _, job = self.json("POST", "/api/jobs?models=LSDIR-4x-TheNoise.details", encoded(photo(200, 200)))
            job = self.wait(job["id"])
        finally:
            FakeLemonade.verdict = "DAMAGED"
        self.assertEqual(job["variants"]["LSDIR-4x-TheNoise.details"]["details"],
                         {"redrawn": [], "left": ["a small dog"]})
        self.assertFalse([call for call in FakeLemonade.calls if call[0] == "Image-Edit"])  # nothing was painted
        plain, restored = (self.call("GET", f"/api/jobs/{job['id']}/export?a=LSDIR-4x-TheNoise{suffix}")[1]
                           for suffix in ("", ".details"))
        self.assertEqual(Image.open(io.BytesIO(plain)).tobytes(), Image.open(io.BytesIO(restored)).tobytes())

    def test_a_redraw_adds_only_what_is_finer_than_the_original(self):
        # The "redraw" is brighter, and has both a broad pattern and a fine one.
        y, x = np.mgrid[0:320, 0:320].astype(np.float32)
        upscaled = Image.new("RGB", (320, 320), (90, 90, 90))
        loud = 150 + 60 * np.sin(x / 40) + 25 * np.sign(np.sin(x * 1.5))
        drawn = Image.fromarray(np.repeat(np.clip(loud, 0, 255).astype(np.uint8)[..., None], 3, axis=2))
        kept = np.asarray(zest._keep_structure(drawn, upscaled, 4.0).convert("L")).astype(np.float32)[40:-40, 40:-40]
        self.assertAlmostEqual(float(kept.mean()), 90, delta=2)                  # the brightness is the original's
        columns = kept.mean(axis=0)
        broad = np.convolve(columns, np.ones(32) / 32, mode="valid")
        self.assertLess(float(broad.max() - broad.min()), 6)                     # the broad pattern is gone
        self.assertGreater(float(np.abs(np.diff(columns)).mean()), 5)            # the fine one is still there

    def test_a_redraw_that_comes_back_blurrier_is_thrown_away(self):
        busy = Image.effect_noise((400, 400), 80).convert("RGB")
        blur = lambda close_up, what: close_up.filter(ImageFilter.GaussianBlur(6))
        out, drawn, left = zest.restore_details(busy, busy, [((0.3, 0.3, 0.7, 0.7), "a dog")], blur)
        self.assertEqual((drawn, left), ([], ["a dog"]))
        self.assertEqual(out.tobytes(), busy.tobytes())

    def test_of_several_redraws_the_one_closest_to_the_original_is_kept(self):
        base, source = Image.new("RGB", (400, 400), (120, 120, 120)), Image.new("RGB", (100, 100), (120, 120, 120))
        y, x = np.mgrid[0:768, 0:768]
        grey = lambda values: Image.fromarray(np.repeat(np.clip(values, 0, 255).astype(np.uint8)[..., None], 3, axis=2))
        # Both add fine stripes, too fine to show at the original's size. One
        # also darkens half the thing, which the original does not bear out.
        faithful = grey(120 + 40 * np.sign(np.sin(x * np.pi / 6)))
        invented = grey(120 + 40 * np.sign(np.sin(y * np.pi / 6)) - 70 * (x > 384))
        for order in ([invented, faithful, invented], [faithful, invented, invented]):
            calls = iter(order)
            out, drawn, left = zest.restore_details(base, source, [((0.3, 0.3, 0.7, 0.7), "a dog")],
                                                    lambda close_up, what: next(calls), tries=3)
            self.assertEqual((drawn, left, list(calls)), (["a dog"], [], []))
            dog = np.asarray(out.convert("L")).astype(np.float32)[150:250, 150:250]
            across, down = np.abs(np.diff(dog, axis=1)).mean(), np.abs(np.diff(dog, axis=0)).mean()
            self.assertGreater(across, 4 * down)  # the stripes of the faithful one

    def test_a_failed_redraw_never_wins_and_one_good_one_is_enough(self):
        busy = Image.effect_noise((400, 400), 80).convert("RGB")
        calls = iter([lambda im: im.filter(ImageFilter.GaussianBlur(6)),
                      lambda im: im.filter(ImageFilter.UnsharpMask(3, 400))])
        out, drawn, left = zest.restore_details(busy, busy, [((0.3, 0.3, 0.7, 0.7), "a dog")],
                                                lambda close_up, what: next(calls)(close_up), tries=2)
        self.assertEqual((drawn, left), (["a dog"], []))
        blur = lambda close_up, what: close_up.filter(ImageFilter.GaussianBlur(6))
        self.assertEqual(zest.restore_details(busy, busy, [((0.3, 0.3, 0.7, 0.7), "a dog")], blur, tries=3)[1:],
                         ([], ["a dog"]))

    def test_the_number_of_redraws_is_a_setting_kept_within_reason(self):
        for given, used in (("5", 5), ("0", 1), ("99", 8)):
            with unittest.mock.patch.dict(os.environ, ZEST_DETAIL_TRIES=given):
                self.assertEqual(zest.Settings().detail_tries, used)
        for given, used in (("Gentle", "gentle"), ("strong", "strong"), ("wild", "normal")):
            with unittest.mock.patch.dict(os.environ, ZEST_DETAIL_STRENGTH=given):
                self.assertEqual(zest.Settings().detail_strength, used)

    def test_a_gentler_redraw_changes_less(self):
        # The upscale is smooth; the "redraw" adds ripples of several sizes. How
        # much of that arrives depends on the strength, coarsest ripples last.
        y, x = np.mgrid[0:400, 0:400].astype(np.float32)
        base = Image.fromarray(np.repeat((128 + 60 * np.sin(x / 50))[..., None], 3, axis=2).astype(np.uint8))
        def paint(close_up, what):  # ripples 6, 16 and 30 pixels long in the result, drawn three times the size
            across = np.arange(close_up.width, dtype=np.float32)
            ripples = sum(18 * np.sin(across * 2 * np.pi / (3 * length)) for length in (6, 16, 30))
            return Image.fromarray(np.clip(np.asarray(close_up, dtype=np.float32) + ripples[None, :, None], 0, 255)
                                   .astype(np.uint8))

        changed = {}
        for name, soft in zest.STRENGTH.items():
            out, drawn, _ = zest.restore_details(base, base.resize((100, 100)), [((0.3, 0.3, 0.7, 0.7), "a dog")], paint,
                                                 soft=soft)
            self.assertEqual(drawn, ["a dog"])
            changed[name] = float(np.abs(np.asarray(out, dtype=np.float32) - np.asarray(base, dtype=np.float32)).mean())
        self.assertLess(changed["gentle"] * 1.1, changed["normal"])
        self.assertLess(changed["normal"] * 1.1, changed["strong"])

    def test_the_strength_asked_for_is_what_a_run_and_its_redos_use(self):
        _, job = self.json("POST", "/api/jobs?models=LSDIR-4x-TheNoise", encoded(photo(200, 200)))
        self.wait(job["id"])
        name, variant = self.details(job["id"], base="LSDIR-4x-TheNoise", tries=1, strength="gentle")
        self.assertEqual(variant["options"]["strength"], "gentle")
        jobs = self.server.RequestHandlerClass.jobs
        self.assertEqual(jobs._painter(variant)[2:4], (False, zest.STRENGTH["gentle"]))
        sharp = {"base": "LSDIR-4x-TheNoise", "options": {"scope": "sharp", "blur": 2.0, "strength": "strong"}}
        self.assertEqual(jobs._painter(sharp)[2:4], (True, zest.DETAIL_FILL * 2.0 * zest.STRENGTH["strong"]))
        sharp["options"]["blur"] = 0.5   # a sharp photo: no more is let in than for details
        self.assertEqual(jobs._painter(sharp)[3], zest.STRENGTH["strong"])

    def test_sharpening_redraws_large_things_small_and_has_them_enlarged(self):
        things = [((0.2, 0.2, 0.8, 0.8), "a man"), ((0.45, 0.2, 0.55, 0.4), "his face"), ((0, 0, 0.004, 0.004), "a speck")]
        size = (2000, 1200)
        self.assertEqual([spot["what"] for spot in zest.detail_spots(things, size)], ["his face"])
        self.assertEqual([spot["what"] for spot in zest.detail_spots(things, size, every=True)], ["a man", "his face"])
        many = [((0, 0, i / 100, i / 100), f"thing {i}") for i in range(10, 70)]
        kept = zest.detail_spots(many, size, every=True)
        self.assertEqual((len(kept), kept[0]["what"], kept[-1]["what"]), (zest.DETAIL_LIMIT, "thing 69", "thing 30"))

        # A soft original, 500 by 300, and its upscale; the "redraw" sharpens what it is shown.
        y, x = np.mgrid[0:300, 0:500].astype(np.float32)
        soft = Image.fromarray(np.repeat((128 + 70 * np.sin(x / 9) * np.cos(y / 7)).astype(np.uint8)[..., None], 3, axis=2))
        base = soft.resize(size, Image.BICUBIC)
        painted, enlarged, heard = [], [], []

        def paint(close_up, what):
            painted.append((what, close_up.size))
            return close_up.filter(ImageFilter.UnsharpMask(6, 300))

        def enlarge(image):
            enlarged.append(image.size)
            return image.resize((image.width * 4, image.height * 4), Image.BICUBIC)

        out, drawn, left = zest.restore_details(base, soft, things, paint, tries=2, every=True, soft=2.0, enlarge=enlarge,
                                                watch=lambda index, state, detail=None: heard.append((index, state)))
        self.assertEqual((drawn, left), (["a man", "his face"], []))
        # The man is too large to paint at the size of the result: he is
        # painted in a close-up of his own shape, far smaller, and only the
        # try that is kept is enlarged. His face is painted at full size.
        self.assertEqual(painted, [("a man", (1024, 688))] * 2 + [("his face", (768, 768))] * 2)
        self.assertEqual(enlarged, [(1024, 688)])
        self.assertEqual([state for index, state in heard if index == 0], ["drawing"] * 3 + ["redrawn"])
        self.assertEqual(out.size, base.size)
        before, after = (np.asarray(im.convert("L")).astype(np.float32) for im in (base, out))
        steep = lambda v: float(np.abs(np.diff(v[300:900, 500:1500], axis=1)).mean())
        self.assertGreater(steep(after), steep(before) * 1.3)                    # it is sharper
        blur = lambda v: np.asarray(Image.fromarray(v.astype(np.uint8)).filter(ImageFilter.GaussianBlur(24)), np.float32)
        self.assertLess(float(np.abs(blur(after) - blur(before)).max()), 6)     # and its shading is where it was
        self.assertLess(float(np.abs(after - before)[:40, :40].max()), 2)       # away from him nothing has changed

    def test_the_painter_sees_the_blurry_thing_in_its_sharp_surroundings(self):
        base, source = Image.new("RGB", (400, 400), "black"), Image.new("RGB", (100, 100), "white")
        seen = []

        def paint(close_up, what):
            seen.append((close_up.size, what, close_up.getpixel((384, 384))[0], close_up.getpixel((20, 20))[0]))
            return grainy(close_up, 90)

        asked = []
        needs = lambda close_up, what: asked.append((what, close_up.getpixel((5, 5))[0])) or True
        out, drawn, left = zest.restore_details(base, source, [((0.3, 0.3, 0.7, 0.7), "a dog")], paint, needs)
        # The question is asked of the upscale. In the close-up to paint, the
        # dog is the white original and its corner is the black upscale.
        self.assertEqual((drawn, left, asked), (["a dog"], [], [("a dog", 0)]))
        self.assertEqual(seen, [((768, 768), "a dog", 255, 0)])
        changed = np.asarray(out.convert("L")).astype(int) > 8
        self.assertTrue(changed[130:270, 130:270].mean() > 0.2)   # detail arrived on the dog
        self.assertFalse(changed[:60, :].any())                     # and not around it
        self.assertFalse(changed[:, 340:].any())

    def test_a_picture_is_covered_by_overlapping_stretches(self):
        self.assertEqual(zest.frame_pieces((912, 680), 2048), [(0, 0, 912, 680, 0, 0)])
        self.assertEqual(len(zest.frame_pieces((1300, 1000), 1024)), 1)       # a little over is better as one
        for size, reach in (((4000, 3000), 1024), ((2500, 600), 1000), ((3964, 6436), 2048), ((20000, 15000), 512)):
            pieces = zest.frame_pieces(size, reach)
            self.assertLessEqual(len(pieces), zest.FRAME_PIECES)
            covered = np.zeros(size[::-1], bool)
            for x, y, across, down, lap_x, lap_y in pieces:
                self.assertTrue(x >= 0 and y >= 0 and x + across <= size[0] and y + down <= size[1])
                if x:  # what it shares with its neighbour to the left is covered already, and is enough to fade over
                    self.assertTrue(covered[y + down - 1, x:x + lap_x].all() and lap_x >= across * zest.FRAME_LAP * 0.9)
                if y:
                    self.assertTrue(covered[y:y + lap_y, x + across - 1].all() and lap_y >= down * zest.FRAME_LAP * 0.9)
                covered[y:y + down, x:x + across] = True
            self.assertTrue(covered.all())

    def test_the_whole_picture_is_redrawn_from_the_blurry_original(self):
        # A soft original and an "upscale" of it that went wrong: it has a white blot the original lacks.
        y, x = np.mgrid[0:150, 0:200].astype(np.float32)
        soft = Image.fromarray(np.repeat((128 + 70 * np.sin(x / 9) * np.cos(y / 7)).astype(np.uint8)[..., None], 3, axis=2))
        base = soft.resize((800, 600), Image.BICUBIC)
        base.paste("white", (380, 280, 420, 320))
        seen, heard = [], []

        def paint(close_up, what):
            seen.append((what, close_up.size, close_up.getpixel((512, 384))[0]))
            return close_up.filter(ImageFilter.UnsharpMask(12, 400))

        out = zest.redraw_whole(base, soft, paint, tries=2, attempt=lambda *at: heard.append(at), soft=2.0)
        # One stretch takes in all of a small picture, and the painter is told
        # it is the whole picture. It is shown the original enlarged, in which there is no blot.
        self.assertEqual(seen, [(zest.WHOLE, (1024, 768), soft.resize((1024, 768), Image.BICUBIC).getpixel((512, 384))[0])] * 2)
        self.assertEqual(heard, [(0, 1, 0), (0, 1, 1)])
        before, after = (np.asarray(im.convert("L")).astype(np.float32) for im in (base, out))
        steep = lambda v: float(np.abs(np.diff(v[:250], axis=1)).mean())
        self.assertGreater(steep(after), steep(before) * 1.3)                    # it is sharper
        blur = lambda v: np.asarray(Image.fromarray(v.astype(np.uint8)).filter(ImageFilter.GaussianBlur(24)), np.float32)
        self.assertLess(float(np.abs(blur(after) - blur(before)).max()), 6)     # and its shading is where it was
        # A redraw that comes back blurrier than the upscale is no redraw at all.
        self.assertIsNone(zest.redraw_whole(noisy(base, 10), soft, lambda close_up, what: Image.new("RGB", close_up.size, "gray")))
        with self.assertRaises(zest.UserError):
            zest.redraw_whole(base, soft, paint, cancelled=lambda: True)

    def test_a_redraw_of_something_else_is_not_used(self):
        # Told what the whole photograph showed while shown a stretch of it, the editing model drew all
        # of it there. A redraw that follows what it was shown is used; one of something else is not.
        soft = photo(200, 150).filter(ImageFilter.GaussianBlur(1))
        base = soft.resize((800, 600), Image.BICUBIC)
        sharpen = lambda close_up, what: close_up.filter(ImageFilter.UnsharpMask(12, 400))
        other = lambda close_up, what: photo(*close_up.size, seed=7).filter(ImageFilter.UnsharpMask(12, 400))
        shown = soft.resize((1024, 768), Image.BICUBIC)
        self.assertFalse(zest.strayed(sharpen(shown, ""), shown))
        self.assertTrue(zest.strayed(other(shown, ""), shown))
        # Too even to be taken for anything, as a blank or a grain is: other checks see to those.
        self.assertFalse(zest.strayed(Image.new("RGB", shown.size, "white"), shown))
        self.assertFalse(zest.strayed(noisy(Image.new("RGB", shown.size, "gray"), 50), shown))
        self.assertIsNotNone(zest.redraw_whole(base, soft, sharpen, soft=2.0))
        self.assertIsNone(zest.redraw_whole(base, soft, other, soft=2.0))
        spot, colour = {"what": "a face", "box": (0.4, 0.4, 0.5, 0.5)}, base.convert("RGB")
        self.assertIsNotNone(zest.redraw_thing(colour, colour, soft, spot, sharpen))
        self.assertIsNone(zest.redraw_thing(colour, colour, soft, spot, other))

    def test_a_large_picture_is_redrawn_in_stretches_and_each_is_enlarged(self):
        soft = photo(1500, 600).filter(ImageFilter.GaussianBlur(2))
        base = soft.resize((6000, 2400), Image.BICUBIC)
        painted, enlarged, heard, told = [], [], [], set()

        def paint(close_up, what):
            painted.append(close_up.size)
            told.add(what)
            return close_up.filter(ImageFilter.UnsharpMask(12, 400))

        def enlarge(image):
            enlarged.append(image.size)
            return image.resize((image.width * 4, image.height * 4), Image.BICUBIC)

        out = zest.redraw_whole(base, soft, paint, attempt=lambda *at: heard.append(at), enlarge=enlarge)
        # The painter gets two pixels for each of the original's, so a
        # stretch takes in 512 of them: four stretches along, and one down,
        # as 600 is only a little over that.
        pieces = zest.frame_pieces(base.size, 2048)
        self.assertEqual((len(pieces), painted, enlarged), (4, [(880, 1024)] * 4, [(880, 1024)] * 4), pieces)
        self.assertEqual(heard[:2], [(0, 4, 0), (0, 4, -1)])
        # Each stretch is part of the picture, so none is told what the whole of it shows.
        self.assertEqual(told, {""})
        before, after = (np.asarray(im.convert("L")).astype(np.float32) for im in (base, out))
        self.assertGreater(float(np.abs(np.diff(after, axis=1)).mean()), float(np.abs(np.diff(before, axis=1)).mean()) * 1.2)
        # Where two stretches meet there is no step: the picture is as smooth across the join as beside it.
        join = pieces[1][0] + pieces[1][4] // 2
        step = lambda at: float(np.abs(after[:, at] - after[:, at - 1]).mean())
        self.assertLess(step(join), step(join + 40) * 1.5 + 0.5)
        self.assertLess(step(pieces[1][0]), step(pieces[1][0] + 40) * 1.5 + 0.5)

    def test_what_the_picture_shows_is_read_from_the_reply_and_told_to_the_painter(self):
        reply = '```json\n{"scene": "A wedding in Lisbon in 1975.\\nThe sign reads \\"Caf\u00e9\\".", "things": []}\n```'
        self.assertEqual(zest.parse_scene(reply), 'A wedding in Lisbon in 1975. The sign reads "Caf\u00e9".')
        self.assertEqual(zest.parse_scene('[{"left": 1, "top": 1, "right": 9, "bottom": 9}]'), "")
        self.assertEqual(zest.parse_scene('{"scene": "Two dogs"}'), "Two dogs.")
        long = zest.parse_scene(json.dumps({"scene": "A street. " * 100}))
        self.assertTrue(len(long) <= zest.SCENE_LENGTH and long.endswith("A street."))
        self.assertEqual(zest.clean_notes('  Everyone here is "Chinese".\n\tTaken in 1979. ' + "x" * 900)[:48],
                         "Everyone here is 'Chinese'. Taken in 1979. xxxxxx"[:48])
        self.assertEqual((zest.clean_notes(None), len(zest.clean_notes("x" * 900))), ("", zest.NOTES_LENGTH))
        thing, whole = zest.redraw_prompt("a face", "A wedding."), zest.redraw_prompt(zest.WHOLE, "A wedding.")
        self.assertIn("It shows: A wedding. Re-photograph", whole)
        self.assertNotIn("close-up", whole)
        # Nor is a stretch of a picture redrawn in several: told the scene, the painter draws all of it in each.
        part = zest.redraw_prompt("", "A wedding.")
        self.assertEqual(part, zest.redraw_prompt(zest.WHOLE))
        self.assertNotIn("wedding", part)
        # A close-up is told what the thing is and no more: told of the wedding, the painter draws a wedding in it.
        self.assertIn("close-up of a face", thing)
        self.assertNotIn("wedding", thing)
        self.assertNotIn("shows", zest.redraw_prompt(""))

    def test_things_go_on_top_of_a_redraw_of_the_whole_picture_and_are_judged_there(self):
        base, source = Image.new("RGB", (400, 400), "black"), Image.new("RGB", (100, 100), "white")
        under, asked, seen = Image.new("RGB", (400, 400), (90, 90, 90)), [], []

        def paint(close_up, what):
            seen.append((close_up.getpixel((384, 384))[0], close_up.getpixel((20, 20))[0]))
            return grainy(close_up, 90)

        needs = lambda close_up, what: asked.append(close_up.getpixel((5, 5))[0]) or True
        out, drawn, left = zest.restore_details(base, source, [((0.3, 0.3, 0.7, 0.7), "a dog")], paint, needs, under=under)
        # The question is asked of the redrawn picture, and the dog is painted
        # as the white original set in it. Around the dog the redrawn picture stands.
        self.assertEqual((drawn, asked, seen), (["a dog"], [90], [(255, 90)]))
        self.assertEqual((out.getpixel((10, 10)), out.getpixel((390, 200))), ((90, 90, 90), (90, 90, 90)))
        self.assertEqual(under.getpixel((200, 200)), (90, 90, 90))  # which is not itself drawn on
        self.assertNotEqual(out.getpixel((200, 200)), (90, 90, 90))

    def test_a_close_up_redraw_is_left_no_sharper_than_the_whole_pictures(self):
        rng = np.random.default_rng(5)
        blocks = lambda size: Image.fromarray(np.repeat(rng.integers(40, 216, (size // 8, size // 8), dtype=np.uint8)[..., None], 3, 2)
                                              ).resize((size, size), Image.NEAREST)
        blur = lambda im: zest._blur(np.asarray(im.convert("L"), dtype=np.float32))
        crisp = blocks(320)
        soft = crisp.filter(ImageFilter.GaussianBlur(2))
        levelled = zest._level(crisp, soft)
        self.assertGreater(blur(soft), 2.5 * blur(crisp))
        self.assertGreaterEqual(blur(levelled), blur(soft) / zest.LEVEL * 0.97)   # brought level,
        self.assertLess(blur(levelled), blur(soft) * 1.1)                          # and not blurred beyond it
        self.assertIs(zest._level(soft, crisp), soft)                              # one that is softer already is left alone
        # With a redraw of the whole picture under it, a thing is levelled to that.
        base, source = Image.new("RGB", (400, 400), "gray"), Image.new("RGB", (100, 100), "gray")
        under = blocks(400).filter(ImageFilter.GaussianBlur(2))
        # A crisp redraw of the grey, with fine detail and nothing broad of its own.
        paint = lambda close_up, what: blocks(1536).resize((768, 768), Image.NEAREST)
        thing, at = [((0.3, 0.3, 0.7, 0.7), "a dog")], (140, 140, 260, 260)
        free, drawn, _ = zest.restore_details(base, source, thing, paint, soft=3.0)
        self.assertEqual(drawn, ["a dog"])
        held, drawn, _ = zest.restore_details(base, source, thing, paint, soft=3.0, under=under)
        self.assertEqual(drawn, ["a dog"])
        self.assertGreater(blur(held.crop(at)), 1.5 * blur(free.crop(at)))

    def test_only_what_the_whole_picture_had_too_few_pixels_for_is_looked_at_again(self):
        things = [((0.2, 0.1, 0.8, 0.9), "a man"), ((0.45, 0.2, 0.5, 0.25), "his face"), ((0.1, 0.1, 0.4, 0.5), "a dog")]
        size = (1600, 1600)
        spots = zest.detail_spots(things, size, every=True)
        self.assertEqual([spot["what"] for spot in spots], ["a man", "a dog", "his face"])
        # The whole of a picture this size is redrawn at 1024 pixels: 0.64 to
        # each of its own. The face, 80 pixels of it, got 51 of those; the dog 410.
        scale = zest.frame_scale(size, zest.frame_reach(4.0, 1.0))
        self.assertEqual(scale, 0.64)
        self.assertEqual([zest.had_enough(spot, size, scale) for spot in spots], [True, True, False])
        self.assertTrue(zest.had_enough({"box": (0.45, 0.2, 0.51, 0.25)}, size, scale))   # 96 pixels: 61 in the redraw
        # A larger, sharp picture is redrawn in stretches at half its size, two pixels to one of the original's.
        self.assertEqual(zest.frame_scale((8000, 6000), zest.frame_reach(4.0, 1.0)), 0.5)
        self.assertEqual(zest.frame_scale((8000, 6000), zest.frame_reach(4.0, 2.0)), 0.25)   # a soft one, at a quarter
        # Those with pixels enough are neither asked about nor redrawn, and the others are counted without them.
        base, asked, painted, heard, told = Image.new("RGB", size, "gray"), [], [], [], []
        paint = lambda close_up, what: painted.append(what) or grainy(close_up, 90)
        needs = lambda close_up, what: asked.append(what) or True
        _, drawn, left = zest.restore_details(base, base.resize((400, 400)), things, paint, needs, every=True, under=base,
                                              skip={0, 1}, watch=lambda index, state, detail=None: heard.append((index, state)),
                                              progress=lambda done, total, what: told.append((done, total, what)))
        self.assertEqual((asked, painted, drawn, left), (["his face"], ["his face"], ["his face"], ["a man", "a dog"]))
        self.assertEqual((heard, told), ([(2, "drawing"), (2, "redrawn")], [(0, 1, "his face"), (1, 1, "")]))

    def test_each_try_of_the_whole_picture_is_kept_for_each_thing_it_holds(self):
        rng = np.random.default_rng(3)
        source = Image.fromarray(np.repeat(rng.integers(60, 200, (40, 40), dtype=np.uint8)[..., None], 3, 2)
                                 ).resize((200, 200), Image.NEAREST).filter(ImageFilter.GaussianBlur(1))
        base = source.resize((800, 800), Image.BICUBIC)
        spots = [{"what": "a block", "box": (0.4, 0.4, 0.6, 0.6)}, {"what": "the edge", "box": (0.0, 0.0, 1.0, 0.2)}]
        calls = {"n": 0}

        def paint(close_up, what):  # the second try is the one closest to the original
            calls["n"] += 1
            sharp = close_up.filter(ImageFilter.UnsharpMask(4, 150))
            return sharp if calls["n"] == 2 else Image.blend(sharp, Image.merge("RGB", [Image.effect_noise(close_up.size, 70)] * 3), 0.5)

        choices = {}
        out = zest.redraw_whole(base, source, paint, tries=3, spots=spots, choices=choices)
        self.assertEqual(sorted(choices), [0, 1])
        block = choices[0]
        self.assertEqual((len(block["tries"]), block["auto"]), (3, 1))
        # Each is the try's rendering of the thing, fading out at its edge, placed where it lies.
        patch, (x, y) = block["tries"][1], block["at"]
        self.assertTrue(280 < x < 320 and 280 < y < 320 and patch.mode == "RGBA" and patch.getpixel((5, 5))[3] < 128)
        inside = np.asarray(out.crop((x, y, x + patch.width, y + patch.height)).convert("RGB"), np.int16)
        drawn = np.asarray(patch.convert("RGB"), np.int16)
        middle = np.s_[patch.height // 2 - 10:patch.height // 2 + 10, patch.width // 2 - 10:patch.width // 2 + 10]
        self.assertLessEqual(int(np.abs(inside - drawn)[middle].max()), 1)     # the one in use is what the picture has
        self.assertGreater(int(np.abs(np.asarray(block["tries"][0].convert("RGB"), np.int16) - drawn)[middle].max()), 20)
        # A picture redrawn in stretches that are enlarged afterwards keeps none.
        choices = {}
        zest.redraw_whole(base.resize((6000, 6000)), source, paint, tries=3, spots=spots, choices=choices,
                          enlarge=lambda image: image.resize((image.width * 4, image.height * 4)))
        self.assertEqual(choices, {})

    def test_the_check_answers_straight_away_and_thinks_only_after_nothing_wrong(self):
        lemonade, sent = zest.Lemonade(self.settings), []

        def answering(*words):
            def request(path, body, timeout, content="application/json"):
                sent.append((body["chat_template_kwargs"]["enable_thinking"], body["max_tokens"]))
                return {"choices": [{"message": {"content": words[len(sent) - 1]}}]}
            return request

        face = Image.new("RGB", (60, 60), "gray")
        for words, wrong, asked in ((("DAMAGED",), True, [(False, 16)]),
                                    (("NATURAL", "On reflection: DAMAGED"), True, [(False, 16), (True, 4000)]),
                                    (("NATURAL", "NATURAL"), False, [(False, 16), (True, 4000)]),
                                    (("", ""), False, [(False, 16), (True, 4000)])):  # cut short, or no switch
            sent.clear()
            with unittest.mock.patch.object(lemonade, "_request", answering(*words)):
                self.assertEqual((lemonade.went_wrong(face, "a face", "Qwen-Small"), sent), (wrong, asked))

    def test_a_large_thing_is_shown_where_its_tries_differ(self):
        # Three tries of a wide caption, alike but for one small stretch near its right end.
        tries = []
        for shade in (40, 120, 200):
            patch = Image.new("RGBA", (900, 120), (128, 128, 128, 255))
            patch.paste((shade, shade, shade, 255), (700, 40, 740, 80))
            tries.append(patch)
        x, y = zest._most_different(tries, 200, (1000, 500))
        self.assertTrue(1000 + 620 <= x <= 1000 + 820 and 500 + 40 <= y <= 500 + 80, (x, y))

    def test_a_redraw_that_came_back_moved_is_put_back_where_the_picture_is(self):
        from PIL import ImageChops
        rng = np.random.default_rng(5)
        shown = Image.fromarray(np.repeat(rng.integers(40, 216, (48, 64), dtype=np.uint8)[..., None], 3, 2)
                                ).resize((1024, 768), Image.NEAREST).filter(ImageFilter.GaussianBlur(3))
        luma = lambda im: np.asarray(im.convert("L"), dtype=np.float32)
        apart = lambda im: float(np.abs(luma(im) - luma(shown))[80:-80, 80:-80].mean())
        sharp = shown.filter(ImageFilter.UnsharpMask(4, 200))                    # a redraw is sharper than what it was shown
        moved = ImageChops.offset(sharp, 11, -5)
        self.assertEqual(zest._moved(luma(shown), luma(moved), 48)[:2], (11, -5))
        self.assertGreater(apart(moved), 2 * apart(sharp))
        self.assertLess(apart(zest.register(moved, shown)), apart(sharp) + 0.5)   # back to where it would have been
        grown = sharp.resize((1044, 783), Image.BICUBIC).crop((4, 9, 1028, 777))   # two percent larger, and off centre
        self.assertLess(apart(zest.register(grown, shown)), 0.5 * apart(grown))
        self.assertLess(apart(zest.register(sharp, shown)), apart(sharp) + 0.01)   # one that is in place stays there
        # Where it was moved from, the edge is filled with what was shown, not left black.
        self.assertEqual(zest.register(moved, shown).getpixel((2, 765)), shown.getpixel((2, 765)))
        # With nothing to go by, or something else altogether, a redraw is left as it came.
        flat, noise = Image.new("RGB", (640, 480), "gray"), Image.merge("RGB", [Image.effect_noise((640, 480), 60)] * 3)
        self.assertEqual(zest.register(noise, flat).tobytes(), noise.tobytes())
        self.assertEqual(zest.register(noise, shown.resize((640, 480))).tobytes(), noise.tobytes())
        # A redraw of the whole picture that came back moved gives the same result as one that did not.
        base, source = shown.resize((1280, 960), Image.BICUBIC), shown.resize((320, 240), Image.BICUBIC)
        redraw = lambda by: luma(zest.redraw_whole(base, source, lambda close_up, what: ImageChops.offset(
            close_up.filter(ImageFilter.UnsharpMask(6, 300)), by, 0)))[100:-100, 100:-100]
        self.assertLess(float(np.abs(redraw(14) - redraw(0)).mean()), 0.2)

    def test_small_things_are_chosen_and_drawn_over_larger_ones(self):
        base, order = Image.new("RGB", (1000, 1000), "gray"), []
        things = [((0.40, 0.40, 0.45, 0.45), "a face"), ((0.3, 0.3, 0.6, 0.9), "a person"),
                  ((0.0, 0.0, 0.01, 0.01), "a speck"), ((0.0, 0.0, 0.9, 0.9), "a crowd")]
        paint = lambda close_up, what: order.append(what) or close_up
        _, drawn, _ = zest.restore_details(base, base, things, paint)
        self.assertEqual((drawn, order), (["a person", "a face"], ["a person", "a face"]))  # too small, too large: left
        _, drawn, left = zest.restore_details(base, base, things, paint, lambda close_up, what: what == "a face")
        self.assertEqual((drawn, left), (["a face"], ["a person"]))  # only what went wrong is redrawn
        many = [((i / 100, 0.5, i / 100 + 0.03 + i / 10000, 0.53), f"thing {i}") for i in range(60)]
        _, drawn, _ = zest.restore_details(base, base, many, paint)
        self.assertEqual(len(drawn), zest.DETAIL_LIMIT)
        self.assertNotIn("thing 59", drawn)  # the largest are the ones left out

    def test_things_are_read_in_either_form_and_scale(self):
        size = (800, 400)
        named = zest.parse_things('[{"left": 250, "top": 500, "right": 500, "bottom": 1000, "what": "a red car"}]', size)
        qwen = zest.parse_things('```json\n[{"bbox_2d": [250, 500, 500, 1000], "label": "a red car"}]\n```', size)
        pixels = zest.parse_things('[{"left": 200, "top": 200, "right": 400, "bottom": 1200}]', (800, 2400))
        self.assertEqual(named, [((0.25, 0.5, 0.5, 1.0), "a red car")])
        self.assertEqual(qwen, named)
        self.assertEqual(pixels, [((0.25, 200 / 2400, 0.5, 0.5), "part of the scene")])
        self.assertEqual(zest.parse_things("I see nothing here.", size), [])
        self.assertEqual(zest.parse_things('[{"left": 5, "top": 5, "right": 5, "bottom": 9}, {"oops": 1}]', size), [])
        odd = zest.parse_things('[{"left": 1, "top": 1, "right": 9, "bottom": 9, "what": "a <b>sign</b>\\n\\"x\\""}]', size)
        self.assertEqual(odd[0][1], "a  b sign  b   x")  # plain words only reach the painter's prompt

    def test_details_need_their_models_and_something_to_restore(self):
        _, job = self.json("POST", "/api/jobs?models=LSDIR-4x-TheNoise", encoded(photo(40, 40)))
        self.wait(job["id"])
        FakeLemonade.things = "[]"
        try:
            self.json("POST", f"/api/jobs/{job['id']}/variants?models=LSDIR-4x-TheNoise.details")
            variant = self.wait(job["id"])["variants"]["LSDIR-4x-TheNoise.details"]
            self.assertEqual((variant["state"], variant["error"]),
                             ("error", "Nothing to restore was found in this image."))
        finally:
            FakeLemonade.things = FakeLemonade.two_things
        FakeLemonade.helpers = False
        self.server.RequestHandlerClass.jobs.lemonade._models = (0.0, [], "")  # forget the cached list
        try:
            status, reply = self.json("POST", f"/api/jobs/{job['id']}/variants?models=Remacri-4x-TheNoise.details")
            self.assertEqual(status, 409)
            self.assertIn("image editing model", reply["error"])
            self.assertIn("Qwen vision model", self.json("GET", "/api/state")[1]["details"]["problem"])
        finally:
            FakeLemonade.helpers = True
            self.server.RequestHandlerClass.jobs.lemonade._models = (0.0, [], "")

    def test_greyscale_stays_grey_and_alpha_survives(self):
        grey = photo(40, 40).convert("LA")
        grey.putalpha(Image.linear_gradient("L").resize(grey.size))
        _, job = self.json("POST", "/api/jobs?models=LSDIR-4x-TheNoise", encoded(grey))
        self.wait(job["id"])
        _, body, _ = self.call("GET", f"/api/jobs/{job['id']}/view/LSDIR-4x-TheNoise")
        self.assertEqual(Image.open(io.BytesIO(body)).format, "WEBP")  # transparency rules out JPEG
        _, body, _ = self.call("GET", f"/api/jobs/{job['id']}/export?a=LSDIR-4x-TheNoise")
        out = Image.open(io.BytesIO(body))
        self.assertEqual(out.mode, "RGBA")
        r, g, b, _ = out.split()
        self.assertEqual(r.tobytes(), g.tobytes())
        self.assertEqual(g.tobytes(), b.tobytes())

    def test_deleting_and_cancelling(self):
        FakeLemonade.delay = 0.15
        try:
            _, job = self.json("POST", "/api/jobs?models=all", encoded(photo(150, 100)))
            status, cancelled = self.json("POST", f"/api/jobs/{job['id']}/cancel")
            self.assertEqual(status, 200)
            states = {v["state"] for v in self.wait(job["id"])["variants"].values()}
            self.assertTrue(states <= {"cancelled", "done"}, states)
            self.assertIn("cancelled", states)
        finally:
            FakeLemonade.delay = 0.0
        self.assertEqual(self.json("DELETE", f"/api/jobs/{job['id']}")[0], 200)
        self.assertEqual(self.call("GET", f"/api/jobs/{job['id']}/input")[0], 404)
        self.assertFalse((Path(self.folder.name) / job["id"]).exists())

    def test_refusals(self):
        self.assertEqual(self.json("POST", "/api/jobs", encoded(photo()), header=False)[0], 403)
        self.assertEqual(self.json("POST", "/api/jobs", b"junk")[0], 400)
        self.assertEqual(self.json("POST", "/api/jobs", b"x" * (2**20 + 1))[0], 413)
        status, reply = self.json("POST", "/api/jobs", encoded(photo(800, 800), "JPEG"))  # 10 MP out, limit 8
        self.assertEqual(status, 400)
        self.assertIn("too large", reply["error"])
        for path in ("/api/jobs/../../etc/passwd", "/api/jobs/zzzzzzzzzzzz/input", "/api/jobs/000000000000/input",
                     "/etc/passwd", "/api/nothing"):
            self.assertEqual(self.call("GET", path)[0], 404, path)

    def test_results_outlive_a_restart_and_old_ones_are_pruned(self):
        _, job = self.json("POST", "/api/jobs?models=LSDIR-4x-TheNoise&name=keeper", encoded(photo(40, 40)))
        self.wait(job["id"])
        again = zest.Jobs(self.settings, zest.Lemonade(self.settings))
        self.assertEqual(again.get(job["id"])["variants"]["LSDIR-4x-TheNoise"]["state"], "done")
        again.jobs[job["id"]]["created"] -= self.settings.keep_seconds + 60
        again.prune()
        self.assertNotIn(job["id"], again.jobs)
        self.assertFalse((Path(self.folder.name) / job["id"]).exists())


class Startup(unittest.TestCase):
    def test_a_taken_port_is_reported_not_retried(self):
        with socket.socket() as taken, tempfile.TemporaryDirectory() as folder:
            taken.bind(("127.0.0.1", 0))
            taken.listen()
            saved = dict(os.environ)
            os.environ.update(ZEST_HOST="127.0.0.1", ZEST_PORT=str(taken.getsockname()[1]), ZEST_DATA=folder)
            try:
                with contextlib.redirect_stderr(io.StringIO()) as said:
                    self.assertEqual(zest.main([]), 78)
            finally:
                os.environ.clear()
                os.environ.update(saved)
            self.assertIn("cannot listen", said.getvalue())


class LemonadeDown(unittest.TestCase):
    def test_the_reason_reaches_the_page(self):
        with tempfile.TemporaryDirectory() as folder:
            os.environ.update(ZEST_DATA=folder, ZEST_LEMONADE_URL="http://127.0.0.1:9")
            jobs = zest.Jobs(zest.Settings(), zest.Lemonade(zest.Settings()))
            self.assertIn("did not answer", jobs.state()["problem"])
            with self.assertRaises(zest.UserError) as caught:
                jobs.create(encoded(photo()), "x.png", "auto")
            self.assertEqual(caught.exception.status, 503)


if __name__ == "__main__":
    unittest.main(verbosity=1)
