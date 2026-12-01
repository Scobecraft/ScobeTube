"""Download-Warteschlange auf Basis von yt-dlp."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

import yt_dlp
from yt_dlp.postprocessor.ffmpeg import FFmpegSplitChaptersPP
from yt_dlp.utils import DownloadCancelled, download_range_func

from . import config, imgproxy, spotify, tags, tidal
from .healer import healer

log = logging.getLogger("scobetube")

VIDEO_FORMATS = ("mp4", "mkv", "webm")
AUDIO_FORMATS = ("mp3", "original", "m4a", "opus", "flac", "wav")
VIDEO_QUALITIES = ("best", "2160", "1440", "1080", "720", "480", "360")
AUDIO_QUALITIES = ("best", "320", "256", "192", "128")

ACTIVE = ("preparing", "queued", "downloading", "processing")
FINISHED = ("done", "error", "cancelled")


@dataclass
class Options:
    kind: str = "video"          # video | audio
    format: str = "mp4"
    quality: str = "best"
    playlist: bool = False
    subtitles: bool = False
    thumbnail: bool = True
    sponsorblock: bool = False   # Werbung/Intros aus YouTube-Videos herausschneiden
    chapters: bool = False       # anhand der Kapitel in einzelne Dateien aufteilen
    lyrics: bool = False         # Songtext (wenn möglich synchronisiert) in die Audiodatei schreiben
    start: float | None = None   # Zuschnitt in Sekunden
    end: float | None = None

    @property
    def cut(self) -> bool:
        return self.start is not None or self.end is not None

    @classmethod
    def parse(cls, data: dict[str, Any]) -> "Options":
        kind = data.get("kind", "video")
        if kind not in ("video", "audio"):
            raise ValueError("Ungültiger Typ")
        fmt = data.get("format") or ("mp4" if kind == "video" else "mp3")
        allowed = VIDEO_FORMATS if kind == "video" else AUDIO_FORMATS
        if fmt not in allowed:
            raise ValueError(f"Ungültiges Format: {fmt}")
        quality = str(data.get("quality") or "best")
        if quality not in (VIDEO_QUALITIES if kind == "video" else AUDIO_QUALITIES):
            raise ValueError(f"Ungültige Qualität: {quality}")
        return cls(
            kind=kind,
            format=fmt,
            quality=quality,
            playlist=bool(data.get("playlist", False)),
            subtitles=bool(data.get("subtitles", False)),
            thumbnail=bool(data.get("thumbnail", True)),
            sponsorblock=bool(data.get("sponsorblock", False)),
            chapters=bool(data.get("chapters", False)),
            lyrics=kind == "audio" and bool(data.get("lyrics", False)),
            **_parse_cut(data.get("start"), data.get("end")),
        )


def parse_time(value: Any) -> float | None:
    """'1:20', '01:02:03', '95', '95.5' → Sekunden. Leer → None."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        secs = float(value)
    else:
        text = str(value).strip().replace(",", ".")
        if not text:
            return None
        if not re.fullmatch(r"\d{1,3}(:\d{1,2}){0,2}(\.\d+)?", text):
            raise ValueError(f"Ungültige Zeit: {text} (Beispiel: 1:20 oder 1:02:03)")
        secs = 0.0
        for part in text.split(":"):
            secs = secs * 60 + float(part)
    if secs < 0 or secs > 24 * 3600:
        raise ValueError("Zeit außerhalb des gültigen Bereichs")
    return secs


def _parse_cut(start: Any, end: Any) -> dict[str, float | None]:
    s, e = parse_time(start), parse_time(end)
    if s == 0:
        s = None
    if s is not None and e is not None and e <= s:
        raise ValueError("Das Ende muss nach dem Start liegen")
    return {"start": s, "end": e}


def fmt_time(secs: float) -> str:
    secs = int(round(secs))
    h, m, s = secs // 3600, secs % 3600 // 60, secs % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


@dataclass
class Item:
    url: str
    options: Options
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    title: str = ""
    thumbnail: str | None = None
    uploader: str | None = None
    duration: float | None = None
    playlist: str | None = None
    status: str = "preparing"
    progress: float = 0.0
    speed: float | None = None
    eta: float | None = None
    downloaded: float | None = None
    total: float | None = None
    filename: str | None = None   # relativ zu DOWNLOAD_DIR
    filesize: int | None = None
    error: str | None = None
    created: float = field(default_factory=time.time)
    finished: float | None = None
    owner: str | None = None      # Benutzername
    source: str | None = None     # z. B. "youtube", "soundcloud", "spotify"
    note: str | None = None       # kurzer Hinweis zum aktuellen Schritt
    spotify: dict[str, Any] | None = None   # Metadaten von Spotify bzw. Tidal (Titel, Interpreten, Album, Cover …)
    match_url: str | None = None  # gefundener Song auf YouTube Music
    keep: bool = False            # 📌 von der Auto-Löschung ausnehmen
    shared_with: list[str] = field(default_factory=list)
    library: str | None = None    # Pfad in der Mediathek (relativ), falls dorthin übernommen   # Benutzernamen (klein), die den Download sehen dürfen
    chapter: dict[str, Any] | None = None   # gesetzt, wenn dies ein Kapitel eines größeren Downloads ist

    def public(self) -> dict[str, Any]:
        d = asdict(self)
        d["title"] = self.title or self.url
        d["thumbnail"] = imgproxy.wrap(self.thumbnail)   # Bilder über den Server laden (Datenschutz)
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Item":
        d = dict(d)
        d["options"] = Options(**d.get("options", {}))
        known = cls.__dataclass_fields__.keys()
        return cls(**{k: v for k, v in d.items() if k in known})


