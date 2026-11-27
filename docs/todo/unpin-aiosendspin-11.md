# Unpin aiosendspin from <11

> **Status: WAITING ON UPSTREAM.** Created 2026-11-26.

## Summary

`pyproject.toml` caps `aiosendspin>=10.3.0,<11`. Music Assistant 2.10.13 bundles aiosendspin 10.2.1 as its Sendspin server, which sends UUID group ids; an 11.0.0 client validates them and drops the connection right after the handshake with `Closing connection on protocol error: group/update group_id is not 43 base64url characters` (spiked against the live MA on 2026-11-26). 10.3.0 clients work.

## Trigger

A Music Assistant release that bundles aiosendspin 11.x. Check what the running MA ships with:

```bash
docker exec music-assistant sh -c 'ls -d /app/venv/lib/python3.14/site-packages/aiosendspin-*.dist-info'
```

## Steps

1. Change the dependency to `"aiosendspin>=11"` and delete the pin comment above it.
2. `uv lock --upgrade-package aiosendspin`, then `uv run ruff check`, `uv run ty check` and `uv run pytest` (11.0 may change the client API used in `music.py`; the tests mock the Sendspin player's start/stop, so only the live step below exercises the client).
3. `docker compose up -d --build`, run `/music join`, and confirm a playlist plays, skip works, and the existing pairing still holds.
4. Remove the aiosendspin cap line from `AGENTS.MD` Dependencies and delete this todo.
