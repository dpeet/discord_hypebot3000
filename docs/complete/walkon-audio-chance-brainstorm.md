# Walk-On Audio Chance System

**Status:** Complete (superseded — simpler approach taken)

**What happened:** `AUDIO_PLAY_CHANCE` was replaced with a stateless three-way weighted random system (`AUDIO_WEIGHT_CUSTOM/NFL/TTS`) as part of the NFL intro feature (see `nfl-intro-walkon.md`). Every join now produces custom music, an NFL intro, or TTS — there's no silent skip, which reduces the drought problem this doc was trying to solve. The stateful options below (diminishing odds, draining jar, song budget) were never implemented but could be layered on top if the current stateless weights don't feel right in practice.

---

## Problem Statement

The bot plays per-user walk-on audio when someone joins voice. We want a randomness system that makes walk-on audio feel surprising while happening often enough to be fun. Pure flat chance (the old `AUDIO_PLAY_CHANCE = 0.33`) was stateless — every join was an independent coin flip with no memory.

**Key insight:** The system needs *memory* so it can prevent droughts and adapt to group size.

## Actual Usage Patterns

| Night type | People joining | People with mapped audio |
|---|---|---|
| Typical weeknight | 2 | 2 |
| Tuesdays | ~4 | ~4 |
| Big night (rare) | ~6 | 4 (2 have no custom audio) |

- Each person joins **once per session** (`announced_users` prevents re-triggers)
- So a typical night has exactly 2 join events, not a stream of repeated joins
- The original "roughly every ~4 joins" framing was wrong — it implied a single user joining repeatedly

## Desired Experience

| Scenario | Goal |
|---|---|
| 2-person night | Both **usually** get their walk-on song |
| 4-person Tuesday | About **half** (2-3) get songs, rest get TTS |
| First person of the night | **Almost always** gets their song |
| Lucky streaks (multiple songs in a row) | Fine — no cap needed |
| Unlucky streaks (no songs) | Should be prevented |

**Core tension:** A flat per-join chance can't satisfy both "usually both on 2-person nights" and "about half on 4-person nights." You need the chance to *decrease as more songs play that night.*

- At 75% flat: 2-person = both 56% of time ✓, but 4-person = expected 3 songs ✗
- At 60% flat: 4-person = expected 2.4 songs ✓, but 2-person = both only 36% ✗

---

## Top Options Under Consideration

### Option A: Diminishing Odds Counter

Track songs played tonight, decay the chance with a simple formula.

```python
songs_tonight: dict[int, int] = {}  # guild_id -> count, reset daily

def should_play_walkon(guild_id: int) -> bool:
    # Daily reset logic here...
    played = songs_tonight.get(guild_id, 0)
    chance = 0.90 / (1 + played * 0.35)
    if random.random() < chance:
        songs_tonight[guild_id] = played + 1
        return True
    return False
```

| Songs played so far | Chance |
|---|---|
| 0 (first join) | 90% |
| 1 | 67% |
| 2 | 53% |
| 3 | 44% |

**2-person night:** First gets song (90%), second gets song (67%). Both get songs ~60% of nights.
**4-person Tuesday:** Expected ~2.5 songs. Right in the 2-3 zone.

**Pros:** Simplest code (~5 lines of logic). One integer per guild. Easy to tune (BASE and DECAY).
**Cons:** Deterministic decay curve — every night with the same count follows the same probability ladder. No night-to-night variety in the *pattern*.

### Option B: Draining Jar

Start the night with a full jar. Each song played drains it by a random amount. Chance to play = jar level.

```python
walkon_jar: dict[int, float] = {}  # guild_id -> jar level, reset daily

def should_play_walkon(guild_id: int) -> bool:
    # Daily reset logic here...
    jar = walkon_jar.get(guild_id, 0.90)
    if random.random() < max(jar, 0.05):  # floor at 5%
        walkon_jar[guild_id] = jar - random.uniform(0.25, 0.40)
        return True
    return False
```