class Manager:
    def __init__(self) -> None:
        self.items: dict[str, Item] = {}
        self.on_done = None   # wird nach jedem fertigen Download aufgerufen (Mediathek, Verlauf)
        self.quota_check = None   # (owner) → Fehlermeldung, falls das Speicher-Kontingent voll ist
        self.lock = threading.RLock()
        self.executor = ThreadPoolExecutor(max_workers=config.MAX_CONCURRENT, thread_name_prefix="dl")
        self.resolver = ThreadPoolExecutor(max_workers=4, thread_name_prefix="resolve")
        self.cancel_flags: dict[str, threading.Event] = {}
        self.subscribers: set[asyncio.Queue] = set()
        self.loop: asyncio.AbstractEventLoop | None = None
        self._last_emit: dict[str, float] = {}
        self._save_pending = False
        self.state_file = config.STATE_DIR / "state.json"
        # Statistik je Benutzer (bleibt auch nach dem Löschen der Dateien erhalten)
        self.stats: dict[str, dict[str, int]] = {}
        self.tmp_dir = config.STATE_DIR / "tmp"

    # ------------------------------------------------------------------ setup
    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        config.DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
        config.STATE_DIR.mkdir(parents=True, exist_ok=True)
        shutil.rmtree(self.tmp_dir, ignore_errors=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self._load()

    def _load(self) -> None:
        if not self.state_file.exists():
            return
        try:
            data = json.loads(self.state_file.read_text("utf-8"))
        except Exception as e:  # noqa: BLE001
            log.warning("Status-Datei konnte nicht gelesen werden: %s", e)
            return
        self.stats = {k: dict(v) for k, v in (data.get("stats") or {}).items() if isinstance(v, dict)}
        for raw in data.get("items", []):
            try:
                item = Item.from_dict(raw)
            except Exception:  # noqa: BLE001
                continue
            self.items[item.id] = item
        if "stats" not in data:  # Update von älterer Version: vorhandene Downloads nachzählen
            for item in self.items.values():
                if item.status == "done":
                    self._count(item)
        # Unterbrochene Downloads wieder einreihen
        for item in list(self.items.values()):
            if item.status in ACTIVE and item.source == "upload":   # hochgeladene Datei ist nach einem Neustart weg
                item.status, item.note = "error", None
                item.error = "Der Server wurde während der Umwandlung neu gestartet – bitte die Datei noch einmal hochladen."
                continue
            if item.status in ACTIVE:
                item.progress = 0
                if item.status == "preparing":
                    self._submit_resolve(item)
                else:
                    self._enqueue(item)
        log.info("%d Einträge geladen", len(self.items))

    def save(self) -> None:
        with self.lock:
            data = {"items": [asdict(i) for i in self.items.values()], "stats": self.stats}
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
        tmp.replace(self.state_file)

    def _schedule_save(self) -> None:
        if self._save_pending or not self.loop:
            return
        self._save_pending = True

        def do_save() -> None:
            self._save_pending = False
            try:
                self.save()
            except Exception as e:  # noqa: BLE001
                log.error("Speichern fehlgeschlagen: %s", e)

        self.loop.call_soon_threadsafe(lambda: self.loop.call_later(0.5, do_save))

    # ----------------------------------------------------------------- events
    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        self.subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self.subscribers.discard(q)

    def emit(self, event: str, data: Any) -> None:
        if not self.loop:
            return

        def push() -> None:
            for q in list(self.subscribers):
                try:
                    q.put_nowait((event, data))
                except asyncio.QueueFull:
                    pass

        self.loop.call_soon_threadsafe(push)

    def _update(self, item: Item, persist: bool = True) -> None:
        self.emit("update", item.public())
        if persist:
            self._schedule_save()

    def snapshot(self, visible=None) -> list[dict[str, Any]]:
        with self.lock:
            return [i.public() for i in self.items.values() if visible is None or visible(i)]

    # --------------------------------------------------------------- yt-dlp
    def _base_opts(self) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "cachedir": str(config.STATE_DIR / "cache"),
            "updatetime": False,  # Datei-Zeitstempel = Download-Zeit (wichtig für die Auto-Löschung)
            "windowsfilenames": config.WINDOWS_FILENAMES,
            "socket_timeout": 30,
            "retries": 10,
            "fragment_retries": 10,
        }
        if config.COOKIES_FILE.is_file():
            opts["cookiefile"] = str(config.COOKIES_FILE)
        opts.update(config.YTDL_EXTRA_OPTIONS)
        return opts

    def _download_opts(self, item: Item) -> dict[str, Any]:
        o = item.options
        opts = self._base_opts()
        target = config.DOWNLOAD_DIR
        if item.playlist and config.PLAYLIST_SUBFOLDER:
            target = target / _safe_dirname(item.playlist)
        pps: list[dict[str, Any]] = []

        if o.kind == "audio":
            opts["format"] = "bestaudio/best"
            # "original" = Tonspur ohne Neukodierung übernehmen (z. B. SoundCloud-MP3/Opus)
            codec = "best" if o.format == "original" else o.format
            pp: dict[str, Any] = {"key": "FFmpegExtractAudio", "preferredcodec": codec}
            if o.format in ("mp3", "m4a", "opus") and o.quality != "best":
                pp["preferredquality"] = o.quality
            elif o.format == "mp3":
                pp["preferredquality"] = "0"  # beste VBR-Qualität
            pps.append(pp)
            thumb_ok = o.format in ("mp3", "m4a", "opus", "flac", "original")
        else:
            sort = []
            if o.quality != "best":
                sort.append(f"res:{o.quality}")
            if o.format == "mp4":
                sort += ["ext:mp4:m4a", "vcodec:h264"]
            elif o.format == "webm":
                sort += ["ext:webm:webm"]
            opts["format"] = "bv*+ba/b"
            opts["format_sort"] = sort
            opts["merge_output_format"] = o.format
            if o.format == "webm":
                opts["format"] = "bv*[ext=webm]+ba[ext=webm]/bv*+ba/b"
            thumb_ok = o.format in ("mp4", "mkv")
            if o.format in ("mp4", "mkv"):
                # Einzeldateien (ohne Zusammenführen) ins gewünschte Format umpacken
                pps.append({"key": "FFmpegVideoRemuxer", "preferedformat": o.format})
            if o.subtitles:
                opts["writesubtitles"] = True
                opts["subtitleslangs"] = ["de.*", "en.*", "de", "en"]
                pps.append({"key": "FFmpegEmbedSubtitle", "already_have_subtitle": False})

        if o.sponsorblock:
            # Segmente von sponsor.ajay.app holen und herausschneiden (nur YouTube)
            pps.insert(0, {"key": "SponsorBlock", "categories": list(SPONSOR_CATEGORIES), "when": "after_filter"})
            pps.append({"key": "ModifyChapters", "remove_sponsor_segments": set(SPONSOR_CATEGORIES),
                        "force_keyframes": False})
        pps.append({"key": "FFmpegMetadata", "add_metadata": True, "add_chapters": True})
        if o.thumbnail and thumb_ok:
            opts["writethumbnail"] = True
            pps.append({"key": "FFmpegThumbnailsConvertor", "format": "jpg", "when": "before_dl"})
            pps.append({"key": "EmbedThumbnail", "already_have_thumbnail": False})

        opts["postprocessors"] = pps
        opts["paths"] = {"home": str(target), "temp": str(self.tmp_dir / item.id)}
        template = config.OUTPUT_TEMPLATE
        if o.cut:
            # Ausschnitt bekommt eigenen Namen, damit er die volle Version nicht überschreibt
            label = f"{fmt_time(o.start or 0)}-{fmt_time(o.end) if o.end is not None else 'Ende'}".replace(":", "-")
            if template.endswith(".%(ext)s"):
                template = template[: -len(".%(ext)s")] + f" (Ausschnitt {label}).%(ext)s"
            else:
                template += f" (Ausschnitt {label})"
            opts["download_ranges"] = download_range_func(None, [(o.start or 0, o.end if o.end is not None else float("inf"))])
            # Kein force_keyframes_at_cuts: bricht mit manchen ffmpeg-Versionen ab.
            # Videos werden daher am nächsten Keyframe geschnitten (≈ ±1 s), Audio exakt.
        opts["outtmpl"] = {"default": template}
        if o.chapters:
            # Kapitel landen in einem eigenen Ordner, benannt nach dem Video
            opts["outtmpl"]["chapter"] = "%(title)s/%(section_number)02d - %(section_title)s.%(ext)s"
        opts["noplaylist"] = True
        opts["progress_hooks"] = [lambda d: self._on_progress(item, d)]
        opts["postprocessor_hooks"] = [lambda d: self._on_postprocess(item, d)]
        return opts

    # -------------------------------------------------------------- resolve
    def add(self, urls: list[str], options: Options, owner: str | None = None) -> list[Item]:
        created = []
        for url in urls:
            item = Item(url=url, options=options, owner=owner)
            with self.lock:
                self.items[item.id] = item
            self.emit("added", item.public())
            self._submit_resolve(item)
            created.append(item)
        self._schedule_save()
        return created

    def _submit_resolve(self, item: Item) -> None:
        item.status = "preparing"
        self.resolver.submit(self._resolve, item)

    def _resolve(self, item: Item) -> None:
        if spotify.parse_url(item.url) or tidal.parse_url(item.url):
            self._resolve_spotify(item)
            return
        opts = self._base_opts()
        opts.update({"extract_flat": "in_playlist", "skip_download": True,
                     "noplaylist": not item.options.playlist})
        if config.PLAYLIST_LIMIT > 0:
            opts["playlistend"] = config.PLAYLIST_LIMIT
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(item.url, download=False)
        except Exception as e:  # noqa: BLE001
            self._fail(item, e)
            return
        if item.status == "cancelled":
            return

        if info.get("_type") in ("playlist", "multi_video") and info.get("entries") is not None:
            entries = [e for e in info["entries"] if e]
            ptitle = info.get("title") or info.get("id") or "Playlist"
            if not entries:
                self._fail(item, Exception("Playlist ist leer"))
                return
            # Platzhalter entfernen, Einträge einzeln einreihen
            with self.lock:
                self.items.pop(item.id, None)
            self.emit("removed", {"id": item.id, "owner": item.owner, "shared_with": item.shared_with})
            for e in entries:
                url = e.get("webpage_url") or e.get("url")
                if not url:
                    continue
                child = Item(url=url, options=item.options, playlist=ptitle, owner=item.owner)
                child.title = e.get("title") or ""
                child.thumbnail = _thumb(e)
                child.duration = e.get("duration")
                child.uploader = e.get("uploader") or e.get("channel")
                child.source = _source(e) or _source(info)
                with self.lock:
                    self.items[child.id] = child
                self.emit("added", child.public())
                self._enqueue(child)
            self._schedule_save()
            return

        item.title = info.get("title") or item.title
        item.thumbnail = _thumb(info)
        item.duration = info.get("duration")
        item.uploader = info.get("uploader") or info.get("channel")
        item.source = _source(info)
        item.url = info.get("webpage_url") or item.url
        self._enqueue(item)

    def _resolve_spotify(self, item: Item) -> None:
        # Spotify liefert nur Musik → immer Audio
        o = item.options
        if o.kind != "audio" or o.format not in AUDIO_FORMATS:
            item.options = replace(o, kind="audio", format="mp3", quality="best" if o.kind != "audio" else o.quality)
        try:
            svc = tidal if tidal.parse_url(item.url) else spotify
            name = "tidal" if svc is tidal else "spotify"
            data = svc.resolve(item.url)
            if name == "tidal" and data["kind"] == "album" and data["tracks"][0].get("album"):
                data["title"] = data["tracks"][0]["album"]
        except Exception as e:  # noqa: BLE001
            self._fail(item, e)
            return
        if item.status == "cancelled":
            return
        tracks = data["tracks"]
        if not tracks:
            self._fail(item, Exception("Keine Songs gefunden (privat oder leer?)"))
            return

        def fill(target: Item, t: dict[str, Any], cover: str | None) -> None:
            artists = t.get("artists") or []
            target.spotify = t
            target.title = f"{', '.join(artists)} - {t['title']}" if artists else (t.get("title") or "")
            target.uploader = ", ".join(artists) or None
            target.duration = t.get("duration")
            target.thumbnail = t.get("cover") or cover
            target.source = name

        if data["kind"] == "track":
            fill(item, tracks[0], data.get("cover"))
            item.url = track_url(name, tracks[0]["id"])
            self._enqueue(item)
            return

        if config.PLAYLIST_LIMIT > 0:
            tracks = tracks[:config.PLAYLIST_LIMIT]
        ptitle = data["title"] + (" (Top-Songs)" if data["kind"] == "artist" else "")
        album_cover = data.get("cover") if data["kind"] == "album" else None
        with self.lock:
            self.items.pop(item.id, None)
        self.emit("removed", {"id": item.id, "owner": item.owner, "shared_with": item.shared_with})
        for t in tracks:
            child = Item(url=track_url(name, t["id"]), options=item.options, playlist=ptitle,
                         owner=item.owner)
            if data["kind"] == "album":
                t = {**t, "album": data["title"]}
            fill(child, t, album_cover)
            with self.lock:
                self.items[child.id] = child
            self.emit("added", child.public())
            self._enqueue(child)
        self._schedule_save()

    def _prepare_spotify(self, item: Item) -> str:
        """Ergänzt Metadaten und sucht den passenden Song. Gibt die Download-URL zurück."""
        if item.match_url:
            return item.match_url
        item.note = "Suche den Song auf YouTube Music…"
        self._update(item, persist=False)
        svc = tidal if item.source == "tidal" else spotify
        details = svc.track_details(item.spotify or {})
        item.spotify = details
        item.thumbnail = details.get("cover") or item.thumbnail
        match = spotify.find_match(details, self._base_opts())
        if not match:
            raise Exception("Kein passender Song auf YouTube Music gefunden")
        item.match_url = match
        item.note = None
        self._update(item)
        return match

    # ------------------------------------------------------------- download
    def _enqueue(self, item: Item) -> None:
        item.status = "queued"
        item.error = None
        item.progress = 0
        flag = threading.Event()
        self.cancel_flags[item.id] = flag
        self._update(item)
        self.executor.submit(self._download, item, flag)

    def _download(self, item: Item, flag: threading.Event) -> None:
        # Veraltete Aufträge (abgebrochen / neu eingereiht) überspringen
        if item.status != "queued" or flag.is_set() or self.cancel_flags.get(item.id) is not flag:
            return
        if self.quota_check and item.owner:
            full = self.quota_check(item.owner)
            if full:
                item.status = "error"
                item.error = full
                item.finished = time.time()
                self.cancel_flags.pop(item.id, None)
                self._update(item)
                return
        item.status = "downloading"
        self._update(item)
        tmp = self.tmp_dir / item.id
        try:
            url = item.url
            if item.spotify is not None:
                url = self._prepare_spotify(item)
                if flag.is_set():
                    raise DownloadCancelled("Abgebrochen")
            splitter = None
            with yt_dlp.YoutubeDL(self._download_opts(item)) as ydl:
                if item.spotify is not None:
                    ydl.add_post_processor(spotify.SpotifyMetadataPP(item.spotify), when="pre_process")
                if item.options.chapters:
                    splitter = _ChapterSplitter(ydl, item)
                    ydl.add_post_processor(splitter, when="post_process")
                info = ydl.extract_info(url, download=True)
            path = None
            reqs = (info or {}).get("requested_downloads") or []
            if reqs:
                path = reqs[0].get("filepath")
            path = path or (info or {}).get("filepath")
            if path:
                p = Path(path).resolve()
                try:
                    item.filename = str(p.relative_to(config.DOWNLOAD_DIR))
                except ValueError:
                    item.filename = p.name
                if p.exists():
                    item.filesize = p.stat().st_size
            item.note = None
            if info and item.spotify is None:
                item.title = info.get("title") or item.title
                item.thumbnail = item.thumbnail or _thumb(info)
            if splitter and splitter.files:
                self._finish_chapters(item, splitter.files, info or {})
                return
            if item.options.lyrics and path and item.options.kind == "audio":
                from . import lyrics
                p = Path(path)
                if p.is_file() and tags.supported(p):
                    item.note = "Songtext wird gesucht …"
                    self._update(item)
                    item.note = None if lyrics.auto_embed(item, p) else "Kein Songtext gefunden"
                    item.filesize = p.stat().st_size
            item.status = "done"
            self._count(item)
            item.progress = 100
            item.speed = item.eta = None
            item.finished = time.time()
            self._update(item)
            if self.on_done:
                try:
                    self.on_done(item)
                except Exception as e:  # noqa: BLE001
                    log.warning("Nachbearbeitung fehlgeschlagen: %s", e)
        except DownloadCancelled:
            item.status = "cancelled"
            item.speed = item.eta = None
            item.finished = time.time()
            self._update(item)
        except Exception as e:  # noqa: BLE001
            if flag.is_set():
                item.status = "cancelled"
                item.finished = time.time()
                self._update(item)
            else:
                self._fail(item, e)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
            if self.cancel_flags.get(item.id) is flag:
                self.cancel_flags.pop(item.id, None)
            self._last_emit.pop(item.id, None)

    def _finish_chapters(self, item: Item, files: list[tuple[int, dict[str, Any], str]], info: dict[str, Any]) -> None:
        """Ersetzt den Eintrag durch je einen Eintrag pro Kapitel; die Gesamtdatei wird gelöscht."""
        full = self.file_path(item)
        title = item.title or info.get("title") or "Kapitel"
        artist = item.uploader or info.get("artist") or info.get("uploader")
        now = time.time()
        children = []
        for number, chapter, filepath in files:
            p = Path(filepath).resolve()
            if not p.is_file() or config.DOWNLOAD_DIR not in p.parents:
                continue
            ctitle = chapter.get("title") or f"Kapitel {number}"
            if item.options.kind == "audio" and tags.supported(p):
                try:  # sinnvolle Tags pro Kapitel: Titel = Kapitel, Album = Video
                    tags.write(p, ctitle, artist or "", title, None)
                    tags.set_track(p, number, len(files))
                except Exception as e:  # noqa: BLE001
                    log.debug("Kapitel-Tags für %s nicht gesetzt: %s", p, e)
            child = Item(url=item.url, options=item.options, owner=item.owner, source=item.source,
                         title=ctitle, thumbnail=item.thumbnail, uploader=artist, playlist=title,
                         status="done", progress=100, finished=now, created=item.created + number / 1000,
                         filename=str(p.relative_to(config.DOWNLOAD_DIR)), filesize=p.stat().st_size,
                         duration=(chapter.get("end_time") or 0) - (chapter.get("start_time") or 0) or None,
                         chapter={"number": number, "count": len(files), "start": chapter.get("start_time"),
                                  "end": chapter.get("end_time")})
            children.append(child)
        if not children:  # Aufteilen fehlgeschlagen → normalen Download behalten
            item.status, item.progress, item.finished = "done", 100, now
            self._count(item)
            self._update(item)
            return
        if full and full.is_file():
            full.unlink(missing_ok=True)
        with self.lock:
            self.items.pop(item.id, None)
            for c in children:
                self.items[c.id] = c
        self.emit("removed", {"id": item.id, "owner": item.owner, "shared_with": item.shared_with})
        for n, c in enumerate(children):
            self._count(c, downloads=1 if n == 0 else 0)  # ein Video = ein Download
            self.emit("added", c.public())
        self._schedule_save()
        log.info("„%s“ in %d Kapitel aufgeteilt", title, len(children))

    def set_shared(self, item_id: str, names: list[str]) -> Item | None:
        item = self.items.get(item_id)
        if not item:
            return None
        before = set(item.shared_with)
        item.shared_with = sorted(set(names))
        # Wer nicht mehr berechtigt ist, bekommt den Eintrag entfernt
        for gone in before - set(item.shared_with):
            self.emit("revoked", {"id": item.id, "user": gone})
        self._update(item)
        return item

    def set_keep(self, item_id: str, keep: bool) -> Item | None:
        item = self.items.get(item_id)
        if not item:
            return None
        item.keep = bool(keep)
        self._update(item)
        return item

    def _on_progress(self, item: Item, d: dict[str, Any]) -> None:
        flag = self.cancel_flags.get(item.id)
        if flag and flag.is_set():
            raise DownloadCancelled("Abgebrochen")
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            done = d.get("downloaded_bytes")
            if total and done:
                item.progress = round(min(99.9, done / total * 100), 1)
            item.speed = d.get("speed")
            item.eta = d.get("eta")
            item.downloaded = done
            item.total = total
            now = time.monotonic()
            if now - self._last_emit.get(item.id, 0) > 0.4:
                self._last_emit[item.id] = now
                self._update(item, persist=False)
        elif d.get("status") == "finished":
            item.progress = 99.9
            self._update(item, persist=False)

    def _on_postprocess(self, item: Item, d: dict[str, Any]) -> None:
        if d.get("status") == "started" and item.status != "processing":
            item.status = "processing"
            item.speed = item.eta = None
            self._update(item, persist=False)

    def _fail(self, item: Item, e: Exception) -> None:
        msg = str(e)
        try:  # Selbstheilung über typische „YouTube hat etwas geändert“-Fehler informieren
            healer.report_failure(item.id, re.sub(r"\x1b\[[0-9;]*m", "", msg), item.url)
        except Exception:  # noqa: BLE001
            pass
        if msg.startswith("ERROR: "):
            msg = msg[7:]
        msg = re.sub(r"\x1b\[[0-9;]*m", "", msg)
        if "confirm you" in msg and "not a bot" in msg:
            msg = ("YouTube verlangt eine Anmeldung („Bist du ein Bot?“). Lösung: In den Einstellungen "
                   "eine cookies.txt hochladen oder yt-dlp aktualisieren.")
        elif "Video unavailable" in msg:
            msg = "Video nicht verfügbar (gelöscht, privat oder in deinem Land gesperrt)."
        item.status = "error"
        item.note = None
        item.error = msg[:1000]
        item.speed = item.eta = None
        item.finished = time.time()
        log.warning("Fehler bei %s: %s", item.url, msg)
        self._update(item)

    # -------------------------------------------------------------- actions
    def get(self, item_id: str) -> Item | None:
        return self.items.get(item_id)

    def cancel(self, item_id: str) -> bool:
        item = self.items.get(item_id)
        if not item or item.status not in ACTIVE:
            return False
        flag = self.cancel_flags.get(item_id)
        if flag:
            flag.set()
        if item.status in ("queued", "preparing"):
            item.status = "cancelled"
            item.finished = time.time()
            self._update(item)
        return True

    def add_upload(self, src: Path, name: str, options: Options, owner: str, info: dict[str, Any]) -> Item:
        """Hochgeladene Datei umwandeln – läuft in der normalen Warteschlange (gleiche Parallelität)."""
        from . import convert
        item = Item(url="", options=options, owner=owner, source="upload")
        item.title = info.get("title") or Path(name).stem
        item.uploader = info.get("artist")
        item.duration = info.get("duration")
        item.status = "queued"
        item.note = "Hochgeladen – wartet aufs Umwandeln"
        flag = threading.Event()
        self.cancel_flags[item.id] = flag
        with self.lock:
            self.items[item.id] = item
        self.emit("added", item.public())
        self._update(item)
        self.executor.submit(convert.run, self, item, src, info, flag)
        return item

    def retry(self, item_id: str) -> bool:
        item = self.items.get(item_id)
        if not item or item.status not in FINISHED or item.source == "upload":
            return False
        item.finished = None
        if item.status == "error":
            item.match_url = None
        item.filename = None
        item.filesize = None
        if item.title:
            self._enqueue(item)
        else:
            self._submit_resolve(item)
            self._update(item)
        return True

    def remove(self, item_id: str, delete_file: bool) -> bool:
        item = self.items.get(item_id)
        if not item:
            return False
        if item.status in ACTIVE:
            self.cancel(item_id)
        if delete_file:
            self.delete_file(item)
        with self.lock:
            self.items.pop(item_id, None)
        self.emit("removed", {"id": item_id, "owner": item.owner, "shared_with": item.shared_with})
        self._schedule_save()
        return True

    def delete_file(self, item: Item) -> None:
        path = self.file_path(item)
        if path and path.is_file():
            try:
                path.unlink()
                parent = path.parent
                if parent != config.DOWNLOAD_DIR and not any(parent.iterdir()):
                    parent.rmdir()
            except OSError as e:
                log.warning("Datei konnte nicht gelöscht werden: %s", e)

    def clear(self, which: str, delete_files: bool, visible=None) -> int:
        statuses = {"done": ("done",), "failed": ("error", "cancelled"), "finished": FINISHED}.get(which, ())
        ids = [i.id for i in self.items.values() if i.status in statuses and (visible is None or visible(i))]
        for i in ids:
            self.remove(i, delete_files)
        return len(ids)

    def file_path(self, item: Item) -> Path | None:
        if not item.filename:
            return None
        p = (config.DOWNLOAD_DIR / item.filename).resolve()
        if config.DOWNLOAD_DIR not in p.parents:
            return None
        return p

    def purge_downloads(self) -> tuple[int, int]:
        """Löscht alle Dateien im Download-Ordner und entfernt fertige Einträge.

        Laufende Downloads schreiben in einen separaten Temp-Ordner und bleiben unberührt.
        Gibt (Anzahl Dateien, freigegebene Bytes) zurück.
        """
        active_files = {self.file_path(i) for i in self.items.values() if i.status in ACTIVE or i.keep}
        count = freed = 0
        root = config.DOWNLOAD_DIR
        for path in sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            try:
                if path.is_symlink() or path.is_file():
                    if path in active_files:
                        continue
                    size = path.lstat().st_size
                    path.unlink()
                    count += 1
                    freed += size
                elif path.is_dir() and not any(path.iterdir()):
                    path.rmdir()
            except OSError as e:
                log.warning("Konnte %s nicht löschen: %s", path, e)
        for item in [i for i in self.items.values() if i.status in FINISHED and not i.keep]:
            with self.lock:
                self.items.pop(item.id, None)
            self.emit("removed", {"id": item.id, "owner": item.owner, "shared_with": item.shared_with})
        self._schedule_save()
        log.info("Speicher geleert: %d Dateien, %d Bytes", count, freed)
        return count, freed

    # ------------------------------------------------------------ statistik
    def _count(self, item: Item, downloads: int = 1) -> None:
        key = (item.owner or "").lower()
        if not key:
            return
        with self.lock:
            st = self.stats.setdefault(key, {"downloads": 0, "bytes": 0})
            st["downloads"] = st.get("downloads", 0) + downloads
            st["bytes"] = st.get("bytes", 0) + int(item.filesize or 0)

    def usage(self) -> dict[str, dict[str, int]]:
        """Je Benutzer: Downloads gesamt, Datenmenge gesamt, aktuell belegter Speicher."""
        out: dict[str, dict[str, int]] = {}
        with self.lock:
            for key, st in self.stats.items():
                out[key] = {"downloads": st.get("downloads", 0), "bytes_total": st.get("bytes", 0),
                            "files_now": 0, "bytes_now": 0}
            for item in self.items.values():
                if item.status != "done" or not item.owner:
                    continue
                path = self.file_path(item)
                try:
                    size = path.stat().st_size if path else 0
                except OSError:
                    continue
                u = out.setdefault(item.owner.lower(), {"downloads": 0, "bytes_total": 0, "files_now": 0, "bytes_now": 0})
                u["files_now"] += 1
                u["bytes_now"] += size
                if item.keep:
                    u["bytes_kept"] = u.get("bytes_kept", 0) + size
        return out

    # ------------------------------------------------------- auto-löschung
    def cleanup_expired(self) -> tuple[int, int]:
        """Löscht Dateien und fertige Einträge, die älter als RETENTION_HOURS sind."""
        if config.RETENTION_HOURS <= 0:
            return 0, 0
        cutoff = time.time() - config.RETENTION_HOURS * 3600
        protected = {self.file_path(i) for i in self.items.values() if i.status in ACTIVE or i.keep}
        files = freed = 0
        root = config.DOWNLOAD_DIR
        for path in sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            try:
                if path.is_symlink() or path.is_file():
                    st = path.lstat()
                    # ctime = Zeitpunkt, an dem die Datei hier angelegt wurde
                    if path in protected or max(st.st_mtime, st.st_ctime) > cutoff:
                        continue
                    path.unlink()
                    files += 1
                    freed += st.st_size
                elif path.is_dir() and not any(path.iterdir()):
                    path.rmdir()
            except OSError as e:
                log.warning("Auto-Löschung: %s nicht gelöscht: %s", path, e)
        old = [i for i in self.items.values()
               if i.status in FINISHED and not i.keep and (i.finished or i.created) < cutoff]
        for item in old:
            with self.lock:
                self.items.pop(item.id, None)
            self.emit("removed", {"id": item.id, "owner": item.owner, "shared_with": item.shared_with})
        if files or old:
            self._schedule_save()
            log.info("Auto-Löschung: %d Dateien (%d Bytes) und %d Einträge entfernt", files, freed, len(old))
        return files, freed

    def active_count(self) -> int:
        return sum(1 for i in self.items.values() if i.status in ("downloading", "processing"))


