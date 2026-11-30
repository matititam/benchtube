import argparse
import html
import json
import os
import re
import time
import unittest
from collections import defaultdict
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qs, urlparse

import requests

# --- Configuration ---
ARCTIC_SHIFT_URL = "https://arctic-shift.photon-reddit.com/api/comments/search"
YOUTUBE_OEMBED_URL = "https://www.youtube.com/oembed"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"
DEFAULT_SUBREDDITS = ["PrintedCircuitBoard", "AskElectronics", "ElectricalEngineering", "ECE"]
DROPPED_FILE = "dropped_ids.json"
USER_AGENT = "BenchTube-Phase1/0.2 (Personal Hardware Engineering Aggregator)"

YOUTUBE_URL_RE = re.compile(
    r"https?://(?:www\.|m\.)?"
    r"(?:youtube\.com/(?:watch\?[^\s\)\]\>\"']+|shorts/[A-Za-z0-9_-]{11}[^\s\)\]\>\"']*)"
    r"|youtu\.be/[A-Za-z0-9_-]{11}[^\s\)\]\>\"']*)"
)
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
HMS_RE = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s?)?$")


def parse_timestamp_to_seconds(raw_t: Optional[str]) -> Optional[int]:
    """Converts YouTube timestamp formats ('90', '90s', '2m30s', '1h2m3s') to seconds."""
    if not raw_t:
        return None
    raw_t = raw_t.strip().lower()
    if raw_t.isdigit():
        return int(raw_t)
    match = HMS_RE.match(raw_t)
    if not match or not any(match.groups()):
        return None
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2) or 0)
    seconds = int(match.group(3) or 0)
    return hours * 3600 + minutes * 60 + seconds


def extract_youtube_links(text: str) -> List[Tuple[str, Optional[int]]]:
    """Extracts unique (video_id, start_timestamp_sec) tuples from Reddit comment text."""
    if not text:
        return []
    clean_text = html.unescape(text)
    results: List[Tuple[str, Optional[int]]] = []
    seen_ids = set()

    for match in YOUTUBE_URL_RE.finditer(clean_text):
        url = match.group(0).rstrip(".,;:!?")
        parsed = urlparse(url)
        host = parsed.netloc.lower()
        qs = parse_qs(parsed.query)

        video_id = None
        if "youtu.be" in host:
            video_id = parsed.path.lstrip("/").split("/")[0]
        elif "/shorts/" in parsed.path:
            video_id = parsed.path.split("/shorts/")[1].split("/")[0]
        elif "v" in qs:
            video_id = qs["v"][0]

        if not video_id or not VIDEO_ID_RE.match(video_id):
            continue

        raw_t = (qs.get("t") or qs.get("start") or [None])[0]
        timestamp_sec = parse_timestamp_to_seconds(raw_t)

        if video_id not in seen_ids:
            seen_ids.add(video_id)
            results.append((video_id, timestamp_sec))

    return results


def fetch_arctic_shift_comments(
    subreddit: str, pages: int = 25, limit: int = 100, retries: int = 4
) -> List[Dict[str, Any]]:
    """Fetches recent comments from a subreddit via Arctic Shift with polite pacing."""
    headers = {"User-Agent": USER_AGENT}
    collected: List[Dict[str, Any]] = []
    before_ts: Optional[int] = None

    for page in range(1, pages + 1):
        params: Dict[str, Any] = {
            "subreddit": subreddit,
            "limit": min(limit, 100),
            "sort": "desc",
        }
        if before_ts is not None:
            params["before"] = before_ts

        batch = []
        for attempt in range(1, retries + 1):
            try:
                resp = requests.get(ARCTIC_SHIFT_URL, params=params, headers=headers, timeout=25)
                if resp.status_code == 200:
                    batch = resp.json().get("data", [])
                    break
                if attempt == retries:
                    print(f"  [WARN] HTTP {resp.status_code} on page {page}/{pages}, skipping rest of r/{subreddit}", flush=True)
            except requests.RequestException as exc:
                if attempt == retries:
                    print(f"  [WARN] Network error on page {page}/{pages}: {exc}", flush=True)
            time.sleep(2.5 * attempt)

        if not batch:
            break

        collected.extend(batch)
        before_ts = batch[-1].get("created_utc")
        if page % 5 == 0 or page == pages:
            print(f"  r/{subreddit}: page {page}/{pages} ({len(collected)} comments)", flush=True)
        time.sleep(1.1)

    return collected


