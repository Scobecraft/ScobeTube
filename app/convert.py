"""Eigene Dateien hochladen und umwandeln (z. B. MP4 → MP3).

Hochgeladen wird in Stücken (je 32 MB), damit auch große Videos durch Reverse-Proxys wie
Cloudflare passen (dort ist eine einzelne Anfrage auf 100 MB begrenzt). Danach wandelt ffmpeg
die Tonspur ins gewünschte Format um; das Ergebnis erscheint wie ein normaler Download in der Queue.
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from . import aicover, config, tags

log = logging.getLogger("scobetube.convert")

# Größtes erlaubtes Stück pro Anfrage. Der Browser passt die Größe an die Leitung an (Ziel ~20 s pro Stück),
# damit Cloudflare (100 MB und 100 s pro Anfrage) nie zuschlägt.
CHUNK = 64 * 1024 * 1024
CHUNK_START = 8 * 1024 * 1024
DISK_RESERVE = 1024 ** 3   # so viel muss auf dem Server immer frei bleiben
try:
    MAX_BYTES = max(1, int(os.environ.get("UPLOAD_MAX_MB", "10240"))) * 1024 * 1024
except ValueError:
    MAX_BYTES = 10240 * 1024 * 1024
IDLE_TIMEOUT = 3600
FORMATS = ("mp3", "m4a", "opus", "flac", "wav", "original")
QUALITIES = ("best", "320", "256", "192", "128")
_ALLOWED_EXT = {".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".wmv", ".flv", ".mpg", ".mpeg", ".ts", ".3gp",
                ".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".opus", ".wma", ".aiff", ".aif", ".amr", ".mka"}

_lock = threading.Lock()
_sessions: dict[str, dict[str, Any]] = {}


def _dir() -> Path:
    d = config.STATE_DIR / "tmp" / "uploads"
    d.mkdir(parents=True, exist_ok=True)
    return d


def clean_name(name: str) -> str:
    name = Path(name or "").name
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    return name[:180] or "Upload"


# ------------------------------------------------------------ upload in stücken
def start(owner: str, name: str, size: int) -> dict[str, Any]:
    name = clean_name(name)
    if Path(name).suffix.lower() not in _ALLOWED_EXT:
        raise ValueError("Bitte eine Video- oder Audiodatei wählen (z. B. MP4, MOV, MKV, WEBM, M4A, WAV)")
    if size <= 0:
        raise ValueError("Die Datei ist leer")
    if size > MAX_BYTES:
        raise ValueError(f"Die Datei ist zu groß (max. {limit_text()})")
    expire()
    # Passt die Datei noch auf den Server? (inkl. der Uploads, die gerade laufen)
    with _lock:
        pending = sum(x["size"] - x["received"] for x in _sessions.values())
    free = shutil.disk_usage(_dir()).free
    if size + pending + DISK_RESERVE > free:
        room = max(0, free - pending - DISK_RESERVE)
        raise ValueError(f"Auf dem Server ist nicht genug Platz frei (noch {_gb(room)} möglich, "
                         f"die Datei hat {_gb(size)}). Bitte alte Downloads löschen.")
    uid = secrets.token_urlsafe(12)
    path = _dir() / uid
    path.write_bytes(b"")
    with _lock:
        _sessions[uid] = {"owner": owner.lower(), "name": name, "size": size, "received": 0, "path": path,
                          "ts": time.time()}
    return {"id": uid, "chunk": CHUNK, "chunk_start": CHUNK_START}


def _gb(b: float) -> str:
    return f"{b / 1024 ** 3:.1f} GB".replace(".", ",") if b >= 1024 ** 3 else f"{b / 1024 ** 2:.0f} MB"


def limit_text() -> str:
    return f"{MAX_BYTES // 1024 ** 3} GB" if MAX_BYTES >= 1024 ** 3 else f"{MAX_BYTES // 1024 ** 2} MB"


def get(uid: str, owner: str) -> dict[str, Any]:
    with _lock:
        s = _sessions.get(uid)
    if not s or s["owner"] != owner.lower():
        raise KeyError(uid)
    return s


def append_stream(uid: str, owner: str, offset: int):
    """Prüft die Position und gibt (Datei-Handle, Sitzung) zum Anhängen zurück."""
    s = get(uid, owner)
    if offset != s["received"]:
        raise ValueError(f"Falsche Position (erwartet {s['received']})")
    return s


def commit(uid: str, owner: str, s: dict[str, Any], written: int) -> int:
    with _lock:
        s["received"] += written
        s["ts"] = time.time()
        return s["received"]


def append(uid: str, owner: str, offset: int, data: bytes) -> int:
    s = get(uid, owner)
    with _lock:
        if offset != s["received"]:
            raise ValueError(f"Falsche Position (erwartet {s['received']})")
        if s["received"] + len(data) > s["size"]:
            raise ValueError("Mehr Daten als angekündigt")
        with s["path"].open("ab") as f:
            f.write(data)
        s["received"] += len(data)
        s["ts"] = time.time()
        return s["received"]


def take(uid: str, owner: str) -> tuple[Path, str]:
    """Upload abschließen: gibt Datei und Originalnamen zurück (Sitzung endet).
    Die Datei heißt danach „<id>.work.src“, damit das Aufräumen sie während der Umwandlung nicht anfasst."""
    s = get(uid, owner)
    if s["received"] != s["size"]:
        raise ValueError("Der Upload ist noch nicht vollständig")
    with _lock:
        _sessions.pop(uid, None)
    src = s["path"].with_name(s["path"].name + ".work.src")
    s["path"].rename(src)
    return src, s["name"]


def abort(uid: str, owner: str) -> None:
    s = get(uid, owner)
    with _lock:
        _sessions.pop(uid, None)
    s["path"].unlink(missing_ok=True)


def expire() -> None:
    """Abgebrochene Uploads aufräumen (nach 1 Stunde ohne neue Daten)."""
    now = time.time()
    with _lock:
        dead = [k for k, s in _sessions.items() if now - s["ts"] > IDLE_TIMEOUT]
        for k in dead:
            _sessions.pop(k)["path"].unlink(missing_ok=True)
    known = {s["path"].name for s in _sessions.values()}
    for f in _dir().iterdir():
        try:
            if f.name not in known and ".work" not in f.name and now - f.stat().st_mtime > IDLE_TIMEOUT:
                f.unlink()
        except OSError:
            pass


# ------------------------------------------------------------ umwandeln
def probe(path: Path) -> dict[str, Any]:
    proc = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
                          capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise ValueError("Die Datei konnte nicht gelesen werden – ist sie beschädigt?")
    data = json.loads(proc.stdout or "{}")
    streams = data.get("streams") or []
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not audio:
        raise ValueError("Diese Datei hat keine Tonspur")
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not (s.get("disposition") or {}).get("attached_pic")), None)
    fmt = data.get("format") or {}
    tags_ = {k.lower(): v for k, v in (fmt.get("tags") or {}).items()}
    try:
        duration = float(fmt.get("duration") or audio.get("duration") or 0) or None
    except ValueError:
        duration = None
    pic = next((s for s in streams if s.get("codec_type") == "video"
                and (s.get("disposition") or {}).get("attached_pic")), None)
    return {"codec": audio.get("codec_name"), "duration": duration, "video": bool(video), "has_pic": bool(pic),
            "title": tags_.get("title"), "artist": tags_.get("artist") or tags_.get("album_artist")}


_ORIGINAL = {"aac": "m4a", "alac": "m4a", "mp3": "mp3", "opus": "opus", "vorbis": "ogg", "flac": "flac",
             "pcm_s16le": "wav", "pcm_s24le": "wav"}


def codec_args(fmt: str, quality: str, src_codec: str | None) -> tuple[list[str], str]:
    if fmt == "original":
        ext = _ORIGINAL.get(src_codec or "")
        if ext:
            return ["-c:a", "copy"], ext
        fmt, quality = "mp3", "best"   # unbekannter Codec → sicher als MP3
    q = None if quality == "best" else quality
    if fmt == "mp3":
        return (["-c:a", "libmp3lame", "-b:a", f"{q}k"] if q else ["-c:a", "libmp3lame", "-q:a", "0"]), "mp3"
    if fmt == "m4a":
        return ["-c:a", "aac", "-b:a", f"{q or 256}k"], "m4a"
    if fmt == "opus":
        return ["-c:a", "libopus", "-b:a", f"{q or 192}k"], "opus"
    if fmt == "flac":
        return ["-c:a", "flac"], "flac"
    return ["-c:a", "pcm_s16le"], "wav"


def _unique(target: Path) -> Path:
    n, stem = 2, target.stem
    while target.exists():
        target = target.with_name(f"{stem} ({n}){target.suffix}")
        n += 1
    return target


def _cover_from_video(src: Path, duration: float | None, embedded: bool = False) -> bytes | None:
    """Ein Standbild aus dem Video als Cover (bei ca. 10 % der Länge) – oder das eingebettete Cover einer Audiodatei."""
    at = 0.0 if embedded else max(0.0, (duration or 0) * 0.1)
    try:
        proc = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-ss", f"{at:.2f}", "-i", str(src), "-map", "0:v:0", "-frames:v", "1",
                               "-vf", "scale='min(1000,iw)':-2", "-q:v", "3", "-f", "image2", "-c:v", "mjpeg", "pipe:1"],
                              capture_output=True, timeout=60)
    except subprocess.SubprocessError:
        return None
    return proc.stdout if proc.returncode == 0 and len(proc.stdout) > 1000 else None


COVER_EXT = ("mp3", "m4a", "flac", "opus")


def start_ai_cover(manager, item, prompt: str | None, style: str) -> None:
    """KI-Cover im Hintergrund malen lassen; die Datei ist schon fertig und nutzbar."""
    item.note = "🎨 KI malt das Cover … (kann ein paar Minuten dauern)"
    manager._update(item)

    def work() -> None:
        try:
            jpeg = aicover.generate(aicover.build_prompt(item.title or "Song", item.uploader, prompt, style))
            path = manager.file_path(item)
            if not path or not path.is_file():
                return   # inzwischen gelöscht
            tags.write(path, None, None, None, jpeg)
            item.thumbnail = f"api/items/{item.id}/cover?v={int(time.time())}"
            item.filesize = path.stat().st_size
            item.note = None
            manager._update(item)
            log.info("KI-Cover fertig: %s", item.title)
            if manager.on_done and item.library:
                manager.on_done(item)   # Mediathek-Kopie mit neuem Cover aktualisieren
        except Exception as e:  # noqa: BLE001
            log.info("KI-Cover für %s fehlgeschlagen: %s", item.id, e)
            item.note = f"KI-Cover ging nicht: {e}"[:200]
            manager._update(item)

    threading.Thread(target=work, name=f"aicover-{item.id}", daemon=True).start()


def run(manager, item, src: Path, info: dict[str, Any], flag: threading.Event) -> None:
    """Läuft im Download-Thread: Tonspur umwandeln, Cover setzen, Eintrag fertigmelden."""
    base = src.name.split(".work")[0]
    try:
        if flag.is_set():
            raise InterruptedError
        item.status = "processing"
        item.note = "Wird umgewandelt …"
        manager._update(item)
        args, ext = codec_args(item.options.format, item.options.quality, info.get("codec"))
        stem = Path(item.title or "Upload").stem if item.title else "Upload"
        target = _unique(config.DOWNLOAD_DIR / f"{clean_name(stem)}.{ext}")
        tmp_out = src.with_name(f"{base}.work.out.{ext}")
        cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", str(src), "-map", "0:a:0", "-vn", "-map_metadata", "0",
               *args, "-progress", "pipe:1", "-nostats", str(tmp_out)]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        duration = info.get("duration") or 0
        last = 0.0
        for line in proc.stdout:  # type: ignore[union-attr]
            if flag.is_set():
                proc.kill()
                break
            if line.startswith("out_time_us=") and duration:
                try:
                    pos = int(line.split("=", 1)[1]) / 1e6
                except ValueError:
                    continue
                item.progress = max(0.0, min(99.0, pos / duration * 100))
                if time.time() - last > 0.5:
                    last = time.time()
                    manager._update(item, persist=False)
        err = proc.stderr.read() if proc.stderr else ""
        proc.wait()
        if flag.is_set():
            raise InterruptedError
        if proc.returncode != 0 or not tmp_out.exists():
            raise RuntimeError("Umwandeln fehlgeschlagen: " + (err.strip().splitlines() or ["unbekannter Fehler"])[-1][:300])
        # Cover: Standbild/vorhandenes Cover, eigenes Bild, KI (kommt im Hintergrund nach) oder keins
        mode = info.get("cover_mode") or "video"
        jpeg = None
        if ext in COVER_EXT and mode != "none":
            if mode == "custom" and info.get("cover_jpeg"):
                jpeg = info["cover_jpeg"]
            elif info.get("video") or info.get("has_pic"):
                item.note = "Cover wird erstellt …"
                manager._update(item, persist=False)
                jpeg = _cover_from_video(src, duration, embedded=not info.get("video"))
        try:
            if jpeg:
                tags.write(tmp_out, item.title or None, None, None, jpeg)
                item.thumbnail = f"api/items/{item.id}/cover?v={int(time.time())}"
            elif tags.supported(tmp_out) and item.title and not tags.read(tmp_out).get("title"):
                tags.write(tmp_out, item.title, None, None, None)
        except Exception as e:  # noqa: BLE001
            log.info("Cover/Titel für %s nicht gesetzt: %s", item.id, e)
        shutil.move(str(tmp_out), target)
        item.filename = str(target.relative_to(config.DOWNLOAD_DIR))
        item.filesize = target.stat().st_size
        item.note = None
        item.status = "done"
        manager._count(item)
        item.progress = 100
        item.finished = time.time()
        manager._update(item)
        log.info("Umgewandelt: %s → %s", item.title, item.filename)
        if manager.on_done:
            try:
                manager.on_done(item)
            except Exception as e:  # noqa: BLE001
                log.warning("Nachbearbeitung fehlgeschlagen: %s", e)
        if mode == "ai" and ext in COVER_EXT:
            start_ai_cover(manager, item, info.get("cover_prompt"), info.get("cover_style") or "art")
    except InterruptedError:
        item.status, item.note = "cancelled", None
        item.finished = time.time()
        manager._update(item)
    except Exception as e:  # noqa: BLE001
        item.status, item.note = "error", None
        item.error = str(e)[:500]
        item.finished = time.time()
        manager._update(item)
        log.warning("Umwandeln von %s fehlgeschlagen: %s", item.id, e)
    finally:
        src.unlink(missing_ok=True)
        for f in src.parent.glob(base + ".work*"):
            f.unlink(missing_ok=True)
        manager.cancel_flags.pop(item.id, None)
