"""Free Agnes Video 2.5 Flash integration for NOVA Shorts.

Uses the free/default Agnes API key pool only. No paid fallback, no key output,
and no publishing. Jobs run as FastAPI background tasks and are stored locally
on the Render instance (ephemeral on the free plan).
"""
import os
import re
import json
import time
import uuid
import urllib.request
import urllib.error
from pathlib import Path
from threading import Lock
from typing import List, Optional

import edge_tts
import imageio_ffmpeg
from fastapi import APIRouter, BackgroundTasks, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

router = APIRouter()
API_BASE = "https://apihub.agnes-ai.com"
MODEL = "agnes-video-2.5-flash"
OUTPUT_DIR = Path(os.getenv("NOVA_AGNES_VIDEO_DIR", "/tmp/nova_agnes_videos"))
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
API_KEY = os.getenv("AGNES_API_KEY", "").strip()
VOICE = os.getenv("NOVA_TTS_VOICE", "sv-SE-MattiasNeural")
JOBS = {}
LAST_CREATE_AT = 0.0
CREATE_LOCK = Lock()


class Scene(BaseModel):
    prompt: str = Field(min_length=20, max_length=1800)
    seconds: int = Field(default=10, ge=4, le=12)


class FreeShortRequest(BaseModel):
    title: str = Field(min_length=2, max_length=100)
    scenes: List[Scene] = Field(min_length=2, max_length=5)
    narration: Optional[str] = Field(default=None, max_length=6000)
    visual_style: str = Field(
        default="cinematic high-end 3D animated family short film, expressive natural acting, detailed tactile materials, soft volumetric lighting, nuanced facial animation, film-quality depth of field",
        max_length=500,
    )


def _api_request(path: str, method: str = "GET", payload=None):
    if not API_KEY:
        raise RuntimeError("AGNES_API_KEY saknas i serverns miljövariabler.")
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        API_BASE + path,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {API_KEY}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            raw = response.read()
        return json.loads(raw.decode("utf-8") or "{}")
    except urllib.error.HTTPError as error:
        # Never include request headers or secrets in surfaced errors.
        body = error.read(1200).decode("utf-8", "replace")
        raise RuntimeError(f"Agnes API HTTP {error.code}: {body[:500]}")
    except (urllib.error.URLError, TimeoutError, ValueError) as error:
        raise RuntimeError(f"Agnes API kunde inte nås: {type(error).__name__}")



def _create_video_with_queue_retry(job_id: str, scene_index: int, total_scenes: int, payload: dict):
    """Retry only explicit queue-full rejections; never resubmit ambiguous requests."""
    global LAST_CREATE_AT
    retry_delays = (90, 180, 300)
    for attempt in range(len(retry_delays) + 1):
        try:
            with CREATE_LOCK:
                wait = max(0.0, 61.0 - (time.time() - LAST_CREATE_AT))
                if wait:
                    JOBS[job_id].update({
                        "phase": f"Väntar på gratis API-gräns före scen {scene_index}/{total_scenes}",
                        "progress": int((scene_index - 1) / total_scenes * 65),
                    })
                    time.sleep(wait)
                try:
                    created = _api_request("/v1/videos", method="POST", payload=payload)
                finally:
                    # Even a rejected queue-full request counts as an API attempt.
                    LAST_CREATE_AT = time.time()
            return created
        except RuntimeError as error:
            message = str(error)
            is_queue_full = "HTTP 503" in message and "video_queue_full" in message
            if not is_queue_full or attempt >= len(retry_delays):
                raise
            delay = retry_delays[attempt]
            JOBS[job_id].update({
                "phase": f"Agnes-kön är full. Nytt automatiskt försök om {delay} sekunder ({attempt + 1}/3)",
                "progress": int((scene_index - 1) / total_scenes * 65),
                "last_retry_in_seconds": delay,
            })
            time.sleep(delay)
    raise RuntimeError("Agnes-kön förblev full efter automatiska försök.")

def _poll_video(video_id: str):
    from urllib.parse import quote
    deadline = time.time() + 900
    while time.time() < deadline:
        query = f"/agnesapi?video_id={quote(video_id)}&model_name={quote(MODEL)}"
        result = _api_request(query)
        status = str(result.get("status", "")).lower()
        if status == "completed":
            if not result.get("url"):
                raise RuntimeError("Agnes markerade videon klar men returnerade ingen videolänk.")
            return result
        if status == "failed":
            raise RuntimeError(str(result.get("error") or "Agnes-videon misslyckades")[:500])
        time.sleep(10)
    raise RuntimeError("Tidsgränsen för videogenereringen överskreds.")


