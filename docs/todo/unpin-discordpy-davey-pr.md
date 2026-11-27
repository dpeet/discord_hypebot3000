# Unpin discord.py from the davey 0.2 PR tarball

> **Status: WAITING ON UPSTREAM.** Created 2026-11-19.

## Summary

`pyproject.toml` `[tool.uv.sources]` points `discord-py` at a tarball of commit `283cafb`, the head of unmerged PR [Rapptz/discord.py#10548](https://github.com/Rapptz/discord.py/pull/10548) ("Update `davey` to 0.2.0 + voice-related fixes", by davey's author). Released discord.py 2.7.1 doesn't call davey 0.2's `prepare_transition`/`execute_transition`, so the encryption key never switches and the bot plays silence ([Rapptz/discord.py#10549](https://github.com/Rapptz/discord.py/issues/10549)). The tarball also carries ~40 unreleased master commits (reports as `2.8.0a0`).

## Trigger

A discord.py release on PyPI that includes #10548. Check with:

```bash
gh api repos/Rapptz/discord.py/pulls/10548 --jq '.state + " merged=" + (.merged_at // "no")'
```

## Steps

1. Delete the `[tool.uv.sources]` block in `pyproject.toml`.
2. Raise the floor to that release: `"discord.py[voice]>=<release>"`.
3. `uv lock --upgrade`, then `uvx ruff check`, `uvx ty check` and `uv run pytest` (the music tests' fake voice client models discord.py's `VoiceClient`/`AudioPlayer`; recheck it against the new `voice_client.py`/`player.py` if their behavior changed).
4. `docker compose up -d --build` and confirm a walk-on is audible.
5. Remove the discord.py-source line from `AGENTS.MD` Dependencies and delete this todo.

## Fallback

If the PR stalls or the tarball misbehaves in production: drop the source block and add `"davey>=0.1.6,<0.2"` to dependencies (the workaround confirmed in #10549).
