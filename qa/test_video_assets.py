"""Unit tests for free, license-filtered Commons visual sourcing."""
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import video_assets


def main():
    payload = {"query": {"pages": {
        "1": {"title": "File:Solar panels.jpg", "imageinfo": [{
            "thumburl": "https://upload.wikimedia.org/solar.jpg",
            "descriptionurl": "https://commons.wikimedia.org/wiki/File:Solar_panels.jpg",
            "extmetadata": {
                "LicenseShortName": {"value": "CC BY-SA 4.0"},
                "LicenseUrl": {"value": "https://creativecommons.org/licenses/by-sa/4.0/"},
                "Artist": {"value": "Example Photographer"},
                "Credit": {"value": "Example credit"},
            },
        }]},
        "2": {"title": "File:Unknown rights.jpg", "imageinfo": [{
            "thumburl": "https://upload.wikimedia.org/unknown.jpg",
            "extmetadata": {"LicenseShortName": {"value": "All rights reserved"}},
        }]},
        "3": {"title": "File:Old windmill.jpg", "imageinfo": [{
            "thumburl": "https://upload.wikimedia.org/windmill.jpg",
            "extmetadata": {"LicenseShortName": {"value": "Public domain"}},
        }]},
        "4": {"title": "File:Noncommercial.jpg", "imageinfo": [{
            "thumburl": "https://upload.wikimedia.org/noncommercial.jpg",
            "extmetadata": {"LicenseShortName": {"value": "CC BY-NC 4.0"}},
        }]},
        "5": {"title": "File:No derivatives.jpg", "imageinfo": [{
            "thumburl": "https://upload.wikimedia.org/no-derivatives.jpg",
            "extmetadata": {"LicenseShortName": {"value": "CC BY-ND 4.0"}},
        }]},
        "6": {"title": "File:Older share-alike.jpg", "imageinfo": [{
            "thumburl": "https://upload.wikimedia.org/older-share-alike.jpg",
            "extmetadata": {"LicenseShortName": {"value": "CC BY-SA 2.5"}},
        }]},
        "7": {"title": "File:Older attribution.jpg", "imageinfo": [{
            "thumburl": "https://upload.wikimedia.org/older-attribution.jpg",
            "extmetadata": {"LicenseShortName": {"value": "CC BY 2.5"}},
        }]},
    }}}
    with patch.object(video_assets, "_request_json", return_value=payload):
        assets = video_assets.search_commons_images("solenergi", limit=5)
    assert len(assets) == 4, assets
    assert assets[0]["license"] == "CC BY-SA 4.0"
    assert assets[0]["artist"] == "Example Photographer"
    assert assets[1]["license"] == "Public domain"
    assert assets[2]["license"] == "CC BY-SA 2.5"
    assert assets[3]["license"] == "CC BY 2.5"
    with patch.object(video_assets, "_request_json", side_effect=RuntimeError("offline")):
        assert video_assets.search_commons_images("solenergi") == []
    print("PASS Commons license filtering, attribution extraction and offline fallback.")
    test_scene_search_uses_english_visual_terms_and_topic_fallback()
    test_scene_search_falls_back_to_topic_for_explainers()
    print("PASS scene-aware English image search and topic fallback.")


def test_scene_search_uses_english_visual_terms_and_topic_fallback():
    calls = []
    coffee = {
        "title": "File:Coffee cup.jpg",
        "image_url": "https://upload.wikimedia.org/coffee.jpg",
        "page_url": "https://commons.wikimedia.org/wiki/File:Coffee_cup.jpg",
        "license": "CC BY-SA 4.0",
    }

    def fake_search(query, limit=5):
        calls.append(query)
        if query == "coffee cup":
            return [coffee]
        return []

    with patch.object(video_assets, "search_commons_images", side_effect=fake_search):
        results = video_assets.search_commons_images_for_scenes(
            "en rolig vardagsscen med kaffe", ["coffee", "phone"], "humor", limit=3
        )
    assert calls == ["coffee cup", "smartphone", "en rolig vardagsscen med kaffe"]
    assert results == [coffee]


def test_scene_search_falls_back_to_topic_for_explainers():
    calls = []
    topic_asset = {"image_url": "https://upload.wikimedia.org/topic.jpg"}

    def fake_search(query, limit=5):
        calls.append(query)
        return [topic_asset] if query == "solenergi" else []

    with patch.object(video_assets, "search_commons_images", side_effect=fake_search):
        results = video_assets.search_commons_images_for_scenes(
            "solenergi", ["work", "phone"], "explainer", limit=2
        )
    assert calls == ["solenergi", "office desk", "smartphone"]
    assert results == [topic_asset]


if __name__ == "__main__":
    main()
