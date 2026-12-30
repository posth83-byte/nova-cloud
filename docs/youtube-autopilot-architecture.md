# JARVIS YouTube Autopilot — implementation plan

## Goal
Build a reliable YouTube Shorts production workflow under NOVA/JARVIS. JARVIS coordinates research, scripting, scene planning, generation, editing, quality review, and publishing. The system must produce genuinely cinematic footage rather than procedural slides or animated vector cards.

## Current repository findings
- `video_creator_engine.py` is explicitly a free procedural renderer using Pillow, FFmpeg and Edge TTS. Its own module documentation says it does not produce photorealistic text-to-video.
- `video_team_engine.py` is a finishing/conversion pipeline for an already-uploaded source clip; it does not create cinematic source footage.
- `runway_engine.py` and `kling_engine.py` already contain provider integrations, but paid engines are fail-closed behind `ENABLE_PAID_VIDEO_ENGINES`. Runway also checks the credit balance before creating a task.
- `video_cost_guard.py` defaults paid video providers to disabled.
- The repository root currently has no dedicated YouTube OAuth/upload module. Publishing must be implemented as a separate, authenticated stage.

## Architecture decision
Treat OpenClaw as an optional orchestration agent, not as the video model and not as a replacement for NOVA. Keep NOVA's existing API, Supabase persistence, and job records as the system of record. Do not try to host an always-on OpenClaw gateway on the current Render Free web service: agent runtime and media rendering have different uptime/resource needs. Evaluate a separate always-on host only after a cost/uptime check.

## Production pipeline
1. Trend research: collect candidate topics and source links; reject unsupported claims and reused/copyrighted footage.
2. Script: generate a short hook-first Swedish/English script with target duration, voice, audience, and CTA.
3. Storyboard: split into shots with consistent characters, setting, camera movement, lighting, and visual continuity.
4. Generation: use a configured high-quality image-to-video/text-to-video provider. Provider choice must be capability- and cost-aware; no paid generation without an explicit enabled provider and budget cap.
5. Assembly: combine clips, narration, captions, sound design and music with FFmpeg; preserve vertical 9:16 output and platform-safe audio levels.
6. QA gate: inspect duration, resolution, audio, captions, scene continuity, factual claims, duplicate content, and visual quality. Reject weak outputs rather than auto-publish them.
7. Publishing: implement YouTube Data API OAuth separately; default to private/unlisted or draft review until the owner explicitly enables public auto-publishing.
8. Analytics: read views, retention and engagement and feed results into future topic/script decisions.

## Non-negotiable safeguards
- No automatic public upload until YouTube OAuth is connected and the owner explicitly enables it.
- Never silently spend credits. Enforce a per-video and monthly cost ceiling and report estimated cost before generation.
- Never claim a video is complete until the MP4 exists, passes QA, and is stored persistently.
- Keep provider API keys and YouTube refresh tokens in server-side environment secrets only.
- Keep a human review path for copyright, factual accuracy, and brand safety.

## First implementation milestones
- M1: provider capability/status endpoint and generation cost gate; identify the best available provider and fail clearly if no usable credits/key exist.
- M2: shot-based storyboard and continuity-aware prompt builder; generate a short proof-of-quality clip before building a full episode.
- M3: robust render job persistence and QA report.
- M4: YouTube OAuth connection and private test upload; only later enable scheduled public publishing.
- M5: optional OpenClaw adapter that submits/monitors NOVA jobs without bypassing NOVA's security and cost controls.

## Acceptance test
A 20–35 second vertical Short must contain multiple coherent, cinematic shots with consistent visual style, intelligible Swedish narration, readable captions, clean sound, and no slideshow/vector-template look. It must pass QA and be stored before any upload step is offered.
