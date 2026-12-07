"""Integration checks for the procedural short-video renderer."""
import asyncio
import io
import subprocess
import re
import tempfile
import sys
import uuid
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import video_creator_engine as engine


def media_duration(path):
    result = subprocess.run(
        [engine.imageio_ffmpeg.get_ffmpeg_exe(), "-i", str(path), "-f", "null", "-"],
        capture_output=True, text=True, timeout=60
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr[-1500:])
    # This bundled FFmpeg build omits the input "Duration:" banner.
    # Its final progress record reliably reports the decoded end timestamp.
    matches = re.findall(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)", result.stderr)
    assert matches, result.stderr[-1500:]
    hours, minutes, seconds = matches[-1]
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def main():
    rss = b"""<?xml version='1.0' encoding='UTF-8'?>
    <rss xmlns:ht='https://trends.google.com/trending/rss'><channel>
      <item><title>Exempeltrend Sverige</title><ht:approx_traffic>20K+</ht:approx_traffic>
      <link>https://trends.google.com/trending?geo=SE</link></item>
    </channel></rss>"""
    with patch.object(engine.urllib.request, "urlopen", return_value=io.BytesIO(rss)):
        trends = engine.discover_video_ideas()
    assert trends["status"] == "ok", trends
    assert trends["ideas"][0]["title"] == "Exempeltrend Sverige"
    assert trends["ideas"][0]["traffic"] == "20K+"

    assert len(engine._build_script("kaffet tar slut")) == 5
    assert len(engine._build_script("sova")) == 5
    assert len(engine._build_script("vardagslivet")) == 5
    sample_beats = engine._build_script("kaffet tar slut", "humor")
    short_beats = engine._apply_duration_mode(sample_beats, "short", "kaffe", "humor")
    standard_beats = engine._apply_duration_mode(sample_beats, "standard", "kaffe", "humor")
    long_beats = engine._apply_duration_mode(sample_beats, "long", "kaffe", "humor")
    assert len(short_beats) == 3
    assert len(standard_beats) == 5
    assert len(long_beats) == 7
    short_voice = engine._build_narration(short_beats, "humor", "short")
    standard_voice = engine._build_narration(standard_beats, "humor", "standard")
    assert all(caption not in short_voice for _, _, caption, _ in short_beats)
    assert all(caption in standard_voice for _, _, caption, _ in standard_beats)
    for kind in ("explainer", "tutorial", "promo", "inspiration", "story"):
        assert len(engine._build_script("solenergi", kind)) == 5, kind
        assert "solenergi" in " ".join(beat[1] for beat in engine._build_script("solenergi", kind)).casefold()
    assert "PANG!" not in engine._motion_filter("generic", 1, "tutorial")
    for topic, expected in (("träning på gymmet", "gym"), ("lön och budget", "money"),
                            ("första dejten", "love"), ("laga middag", "food")):
        beats = engine._build_script(topic)
        assert len(beats) == 5, (topic, beats)
        assert expected in {beat[3] for beat in beats}, (topic, beats)
    assert len({beat[3] for beat in engine._build_script("lön och budget")}) >= 4
    assert len({beat[3] for beat in engine._build_script("första dejten")}) >= 3
    animated_filter = engine._motion_filter("coffee", 2, "humor")
    assert "zoompan=" in animated_filter and "drawtext=" not in animated_filter
    assert "sin(on/" in animated_filter and "fade=t=in" in animated_filter
    assert engine.CHARACTER_REACTIONS["coffee"] == "VA?!"
    assert engine._character_punchline_start(5.2) == 4.32
    assert engine._character_punchline_start(2.0) == 1.12
    timing_start = engine._character_punchline_start(5.2)
    anticipation, held_reaction, impact_burst = engine._character_reaction_timing(timing_start - 0.12, 5.2)
    assert anticipation == 1.0 and held_reaction == 0.0 and impact_burst == 0.0
    _, impact_reaction, impact_burst = engine._character_reaction_timing(timing_start + 0.16, 5.2)
    assert impact_reaction > 0.95 and impact_burst > 0.9
    _, settled_reaction, settled_burst = engine._character_reaction_timing(5.15, 5.2)
    assert 0.5 <= settled_reaction < impact_reaction and settled_burst < 0.01

    timing_beats = [
        ("KORT", "Kort replik.", "kort skämt", "coffee"),
        ("LÅNG", "Det här är en betydligt längre replik som behöver mer utrymme.",
         "Och dessutom kommer en längre visuell punchline.", "work"),
    ]
    standard_scene_times = engine._scene_durations(timing_beats, 12.0, "humor", "standard")
    short_scene_times = engine._scene_durations(timing_beats, 12.0, "humor", "short")
    assert standard_scene_times[1] > standard_scene_times[0]
    assert short_scene_times[1] > short_scene_times[0]
    assert abs(sum(standard_scene_times) - 12.0) < 1e-9
    assert abs(sum(short_scene_times) - 12.0) < 1e-9
    explainer_scene_times = engine._scene_durations(timing_beats, 12.0, "explainer", "standard")
    assert explainer_scene_times[1] > explainer_scene_times[0]
    try:
        engine._scene_durations([], 12.0)
    except ValueError:
        pass
    else:
        raise AssertionError("Scene timing must reject an empty beat list.")
    assert (engine.W, engine.H, engine.FPS) == (540, 960, 20)
    assert engine.CHARACTER_FPS == 10
    for aspect in ("9:16", "16:9", "1:1"):
        assert 0 <= engine._character_overlay_x(aspect) <= engine.W - 184
    start_pose = engine._draw_character_frame("coffee", 0, 0.2, 5.2)
    moving_pose = engine._draw_character_frame("coffee", 0, 1.4, 5.2)
    punchline_pose = engine._draw_character_frame("coffee", 0, 4.7, 5.2)
    assert start_pose.mode == "RGBA" and start_pose.size == (184, 250)
    assert start_pose.getbbox(), "The procedural character frame must not be empty."
    assert start_pose.tobytes() != moving_pose.tobytes(), "The character must move between frames."
    assert moving_pose.tobytes() != punchline_pose.tobytes(), "The punchline must change the character pose."
    # Every comedy archetype gets a distinct animated prop/reaction, not only a speech bubble.
    for kind in engine.CHARACTER_REACTIONS:
        accent = (255, 151, 91, 255)
        early_gag = Image.new("RGBA", (184, 250), (0, 0, 0, 0))
        late_gag = Image.new("RGBA", (184, 250), (0, 0, 0, 0))
        engine._draw_character_gag(ImageDraw.Draw(early_gag), kind, 1.0, 0.0, accent, 0.0)
        engine._draw_character_gag(ImageDraw.Draw(late_gag), kind, 4.7, 1.0, accent, 0.0)
        assert early_gag.tobytes() != late_gag.tobytes(), f"{kind} gag must animate into its punchline."

    original_output = engine.OUTPUT_DIR
    with tempfile.TemporaryDirectory(prefix="jarvis-video-test-") as temporary:
        engine.OUTPUT_DIR = Path(temporary)
        preview = Path(temporary) / "scene-layout.jpg"
        engine._make_scene(preview, "TEST", "Rubrik i bild", "Punchline i bild", "coffee", 0)
        with Image.open(preview) as scene_preview:
            assert scene_preview.size == (engine.W, engine.H)
            assert (
                scene_preview.getpixel((270, 750)) != scene_preview.getpixel((270, 660))
            ), "The scaled subtitle panel must remain visible inside the frame."
            assert (
                scene_preview.getpixel((480, 750)) != scene_preview.getpixel((480, 660))
            ), "The subtitle panel must span the full design width."
        character_pattern = engine._write_character_frames(Path(temporary), "coffee", 0, 2.0)
        character_frames = sorted(character_pattern.parent.glob("frame_*.png"))
        assert len(character_frames) == 20
        assert len({frame.read_bytes() for frame in character_frames}) > 1

        class LocalSpeechFixture:
            def __init__(self, text, voice):
                assert voice == engine.VOICE
                assert text

            async def save(self, path):
                command = [
                    engine.imageio_ffmpeg.get_ffmpeg_exe(), "-y",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=28",
                    "-c:a", "libmp3lame", "-b:a", "64k", str(path)
                ]
                completed = subprocess.run(command, capture_output=True, text=True, timeout=60)
                if completed.returncode:
                    raise RuntimeError(completed.stderr[-1200:])

        with patch.object(engine, "search_commons_images_for_scenes", return_value=[]), patch.object(engine.edge_tts, "Communicate", LocalSpeechFixture):
            result = asyncio.run(engine._render_original_video(
                "när kaffet tar slut precis när jobbet börjar", "original", "humor",
                "9:16", "standard", uuid.uuid4().hex[:12]))

        assert result["status"] == "completed", result
        assert result["format"] == "9:16"
        assert result["video_type"] == "humor"
        assert result["resolution"] == "540x960"
        assert len(result["script"]) == 5
        job_dir = Path(temporary) / result["job_id"]
        output = job_dir / "jarvis_original.mp4"
        assert output.is_file() and output.stat().st_size > 10000
        assert len(list(job_dir.glob("scene_*.jpg"))) == 5
        rendered_character_frames = sorted((job_dir / "character_00").glob("frame_*.png"))
        assert len(rendered_character_frames) >= 45, "Comedy scenes must include the animated character sequence."
        decode = subprocess.run(
            [engine.imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-i", str(output), "-f", "null", "-"],
            capture_output=True, text=True, timeout=120)
        assert decode.returncode == 0, decode.stderr
        actual_duration = media_duration(output)
        assert abs(actual_duration - result["duration_target_seconds"]) <= 0.25, (
            actual_duration, result["duration_target_seconds"]
        )
        assert abs(actual_duration - 28.0) <= 0.25, actual_duration
        response = engine.download_original_video(result["job_id"])
        assert Path(response.path) == output
        subtitles = job_dir / "undertexter.srt"
        assert subtitles.is_file()
        subtitle_text = subtitles.read_text(encoding="utf-8")
        assert " --> " in subtitle_text and "kaffemaskinen" in subtitle_text
        assert len([line for line in subtitle_text.splitlines() if line.isdigit()]) > 5
        subtitle_response = engine.download_video_subtitles(result["job_id"])
        assert Path(subtitle_response.path) == subtitles

        wide = asyncio.run(engine._render_original_video(
            "när kaffet tar slut precis när jobbet börjar",
            "original", "humor", "16:9", "standard", uuid.uuid4().hex[:12]))
        assert wide["status"] == "completed", wide
        assert wide["format"] == "16:9" and wide["resolution"] == "960x540"
        wide_path = Path(temporary) / wide["job_id"] / "jarvis_original.mp4"
        assert wide_path.is_file() and wide_path.stat().st_size > 10000
        wide_decode = subprocess.run(
            [engine.imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-i", str(wide_path), "-f", "null", "-"],
            capture_output=True, text=True, timeout=120)
        assert wide_decode.returncode == 0, wide_decode.stderr

        factual_research = {
            "title": "Testfakta",
            "source_url": "https://sv.wikipedia.org/wiki/Testfakta",
            "language": "sv",
            "sentences": [
                f"Detta är ett faktapåstående nummer {index} om testämnet och dess bakgrund."
                for index in range(1, 31)
            ],
        }
        with (
            patch.object(engine, "research_wikipedia", return_value=factual_research),
            patch.object(engine, "search_commons_images_for_scenes", return_value=[]),
            patch.object(engine.edge_tts, "Communicate", LocalSpeechFixture),
        ):
            factual_result = asyncio.run(engine._render_original_video(
                "testfakta", "original", "explainer", "9:16", "short",
                uuid.uuid4().hex[:12]))
        assert factual_result["status"] == "completed", factual_result
        assert factual_result["fact_check_required"] is True
        assert factual_result["research_url"] == factual_research["source_url"]
        assert len(factual_result["script"]) == 10
        factual_dir = Path(temporary) / factual_result["job_id"]
        assert len(list(factual_dir.glob("scene_*.jpg"))) == 10
        factual_video = factual_dir / "jarvis_original.mp4"
        assert abs(media_duration(factual_video) - factual_result["duration_target_seconds"]) <= 0.25
        factual_subtitles = (factual_dir / "undertexter.srt").read_text(encoding="utf-8")
        assert len([line for line in factual_subtitles.splitlines() if " --> " in line]) >= 10

        square = asyncio.run(engine._render_original_video(
            "när kaffet tar slut precis när jobbet börjar",
            "original", "humor", "1:1", "standard", uuid.uuid4().hex[:12]))
        assert square["status"] == "completed", square
        assert square["format"] == "1:1" and square["resolution"] == "720x720"
        square_path = Path(temporary) / square["job_id"] / "jarvis_original.mp4"
        assert square_path.is_file() and square_path.stat().st_size > 10000
        square_decode = subprocess.run(
            [engine.imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-i", str(square_path), "-f", "null", "-"],
            capture_output=True, text=True, timeout=120)
        assert square_decode.returncode == 0, square_decode.stderr
        try:
            engine.download_original_video("../invalid")
        except Exception as error:
            assert getattr(error, "status_code", None) == 400
        else:
            raise AssertionError("Invalid job IDs must be rejected.")
        print(f"PASS trend parsing; PASS vertical, landscape and square MP4 renders; PASS SRT subtitles; PASS MP4 decode ({output.stat().st_size} bytes).")
        engine.OUTPUT_DIR = original_output


if __name__ == "__main__":
    main()