- Person 1: jar=0.90, 90% chance → plays → jar drops to ~0.55
- Person 2: jar=0.55, 55% chance → plays → jar drops to ~0.22
- Person 3: jar=0.22, 22% chance → probably TTS
- Person 4: jar low → almost certainly TTS

**Pros:** Night-to-night variety (random drain means some Tuesdays are 3-song nights, some are 1-song). Same overall averages as A. The randomness in drain amount creates organic-feeling variance.
**Cons:** Slightly more state (float vs int). The jar metaphor is less intuitive than "songs played tonight."

### Option C: Song Budget

Pre-roll how many songs tonight gets, then hand them out first-come-first-served.

```python
song_budget: dict[int, int] = {}  # guild_id -> remaining budget, set daily

def should_play_walkon(guild_id: int) -> bool:
    # Daily reset: budget = random.choice([1, 2, 2, 2, 3])
    budget = song_budget.get(guild_id, 0)
    if budget > 0:
        song_budget[guild_id] = budget - 1
        return True
    return False
```

- Budget averages ~2.2 songs per night
- 2-person night: budget usually >= 2, both get songs
- 4-person night: budget usually 2-3, about half get songs

**Pros:** Most predictable behavior. Dead simple. Guarantees a specific count.
**Cons:** Join order is deterministic — person #3 always gets TTS if budget is 2. People might notice the pattern. No per-join suspense after budget is spent.

### Comparison

| Aspect | A: Diminishing | B: Draining Jar | C: Budget |
|---|---|---|---|
| Lines of logic | ~5 | ~8 | ~5 |
| State per guild | int + date | float + date | int + date |
| Night-to-night variety | Low (same curve) | High (random drain) | Medium (random budget) |
| Per-join suspense | Yes (always a roll) | Yes (always a roll) | No (deterministic after budget) |
| First-of-night feel | 90% (almost always) | 90% (almost always) | Always (if budget > 0) |
| Tunability | 2 params | 3 params | 1 param (budget distribution) |

---

## Open Questions

- [ ] Which option to implement (A, B, or C)?
- [ ] Should the system account for users *without* mapped audio? (Currently 2 of 6 have no songs — should their joins affect the counter/jar for others?)
- [ ] Should multi-person batches (simultaneous joins) count as one "event" or multiple for the counter?
- [ ] Do we want env var tunability or just hardcoded defaults?

---

## Appendix: Randomness Patterns Research

Comprehensive survey of how games, music apps, and statistics handle "feels random but isn't truly random" systems.

### A.1 Gaming Patterns

#### Linear Ramp Pity (Genshin Impact)
- Flat base rate for N attempts, then linear escalation after a "soft pity" threshold, with a hard cap guarantee
- **How:** `if attempts <= SOFT_PITY: chance = BASE; else: chance = BASE + (attempts - SOFT_PITY) * RAMP`
- **Key insight:** Two-phase feel — quiet anticipation, then building tension
- **Example:** Base 15%, soft pity at 2 joins, hard cap at 6. Normal for first 2, then ramp kicks in.

#### Pseudo-Random Distribution / PRD (Dota 2, Warcraft 3)
- `P(n) = C * n` where C is a constant tuned so the average across many trials equals the stated probability
- Eliminates streaks in **both** directions — no lucky runs AND no unlucky runs
- **Key insight:** Preserves the exact stated average probability while making outcomes feel more "fair"
- **Example:** For 25% average, C ≈ 0.085. First attempt: 8.5%, then 17%, 25.5%, 34%... guaranteed by attempt ~12
- **Tradeoff:** First attempt has very low chance, which can feel bad for "first of the day" scenarios

#### Miss Streak Breaker (XCOM 2)
- Simple additive bonus per consecutive miss: `chance = BASE + (misses * BONUS_PER_MISS)`
- Reset to base on hit
- **Key insight:** Dead simple implementation, very transparent behavior
- **Example:** Base 35%, +25% per miss → 35%, 60%, 85%, 100%. Guaranteed by 4th attempt.
- **Tradeoff:** Only prevents droughts, doesn't cap lucky streaks (which is fine per our requirements)

