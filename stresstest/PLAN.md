# Zhao Observatory — FUTURE Final Shakedown (NOT active work)

> **Status: DEFERRED.** Per the operator, this is the final stress test /
> shakedown to run **when the product is ready** — not a build to start now.
> Only the spec placement was requested at this stage. The plan below is
> forward-looking preparation for that eventual run.

Spec: [SPEC.md](SPEC.md) (issue #8). This is a stress test of **Zhao** (the
engine, currently glyphon-named in code; rebrand pending) — can it be used to
build and maintain a real 12-language system without breaking? App success is
tracked separately from Zhao success.

## Toolchain inventory (this machine, Linux x86-64)

| Language | Toolchain | Status | Bootstrap |
|---|---|---|---|
| C | gcc 15.2 | present | — |
| C++ | g++ 15.2 | present | — |
| Go | go 1.26.8 | present | — |
| Elixir | elixir/mix (mise) | present | — |
| Python | 3.14 | present | — |
| JavaScript | node 22 / npm | present | — |
| TypeScript | tsc | missing | local npm dev-dep `typescript` (pinned) |
| SQL | PostgreSQL 17/18 server installed (`/usr/lib/postgresql/*/bin`), psql client | present (off PATH) | init + start a cluster on loopback |
| Java | javac | missing | mise `java` (corretto, pinned) |
| C# / VB.NET | dotnet | missing | mise/dotnet-install SDK (pinned) |
| R | Rscript | missing | mise `R` or apt (pinned) |

docker + mise + passwordless sudo available. Containers acceptable (spec).
All twelve feasible. No cloud/paid/GPU/proprietary runtimes.

## Zhao language-support matrix (what the test measures)

| Language | Zhao pack | Navigation/editing | Maintenance renames |
|---|---|---|---|
| Python | supported | via Zhao | via Zhao |
| TypeScript | supported | via Zhao | via Zhao |
| Go | landing (3f80bdc b) | via Zhao | via Zhao |
| C, C++, Java, C#, R, SQL, VB.NET, Elixir, JavaScript | NOT supported | bootstrap fallback (RECORDED) | unsupported (RECORDED) |

Unsupported-language work uses ordinary tools and is logged as a gap, per
spec §8. The pack abstraction (landed) makes adding these tractable; this
test prioritizes that wave-1 expansion. Zhao is NOT modified to pass.

## Phases

0. **Scaffold + bootstrap** (this): directory layout, single documented
   bootstrap/build/start/test/stop workflow, toolchain installs (pinned),
   PostgreSQL cluster, architecture doc. v1 spec checkpoint.
1. **v1 build**: 12 components, meaningful critical-path logic, native
   C/C++ linkage, .NET project refs, TS→JS compile, PostgreSQL durable truth,
   loopback. Supported langs edited via Zhao; fallbacks recorded.
2. **v1 acceptance suite**: the 10 spec items, independent oracles, fixed
   fixtures (golden frame/CRC, 360 readings, 16 connections, supervised
   recovery, pagination, R MAD, Python OLS, VB calibration, SDK/browser,
   clean-checkout end-to-end).
3. **v1 checkpoint**: reproducible commit/snapshot + manifest.
4. **Maintenance A–E via Zhao**: C rename; Go move + Java overload rename +
   VB rename + Elixir tag rename; SQL column migration; v2 36-byte
   uncertainty frame; revision/undo exercise on a disposable copy.
5. **Results report**: each acceptance item PASS/FAIL/NOT RUN + evidence;
   every Zhao blocker/fallback; development + telemetry log (§8).

## Directory layout (app files stay inside stresstest/)

```
stresstest/
  SPEC.md  PLAN.md  ARCHITECTURE.md  BOOTSTRAP.md  RESULTS.md
  evidence/log.jsonl          # §8 development + Zhao usage log
  c/  cpp/  go/  elixir/  java/  sql/  r/  python/  vbnet/  csharp/  ts/  js/
  scripts/                    # bootstrap/build/start/test/stop
  fixtures/                   # golden frames, independent expected values
```

## Evidence discipline (§8)

Every Zhao operation logged: timestamp, phase, operation, outcome, fallback
reason, task. Indexing times, freshness, cold/warm activation, tool errors,
stale handles, wrong-target, missed refs, false positives, recovery, undo.
Compiler/test evidence + independent checks verify references (Zhao's graph
is not the sole oracle). No invented telemetry; unavailable = unknown.
Three failed attempts ⇒ record blocker + safe fallback. Never weaken
acceptance criteria.