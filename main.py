import asyncio
import base64
import io
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Dict, Literal, Optional
from urllib.parse import parse_qs, urlparse

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from mutagen.id3 import APIC, ID3, TALB, TIT2, TPE1, USLT, ID3NoHeaderError
from mutagen.mp4 import MP4, MP4Cover
from PIL import Image
from pydantic import BaseModel, Field

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("omnivision-converter")

DOWNLOAD_DIR = Path(os.getenv("DOWNLOAD_DIR", "/tmp/omnivision_downloads")).resolve()
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

FILE_TTL_SECONDS = int(os.getenv("FILE_TTL_SECONDS", "1800"))
MAX_CONCURRENT_JOBS = int(os.getenv("MAX_CONCURRENT_JOBS", "2"))
YTDLP_TIMEOUT_SECONDS = int(os.getenv("YTDLP_TIMEOUT_SECONDS", "180"))
FFMPEG_TIMEOUT_SECONDS = int(os.getenv("FFMPEG_TIMEOUT_SECONDS", "180"))
POT_SERVER_URL = os.getenv("POT_SERVER_URL", "http://127.0.0.1:4416")

YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "www.youtu.be",
}
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")

app = FastAPI(title="OmniVision Converter API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition"],
)

jobs: Dict[str, dict] = {}
conversion_semaphore = asyncio.Semaphore(MAX_CONCURRENT_JOBS)


class ConvertRequest(BaseModel):
    url: str = Field(..., min_length=5, max_length=2048)
    format_type: Literal["m4a", "mp3", "mp4"] = "m4a"
    quality: Optional[str] = "ultra"
    custom_lyrics: Optional[str] = None
    custom_title: Optional[str] = None
    custom_artist: Optional[str] = None
    api_key: Optional[str] = None


def extract_youtube_video_id(raw_url: str) -> Optional[str]:
    text = (raw_url or "").strip()
    if not text:
        return None
    if VIDEO_ID_RE.match(text):
        return text

    try:
        parsed = urlparse(text)
    except ValueError:
        return None

    if parsed.scheme not in ("http", "https"):
        return None

    host = (parsed.hostname or "").lower()
    if host not in YOUTUBE_HOSTS:
        return None

    path_parts = [p for p in parsed.path.split("/") if p]
    candidate = None

    if host in ("youtu.be", "www.youtu.be"):
        if path_parts:
            candidate = path_parts[0]
    elif parsed.path == "/watch":
        candidate = parse_qs(parsed.query).get("v", [None])[0]
    elif len(path_parts) >= 2 and path_parts[0] in ("shorts", "embed", "live", "v"):
        candidate = path_parts[1]

    if candidate and VIDEO_ID_RE.match(candidate):
        return candidate
    return None


def sanitize_filename(name: str, max_len: int = 120) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|#%]+', " ", name or "")
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ._-")
    if not cleaned:
        cleaned = "omnivision-track"
    return cleaned[:max_len].strip(" ._-") or "omnivision-track"


def clean_metadata_title(raw_title: str) -> str:
    title = re.sub(
        r"\s*[\(\[]\s*(official\s*(music\s*)?video|official\s*audio|lyric\s*video|lyrics?|4k\s*remaster|hd|hq|remastered|audio|video\s*oficial|letra)\s*[\)\]]",
        "",
        raw_title or "",
        flags=re.IGNORECASE,
    )
    return re.sub(r"\s+", " ", title).strip() or raw_title.strip()


def resolve_cookies_file() -> Optional[str]:
    cookies_path = Path("/tmp/omnivision_cookies.txt")
    raw_b64 = os.getenv("YOUTUBE_COOKIES_B64", "").strip()
    raw_txt = os.getenv("YOUTUBE_COOKIES", "").strip()

    if raw_b64:
        try:
            decoded = base64.b64decode(raw_b64).decode("utf-8")
            cookies_path.write_text(decoded, encoding="utf-8")
            os.chmod(cookies_path, 0o600)
            return str(cookies_path)
        except Exception as exc:
            logger.warning("Invalid YOUTUBE_COOKIES_B64: %s", exc)
            return None

    if raw_txt:
        cookies_path.write_text(raw_txt, encoding="utf-8")
        os.chmod(cookies_path, 0o600)
        return str(cookies_path)

    return None


