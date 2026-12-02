#!/usr/bin/env python3
"""CLI tool to trigger test audio playback via the bot's internal HTTP endpoint."""

import json
import sys
import urllib.error
import urllib.parse
import urllib.request

TEST_AUDIO_URL = "http://127.0.0.1:8765/test-audio"


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: test_audio.py CHANNEL_ID [TEXT | --user USER_ID] [--intro]")
        print()
        print("Examples:")
        print("  test_audio.py 123456789 'Hello world'       # Play TTS")
        print("  test_audio.py 123456789 --user 987654321    # Play user's walk-on audio")
        print("  test_audio.py 123456789 --user 987654321 --intro  # Force themed intro")
        print("  test_audio.py 123456789                     # Play default TTS")
        return 1

    channel_id = sys.argv[1]
    params: dict[str, str] = {"channel": channel_id}

    args = sys.argv[2:]
    # --nfl is the legacy alias for --intro
    intro = "--intro" in args or "--nfl" in args
    args = [a for a in args if a not in ("--intro", "--nfl")]

    # Check for --user flag
    if len(args) >= 2 and args[0] == "--user":
        params["user"] = args[1]
    elif args:
        params["text"] = args[0]

    if intro:
        if "user" not in params:
            print("✗ Error: --intro requires --user")
            return 1
        params["intro"] = "1"

    url = f"{TEST_AUDIO_URL}?{urllib.parse.urlencode(params)}"

    try:
        # The bot answers only after preparing the audio: up to 30 s for Kokoro, 10 s for the
        # espeak fallback, plus intro mixing, so a shorter timeout gives up on working requests.
        with urllib.request.urlopen(url, timeout=60) as response:
            data = json.loads(response.read().decode())
            if "user" in data:
                print(f"✓ Playing walk-on audio for user {data['user']}")
            else:
                print(f"✓ {data.get('status', 'ok')}: {data.get('text', '')}")
            return 0
    except urllib.error.HTTPError as e:
        try:
            data = json.loads(e.read().decode())
            print(f"✗ Error: {data.get('error', 'Unknown error')}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            print(f"✗ HTTP {e.code}: {e.reason}")
        return 1
    except urllib.error.URLError as e:
        print(f"✗ Connection failed: {e.reason}")
        print("  Is the bot running?")
        return 1


if __name__ == "__main__":
    sys.exit(main())
