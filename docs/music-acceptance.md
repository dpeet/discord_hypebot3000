# Background music: acceptance runbook

Confirms `/music join` plays Music Assistant (MA) audio into Discord with walk-ons over it, and that the review fixes (commits `e232577`, `06e4085`, `4127d4b`) survive voice blips without dropping or stealing audio. Steps marked ✓ were already seen working on the first build (`1978fd2`); re-check them on the deployed build, because the lifecycle code around them changed since.

**Preconditions:** on the Docker host, the bot rebuilt from `main` (`docker compose up -d --build`, then wait for the `Music: Sendspin ws://music-assistant.local:8927/sendspin as 'Discord'` log line, about 90 s while loudnorm warms up). You are in a voice channel in my-server. MA web UI is open (http://music-assistant.local:8095). Keep a log tail open: `docker compose logs -f --since 1m | grep -v '\[3'`.

## Primary flow

1. In Discord, run `/music join` from your voice channel. Expect: ephemeral reply "🎵 Music on in #channel…"; the bot joins your channel; log `Sendspin player 'Discord' connected`. MA Settings → Players shows **Discord** available (no "requires setup"). ✓
2. In MA (or HA's media browser), start a playlist on **Discord**. Expect: music in Discord within ~1 s; log `Stream started with codec pcm`. ✓
3. Change volume in MA (e.g. 30 → 60 → 20). Expect: loudness follows; log `Music volume 60`, `Music volume 20`. ✓
4. Pause in MA, then resume. Expect: silence within ~0.5 s, then music resumes.
5. Skip to the next track in MA. Expect: new track within ~1 s, no stretch of the old track.
6. Have someone join the channel (or leave and rejoin yourself). Expect: the walk-on is clearly audible, the music dips under it, and comes back to the MA volume afterwards; log `Playing queued audio for <name>`. ✓ (seen via `!testaudio`; a real join walk-on is still unseen)
7. Wait 30 s with music paused in MA. Expect: the bot stays in voice (no idle disconnect).
8. Run `/music leave`. Expect: reply "🎵 Music off."; the bot leaves voice; log `Music stopped in my-server`; MA shows Discord unavailable.

## Edges

9. Run `/music leave` again. Expect: "Music isn't playing here."; nothing else changes.
10. Run `/music join` while not in a voice channel. Expect: "Join a voice channel first."
11. Start music (steps 1-2), then join a *different* voice channel in my-server with another account. Expect: no walk-on plays there and music keeps playing in the first channel; log `Skipping walk-on in <other>: music is playing in <first>`.
12. With music playing, right-click the bot → Disconnect. Expect: within a few seconds (discord.py first tries to reconnect), log `Bot left the music voice channel; stopping music`; MA shows Discord unavailable; a later `/music join` works normally.
13. After step 12, join voice again (a normal walk-on, no music). Expect: the walk-on plays and the bot leaves ~5 s later, exactly as before this feature.

## Exploratory (timebox 10 min)

Leave music playing for an hour or more of real use. Watch for: music going silent without a log line, `Music audio player ended unexpectedly; restarted it` (a discord.py voice blip the restart handled, so good), `Voice not back within 120s` or `keeps failing` (both stop music; note when they happen), or a walk-on that never plays. A voice outage long enough to exercise the restart path can't be forced on demand; `uv run pytest` covers the restart, leave and kick paths against a fake voice client (`tests/`), and `uv run python tests/mutate.py` checks those tests catch each lifecycle rule being broken.
