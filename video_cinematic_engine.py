"""Cinematic Shorts planning and preflight checks for NOVA/JARVIS.

This module deliberately does not spend provider credits or publish content.
It creates shot-level production briefs and reports which generation providers
are configured, while keeping paid generation disabled unless explicitly enabled.
"""
import os
import re
import subprocess
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import List, Optional

import imageio_ffmpeg
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from video_cost_guard import paid_video_engines_enabled

router = APIRouter()
OUTPUT_DIR = Path(os.getenv("NOVA_VIDEO_OUTPUT_DIR", "/tmp/nova_team_created"))
RUNWAY_OUTPUT_DIR = Path(os.getenv("NOVA_RUNWAY_VIDEO_DIR", "/tmp/nova_runway_videos"))
TEAM_EDIT_DIR = Path("/tmp/nova_team_edits")
RUNWAY_KEY_PRESENT = bool(os.getenv("RUNWAYML_API_SECRET", "").strip())
KLING_KEY_PRESENT = bool(os.getenv("KLING_API_KEY", "").strip())
KLING_ACCESS_PRESENT = bool(os.getenv("JARVIS_KLING_ACCESS_TOKEN", "").strip())
RUNWAY_API_KEY = os.getenv("RUNWAYML_API_SECRET", "").strip()
RUNWAY_API_BASE = "https://api.dev.runwayml.com/v1"