SPONSOR_CATEGORIES = ("sponsor", "selfpromo", "interaction", "intro", "outro", "music_offtopic")


def track_url(service: str, track_id: str) -> str:
    return f"https://tidal.com/track/{track_id}" if service == "tidal" else f"https://open.spotify.com/track/{track_id}"


class _ChapterSplitter(FFmpegSplitChaptersPP):
    """Teilt anhand der Kapitel und merkt sich die erzeugten Dateien."""

    def __init__(self, downloader, item: Item):
        super().__init__(downloader, force_keyframes=False)
        self.item = item
        self.files: list[tuple[int, dict[str, Any], str]] = []

    def _ffmpeg_args_for_chapter(self, number, chapter, info):
        result = super()._ffmpeg_args_for_chapter(number, chapter, info)
        if result:
            self.files.append((number, dict(chapter), result[0]))
        return result


def _source(info: dict[str, Any]) -> str | None:
    key = str(info.get("extractor_key") or info.get("ie_key") or info.get("extractor") or "").lower()
    for name in ("soundcloud", "youtube", "vimeo", "twitch", "tiktok", "instagram", "twitter", "bandcamp",
                 "mixcloud", "reddit", "facebook", "dailymotion"):
        if name in key:
            return name
    return key.split(":")[0] or None