def cleanup_expired_files() -> None:
    now = time.time()
    for path in DOWNLOAD_DIR.iterdir():
        if not path.is_file():
            continue
        try:
            if now - path.stat().st_mtime > FILE_TTL_SECONDS:
                path.unlink(missing_ok=True)
        except OSError:
            pass

    stale_jobs = [
        jid
        for jid, info in list(jobs.items())
        if now - info.get("updated_at", now) > FILE_TTL_SECONDS
    ]
    for jid in stale_jobs:
        jobs.pop(jid, None)


def fetch_square_cover_jpeg(video_id: str, fallback_url: Optional[str] = None) -> Optional[bytes]:
    candidates = [
        f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg",
        f"https://i.ytimg.com/vi/{video_id}/sddefault.jpg",
        f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
    ]
    if fallback_url:
        candidates.append(fallback_url)

    with httpx.Client(timeout=15.0, follow_redirects=True) as client:
        for url in candidates:
            try:
                resp = client.get(url)
                if resp.status_code != 200 or len(resp.content) < 2000:
                    continue
                img = Image.open(io.BytesIO(resp.content)).convert("RGB")
                w, h = img.size
                # Ignore YouTube's tiny 120x90 placeholder image
                if w < 200 or h < 150:
                    continue
                # Center-crop to 1:1 square for Apple Music artwork
                side = min(w, h)
                left = (w - side) // 2
                top = (h - side) // 2
                img = img.crop((left, top, left + side, top + side))
                if side > 1200:
                    img = img.resize((1200, 1200), Image.Resampling.LANCZOS)
                out = io.BytesIO()
                img.save(out, format="JPEG", quality=92, optimize=True)
                return out.getvalue()
            except Exception as exc:
                logger.debug("Cover candidate failed (%s): %s", url, exc)
    return None


def embed_m4a_tags(
    file_path: Path,
    title: str,
    artist: str,
    lyrics: Optional[str],
    cover_jpeg: Optional[bytes],
) -> None:
    audio = MP4(str(file_path))
    if audio.tags is None:
        audio.add_tags()
    audio.tags["\xa9nam"] = [title]
    audio.tags["\xa9ART"] = [artist]
    audio.tags["aART"] = [artist]
    audio.tags["\xa9alb"] = [f"{title} - Single"]
    if lyrics and lyrics.strip():
        audio.tags["\xa9lyr"] = [lyrics.strip()]
    if cover_jpeg:
        audio.tags["covr"] = [MP4Cover(cover_jpeg, imageformat=MP4Cover.FORMAT_JPEG)]
    audio.save()


def embed_mp3_tags(
    file_path: Path,
    title: str,
    artist: str,
    lyrics: Optional[str],
    cover_jpeg: Optional[bytes],
) -> None:
    try:
        tags = ID3(str(file_path))
    except ID3NoHeaderError:
        tags = ID3()

    tags.delall("TIT2")
    tags.delall("TPE1")
    tags.delall("TALB")
    tags.delall("USLT")
    tags.delall("APIC")

    tags.add(TIT2(encoding=3, text=title))
    tags.add(TPE1(encoding=3, text=artist))
    tags.add(TALB(encoding=3, text=f"{title} - Single"))
    if lyrics and lyrics.strip():
        tags.add(USLT(encoding=3, lang="eng", desc="", text=lyrics.strip()))
    if cover_jpeg:
        tags.add(
            APIC(
                encoding=3,
                mime="image/jpeg",
                type=3,
                desc="Cover",
                data=cover_jpeg,
            )
        )
    tags.save(str(file_path), v2_version=3)


