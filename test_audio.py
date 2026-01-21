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
        print("Usage: test_audio.py CHANNEL_ID [TEXT]")
        print("Example: test_audio.py 123456789 'Hello world'")
        return 1

    channel_id = sys.argv[1]
    text = sys.argv[2] if len(sys.argv) > 2 else "Test audio"

    params = urllib.parse.urlencode({"channel": channel_id, "text": text})
    url = f"{TEST_AUDIO_URL}?{params}"

    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            data = json.loads(response.read().decode())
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
