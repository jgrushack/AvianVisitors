"""LAN image service and scheduled AvianVisitors renderer."""
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import re
import sys
import tempfile
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(os.environ.get("BIRD_ROOT", "/opt/bird-renderer"))
DATA = Path(os.environ.get("BIRD_DATA", "/var/lib/bird-renderer"))
CONFIG = Path(os.environ.get("BIRD_CONFIG", "/etc/bird-renderer/config.json"))
sys.path.insert(0, str(ROOT / "avian-visitors/frame"))
import display as upstream_frame
import web_features
import history
import schedule
PALETTE = [0, 0, 0, 255, 255, 255, 255, 255, 0, 255, 0, 0, 0, 0, 255, 0, 255, 0]


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def font_for(size, style="serif"):
    """Keep production fonts; permit equivalent system fonts for macOS previews."""
    candidates = {
        "serif": ["/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf", "/System/Library/Fonts/Supplemental/Georgia.ttf"],
        "italic": ["/usr/share/fonts/truetype/liberation/LiberationSerif-Italic.ttf", "/usr/share/fonts/truetype/liberation2/LiberationSerif-Italic.ttf", "/System/Library/Fonts/Supplemental/Georgia Italic.ttf"],
        "sans": ["/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/System/Library/Fonts/Supplemental/Arial.ttf"],
    }
    for path in candidates[style]:
        if Path(path).is_file():
            return ImageFont.truetype(path, size)
    raise OSError("Install the configured " + style + " font: " + candidates[style][0])


def prune_frames(version=None):
    # Keep old immutable images briefly so clients can finish an in-flight download.
    files = sorted((DATA / "frames").glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
    protected = set()
    if (DATA / "catalog.json").exists():
        protected = {v for m in json.loads((DATA / "catalog.json").read_text()) for v in (m["version"], m.get("night_version")) if v}
    for path in files[300:]:
        if path.stem != version and path.stem not in protected:
            path.unlink()
            (DATA / "previews" / path.name).unlink(missing_ok=True)


def publish(image, state, species, activate=True, prune=True):
    if image.size != (1200, 1600):
        raise ValueError(f"Wrong image dimensions: {image.size}")
    preview = upstream_frame.quantize_spectra6(image)
    # The repo's preview uses approximate physical inks; the EE02 driver accepts
    # six exact RGB codes. Translate the inks after the upstream dithering step.
    codes = [(255,255,255), (0,0,0), (255,0,0), (255,255,0), (0,0,255), (0,255,0)]
    table = []
    for channel in range(3):
        lut = list(range(256))
        for ink, code in zip(upstream_frame.SPECTRA6, codes):
            lut[ink[channel]] = code[channel]
        table.extend(lut)
    quantized = preview.point(table).convert("RGB")
    # Save as an indexed 6-color palette PNG (50-70% smaller than 24-bit RGB).
    pal_img = Image.new("P", (1, 1))
    pal_img.putpalette(PALETTE + [0] * (768 - len(PALETTE)))
    indexed = quantized.quantize(palette=pal_img, dither=Image.Dither.NONE)
    buffer = io.BytesIO()
    indexed.save(buffer, format="PNG", optimize=True)
    png = buffer.getvalue()
    version = hashlib.sha256(png).hexdigest()
    atomic(DATA / "frames" / f"{version}.png", png)
    preview_buffer = io.BytesIO()
    preview.save(preview_buffer, format="PNG")
    atomic(DATA / "previews" / f"{version}.png", preview_buffer.getvalue())
    manifest = {"version": version, "image": f"/frames/{version}.png", "width": 1200,
                "height": 1600, "state": state, "species": species,
                "updated_at": datetime.now(timezone.utc).isoformat()}
    if activate:
        atomic(DATA / "manifest.json", json.dumps(manifest).encode())
    if prune:
        prune_frames(version)
    return manifest


def publish_collage(image, state, species, activate=False):
    day = publish(image, state, species, activate=activate)
    night = image.copy()
    draw = ImageDraw.Draw(night)
    font = font_for(20, "italic")
    # Footer stays within the 40-pixel mat margin; preserve all existing artwork.
    text = "Resting my wings until 6:30 AM"
    bounds = draw.textbbox((600, 1538), text, font=font, anchor="mm")
    from PIL import ImageChops
    area = image.crop((bounds[0]-8, bounds[1]-5, bounds[2]+8, bounds[3]+5)).convert("RGB")
    paper = Image.new("RGB", area.size, image.getpixel((0, 0)))
    if ImageChops.difference(area, paper).getbbox():
        raise RuntimeError("Sleep footer would overlap artwork")
    draw.text((600, 1538), text, font=font, fill="black", anchor="mm")
    overnight = publish(night, state, species, activate=False)
    day["night_version"] = overnight["version"]
    return day


def today_period(now=None):
    """Calendar boundaries in New York, including 23/25-hour DST days."""
    local = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("America/New_York"))
    return {"from": local.date().isoformat(),
            "to": (local.date() + timedelta(days=1)).isoformat(),
            "timezone": "America/New_York"}