def _runway_readonly_diagnostic():
    """Validate the Runway API key and read its balance without creating a task."""
    if not RUNWAY_API_KEY:
        return {"status": "not_configured", "credit_balance": None}
    request = urllib.request.Request(
        RUNWAY_API_BASE + "/organization",
        headers={
            "Authorization": f"Bearer {RUNWAY_API_KEY}",
            "X-Runway-Version": "2024-11-06",
            "Accept": "application/json",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            data = json.loads(response.read().decode("utf-8") or "{}")
        balance = data.get("creditBalance")
        return {
            "status": "authenticated" if balance is not None else "response_unrecognized",
            "credit_balance": balance if isinstance(balance, (int, float)) else None,
        }
    except urllib.error.HTTPError as error:
        status = "unauthorized" if error.code in (401, 403) else "provider_error"
        return {"status": status, "http_status": error.code, "credit_balance": None}
    except (urllib.error.URLError, TimeoutError, ValueError):
        return {"status": "unavailable", "credit_balance": None}


class CinematicPlanRequest(BaseModel):
    topic: str = Field(min_length=3, max_length=220)
    audience: str = Field(default="bred svensk YouTube Shorts-publik", max_length=120)
    language: str = Field(default="sv-SE", max_length=12)
    duration_seconds: int = Field(default=30, ge=15, le=60)
    visual_style: str = Field(
        default="cinematic photorealism, grounded documentary realism, premium streaming-series cinematography",
        max_length=240,
    )


def _clean(value: str, limit: int = 220) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def _shot_prompt(topic: str, shot: dict, style: str, continuity: str) -> str:
    return (
        f"{style}. Subject and action: {shot['visual']}. "
        f"Story context: {topic}. Camera: {shot['camera']}. "
        f"Lighting: {shot['lighting']}. Composition: vertical 9:16, "
        f"subject clearly framed in the central safe area. "
        f"Continuity: {continuity}. Natural physics, realistic human movement, "
        "subtle environmental motion, physically plausible details, high-end color grading. "
        "No text, no subtitles, no logos, no watermarks, no UI, no montage, no slideshow."
    )


@router.get("/api/video/cinematic/status")
def cinematic_provider_status():
    enabled = paid_video_engines_enabled()
    runway_diagnostic = _runway_readonly_diagnostic()
    providers = {
        "runway": {
            "configured": RUNWAY_KEY_PRESENT,
            "api_check": runway_diagnostic,
            "enabled": enabled and RUNWAY_KEY_PRESENT,
            "can_generate": enabled and RUNWAY_KEY_PRESENT and runway_diagnostic["status"] == "authenticated",
            "note": "API-nyckel och saldo kontrolleras med en kostnadsfri läsning. Ingen video skapas."
        },
        "kling": {
            "configured": KLING_KEY_PRESENT and KLING_ACCESS_PRESENT,
            "enabled": enabled and KLING_KEY_PRESENT and KLING_ACCESS_PRESENT,
            "can_generate": enabled and KLING_KEY_PRESENT and KLING_ACCESS_PRESENT,
            "note": "Både API-nyckel och JARVIS-åtkomsttoken krävs."
        },
    }
    return {
        "status": "ready_for_planning",
        "paid_generation_enabled": enabled,
        "providers": providers,
        "free_renderer": {
            "available": True,
            "type": "procedural graphics and stock stills",
            "photorealistic_text_to_video": False
        },
        "publishing": {
            "youtube_oauth_configured": bool(os.getenv("YOUTUBE_CLIENT_ID", "").strip()
                                             and os.getenv("YOUTUBE_CLIENT_SECRET", "").strip()),
            "public_autopublish_enabled": False
        },
        "safety": {
            "credits_spent_by_status_check": False,
            "provider_balance_check_is_read_only": True,
            "automatic_public_upload": False
        }
    }


@router.post("/api/video/cinematic/plan")
def create_cinematic_shot_plan(request: CinematicPlanRequest):
    topic = _clean(request.topic)
    audience = _clean(request.audience, 120)
    style = _clean(request.visual_style, 240)
    if len(topic) < 3:
        raise HTTPException(400, "Ämnet behöver vara minst tre tecken.")

    # A concise, hook-first narrative structure. The prompts are shot-specific,
    # not a list of title cards or static slideshow instructions.
    shot_specs = [
        {
            "beat": "hook",
            "seconds": 3,
            "visual": f"an immediately intriguing, visually striking moment connected to {topic}; show the consequence before explaining the cause",
            "camera": "start on a close detail, then a controlled fast push-in; one continuous take",
            "lighting": "strong motivated practical light with rich shadows and natural highlights",
            "narration_intent": "Öppna med en konkret överraskning eller fråga som väcker nyfikenhet."
        },
        {
            "beat": "establish",
            "seconds": 5,
            "visual": f"wide establishing view of the real-world setting where {topic} takes place, with believable environmental details",
            "camera": "slow cinematic dolly or stabilized tracking move, clear depth between foreground and background",
            "lighting": "natural location lighting, atmospheric depth, consistent time of day",
            "narration_intent": "Ge tittaren precis tillräckligt med sammanhang."
        },
        {
            "beat": "detail",
            "seconds": 5,
            "visual": f"close-up of the most important physical detail or action that makes {topic} understandable",
            "camera": "macro or tight close-up, shallow depth of field, deliberate rack focus",
            "lighting": "soft directional key light, realistic reflections and texture",
            "narration_intent": "Visa den viktigaste detaljen i stället för att bara berätta."
        },
        {
            "beat": "reveal",
            "seconds": 6,
            "visual": f"a clear visual reveal or surprising development related to {topic}, shown as a continuous believable event",
            "camera": "measured orbit or lateral tracking shot that reveals new information",
            "lighting": "cinematic contrast while preserving natural skin tones and material colors",
            "narration_intent": "Leverera videons största aha-ögonblick."
        },
        {
            "beat": "payoff",
            "seconds": 6,
            "visual": f"a satisfying final image that resolves the central question about {topic} and feels like the end of a short film",
            "camera": "slow pull-back or composed locked-off final shot, no abrupt transition",
            "lighting": "cohesive final grade matching all previous shots",
            "narration_intent": "Avsluta med en tydlig poäng och en naturlig anledning att kommentera eller följa."
        },
    ]
    total = sum(item["seconds"] for item in shot_specs)
    scale = request.duration_seconds / total
    scaled = [item["seconds"] * scale for item in shot_specs]
    allocated = [max(3, int(value)) for value in scaled]
    while sum(allocated) > request.duration_seconds:
        candidates = [i for i, value in enumerate(allocated) if value > 3]
        if not candidates:
            break
        index_to_reduce = max(candidates, key=lambda i: allocated[i] - scaled[i])
        allocated[index_to_reduce] -= 1
    while sum(allocated) < request.duration_seconds:
        index_to_increase = max(range(len(scaled)), key=lambda i: scaled[i] - allocated[i])
        allocated[index_to_increase] += 1
        scaled[index_to_increase] = allocated[index_to_increase]
    continuity = (
        "Keep the same main subject identity, wardrobe, props, location, weather, "
        "time of day and color palette across every shot. This is one coherent film."
    )
    shots = []
    for index, spec in enumerate(shot_specs, 1):
        seconds = allocated[index - 1]
        shots.append({
            "shot": index,
            "beat": spec["beat"],
            "duration_seconds": seconds,
            "visual_prompt": _shot_prompt(topic, spec, style, continuity),
            "camera_direction": spec["camera"],
            "narration_intent": spec["narration_intent"]
        })

    return {
        "status": "plan_created",
        "topic": topic,
        "audience": audience,
        "language": request.language,
        "format": "9:16",
        "target_duration_seconds": request.duration_seconds,
        "visual_style_lock": style,
        "continuity_lock": continuity,
        "shots": shots,
        "global_negative_prompt": (
            "cartoon, vector art, flat illustration, slideshow, static poster, "
            "template graphics, text overlay, misspelled text, extra fingers, "
            "warped faces, flicker, jitter, inconsistent character, changing clothes, "
            "unmotivated camera movement, plastic skin, oversharpening, watermark, logo"
        ),
        "narration_brief": (
            f"Write a natural {request.language} voiceover for {audience}. "
            "Hook in the first 1.5 seconds, short spoken sentences, concrete language, "
            "no fabricated facts. Match narration to the five shot beats."
        ),
        "production_note": (
            "This is a shot plan, not a rendered video. Generate each shot with the "
            "same visual reference/seed where supported, then assemble, mix audio, "
            "caption and inspect the complete cut before publishing."
        )
    }


@router.get("/api/video/cinematic/qa/{job_id}")
def cinematic_video_preflight(job_id: str):
    if not re.fullmatch(r"[a-f0-9]{12}", job_id):
        raise HTTPException(400, "Ogiltigt jobb-ID.")
    candidates = [
        OUTPUT_DIR / job_id / "jarvis_original.mp4",
        RUNWAY_OUTPUT_DIR / job_id / "nova_runway_video.mp4",
        TEAM_EDIT_DIR / job_id / "jarvis_finished_video.mp4",
    ]
    path = next((candidate for candidate in candidates if candidate.is_file()), None)
    if path is None:
        raise HTTPException(
            404,
            "Ingen videofil hittades för jobb-ID:t i NOVA-, Runway- eller redigeringslagringen."
        )
    result = subprocess.run(
        [imageio_ffmpeg.get_ffmpeg_exe(), "-i", str(path), "-f", "null", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=90
    )
    details = result.stderr or ""
    duration_match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", details)
    video_match = re.search(r"Video:\s*([^,]+),.*?(\d{2,5})x(\d{2,5})", details, re.DOTALL)
    audio_present = bool(re.search(r"Stream #\S+.*Audio:", details))
    if not duration_match or not video_match:
        return {
            "status": "rejected",
            "job_id": job_id,
            "technical_pass": False,
            "reason": "FFmpeg kunde inte verifiera en komplett video- och ljudström."
        }
    hours, minutes, seconds = duration_match.groups()
    duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    codec, width, height = video_match.groups()
    width, height = int(width), int(height)
    vertical = height > width and abs((width / height) - (9 / 16)) <= 0.04
    checks = {
        "file_exists": True,
        "file_size_over_10kb": path.stat().st_size >= 10_000,
        "vertical_9_16": vertical,
        "minimum_720px_height": height >= 720,
        "duration_15_to_60_seconds": 15 <= duration <= 60,
        "audio_stream_present": audio_present,
    }
    technical_pass = all(checks.values())
    return {
        "status": "technical_pass_visual_review_required" if technical_pass else "rejected",
        "job_id": job_id,
        "technical_pass": technical_pass,
        "checks": checks,
        "duration_seconds": round(duration, 2),
        "resolution": f"{width}x{height}",
        "video_codec": codec,
        "audio_present": audio_present,
        "file_size_bytes": path.stat().st_size,
        "file_path_type": path.name,
        "captions_file_present": (
            (path.parent / "undertexter.srt").is_file()
            or (path.parent / "captions.srt").is_file()
        ),
        "visual_review_required": True,
        "note": "Teknisk kontroll kan inte avgöra om scenerna är filmiska, sammanhängande eller visuellt övertygande. Mänsklig/bildbaserad kvalitetsgranskning krävs."
    }