def aggregate_comments(comments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Deduplicates extracted videos by video_id and aggregates Reddit context."""
    grouped: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {
            "video_id": "",
            "url": "",
            "mentions_count": 0,
            "total_comment_upvotes": 0,
            "subreddits": set(),
            "timestamps": [],
            "comments": [],
        }
    )
    seen_comment_ids = set()

    for c in comments:
        cid = c.get("id")
        if cid and cid in seen_comment_ids:
            continue
        if cid:
            seen_comment_ids.add(cid)

        body = c.get("body", "")
        links = extract_youtube_links(body)
        if not links:
            continue

        score = int(c.get("score") or 0)
        subreddit = c.get("subreddit", "unknown")
        permalink = c.get("permalink", "")
        full_permalink = f"https://reddit.com{permalink}" if permalink.startswith("/") else permalink

        for video_id, ts_sec in links:
            entry = grouped[video_id]
            entry["video_id"] = video_id
            entry["url"] = f"https://www.youtube.com/watch?v={video_id}"
            entry["mentions_count"] += 1
            entry["total_comment_upvotes"] += max(score, 0)
            entry["subreddits"].add(subreddit)

            if ts_sec is not None:
                entry["timestamps"].append(
                    {"seconds": ts_sec, "comment_excerpt": body[:200].replace("\n", " ")}
                )

            entry["comments"].append(
                {
                    "subreddit": subreddit,
                    "score": score,
                    "permalink": full_permalink,
                    "body": body[:600],
                }
            )

    results = []
    for entry in grouped.values():
        entry["subreddits"] = sorted(entry["subreddits"])
        entry["comments"].sort(key=lambda x: x["score"], reverse=True)
        entry["comments"] = entry["comments"][:8]
        results.append(entry)

    results.sort(key=lambda x: (x["mentions_count"], x["total_comment_upvotes"]), reverse=True)
    return results


def load_existing_videos(path: str) -> Dict[str, Dict[str, Any]]:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {v["video_id"]: v for v in data if "video_id" in v}
    except Exception:
        return {}


def load_dropped_ids(path: str) -> Set[str]:
    if not os.path.exists(path):
        return set()
    try:
        with open(path, "r", encoding="utf-8") as f:
            return set(json.load(f))
    except Exception:
        return set()


def save_dropped_ids(path: str, ids: Set[str]) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(sorted(ids), f, indent=2)


def merge_video_lists(
    existing_map: Dict[str, Dict[str, Any]], new_videos: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Merges newly curated videos into existing map without duplicates."""
    merged = dict(existing_map)
    for v in new_videos:
        merged[v["video_id"]] = v
    result = list(merged.values())
    result.sort(key=lambda x: (x.get("mentions_count", 0), x.get("total_comment_upvotes", 0)), reverse=True)
    return result


def enrich_with_youtube_oembed(
    videos: List[Dict[str, Any]], max_videos: int = 50
) -> Tuple[List[Dict[str, Any]], Set[str]]:
    """Fetches title, channel, and thumbnail via YouTube oEmbed. Returns (live_videos, dead_ids)."""
    enriched = []
    dead_ids: Set[str] = set()
    for v in videos[:max_videos]:
        try:
            resp = requests.get(
                YOUTUBE_OEMBED_URL,
                params={"url": v["url"], "format": "json"},
                headers={"User-Agent": USER_AGENT},
                timeout=10,
            )
            if resp.status_code != 200:
                dead_ids.add(v["video_id"])
                continue
            meta = resp.json()
            v["title"] = meta.get("title", "")
            v["channel"] = meta.get("author_name", "")
            v["thumbnail_url"] = meta.get("thumbnail_url", "")
            enriched.append(v)
        except requests.RequestException:
            continue
        time.sleep(0.15)
    return enriched, dead_ids


def curate_with_gemini(videos: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], Set[str]]:
    """Uses Gemini 3.5 Flash-Lite via REST API with strict timeout and live progress."""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY environment variable is required for --curate.")

    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    schema = {
        "type": "OBJECT",
        "properties": {
            "primary_pillar": {
                "type": "STRING",
                "enum": [
                    "PCB Layout & Stackup",
                    "Power Electronics (SMPS)",
                    "EMC / EMI & Compliance",
                    "Signal & Power Integrity",
                    "Magnetics & Thermal",
                    "Lab & Probing",
                ],
            },
            "topics": {"type": "ARRAY", "items": {"type": "STRING"}},
            "format": {
                "type": "STRING",
                "enum": [
                    "Deep-Dive Lecture",
                    "Design Review",
                    "Lab Measurement Demo",
                    "Failure Analysis / Teardown",
                    "Conference Talk",
                ],
            },
            "difficulty": {"type": "STRING", "enum": ["Beginner", "Intermediate", "Senior"]},
            "why_recommended": {"type": "STRING"},
            "is_self_promo": {"type": "BOOLEAN"},
            "signal_score": {"type": "INTEGER"},
        },
        "required": [
            "primary_pillar", "topics", "format", "difficulty",
            "why_recommended", "is_self_promo", "signal_score"
        ],
    }

    curated = []
    rejected_ids: Set[str] = set()
    total = len(videos)

    for i, v in enumerate(videos, 1):
        title = v.get("title", v["video_id"])
        print(f"  [{i}/{total}] Curating: {title[:55]}...", end=" ", flush=True)
        comments_block = "\n".join(
            f"- [r/{c['subreddit']}, {c['score']} upvotes]: {c['body']}" for c in v["comments"][:5]
        )
        prompt = (
            "You are a senior hardware engineer curating a video library for PCB design, Power Electronics, and EMC.\n"
            f"Video Title: {title}\n"
            f"Channel: {v.get('channel')}\n"
            f"Reddit Comments Linking This Video:\n{comments_block}\n\n"
            "Classify this video and score its hardware engineering signal from 1 to 10. "
            "Give off-topic videos, jokes, consumer gadget reviews, or beginner Arduino fluff a score below 7."
        )
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseSchema": schema,
            },
        }
        try:
            resp = requests.post(GEMINI_URL, headers=headers, json=payload, timeout=30)
            if resp.status_code != 200:
                print(f"ERROR HTTP {resp.status_code}", flush=True)
                continue
            text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
            parsed = json.loads(text)
            score = parsed.get("signal_score", 0)
            if score >= 7 and not parsed.get("is_self_promo", False):
                v.update(parsed)
                curated.append(v)
                print(f"KEEP (score {score} | {parsed['primary_pillar']})", flush=True)
            else:
                rejected_ids.add(v["video_id"])
                print(f"DROP (score {score})", flush=True)
        except Exception as exc:
            print(f"WARN: {exc}", flush=True)
        time.sleep(4.5)

    return curated, rejected_ids


