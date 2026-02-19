#!/usr/bin/env python3
"""Generate TTS cache: pre-render all user x template combinations as MP3.

Produces audio/cache/tts_cache/{user_id}/{index:02d}.mp3 for every user in
pronunciations.json x every template in GREETING_TEMPLATES.

Usage:
    uv run python generate_tts_cache.py [--url URL] [--model MODEL] [--voice VOICE]
                                        [--dry-run] [--slack-url URL]

Defaults: --url http://localhost:8882 --model qwen3-tts --voice sports-caster
"""

import argparse
import json
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import requests

# Import templates and pronunciation loader from the bot
from hypebot3000 import GREETING_TEMPLATES, _compute_cache_hash, load_pronunciations

AUDIO_DIR = Path(__file__).parent / "audio"
CACHE_DIR = AUDIO_DIR / "cache" / "tts_cache"


def generate_one(
    text: str, url: str, model: str, voice: str, out_path: Path,
) -> bool:
    """Generate a single TTS clip as MP3. Returns True on success."""
    try:
        resp = requests.post(
            f"{url}/v1/audio/speech",
            json={
                "model": model,
                "voice": voice,
                "input": text,
                "response_format": "mp3",
            },
            timeout=120,
        )
        resp.raise_for_status()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(resp.content)
        return True
    except (requests.RequestException, OSError) as e:
        print(f"  FAILED: {e}")
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate TTS cache for hypebot3000")
    parser.add_argument("--url", default="http://localhost:8882", help="TTS API base URL")
    parser.add_argument("--model", default="qwen3-tts", help="TTS model name")
    parser.add_argument("--voice", default="sports-caster", help="TTS voice name")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be generated")
    parser.add_argument("--slack-url", default="", help="Apprise Slack URL for notification")
    args = parser.parse_args()

    pronunciations = load_pronunciations()
    users = {
        uid: entry
        for uid, entry in pronunciations.items()
        if isinstance(entry, dict) and entry.get("pronunciation")
    }

    total = len(users) * len(GREETING_TEMPLATES)
    print(f"Users: {len(users)}, Templates: {len(GREETING_TEMPLATES)}, Total clips: {total}")
    print(f"TTS: {args.url} (model={args.model}, voice={args.voice})")
    print(f"Output: {CACHE_DIR}/")

    if args.dry_run:
        print("\n--- DRY RUN ---")
        for uid, entry in users.items():
            name = entry["pronunciation"]
            print(f"\n  {name} ({uid}):")
            for i, template in enumerate(GREETING_TEMPLATES):
                text = template.format(name=name)
                out = CACHE_DIR / uid / f"{i:02d}.mp3"
                print(f"    [{i:02d}] {text} -> {out}")
        print(f"\nWould generate {total} clips")
        return 0

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    failures = 0
    generated = 0
    skipped = 0
    start_time = time.monotonic()

    for uid, entry in users.items():
        name = entry["pronunciation"]
        user_dir = CACHE_DIR / uid
        user_dir.mkdir(parents=True, exist_ok=True)

        for i, template in enumerate(GREETING_TEMPLATES):
            generated += 1
            text = template.format(name=name)
            out_path = user_dir / f"{i:02d}.mp3"

            if out_path.exists() and out_path.stat().st_size > 0:
                skipped += 1
                print(f"[{generated}/{total}] SKIP (exists) {out_path.name}")
                continue

            print(f"[{generated}/{total}] {text}")

            if not generate_one(text, args.url, args.model, args.voice, out_path):
                failures += 1

    elapsed = time.monotonic() - start_time

    actual = total - skipped

    # Write cache metadata
    meta = {
        "hash": _compute_cache_hash(),
        "generated": datetime.now(UTC).isoformat(),
        "model": args.model,
        "voice": args.voice,
        "url": args.url,
        "users": len(users),
        "templates": len(GREETING_TEMPLATES),
        "clips": actual - failures,
        "skipped": skipped,
        "failures": failures,
        "elapsed_seconds": round(elapsed),
    }
    meta_path = CACHE_DIR / ".cache_meta.json"
    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2)

    ok = actual - failures
    print(f"\nDone in {elapsed:.0f}s: {ok}/{actual} clips generated, {skipped} skipped")
    if failures:
        print(f"  {failures} failures")

    # Slack notification via apprise
    if args.slack_url:
        status = "with errors" if failures else "successfully"
        title = f"TTS Cache Generated {status}"
        body = (
            f"{total - failures}/{total} clips in {elapsed:.0f}s\n"
            f"Model: {args.model}/{args.voice}\n"
            f"Failures: {failures}"
        )
        try:
            subprocess.run(
                ["apprise", "-t", title, "-b", body, args.slack_url],
                timeout=30, check=False,
            )
        except FileNotFoundError:
            print("apprise not found, skipping Slack notification")

    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