def _download_video(url: str, destination: Path):
    if not url.startswith("https://"):
        raise RuntimeError("Videoleverantören returnerade en osäker nedladdningsadress.")
    request = urllib.request.Request(url, headers={"Accept": "video/mp4,*/*"})
    with urllib.request.urlopen(request, timeout=90) as response, destination.open("wb") as output:
        total = 0
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > 250 * 1024 * 1024:
                raise RuntimeError("En scen överskred storleksgränsen 250 MB.")
            output.write(chunk)
    if destination.stat().st_size < 10000:
        raise RuntimeError("Den nedladdade scenfilen är för liten eller ogiltig.")


def _ffmpeg(args):
    import subprocess
    result = subprocess.run(
        [imageio_ffmpeg.get_ffmpeg_exe(), "-y", *args],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=900
    )
    if result.returncode:
        raise RuntimeError("FFmpeg kunde inte färdigställa videon: " + (result.stderr or "")[-1000:])


def _srt_time(seconds: float) -> str:
    ms = int(round(seconds * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def _write_srt(text: str, duration: float, path: Path):
    sentences = [x.strip() for x in re.split(r"(?<=[.!?])\s+", text) if x.strip()]
    if not sentences:
        return
    total = sum(max(1, len(x)) for x in sentences)
    cursor = 0.0
    rows = []
    for i, sentence in enumerate(sentences, 1):
        end = duration if i == len(sentences) else cursor + duration * max(1, len(sentence)) / total
        rows.append(f"{i}\n{_srt_time(cursor)} --> {_srt_time(end)}\n{sentence}\n")
        cursor = end
    path.write_text("\n".join(rows), encoding="utf-8")


def _run_job(job_id: str, request: FreeShortRequest):
    global LAST_CREATE_AT
    folder = OUTPUT_DIR / job_id
    folder.mkdir(parents=True, exist_ok=True)
    JOBS[job_id].update({"status": "running", "phase": "Skapar scener", "progress": 2})
    try:
        scene_files = []
        total_scenes = len(request.scenes)
        for index, scene in enumerate(request.scenes, 1):
            prompt = (
                f"{request.visual_style}. Story: {request.title}. "
                f"Scene {index} of {total_scenes}. {scene.prompt}. "
                "Maintain coherent character design, wardrobe, age, proportions and color palette. "
                "One continuous cinematic shot with visible natural motion, believable physics, "
                "expressive but restrained acting, carefully composed vertical 9:16 framing. "
                "No text, captions, logos, watermarks, slideshow, still-image zoom or UI."
            )
            payload = {
                "model": MODEL,
                "prompt": prompt,
                "mode": "text",
                "seconds": str(scene.seconds),
                "size": "720P",
                "aspect_ratio": "9:16",
                "n": 1,
            }
            # Retry explicit queue-full rejections with bounded backoff.
            # Ambiguous network errors are never retried to avoid duplicate generations.
            created = _create_video_with_queue_retry(job_id, index, total_scenes, payload)
            video_id = created.get("video_id") or created.get("id") or created.get("task_id")
            if not video_id:
                raise RuntimeError("Agnes API returnerade inget video-ID.")
            JOBS[job_id].update({
                "phase": f"Renderar scen {index}/{total_scenes}",
                "progress": int((index - 1) / total_scenes * 65) + 2,
            })
            completed = _poll_video(str(video_id))
            scene_path = folder / f"scene_{index:02}.mp4"
            _download_video(completed["url"], scene_path)
            scene_files.append(scene_path)
            JOBS[job_id]["progress"] = int(index / total_scenes * 70)

        concat = folder / "concat.txt"
        concat.write_text(
            "".join(f"file '{p.as_posix()}'\n" for p in scene_files),
            encoding="utf-8"
        )
        silent = folder / "silent.mp4"
        _ffmpeg(["-f", "concat", "-safe", "0", "-i", str(concat),
                 "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                 "-r", "24", "-an", str(silent)])
        final = folder / "final.mp4"
        duration = sum(s.seconds for s in request.scenes)
        if request.narration and request.narration.strip():
            JOBS[job_id].update({"phase": "Skapar svensk berättarröst och undertexter", "progress": 82})
            voice = folder / "voice.mp3"
            import asyncio
            asyncio.run(edge_tts.Communicate(request.narration.strip(), VOICE).save(str(voice)))
            _ffmpeg(["-i", str(silent), "-i", str(voice),
                     "-vf", "tpad=stop_mode=clone:stop_duration=120",
                     "-map", "0:v", "-map", "1:a", "-c:v", "libx264",
                     "-preset", "veryfast", "-pix_fmt", "yuv420p",
                     "-c:a", "aac", "-b:a", "160k", "-shortest",
                     "-movflags", "+faststart", str(final)])
            # Approximate subtitle timing to the voice duration.
            _write_srt(request.narration.strip(), duration, folder / "captions.srt")
        else:
            _ffmpeg(["-i", str(silent), "-c:v", "copy", "-movflags", "+faststart", str(final)])
        if not final.is_file() or final.stat().st_size < 20000:
            raise RuntimeError("Slutfilen skapades inte korrekt.")
        JOBS[job_id].update({
            "status": "completed", "phase": "Klar",
            "progress": 100, "duration_seconds": duration,
            "video_url": f"/api/video/free/download/{job_id}",
            "captions_url": f"/api/video/free/captions/{job_id}" if request.narration else None,
            "model": MODEL, "resolution": "720P", "format": "9:16",
        })
    except Exception as error:
        JOBS[job_id].update({
            "status": "failed", "phase": "Misslyckades",
            "error": str(error)[:900], "progress": 0,
        })


@router.get("/api/video/free/status")
def free_video_status():
    return {
        "provider": "Agnes AI",
        "model": MODEL,
        "configured": bool(API_KEY),
        "can_generate": bool(API_KEY),
        "billing": "Free/default API model; no NOVA credit packs or paid fallback",
        "resolution": "720P",
        "format": "9:16",
        "limits": "Free/default API requests are rate-limited; current public docs report 1 executable video request/minute.",
        "key_required": True,
        "key_present": bool(API_KEY),
        "publishing_enabled": False,
        "note": "The provider's free quota and model availability can change. No video is generated by this status check.",
    }


@router.post("/api/video/free/short")
def create_free_short(request: FreeShortRequest, background_tasks: BackgroundTasks):
    if not API_KEY:
        raise HTTPException(503, "Gratisvideomotorn saknar AGNES_API_KEY i Render. Ingen video har skapats.")
    if sum(scene.seconds for scene in request.scenes) < 15:
        raise HTTPException(400, "En Short måste vara minst 15 sekunder.")
    job_id = uuid.uuid4().hex[:12]
    JOBS[job_id] = {"status": "queued", "phase": "Köad", "progress": 0, "title": request.title}
    background_tasks.add_task(_run_job, job_id, request)
    return {"status": "queued", "job_id": job_id, "status_url": f"/api/video/free/jobs/{job_id}"}


@router.get("/api/video/free/jobs/{job_id}")
def free_short_job_status(job_id: str):
    if not re.fullmatch(r"[a-f0-9]{12}", job_id):
        raise HTTPException(400, "Ogiltigt jobb-ID.")
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "Jobbet hittades inte. Render Free kan tappa tillfällig jobbinformation vid omstart.")
    return dict(job)


@router.get("/api/video/free/download/{job_id}")
def download_free_short(job_id: str):
    if not re.fullmatch(r"[a-f0-9]{12}", job_id):
        raise HTTPException(400, "Ogiltigt jobb-ID.")
    path = OUTPUT_DIR / job_id / "final.mp4"
    if not path.is_file():
        raise HTTPException(404, "Den färdiga videon finns inte.")
    return FileResponse(path, media_type="video/mp4", filename="nova_free_short.mp4")


@router.get("/api/video/free/captions/{job_id}")
def download_free_captions(job_id: str):
    if not re.fullmatch(r"[a-f0-9]{12}", job_id):
        raise HTTPException(400, "Ogiltigt jobb-ID.")
    path = OUTPUT_DIR / job_id / "captions.srt"
    if not path.is_file():
        raise HTTPException(404, "Undertextfilen finns inte.")
    return FileResponse(path, media_type="application/x-subrip", filename="captions.srt")
