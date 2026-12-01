"""KI-generierte Cover – immer mit Schallplatte im Bild und ohne Wasserzeichen.

Die KI malt das Motiv; ScobeTube macht daraus eine Plattenhülle, aus der eine Schallplatte
herausschaut (vinylart.py). So ist die Schallplatte garantiert drauf, egal welches Modell malt.

Dienste:
* AI Horde (stablehorde.net): freies, gemeinschaftlich betriebenes Netz, kein Konto nötig, keine
  Wasserzeichen. Anonym kann es ein paar Minuten dauern; mit einem kostenlosen Schlüssel geht es schneller.
* Pollinations.ai: sehr schnell – wird aber nur mit Token benutzt, weil es ohne Token ein Logo ins Bild setzt.

An die Dienste geht nur die Bildbeschreibung (Titel/Interpret bzw. eigene Beschreibung), nie die Datei.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import random
import threading
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import quote, urlencode

from . import config, tags

log = logging.getLogger("scobetube.aicover")

HORDE = "https://stablehorde.net/api/v2"
HORDE_ANON = "0000000000"
# Mehrere gute Modelle erlauben – dann nimmt der nächste freie Rechner den Auftrag (viel kürzere Wartezeit)
HORDE_MODELS = ["AlbedoBase XL (SDXL)", "AlbedoBase XL 3.1", "Juggernaut XL", "Deliberate", "Dreamshaper", "stable_diffusion"]
POLLINATIONS = "https://image.pollinations.ai/prompt/"
CLIENT = "ScobeTube:1.0:github.com/Scobecraft/ScobeTube"
SETTINGS_FILE = config.STATE_DIR / "aicover.json"
MAX_WAIT = 25 * 60
_lock = threading.Lock()

STYLES = {
    "art": "vivid digital painting, cinematic lighting, rich colors",
    "neon": "neon synthwave style, glowing lights, retro futuristic city at night",
    "photo": "atmospheric photograph, shallow depth of field, film grain, moody light",
    "minimal": "minimalist geometric poster art, bold shapes, flat colors",
    "anime": "anime illustration, detailed, vibrant colors, dramatic sky",
    "dark": "dark moody artwork, dramatic shadows, mysterious atmosphere",
}
NEGATIVE = ("text, letters, words, typography, logo, watermark, signature, blurry, low quality, deformed, "
            "nude, nsfw")


# ------------------------------------------------------------ einstellungen
def settings() -> dict[str, Any]:
    try:
        data = json.loads(SETTINGS_FILE.read_text("utf-8"))
    except (OSError, ValueError):
        data = {}
    return {"enabled": data.get("enabled", True),
            "horde_key": data.get("horde_key") or os.environ.get("AIHORDE_KEY", ""),
            "pollinations_token": data.get("pollinations_token") or os.environ.get("POLLINATIONS_TOKEN", "")}


def provider() -> str:
    return "pollinations" if settings()["pollinations_token"] else "horde"


def public() -> dict[str, Any]:
    s = settings()
    return {"enabled": s["enabled"], "has_horde_key": bool(s["horde_key"]),
            "has_pollinations_token": bool(s["pollinations_token"]), "provider": provider()}


def update(data: dict[str, Any]) -> dict[str, Any]:
    with _lock:
        s = settings()
        if "enabled" in data:
            s["enabled"] = bool(data["enabled"])
        for key in ("horde_key", "pollinations_token"):
            if data.get(key):
                s[key] = str(data[key]).strip()[:300]
            if data.get("clear_" + key):
                s[key] = ""
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = SETTINGS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(s), "utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(SETTINGS_FILE)
    return public()


# ------------------------------------------------------------ bildbeschreibung
def build_prompt(title: str, artist: str | None = None, custom: str | None = None, style: str = "art") -> str:
    custom = (custom or "").strip()[:300]
    look = STYLES.get(style, STYLES["art"])
    subject = custom or (f"the mood of a song titled '{title}'" + (f" by {artist}" if artist else ""))
    # Die Schallplatte setzt ScobeTube selbst ins Bild – die KI malt nur das Motiv für die Hülle
    return (f"album cover artwork, {subject}, {look}, "
            "square composition, high quality, highly detailed")[:600]


# ------------------------------------------------------------ http
def _req(url: str, *, data: dict | None = None, headers: dict[str, str] | None = None, method: str | None = None,
         timeout: int = 30) -> tuple[int, bytes]:
    body = json.dumps(data).encode() if data is not None else None
    h = {"User-Agent": "ScobeTube", "Client-Agent": CLIENT, **(headers or {})}
    if body is not None:
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(20 * 1024 * 1024)
    except urllib.error.HTTPError as e:
        return e.code, e.read(4000) if e.fp else b""


# ------------------------------------------------------------ ai horde
def _horde(prompt: str, cancelled: threading.Event | None) -> bytes:
    hdr = {"apikey": settings()["horde_key"] or HORDE_ANON}
    payload: dict[str, Any] = {
        "prompt": f"{prompt} ### {NEGATIVE}",
        "params": {"width": 768, "height": 768, "steps": 22, "sampler_name": "k_euler_a", "cfg_scale": 7, "n": 1},
        "nsfw": False, "censor_nsfw": True, "r2": True, "models": HORDE_MODELS,
    }
    code, body = _req(f"{HORDE}/generate/async", data=payload, headers=hdr)
    if code == 400 and b"model" in body.lower():   # Modell gerade nicht verfügbar → irgendeins nehmen
        payload.pop("models")
        code, body = _req(f"{HORDE}/generate/async", data=payload, headers=hdr)
    if code == 401:
        raise RuntimeError("Der AI-Horde-Schlüssel ist ungültig")
    if code not in (200, 202):
        raise RuntimeError(f"AI Horde antwortet mit HTTP {code}")
    job: str | None = json.loads(body.decode())["id"]
    start = time.time()
    try:
        while True:
            if cancelled and cancelled.is_set():
                raise RuntimeError("abgebrochen")
            if time.time() - start > MAX_WAIT:
                raise RuntimeError("Die KI hat zu lange gebraucht – bitte später nochmal")
            time.sleep(6)
            code, body = _req(f"{HORDE}/generate/check/{job}")
            if code != 200:
                continue
            st = json.loads(body.decode())
            if st.get("faulted") or st.get("is_possible") is False:
                raise RuntimeError("Die KI konnte das Bild gerade nicht malen")
            if st.get("done"):
                break
        code, body = _req(f"{HORDE}/generate/status/{job}")
        gens = (json.loads(body.decode()).get("generations") or []) if code == 200 else []
        if not gens or gens[0].get("censored"):
            raise RuntimeError("Die KI hat kein brauchbares Bild geliefert")
        img_ref = gens[0]["img"]
        if img_ref.startswith("http"):
            code, img = _req(img_ref, timeout=60)
            if code != 200:
                raise RuntimeError("Das Bild konnte nicht geladen werden")
        else:
            img = base64.b64decode(img_ref)
        job = None
        return img
    finally:
        if job:   # bei Abbruch/Fehler den Auftrag wieder freigeben
            _req(f"{HORDE}/generate/status/{job}", method="DELETE", timeout=10)


# ------------------------------------------------------------ pollinations (nur mit token)
def _pollinations(prompt: str) -> bytes:
    token = settings()["pollinations_token"]
    params = {"width": 1024, "height": 1024, "seed": random.randint(1, 2_000_000_000), "nologo": "true",
              "negative": NEGATIVE}
    for attempt in range(2):
        code, body = _req(POLLINATIONS + quote(prompt, safe="") + "?" + urlencode(params),
                          headers={"Authorization": f"Bearer {token}"}, timeout=150)
        if code == 200:
            return body
        if code in (401, 403):
            raise RuntimeError("Der Pollinations-Token wird abgelehnt")
        if code >= 500 and attempt == 0:
            params["seed"] = random.randint(1, 2_000_000_000)
            time.sleep(3)
            continue
        raise RuntimeError(f"Pollinations antwortet mit HTTP {code}")
    raise RuntimeError("Pollinations nicht erreichbar")


def generate(prompt: str, cancelled: threading.Event | None = None) -> bytes:
    """Bild erzeugen und als sauberes JPEG (max. 1200 px) zurückgeben."""
    if not settings()["enabled"]:
        raise PermissionError("KI-Cover sind vom Admin abgeschaltet")
    try:
        raw = _pollinations(prompt) if provider() == "pollinations" else _horde(prompt, cancelled)
    except (urllib.error.URLError, TimeoutError) as e:
        raise RuntimeError("KI-Dienst nicht erreichbar") from e
    from . import vinylart
    return tags.normalize_cover(vinylart.compose(raw))
