import argparse
import json
import os
import time
from typing import Any, Dict, List, Set

import requests
import yt_dlp

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"
DROPPED_FILE = "dropped_ids.json"

# Direct channel feeds (top recent/popular videos)
CHANNEL_SOURCES = [
    ("Phil's Lab", "https://www.youtube.com/@PhilsLab/videos", 100),
    ("Robert Feranec", "https://www.youtube.com/@RobertFeranec/videos", 100),
    ("Altium Academy", "https://www.youtube.com/@AltiumAcademy/videos", 100),
    ("GreatScott!", "https://www.youtube.com/@greatscottlab/videos", 100),
    ("EEVblog", "https://www.youtube.com/@EEVblog/videos", 100),
    ("Sam Ben-Yaakov", "https://www.youtube.com/@w2aew/videos", 100),
    ("w2aew", "https://www.youtube.com/@w2aew/videos", 100),
]

# Targeted searches for legends whose best talks live across multiple channels
SEARCH_SOURCES = [
    ("Rick Hartley", "ytsearch8:Rick Hartley PCB grounding stackup"),
    ("Eric Bogatin", "ytsearch8:Eric Bogatin signal integrity PCB"),
    ("Dan Beeker", "ytsearch8:Dan Beeker EMC PCB layout"),
    ("Sam Ben-Yaakov", "ytsearch8:Sam Ben-Yaakov power electronics SMPS"),
    ("KiCad Tutorials", "ytsearch10:KiCad 9 PCB hardware design tutorial"),
]

PILLARS = [
    "Signal & Power Integrity",
    "PCB Layout & Stackup",
    "KiCad Tutorials",
    "Altium Tutorials",
    "Power Electronics",
    "EMC / EMI & Compliance",
    "Lab & Practical Electronics",
]


def load_existing(path: str) -> Dict[str, Dict[str, Any]]:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return {v["video_id"]: v for v in json.load(f) if "video_id" in v}
    except Exception:
        return {}


def save_videos(path: str, video_map: Dict[str, Dict[str, Any]]) -> None:
    items = list(video_map.values())
    items.sort(key=lambda x: (x.get("signal_score", 0), x.get("view_count", 0)), reverse=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(items, f, indent=2, ensure_ascii=False)


def load_dropped(path: str) -> Set[str]:
    if not os.path.exists(path):
        return set()
    try:
        with open(path, "r", encoding="utf-8") as f:
            return set(json.load(f))
    except Exception:
        return set()


def save_dropped(path: str, ids: Set[str]) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(sorted(ids), f, indent=2)


def fetch_from_yt_dlp(url: str, max_items: int, fallback_channel: str) -> List[Dict[str, Any]]:
    """Extracts video metadata quickly via yt-dlp flat playlist mode (no downloads)."""
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "playlistend": max_items,
        "ignoreerrors": True,
    }
    videos: List[Dict[str, Any]] = []
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)
        if not info:
            return []
        for entry in info.get("entries") or []:
            if not entry or not entry.get("id"):
                continue
            vid = entry["id"]
            if len(vid) != 11:
                continue
            duration = int(entry.get("duration") or 0)
            if duration and duration < 120:  # Skip YouTube Shorts / teasers
                continue
            videos.append(
                {
                    "video_id": vid,
                    "url": f"https://www.youtube.com/watch?v={vid}",
                    "title": entry.get("title") or "",
                    "channel": entry.get("channel") or entry.get("uploader") or fallback_channel,
                    "duration": duration,
                    "view_count": int(entry.get("view_count") or 0),
                    "thumbnail_url": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                }
            )
    return videos