def run_ytdlp_with_fallbacks(
    canonical_url: str,
    work_dir: Path,
    format_selector: str,
    merge_mp4: bool = False,
) -> Path:
    cookies_file = resolve_cookies_file()
    output_template = str(work_dir / "source.%(ext)s")

    # Multiple client strategies to maximize compatibility on cloud IPs
    strategies = [
        ("default+pot", [], True),
        ("mweb+tv+safari", ["--extractor-args", "youtube:player_client=mweb,tv,web_safari"], True),
        ("android_vr+ios", ["--extractor-args", "youtube:player_client=android_vr,ios"], False),
    ]

    last_error = "No se pudo descargar el video desde YouTube."

    for name, extra_args, allow_cookies in strategies:
        # Clean previous partial files in work_dir before retry
        for existing in work_dir.glob("source.*"):
            existing.unlink(missing_ok=True)

        cmd = [
            "yt-dlp",
            "--no-playlist",
            "--no-part",
            "--force-ipv4",
            "--retries",
            "2",
            "--fragment-retries",
            "2",
            "-f",
            format_selector,
            "-o",
            output_template,
        ]
        if merge_mp4:
            cmd.extend(["--merge-output-format", "mp4"])
        if allow_cookies and cookies_file:
            cmd.extend(["--cookies", cookies_file])
        cmd.extend(extra_args)
        cmd.append(canonical_url)

        logger.info("Running yt-dlp strategy=%s url=%s", name, canonical_url)
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=YTDLP_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            last_error = "Tiempo de espera agotado al descargar desde YouTube."
            logger.warning("yt-dlp timed out on strategy=%s", name)
            continue

        if proc.returncode == 0:
            files = [
                f
                for f in work_dir.glob("source.*")
                if f.is_file() and f.stat().st_size > 0 and not f.name.endswith(".part")
            ]
            if files:
                logger.info("yt-dlp succeeded with strategy=%s file=%s", name, files[0].name)
                return files[0]

        stderr_lines = [line.strip() for line in (proc.stderr or "").splitlines() if line.strip()]
        error_summary = stderr_lines[-1] if stderr_lines else f"yt-dlp exited with code {proc.returncode}"
        last_error = error_summary
        logger.warning("yt-dlp strategy=%s failed: %s", name, error_summary)

    # Translate common YouTube bot block message into helpful Spanish
    if "not a bot" in last_error.lower() or "sign in to confirm" in last_error.lower():
        raise RuntimeError(
            "YouTube solicitó verificación anti-bot en el servidor. "
            "Intenta de nuevo en unos segundos o configura YOUTUBE_COOKIES_B64 en Render."
        )
    raise RuntimeError(last_error)


def probe_video_metadata(canonical_url: str, fallback_id: str) -> tuple[str, str, Optional[str]]:
    title = f"YouTube {fallback_id}"
    artist = "YouTube"
    thumb_url = None
    try:
        with httpx.Client(timeout=10.0, follow_redirects=True) as client:
            resp = client.get(
                "https://www.youtube.com/oembed",
                params={"url": canonical_url, "format": "json"},
            )
            if resp.status_code == 200:
                data = resp.json()
                title = clean_metadata_title(data.get("title") or title)
                artist = (data.get("author_name") or artist).strip()
                thumb_url = data.get("thumbnail_url")
    except Exception:
        pass
    return title, artist, thumb_url


def convert_sync(job_id: str, req: ConvertRequest, video_id: str) -> str:
    canonical_url = f"https://www.youtube.com/watch?v={video_id}"
    fallback_title, fallback_artist, fallback_thumb = probe_video_metadata(canonical_url, video_id)

    title = (req.custom_title or "").strip() or fallback_title
    artist = (req.custom_artist or "").strip() or fallback_artist

    base_name = sanitize_filename(f"{artist} - {title}" if artist and artist.lower() != "youtube" else title)
    ext = req.format_type
    final_filename = f"{base_name}.{ext}"
    final_path = DOWNLOAD_DIR / final_filename

    # Avoid overwriting another active download with the same name
    if final_path.exists():
        final_filename = f"{base_name} ({job_id[:6]}).{ext}"
        final_path = DOWNLOAD_DIR / final_filename

    with tempfile.TemporaryDirectory(prefix=f"omni_{job_id[:8]}_") as tmp:
        work_dir = Path(tmp)

        if req.format_type == "m4a":
            src = run_ytdlp_with_fallbacks(
                canonical_url,
                work_dir,
                format_selector="bestaudio[ext=m4a]/bestaudio/best",
            )
            out_file = work_dir / "output.m4a"
            ff_cmd = [
                "ffmpeg",
                "-y",
                "-i",
                str(src),
                "-vn",
                "-c:a",
                "aac",
                "-b:a",
                "256k",
                "-movflags",
                "+faststart",
                str(out_file),
            ]
            proc = subprocess.run(ff_cmd, capture_output=True, text=True, timeout=FFMPEG_TIMEOUT_SECONDS)
            if proc.returncode != 0 or not out_file.exists():
                raise RuntimeError("Error al convertir audio a M4A con FFmpeg.")

            cover_jpeg = fetch_square_cover_jpeg(video_id, fallback_thumb)
            embed_m4a_tags(out_file, title=title, artist=artist, lyrics=req.custom_lyrics, cover_jpeg=cover_jpeg)
            shutil.move(str(out_file), str(final_path))

        elif req.format_type == "mp3":
            src = run_ytdlp_with_fallbacks(
                canonical_url,
                work_dir,
                format_selector="bestaudio/best",
            )
            out_file = work_dir / "output.mp3"
            ff_cmd = [
                "ffmpeg",
                "-y",
                "-i",
                str(src),
                "-vn",
                "-c:a",
                "libmp3lame",
                "-b:a",
                "320k",
                "-id3v2_version",
                "3",
                str(out_file),
            ]
            proc = subprocess.run(ff_cmd, capture_output=True, text=True, timeout=FFMPEG_TIMEOUT_SECONDS)
            if proc.returncode != 0 or not out_file.exists():
                raise RuntimeError("Error al convertir audio a MP3 con FFmpeg.")

            cover_jpeg = fetch_square_cover_jpeg(video_id, fallback_thumb)
            embed_mp3_tags(out_file, title=title, artist=artist, lyrics=req.custom_lyrics, cover_jpeg=cover_jpeg)
            shutil.move(str(out_file), str(final_path))

        elif req.format_type == "mp4":
            src = run_ytdlp_with_fallbacks(
                canonical_url,
                work_dir,
                format_selector=(
                    "bestvideo[ext=mp4][vcodec^=avc1][height<=1080]+bestaudio[ext=m4a]/"
                    "bestvideo[height<=1080]+bestaudio/best[ext=mp4]/best"
                ),
                merge_mp4=True,
            )
            out_file = work_dir / "output.mp4"
            ff_cmd = [
                "ffmpeg",
                "-y",
                "-i",
                str(src),
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                "-metadata",
                f"title={title}",
                "-metadata",
                f"artist={artist}",
                str(out_file),
            ]
            proc = subprocess.run(ff_cmd, capture_output=True, text=True, timeout=FFMPEG_TIMEOUT_SECONDS)
            if proc.returncode == 0 and out_file.exists():
                shutil.move(str(out_file), str(final_path))
            else:
                shutil.move(str(src), str(final_path))

    return final_filename