#### Karma/Bad Luck Protection (WoW Legendaries)
- Accumulate "bad luck protection" points per activity
- Points multiply your chance; the longer the drought, the higher the multiplier
- **Key insight:** Rewards engagement, scales across activity types
- **Tradeoff:** More complex state, designed for systems with varying activity types

#### Hard Pity (Hearthstone pack opening)
- Flat base chance with a hard ceiling — after N failures, guaranteed success
- No escalation, just: `if misses >= MAX: return True; else: return random() < BASE`
- **Key insight:** Simplest possible safety net. Players accept the randomness knowing there's a floor.
- **Tradeoff:** Streaks of bad luck up to N-1 are still fully possible, can feel frustrating

### A.2 Music/Audio Patterns

#### Dithering/Spread (shuffle-style spread)
- Space events evenly across a set, then add jitter
- Humans perceive true randomness as "clumpy" and want **even distribution** instead
- **Key insight:** Pre-planned schedule with small perturbations feels more random than actual randomness
- **Implementation:** Divide N slots into segments, place one event per segment with random offset within segment

#### Fibonacci Hashing (Mathematical)
- Use the golden ratio conjugate (0.618...) to maximally space events
- `next_offset = frac(counter * 0.618...) * range`
- The irrational ratio means the pattern never exactly repeats
- **Key insight:** Provably optimal spacing with minimal code, but feels more "regular" than random

### A.3 Statistical/Mathematical Approaches

#### Beta-Bernoulli (Bayesian shift)
- Start with a prior distribution (e.g., alpha=2, beta=6 → 25% expected)
- On each miss, shift alpha to increase the posterior mean
- On hit, reset to prior
- **Key insight:** S-curve escalation (slow start, fast middle, asymptotic approach to 1.0)
- **Example:** With delta=1.5 per miss: 25% → 37% → 47% → 55% → 62% → 68%...
- **Tradeoff:** Elegant but harder to explain/tune than linear approaches

#### Exponential Hunger
- `chance = min(1.0, BASE * (2 ** misses))`
- **Very** aggressive escalation: doubles each miss
- **Example:** 30%, 60%, 100% — guaranteed by 3rd attempt
- **Key insight:** Almost impossible to go more than a few attempts without triggering
- **Tradeoff:** Less tunable (the doubling IS the mechanism), and after a hit you're always back to the low base rate

#### Exponential Backoff + Jitter
- `chance = base * 2^attempt + random_jitter`
- Well-studied in networking for retry logic
- **Key insight:** Battle-tested pattern, but designed for retry scenarios not entertainment

#### Poisson Rate Modulation
- Model events as a Poisson process with increasing rate parameter since last hit
- Continuous-time generalization of pity timers
- **Key insight:** Natural fit for time-based systems (hours since last play), but overkill for discrete join events

### A.4 Pre-Planned Schedule Approaches

#### Pre-Generated Schedule with Dithering
- On first join of the day, generate a schedule: `[True, False, True, False, False, True, ...]`
- Use Fiedler dithering to space True values ~evenly with jitter
- Pop from schedule on each join
- **Key insight:** Guarantees even spacing, eliminates possibility of long droughts
- **Tradeoff:** Not truly random per-event; the schedule itself is the randomized artifact

#### Song Budget (see Option C above)
- Pre-roll a count, distribute deterministically
- Simplest pre-planned approach
- **Tradeoff:** Join order becomes deterministic once budget is known

### A.5 Key Takeaways from Research

1. **Memory is essential** — all effective systems track state (counters, timestamps, or accumulators)
2. **Humans want even distribution, not true randomness** — true random feels "clumpy" and unfair
3. **Two knobs matter:** base rate and escalation curve. Everything else is tuning.
4. **Lucky streak prevention is optional** — most game systems only prevent droughts, not hot streaks
5. **The simpler the system, the easier to tune** — PRD is mathematically elegant but XCOM's "+X% per miss" is easier to reason about and adjust
6. **Group size changes everything** — systems designed for "one player, many attempts" behave differently than "many players, one attempt each" (our actual scenario)