SEARCH_PREFIX = {"soundcloud": "scsearch", "youtube": "ytsearch"}


def search(source: str, query: str, limit: int = 12) -> list[dict[str, Any]]:
    prefix = SEARCH_PREFIX[source]
    opts = manager._base_opts()
    opts.update({"extract_flat": "in_playlist", "skip_download": True})
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"{prefix}{limit}:{query}", download=False)
    out = []
    for e in (info or {}).get("entries") or []:
        if not e:
            continue
        url = e.get("webpage_url") or e.get("url")
        if not url:
            continue
        out.append({"url": url, "title": e.get("title") or url, "uploader": e.get("uploader") or e.get("channel"),
                    "duration": e.get("duration"), "thumbnail": imgproxy.wrap(_thumb(e)), "source": source})
    return out


def _thumb(info: dict[str, Any]) -> str | None:
    if info.get("thumbnail"):
        return info["thumbnail"]
    thumbs = info.get("thumbnails") or []
    if thumbs:
        return thumbs[-1].get("url")
    if info.get("ie_key") == "Youtube" or "youtube" in str(info.get("extractor_key", "")).lower():
        vid = info.get("id")
        if vid:
            return f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
    return None


def _safe_dirname(name: str) -> str:
    bad = '<>:"/\\|?*\0'
    cleaned = "".join("_" if c in bad or ord(c) < 32 else c for c in name).strip(" .")
    return cleaned[:150] or "Playlist"


manager = Manager()