async def process_conversion_job(job_id: str, req: ConvertRequest, video_id: str) -> None:
    async with conversion_semaphore:
        try:
            filename = await asyncio.to_thread(convert_sync, job_id, req, video_id)
            jobs[job_id] = {
                "status": "completed",
                "file": filename,
                "updated_at": time.time(),
            }
            logger.info("Job %s completed: %s", job_id, filename)
        except Exception as exc:
            logger.exception("Job %s failed", job_id)
            jobs[job_id] = {
                "status": "failed",
                "error": str(exc),
                "updated_at": time.time(),
            }


async def check_pot_provider() -> dict:
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            resp = await client.get(f"{POT_SERVER_URL}/ping")
            if resp.status_code == 200:
                return {"ok": True, "details": resp.json()}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": False}


@app.get("/")
@app.get("/health")
async def health():
    return {
        "status": "ok",
        "service": "omnivision-converter",
        "ffmpeg": shutil.which("ffmpeg") is not None,
        "yt_dlp": shutil.which("yt-dlp") is not None,
        "deno": shutil.which("deno") is not None,
        "cookies_configured": bool(os.getenv("YOUTUBE_COOKIES_B64") or os.getenv("YOUTUBE_COOKIES")),
        "pot_provider": await check_pot_provider(),
    }


@app.post("/api/convert")
async def start_convert(req: ConvertRequest):
    cleanup_expired_files()
    video_id = extract_youtube_video_id(req.url)
    if not video_id:
        raise HTTPException(
            status_code=400,
            detail="La URL no parece un enlace válido de YouTube.",
        )

    job_id = uuid.uuid4().hex
    jobs[job_id] = {
        "status": "processing",
        "updated_at": time.time(),
    }
    asyncio.create_task(process_conversion_job(job_id, req, video_id))
    return {"job_id": job_id, "status": "processing"}


@app.get("/api/status/{job_id}")
async def get_status(job_id: str):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Tarea de conversión no encontrada o expirada.")
    response = {"status": job["status"]}
    if "file" in job:
        response["file"] = job["file"]
    if "error" in job:
        response["error"] = job["error"]
    return response


@app.get("/api/download/{filename}")
async def download_file(filename: str):
    # Strictly prevent path traversal
    if "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Nombre de archivo inválido.")

    target = (DOWNLOAD_DIR / filename).resolve()
    if target.parent != DOWNLOAD_DIR or not target.is_file():
        raise HTTPException(status_code=404, detail="Archivo no encontrado o expirado.")

    media_types = {
        ".m4a": "audio/mp4",
        ".mp3": "audio/mpeg",
        ".mp4": "video/mp4",
    }
    media_type = media_types.get(target.suffix.lower(), "application/octet-stream")
    return FileResponse(
        path=str(target),
        filename=target.name,
        media_type=media_type,
    )
