# Seasons: themed background-music intros

> **Status: IMPLEMENTED (2026-08-29).** All phases landed on `main` (no branch, per request). Deviations from plan: (a) season name/dir is **`top_gun`** (underscore), matching the files the user dropped in — not `topgun`. (b) Top Gun tracks are **m4a** — no conversion needed (FFmpeg decodes AAC natively; the mixer just does `-i <path>`). (c) F2 loader schema-guards implemented via `isinstance` checks in `_validate_theme_entries` + a `_load_active_seasons` helper that also returns active season names for the F5 startup log; `load_theme_pool()` wraps it. (d) F5 startup log reads `_load_active_seasons()` directly at on-ready. (e0) Filename ergonomics: Top Gun files renamed on disk to bare song titles (e.g. `Danger Zone.m4a`) and the one cruft-laden NFL file → `NBC Sunday Night Football Theme.mp3`; `themes.json` regenerated to match, trims preserved (walk-on files left alone — they're wired into `audio_mapping.json`). The `!testaudio file <name>` matcher was changed from exact-stem to **exact-then-substring** with an ambiguity guard (multiple matches → lists options, plays nothing), so `file danger` works. (e) Trim points are **first-pass** (mostly `[0,12]`; a few ballads windowed to their chorus) — see Follow-ups. Verified: ruff clean; loader runtime-tested against real `themes.json` (14 tracks, 0 missing, all fullwidth-quote filenames resolve) and all 6 schema-guard edge cases degrade without raising; F3 allowlist grep gate clean (only intentional `nfl` aliases remain).
>
> **Post-plan addition (2026-08-29):** `!testaudio intro <song>` plays a specific track + the caller's greeting (for trim tuning) — pulls the song's trim from `themes.json` via `get_file_trim`, mixes with `mix_tts_with_theme`. Random form `!testaudio intro [@user]` unchanged. Extracted `_match_content_audio()` so the `file` and `intro <song>` branches share one exact-then-substring matcher. Song name is self-target only (survives no mention; `re` not imported).
>
> **Bugfix (2026-08-29):** `!testaudio <mode> <text> @user` dropped the text — the mention handler blanked `arg` on any mention (assumed arg was *only* the mention). Now strips just the mention tokens (`<@id>`/`<@!id>`), preserving filename/song text. Fixes `!testaudio file danger zone @user` and enables `!testaudio intro <song> @user`. Also cleaned all 5 `ty` diagnostics: `get_voice_client` uses `cast`; `testaudio_command` captures a narrowed `guild = ctx.guild` (assert) so the four `ctx.guild.id` uses drop their `# type: ignore`. `ty`/`ruff` fully clean.
>
> **Follow-ups (not blocking):** trim points for the 10 Top Gun tracks are best-guess. Tune via `!testaudio intro <song>` (plays track + greeting at its configured trim) or `!testaudio file <name>`. (E2 ffmpeg auto-tune declined.)


## Summary

Generalize the hardcoded "NFL intro" audio type into named, swappable **seasons** — pools of themed background music mixed under the TTS greeting (the exact mechanism NFL intros use today). One config file, `audio/themes.json`, holds every season and an `active` list controlling which ones load; the intro background pool is the union of tracks across active seasons. The NFL-specific audio-type token `nfl` is renamed to the season-neutral `intro` (with a back-compat env fallback and command alias). First new season is `topgun` for the Battlefield Top Gun season. **Evolution score: 8/10** — reuses all existing plumbing, degrades gracefully, single control surface; only ceiling is one flat pool + one weight across active seasons (deliberate: A2, not the per-pack-weight A3).

## 1. Requirements

**What's built:** a season abstraction over the existing "TTS greeting mixed over a background track" flow.

- **Inputs:** `audio/themes.json` — `{"active": ["nfl", "topgun"], "seasons": {"<name>": {"files": [{"file": "content/<dir>/<track>.mp3", "trim": [start, end]}]}}}`. Track files live under `audio/content/<season>/`.
- **Outputs:** unchanged runtime behavior — a member joins, weighted selection may pick the `intro` type, a random track from the active pool is mixed under their greeting via the existing `amix` pipeline.
- **Acceptance criteria:**
  - A1. Adding/removing a season in `active` changes which tracks can play, no code edit.
  - A2. Editing a season's `files` changes its tracks; new track plays on next join without restart (loudnorm falls back to live analysis on cache miss — verified: `analyze_loudness` measures live when not in `_loudnorm_cache`).
  - A3. `AUDIO_WEIGHT_INTRO` controls the intro type's weight; an existing `.env` setting `AUDIO_WEIGHT_NFL` still works (fallback).
  - A4. `!testaudio intro` forces an intro; `!testaudio nfl` still works as an alias.
  - A5. If `themes.json` is absent, the bot reads legacy `nfl_themes.json` — no behavior change until migration.
  - A6. Empty/missing/malformed pool degrades to plain TTS (the existing `intro`→`tts` fallthrough), never crashes.

**Constraints:** single-file `hypebot3000.py`; keep existing path-traversal + trim validation; homelab scale (no per-season weighting, no test-suite requirement; the pytest suite in `tests/` covers only the music lifecycle).

## 2. Documentation Review

- AGENTS.MD / CLAUDE.md (CLAUDE.md is `@AGENTS.MD`): describes flows 5 (NFL Intro Mixing), 3 (Audio Type Selection), env vars `AUDIO_WEIGHT_*`, config file list, and `!testaudio nfl`. **All need updating** to the season/intro vocabulary.
- `.env.example`: lines 17-22 document `AUDIO_WEIGHT_NFL` and the "nfl" comment. Update to `AUDIO_WEIGHT_INTRO`.
- The pytest suite in `tests/` covers only the music lifecycle, so seasons validation is manual via `!testaudio` and `test_audio.py`.
- `docs/complete/nfl-intro-walkon.md` is the original design doc for the mechanism being generalized (reference, not edited).

Conventions: config as data in `audio/*.json`, loaders return `list[dict]`, path-traversal guard via `is_relative_to(audio_dir)`, graceful fallthrough on any audio failure.

## 3. Codebase Exploration

The NFL intro is a **generic bed-under-greeting engine** wearing an NFL name. Touchpoints (verified by grep):

- **Config loader** `load_nfl_themes()` (476-510): reads `nfl_themes.json`, validates each entry's path + trim, returns `[{file, trim}]`.
- **Picker** `get_random_nfl_theme()` (513-519): `random.choice` over the pool.
- **Mixer** `mix_tts_with_nfl()` (561+): FFmpeg `amix` of TTS over background; internal, 2 call sites (1021, 1121). Params named `nfl_path`, `nfl_loudnorm`.
- **Type selection** `select_audio_type()` (522-536): weighted pick over `["custom", "nfl", "tts"]` using `AUDIO_WEIGHT_*`.
- **Type token `"nfl"`** appears at 18 literal sites (list in §7): single-user path `play_walkon_for_user` (976-1033), batch path `flush_batch` (1107-1131), single-user dispatch (1144), HTTP endpoint (1214/1236/1240), `!testaudio` parse+branch (1633-1636, 1747-1783).
- **Warmup** `_warmup_loudnorm_cache()` (387-391): pre-analyzes pool tracks; iterates `load_nfl_themes()`.
- **Trim fallback** `get_file_trim()` (444-449): looks up a played file's trim in `load_nfl_themes()` (so `!testaudio file <track>` and the status embed show trims).
- **Status/log** (1278-1279 startup log, 1569-1573 status embed) print "NFL intro".
- **`test_audio.py`** (15-42): `--nfl` flag → `nfl=1` query param.

`_get_float_env(name, default)` (65-83) already returns `default` when the env var is absent — nesting two calls gives the fallback for free, no helper change.

## 4. Lens Analysis

### Pre-mortem (6 months out)
- **P1 — a rename site was missed, so `intro` silently never fires (or the HTTP endpoint reports failure).** The type token is compared in 6+ places; one stale `== "nfl"` breaks a path quietly. *Mitigation:* post-edit `grep -n '"nfl"' hypebot3000.py` must return only the deliberate command-alias line; enumerate all 18 sites in §7 and check each.
- **P2 — `themes.json` typo (bad path / malformed JSON) empties the pool and nobody notices; intros silently become plain TTS.** *Mitigation:* startup log line "Theme pool: N tracks, active seasons: [...]"; existing per-file "theme not found" warnings retained; malformed JSON logs an error (not a silent `[]`).
- **P3 — legacy `.env` with `AUDIO_WEIGHT_NFL` is ignored after rename, silently zeroing intro weight.** *Mitigation:* `AUDIO_WEIGHT_INTRO` falls back to `AUDIO_WEIGHT_NFL` before the 0.30 default; call it out in `.env.example`.

### Gall's Law
Starts simple: it's the working NFL system with a wider config shape and a rename. Simplest shippable version = loader reads `themes.json` (union of active seasons) with `nfl_themes.json` fallback + the token rename. Ships even with zero Top Gun mp3s (empty `topgun.files` → contributes nothing).

### Inversion — how to guarantee failure
- Rename the type token in some sites but not the comparison sites → dead code path (avoided by the §7 site list + grep gate).
- Cache-key the pool at import so edits need a restart, contradicting A2 (avoided: loader stays called-per-use, as `load_nfl_themes` is today).
- List Top Gun files that are not on disk yet → warning spam every load (avoided: ship `topgun` with `files: []` until mp3s land).

### Risk & Uncertainty Audit
- **Riskiest:** the token rename's blast radius (P1). Fully enumerable now — done in §7.
- **Least sure / external fact:** the Top Gun mp3s and their trim points don't exist yet. **Not a code blocker** — the code handles an empty/partial pool. Captured as **Phase 0 (content, parallel)**: source tracks into `audio/content/topgun/`, pick ~12s hooks. Ship code with `topgun.files: []` if content lags.
- Cheap-to-check facts already resolved this session: live-loudnorm fallback (confirmed), `_get_float_env` absent→default (confirmed), full literal-site inventory (confirmed via grep).

### Gate Pre-empt Audit
- **Silent-failure / observability:** new fallible call is JSON parse + per-file existence. Malformed `themes.json` → `logger.error` + return `[]` (degrades to TTS, logged). Missing file → existing `logger.warning("theme not found")`. Add one startup summary log so an empty pool is visible, not silent.
- **Load-bearing assumptions (checked):** (a) `analyze_loudness` measures live on cache miss — confirmed 355-368. (b) `_get_float_env` returns default when unset — confirmed 68-70. (c) intro→tts fallthrough exists so an empty pool never crashes — confirmed 1032-1033. (d) loader is called per-use, not import-cached — confirmed.
- **Edge/error paths enumerated for the loader:** `themes.json` absent → legacy fallback; malformed JSON → error+`[]`; `active` missing/empty → `[]`; `active` names an undefined season → warn+skip; season `files` empty → skip; a file in two active seasons → dedupe by resolved path; trim invalid → existing `[0,10]` default + warn; path traversal → existing reject+warn.

### Evolution Score: **8/10**
Solid. Reuses the whole mixing/warmup/trim stack; single data-file control surface; graceful degradation; non-breaking migration. Not a 9–10 only because active seasons share one flat pool and one weight (A2 by choice); moving to per-season weights later (A3) is an additive change, not a rewrite.

## 5. Design Options

- **Option A1** (alternative): drop Top Gun tracks into `nfl_themes.json`. Zero code, but no season control and the "nfl" name lies. Rejected — user wants season + song control.
- **Option A2** (**recommended, chosen**): one `themes.json` with `active` + named `seasons`, union pool, token rename `nfl`→`intro`. Fits existing loader/return-shape patterns; two clean control surfaces; non-breaking via fallbacks.
- **Option A3** (future): named packs with per-pack weights and `select_audio_type` returning a pack name. Over-built for one season; A2 evolves into it additively if ever needed.

Patterns cited: mirrors `load_audio_mapping`/`load_file_metadata` (JSON loader returning validated structure) and the existing `load_nfl_themes` validation.

## 6. Validation

- [x] Similar pattern exists — `load_nfl_themes` is the direct template; loader/return shape unchanged so `get_random_theme`, `_warmup_loudnorm_cache`, `get_file_trim` consume it identically.
- [x] Dependencies available — no new packages; FFmpeg/mixer reused as-is.
- [x] No conflicting refactor needed — rename is mechanical; return-shape stable.
- [x] Tests follow existing patterns — seasons have no automated tests (the `tests/` suite covers only the music lifecycle); validation is manual (`!testaudio`, `test_audio.py`) per §7 checklist. `load_theme_pool` is pure and could get a test in `tests/`.
- [x] Pre-mortem mitigations incorporated (grep gate, startup log, env fallback).
- [x] Riskiest/uncertain resolved or staged — rename inventory enumerated (§7); Top Gun content is Phase 0.
- [x] Gate audit answered — failure paths logged, assumptions verified, edges enumerated (§4).

## 7. Implementation Plan

### Files to Create
- `audio/themes.json` — season registry. Template: the structure of `audio/nfl_themes.json` (same `{file, trim}` entries), nested under seasons. Seed `nfl` with the current 4 tracks; add `topgun` (empty `files: []` until Phase 0 lands mp3s). `active: ["nfl", "topgun"]`.
- `audio/content/topgun/` — directory for Top Gun mp3s (Phase 0 content).

### Files to Modify — `hypebot3000.py`
1. **Env (86-87):** `AUDIO_WEIGHT_INTRO = _get_float_env("AUDIO_WEIGHT_INTRO", _get_float_env("AUDIO_WEIGHT_NFL", 0.30))`. Keep the `AUDIO_WEIGHT_NFL` name readable as fallback; leave `AUDIO_WEIGHT_CUSTOM/TTS` untouched.
2. **Loader:** rename `load_nfl_themes` → `load_theme_pool()` (476-510). New body: read `themes.json`; for each name in `active`, pull `seasons[name]["files"]`, run the existing path-traversal + trim validation per entry, dedupe by resolved path, accumulate. Unknown season → warn+skip. If `themes.json` absent → read legacy `nfl_themes.json` via the old logic. Return `[{file, trim}]` (unchanged shape). **[F2] Schema robustness — the existing loader only catches `JSONDecodeError`; structurally-valid-but-wrong-shape config (e.g. `seasons` not a dict, a season's `files` a string, an entry not a dict) would raise `AttributeError`/`TypeError` and crash the call, violating A6.** Guard it: `isinstance` checks on `active` (list), `seasons` (dict), each season value (dict), its `files` (list), and each entry (dict) — skip+warn on any mismatch; or wrap the traversal in `except (JSONDecodeError, OSError, TypeError, AttributeError, KeyError)` → `logger.error` + `[]`. Homelab-pragmatic: the broad-except form is fewer lines and the degrade-to-TTS path already exists.
3. **Picker:** rename `get_random_nfl_theme` → `get_random_theme` (513-519); body unchanged except the loader call.
4. **Mixer (561+):** rename `mix_tts_with_nfl` → `mix_tts_with_theme`, params `nfl_path`→`bg_path`, `nfl_loudnorm`→`bg_loudnorm` (internal only, 2 call sites). *Optional cosmetic — do it for consistency; isolated diff.*
5. **Type token `nfl`→`intro`** at every site: 528, 532 (`select_audio_type` lists), 976/978 (docstring), 987, 1001, 1003, 1031 (`play_walkon_for_user`), 1115 (batch), 1144 (dispatch), 1236/1240 (endpoint), 1747/1751/1753/1783 (`!testaudio`). Update the picker/mixer call sites at 1004, 1021, 1116, 1121.
6. **`select_audio_type` weights → `AUDIO_WEIGHT_INTRO`** at **both** branches: line 529 (has-custom) **and line 533 (no-custom `[AUDIO_WEIGHT_NFL, AUDIO_WEIGHT_TTS]`)**, plus the startup-log ref at 1279 and status-embed ref at 1570. **[F1] Missing line 533 → `NameError` for every user without custom audio and every multi-user batch (batches force `has_custom=False`); the C2 grep gate below backstops it.**
7. **Warmup (387-391):** iterate `load_theme_pool()`; docstring "theme pool" not "NFL".
8. **Trim fallback (446):** iterate `load_theme_pool()`.
9. **HTTP endpoint (1214, 1236):** read `request.query.get("intro") or request.query.get("nfl")` so both query keys force the intro type (back-compat for `test_audio.py`).
10. **`!testaudio` parse (1636):** add `"intro"` to the prefix tuple; when the matched prefix is `"nfl"`, normalize `mode = "intro"` (alias). Branch at 1747 keys on `"intro"`. Update docstring (1607-1611) to `!testaudio intro`.
11. **Status/log:** startup log (1278-1279) → "intro=%.0f%%"; status embed (1570-1573) → "intro" wording. **[F5] Theme-pool startup log** — emit "Theme pool: N tracks, active seasons: [...]" as its own line near the weights log (~1278), reading `themes.json`'s `active` list + `len(load_theme_pool())` **directly** — NOT from `_warmup_loudnorm_cache` (early-returns on empty pool) and NOT from the `list[dict]` loader result (carries no season names). This is the sole observability for an empty/typo'd pool, so it must fire on the empty and legacy-fallback cases too.

### Files to Modify — other
- `test_audio.py` (15-42): rename `--nfl` → `--intro` (send `intro=1`); keep `--nfl` accepted as a silent alias (still sends `intro=1`). Update usage text.
- `.env.example` (17-22): `AUDIO_WEIGHT_NFL` → `AUDIO_WEIGHT_INTRO`; comment "intro = TTS over a themed background (seasons in audio/themes.json)"; note the `AUDIO_WEIGHT_NFL` fallback.
- `AGENTS.MD`: update flow 3 (type is `custom`/`intro`/`tts`), flow 5 (seasons + `themes.json`), the env-var list, the config-file list (`audio/themes.json` replaces `nfl_themes.json`; note legacy fallback), and the `!testaudio` reference.
- **[F4] `README.md`**: NFL/`nfl_themes.json`/`AUDIO_WEIGHT_NFL` appear across setup, commands, and config sections (≈ lines 11, 84-99, 160-196), not just line 92. Update all — otherwise operators are pointed at the old file/vocabulary. Grep `README.md` for `nfl`/`NFL` and reconcile every hit.

### Order of Operations
0. **Phase 0 (content, parallel/independent):** source Top Gun mp3s into `audio/content/topgun/`, pick ~12s hooks (ffprobe/listen). Not a code blocker — code ships with `topgun.files: []` if this lags.
1. **Data:** write `audio/themes.json` (nfl seeded, topgun empty).
2. **Core logic:** loader/picker/mixer rename + new loader body (steps 1-4).
3. **Integration:** token rename across all sites + endpoint/command aliases + warmup/trim/status (steps 5-11, `test_audio.py`).
4. **Validation (manual):** `uvx ruff check` + `uvx ty check`. **[F3] Rename gates are an allowlist review, not a zero-hit grep** (two `"nfl"` aliases are intentional: HTTP `nfl=1` key + `!testaudio nfl` prefix):
   - `grep -in nfl hypebot3000.py` — every remaining hit must be a known alias/comment; **no stale identifiers** `load_nfl_themes` / `get_random_nfl_theme` / `mix_tts_with_nfl` / `nfl_path` / `nfl_loudnorm`.
   - `grep -n AUDIO_WEIGHT_NFL hypebot3000.py` — returns **only** the fallback line (86); catches the F1/L533 miss.
   - `grep -rin nfl README.md .env.example AGENTS.MD` — only intentional history/mentions remain.
   Then runtime: `!testaudio intro`, `!testaudio nfl` (alias), `test_audio.py --intro`, `--nfl` (alias); a join by a user with **no** custom audio (exercises the L533 branch) and a multi-user batch; confirm the startup "Theme pool" log lists both seasons + right count; toggle `active` to `["nfl"]` and confirm Top Gun drops out; point a season at a bad path and confirm the warning + degrade-to-TTS.
5. **Docs:** AGENTS.MD, `.env.example`.

### Dependencies
None. No new packages; no compose/config changes beyond the optional `.env` var rename (old name still honored). Deployment note: `docker-compose.yml:11` bind-mounts `./audio:/audio:ro` and the image bakes only the `.py` files, so `themes.json` + `content/topgun/*.mp3` edited on the host are live in-container with no rebuild (`:ro` is fine — the bot only reads them).

## 8. Peer Cross-Validation Record

Verified with Codex (gpt-5.6-luna) + Gemini (3.1-pro) via peer-jobs `standard_review`. Both returned **ship-with-fixes**; all findings checked against the code before folding (no fabrications; the two peers surfaced disjoint gaps).

- **[F1] Gemini Critical** — `AUDIO_WEIGHT_NFL` at line **533** (no-custom branch) omitted by step 6's "528-529" citation → `NameError` for users without custom audio + all batches. **Folded into step 6** + backstopped by the C2 grep gate.
- **[F2] Codex High** — loader guarded only against malformed JSON *syntax*, not wrong-*shape* config → `AttributeError`/`TypeError` crash, violating A6. **Folded into step 2** (isinstance guards or broad-except degrade-to-`[]`).
- **[F3] Codex High** — the "grep returns only the alias line" gate is impossible (two intentional `"nfl"` aliases) and misses stale identifiers. **Rewrote the validation gate** as an allowlist review + identifier/`AUDIO_WEIGHT_NFL`/docs greps.
- **[F4] Codex Medium** (= local C1) — README documents the old file/vars in several sections, not just line 92. **Added `README.md` to the docs scope.**
- **[F5] Codex Medium** — startup "active seasons" log can't ride on warmup (early-returns empty) or the `list[dict]` loader (no season names). **Rewrote step 11** to log it directly from the `active` list at startup.
- **[F6] Gemini Low** — docstring `music/nfl/tts` line: already inside the cited 1607-1611 range; no change.

All folded; plan is execution-ready.