# --- Built-in Unit Tests ---
class TestBenchTubePipeline(unittest.TestCase):
    def test_timestamp_parsing(self):
        self.assertEqual(parse_timestamp_to_seconds("90"), 90)
        self.assertEqual(parse_timestamp_to_seconds("2m30s"), 150)
        self.assertEqual(parse_timestamp_to_seconds("1h2m3s"), 3723)
        self.assertIsNone(parse_timestamp_to_seconds("invalid"))

    def test_youtube_url_extraction(self):
        sample = (
            "Check https://www.youtube.com/watch?v=ySuUZEjARPY&amp;t=14m2s "
            "and [short](https://youtu.be/dQw4w9WgXcQ?t=45)."
        )
        self.assertEqual(
            extract_youtube_links(sample),
            [("ySuUZEjARPY", 842), ("dQw4w9WgXcQ", 45)],
        )

    def test_merge_video_lists(self):
        existing = {"aaa11111111": {"video_id": "aaa11111111", "mentions_count": 3, "total_comment_upvotes": 10}}
        new_vids = [{"video_id": "bbb22222222", "mentions_count": 5, "total_comment_upvotes": 20}]
        merged = merge_video_lists(existing, new_vids)
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0]["video_id"], "bbb22222222")


def main():
    parser = argparse.ArgumentParser(description="BenchTube Phase 1: Incremental Reddit YouTube Extractor")
    parser.add_argument("--test", action="store_true", help="Run built-in unit tests and exit")
    parser.add_argument("--pages", type=int, default=25, help="Pages of 100 comments per subreddit (default: 25)")
    parser.add_argument("--max-videos", type=int, default=60, help="Max NEW videos to enrich/curate per run")
    parser.add_argument("--curate", action="store_true", help="Run Gemini LLM curation (requires GEMINI_API_KEY)")
    parser.add_argument("--output", default="videos.json", help="Output JSON file path")
    args = parser.parse_args()

    if args.test:
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestBenchTubePipeline)
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        raise SystemExit(0 if result.wasSuccessful() else 1)

    existing_map = load_existing_videos(args.output)
    dropped_ids = load_dropped_ids(DROPPED_FILE)
    print(f"Loaded {len(existing_map)} existing videos and {len(dropped_ids)} previously dropped IDs.")

    all_comments: List[Dict[str, Any]] = []
    for sub in DEFAULT_SUBREDDITS:
        print(f"Fetching up to {args.pages * 100} comments from r/{sub}...", flush=True)
        batch = fetch_arctic_shift_comments(sub, pages=args.pages)
        print(f"  -> Retrieved {len(batch)} comments from r/{sub}", flush=True)
        all_comments.extend(batch)

    print(f"Aggregating {len(all_comments)} total comments...")
    candidates = aggregate_comments(all_comments)

    # Filter out videos we already kept or already rejected
    new_candidates = [
        v for v in candidates
        if v["video_id"] not in existing_map and v["video_id"] not in dropped_ids
    ]
    print(f"Found {len(candidates)} unique videos ({len(new_candidates)} brand-new). Enriching up to {args.max_videos}...")

    enriched, dead_ids = enrich_with_youtube_oembed(new_candidates, max_videos=args.max_videos)
    dropped_ids.update(dead_ids)
    print(f"Successfully enriched {len(enriched)} new live videos.")

    if args.curate and enriched:
        print("Running Gemini 3.5 Flash-Lite curation...")
        enriched, rejected_ids = curate_with_gemini(enriched)
        dropped_ids.update(rejected_ids)
        print(f"Retained {len(enriched)} new high-signal videos.")

    final_videos = merge_video_lists(existing_map, enriched)
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(final_videos, f, indent=2, ensure_ascii=False)
    save_dropped_ids(DROPPED_FILE, dropped_ids)

    print(f"Done! Vault now has {len(final_videos)} curated videos saved in {args.output}")


if __name__ == "__main__":
    main()