def curate_video(v: Dict[str, Any], api_key: str) -> Dict[str, Any]:
    """Tags and scores a single video with Gemini 3.5 Flash-Lite."""
    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    schema = {
        "type": "OBJECT",
        "properties": {
            "primary_pillar": {"type": "STRING", "enum": PILLARS},
            "topics": {"type": "ARRAY", "items": {"type": "STRING"}},
            "difficulty": {"type": "STRING", "enum": ["Beginner", "Intermediate", "Senior"]},
            "why_watch": {"type": "STRING"},
            "is_filler": {"type": "BOOLEAN"},
            "signal_score": {"type": "INTEGER"},
        },
        "required": ["primary_pillar", "topics", "difficulty", "why_watch", "is_filler", "signal_score"],
    }
    prompt = (
        "You are a senior hardware engineer curating BenchTube, a library of high-signal electronics "
        "engineering tutorials, PCB design, KiCad, Altium, Signal Integrity, EMC, and Power Electronics talks.\n"
        f"Title: {v['title']}\n"
        f"Channel: {v['channel']}\n"
        f"Duration (sec): {v.get('duration', 0)}\n\n"
        "Classify this video into the best primary_pillar, list 2-4 concise technical topics, write a 1-sentence "
        "'why_watch' takeaway, and score its technical engineering value from 1 to 10.\n"
        "Set is_filler=true and score < 7 for mailbags, Q&A rants, channel updates, unboxing fluff, or non-technical videos."
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "responseSchema": schema},
    }

    for attempt in range(2):
        resp = requests.post(GEMINI_URL, headers=headers, json=payload, timeout=30)
        if resp.status_code == 429 and attempt == 0:
            print("429 (waiting 20s)...", end=" ", flush=True)
            time.sleep(20)
            continue
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code}")
        text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
        return json.loads(text)
    raise RuntimeError("Rate limit exceeded")


def main():
    parser = argparse.ArgumentParser(description="BenchTube v2: Direct Creator & Talk Curator")
    parser.add_argument("--max-videos", type=int, default=60, help="Max NEW videos to curate this run")
    parser.add_argument("--fresh", action="store_true", help="Ignore existing videos.json and start clean")
    parser.add_argument("--output", default="videos.json", help="Output JSON file")
    args = parser.parse_args()

    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("Set GEMINI_API_KEY first: set GEMINI_API_KEY=your_key")

    existing_map = {} if args.fresh else load_existing(args.output)
    dropped_ids = set() if args.fresh else load_dropped(DROPPED_FILE)
    print(f"Vault starts with {len(existing_map)} videos ({len(dropped_ids)} dropped IDs remembered).")

    candidates: Dict[str, Dict[str, Any]] = {}

    print("\n--- Pulling from Curated Channels ---")
    for name, url, count in CHANNEL_SOURCES:
        print(f"  Fetching {name}...", end=" ", flush=True)
        found = fetch_from_yt_dlp(url, count, name)
        print(f"{len(found)} videos", flush=True)
        for v in found:
            candidates.setdefault(v["video_id"], v)

    print("\n--- Searching for Hardware Legends & Tutorials ---")
    for label, query in SEARCH_SOURCES:
        print(f"  Searching {label}...", end=" ", flush=True)
        found = fetch_from_yt_dlp(query, 10, label)
        print(f"{len(found)} videos", flush=True)
        for v in found:
            candidates.setdefault(v["video_id"], v)

    new_list = [
        v for vid, v in candidates.items()
        if vid not in existing_map and vid not in dropped_ids
    ]
    # Prioritize higher-viewed videos first
    new_list.sort(key=lambda x: x.get("view_count", 0), reverse=True)
    batch = new_list[: args.max_videos]

    print(f"\nFound {len(candidates)} total videos ({len(new_list)} brand-new). Curating top {len(batch)}...\n")
    kept = 0

    for i, v in enumerate(batch, 1):
        print(f"  [{i}/{len(batch)}] {v['channel'][:18]} | {v['title'][:48]}...", end=" ", flush=True)
        try:
            parsed = curate_video(v, api_key)
            score = parsed.get("signal_score", 0)
            if score >= 7 and not parsed.get("is_filler", False):
                v.update(parsed)
                existing_map[v["video_id"]] = v
                save_videos(args.output, existing_map)
                kept += 1
                print(f"KEEP ({score}/10 | {parsed['primary_pillar']})", flush=True)
            else:
                dropped_ids.add(v["video_id"])
                save_dropped(DROPPED_FILE, dropped_ids)
                print(f"DROP ({score}/10)", flush=True)
        except Exception as exc:
            print(f"WARN: {exc}", flush=True)
        time.sleep(4.2)

    print(f"\nDone! Added {kept} videos. Vault now has {len(existing_map)} high-signal videos in {args.output}.")


if __name__ == "__main__":
    main()