def empty_today_image(config):
    image = Image.new("RGB", (1200, 1600), "white")
    draw = ImageDraw.Draw(image)
    for text, y, size in ((config["title"], 240, 28),
                           (config["subtitle"].upper(), 310, 54),
                           ("No birds heard yet today", 800, 30)):
        draw.text((600, y), text, fill="black", anchor="mm",
                  font=font_for(size))
    return image


def render():
    import birdweather
    if schedule.plan()["quiet_hours"] and (DATA / "catalog.json").exists() and any("night_version" in m for m in json.loads((DATA / "catalog.json").read_text())):
        return
    config = json.loads(CONFIG.read_text())
    DATA.mkdir(parents=True, exist_ok=True)
    if not config.get("station_id") and not config.get("zip"):
        if not (DATA / "manifest.json").exists():
            image = Image.new("RGB", (1200, 1600), "white")
            draw = ImageDraw.Draw(image)
            font = font_for(60, "sans")
            draw.text((100, 380), "BIRD FRAME", fill="black", font=font)
            draw.text((100, 500), "Server ready", fill="black", font=font)
            draw.text((100, 620), "Waiting for BirdWeather source", fill="black", font=font)
            publish(image, "waiting_for_source", [])
        logging.info("Waiting for BirdWeather station ID or ZIP")
        return
    if config.get("station_id") and config.get("zip"):
        raise ValueError("Choose a station ID or ZIP, not both")
    options = {"target": config["bird_count"], "days": config["days"]}
    period = today_period() if config.get("window") == "today" else None
    if config.get("station_id"):
        options["period"] = period
        species = birdweather.species_for_station(config["station_id"], **options)
    else:
        species = birdweather.species_for_zip(config["zip"], country=config["country"], **options)
        if not species:
            raise RuntimeError("No drawable birds returned; retaining previous frame")
    # Counts, archive content and every rendering dependency affect publication.
    archive = history.api("status", {})
    dependencies = web_features.render_dependencies(ROOT, DATA)
    signature = hashlib.sha256(json.dumps({"renderer_revision": 18, "period": period,
        "history": {key: archive.get(key) for key in ("content_revision", "history_complete")},
        # Rolling 24h/7d pages can lose old observations even without new data.
        # Recheck their HTML each render interval; cache hits start no browser.
        "window_tick": int(datetime.now(timezone.utc).timestamp() // 900),
        "config": config, "species": species, "dependencies": dependencies},
        sort_keys=True).encode()).hexdigest()
    sigfile = DATA / "render-signature"
    if sigfile.exists() and sigfile.read_text() == signature:
        logging.info("Bird data unchanged; retaining image")
        return
    collage_signature = hashlib.sha256(json.dumps({"revision": 13, "period": period, "config": config, "dependencies": dependencies,
        "species": species}, sort_keys=True).encode()).hexdigest()
    cached = DATA / "collage-cache.json"
    previous = json.loads(cached.read_text()) if cached.exists() else {}
    cached_manifest = previous.get("manifest", {})
    cached_versions = [cached_manifest.get("version"), cached_manifest.get("night_version")]
    if previous.get("signature") == collage_signature and all(version and (DATA / "frames" / (version + ".png")).exists() for version in cached_versions):
        collage = previous["manifest"]
    elif not species:
        collage = publish_collage(empty_today_image(config), "ready", [], activate=False)
        atomic(cached, json.dumps({"signature": collage_signature, "manifest": collage}).encode())
    else:
        import shoot
        with tempfile.TemporaryDirectory(dir=DATA) as tmp:
            output = Path(tmp) / "render.png"
            shoot.shoot_birdweather(str(output), species, title=config["title"],
                subtitle=config["subtitle"], bird_names=config["bird_names"], vw=600, vh=1000, dsf=2, cluster_ybias=1.6, small_floor=0)
            with Image.open(output) as image:
                # Keep upstream composition, with configurable spacing for our larger mat.
                upstream_frame.COLLAGE_FRAC = config.get("collage_fraction", 0.66)
                upstream_frame.GAP_FRAC = config.get("title_gap_fraction", 0.1)
                framed = upstream_frame.mat_and_center(image, upstream_frame.DEFAULTS["mat"],
                    min(0.95, config.get("opening", upstream_frame.DEFAULTS["opening"])))
                # 13.3-inch 1200x1600 panel: 0.25 inch is ~38 pixels; reserve 40.
                from PIL import ImageChops
                paper = framed.getpixel((0, 0))
                bounds = ImageChops.difference(framed, Image.new("RGB", framed.size, paper)).getbbox()
                if bounds and (bounds[0] < 40 or bounds[1] < 40 or bounds[2] > 1160 or bounds[3] > 1560):
                    raise RuntimeError("Collage violates quarter-inch frame margin")
                collage = publish_collage(framed, "ready", species, activate=False)
        atomic(cached, json.dumps({"signature": collage_signature, "manifest": collage}).encode())
    web_features.catalog(ROOT, DATA, atomic, publish, collage, dependencies=dependencies)
    prune_frames()
    atomic(sigfile, signature.encode())


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        try:
            if not web_features.routes(self, ROOT, DATA, atomic):
                self.send_error(404)
        except Exception:
            logging.exception("Control request failed")
            self.send_error(503, "Data temporarily unavailable")

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        try:
            if web_features.routes(self, ROOT, DATA, atomic):
                return
        except Exception as exc:
            logging.exception("Request failed")
            self.send_error(503, "Data temporarily unavailable")
            return
        path = urlsplit(self.path).path
        try:
            manifest = json.loads((DATA / "manifest.json").read_text())
            if path == "/":
                body = b'<!doctype html><title>Bird Frame</title><h1>Bird Frame</h1><p><a href="/status.json">Service status</a></p><img src="/preview.png" style="max-width:100%">'
                kind = "text/html"
            elif path == "/preview.png":
                body = (DATA / "previews" / (manifest["version"] + ".png")).read_bytes()
                kind = "image/png"
            elif path in ("/manifest.json", "/health", "/status.json"):
                result = dict(manifest)
                status = DATA / "status.json"
                if status.exists():
                    result["renderer"] = json.loads(status.read_text())
                body, kind = json.dumps(result).encode(), "application/json"
            elif path == "/version":
                body, kind = manifest["version"].encode(), "text/plain"
            elif path == "/frame.png" or re.fullmatch(r"/frames/[a-f0-9]{64}\.png", path):
                name = manifest["image"] if path == "/frame.png" else path
                body, kind = (DATA / name.lstrip("/")).read_bytes(), "image/png"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=86400, immutable" if path.startswith("/frames/") else "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except FileNotFoundError:
            self.send_error(503 if not (DATA / "manifest.json").exists() else 404)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    if sys.argv[1:] == ["render"]:
        try:
            render()
        except Exception as exc:
            atomic(DATA / "status.json", json.dumps({"ok": False, "error": str(exc),
                "checked_at": datetime.now(timezone.utc).isoformat()}).encode())
            raise
        atomic(DATA / "status.json", json.dumps({"ok": True,
            "checked_at": datetime.now(timezone.utc).isoformat()}).encode())
    else:
        ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
