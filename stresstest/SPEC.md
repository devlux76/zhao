Please create a "stresstest" subdirectory and add the following spec. Note: This is a stress test of our code, not the model. The question is can Zhao be used to build the following without breaking. If not then we are not yet done.

#Zhao Observatory

## Assignment

Use Zhao to build the following specification. Start with this document alone. Build a functioning, maintainable system, not a collection of demonstrations. Use Zhao for supported source navigation and editing operations throughout development; use ordinary filesystem/build tools for bootstrapping, unsupported operations and execution. Do not silently substitute ordinary search or editing for a supported Zhao operation. Record fallbacks and their reasons. Do not modify Zhao itself to make this exercise pass; report defects separately. Keep generated application files inside this directory.

## 1. Purpose and scope

Build a local, reproducible environmental telemetry observatory that simulates sensors, ingests readings, supervises processing, stores history, calculates statistics and forecasts, and presents a dashboard. The fixed language set is Python, C, Java, C++, C#, JavaScript, R, SQL, VB.NET, Go, plus TypeScript and Elixir. All twelve must contain meaningful production logic on the critical path. No language may be represented solely by tests, wrappers, generated code, configuration or a hello-world service. This is a fixed benchmark language set, not a claim about future TIOBE rankings.

Target Linux x86-64 and ordinary developer hardware. No cloud accounts, paid APIs, physical sensors, GPUs or proprietary runtimes. Prefer standard libraries, pinned open-source dependencies and portable toolchains. Provide a single documented bootstrap, build, start, test and stop workflow. Containers are acceptable but not mandatory. Avoid unrelated features such as authentication, billing, maps or real weather feeds.

## 2. Required architecture

| Language | Responsibility and mandatory integration |
|---|---|
| C | Portable sensor protocol encoder/decoder, CRC validation, calibration arithmetic; callable from C++ via a public C header. |
| C++ | Deterministic multi-station simulator using the C library; generates binary frames and transmits them to Go. |
| Go | Concurrent TCP ingestion, framing, validation, bounded buffering, acknowledgments and forwarding to Elixir. |
| Elixir | OTP supervision tree, ingestion coordination, retry policy, deduplication coordination and dispatch to Java. |
| Java | Transactional persistence and historical query service, using SQL schema and queries. |
| SQL | PostgreSQL schema, constraints, indexes, migrations, aggregation views and parameterized queries; no substitute in-memory database for integration tests. |
| R | Statistical summaries and robust anomaly scoring using historical readings fetched through Java. |
| Python | Forecast generation from historical data and R statistics; deterministic numerical implementation. |
| VB.NET | Calibration policy library referenced directly by the C# application; validate station calibration profiles and derive corrected measurements. |
| C# | Public HTTP API combining Java history, Python forecasts, R statistics and VB.NET calibration policy. |
| TypeScript | Typed browser client SDK with runtime response validation, error handling and unit conversion. |
| JavaScript | Browser dashboard consuming the compiled TypeScript SDK; charts, station selection and status/error presentation. |

Use actual native linkage between C/C++, actual .NET project references between C#/VB.NET, and actual TypeScript-to-JavaScript compilation. Other service boundaries use documented HTTP JSON except sensor TCP. PostgreSQL is the durable source of truth. Do not duplicate another component's required logic to bypass an integration. Each service must expose a meaningful health check (or documented process-level equivalent for libraries and CLI tools).

## 3. Domain and wire contract

A station has a positive integer ID, name, latitude and longitude, and a calibration profile. A reading has station_id, sequence, observed_at_ms (UTC Unix milliseconds), temperature_c, humidity_pct and pressure_hpa. Station IDs are 1..2147483647; sequence is 0..2147483647; timestamps are nonnegative integers within JavaScript safe integer range. Temperature range -80..80 C; humidity 0..100%; pressure 300..1200 hPa. Reject nonfinite values. A reading identity is (station_id, sequence). All JSON uses UTF-8, snake_case field names and numeric values, not numeric strings. Times are UTC throughout.

Binary v1 frame: exactly 32 bytes, big-endian, no native struct padding. Offsets: 0..1 ASCII ZO; 2 version=1; 3 flags=0; 4..7 unsigned station ID; 8..11 unsigned sequence; 12..19 unsigned timestamp; 20..23 signed temperature in thousandths of C; 24..25 unsigned humidity in hundredths of percent; 26..27 unsigned pressure in tenths of hPa; 28..31 CRC-32/ISO-HDLC over bytes 0..27. Reject bad magic, version, flags, checksum, range or truncated frames. TCP is a byte stream: handle fragmented and coalesced frames. Respond with one newline-terminated JSON acknowledgment per complete frame, containing station_id, sequence and status (accepted, duplicate, rejected, conflict or retry); identity may be null for malformed frames. An accepted acknowledgment means durable persistence, not merely receipt. A duplicate is identical canonical content; conflicting content with the same identity must never overwrite history. Reconnect and retry unacknowledged frames with the same identity. Close malformed streams when framing cannot safely resume.

## 4. Functional requirements

### Simulation

Provide CLI options for seed, station count, readings per station, start timestamp, interval and ingestion address. Same seed and arguments produce byte-identical frames regardless of wall clock. Default fixture: 3 stations, 120 readings each, one-minute intervals, start 1700000000000 ms. Generate bounded realistic periodic signals and deterministic noise; inject a documented anomaly into station 2. Provide a fault mode for duplicates, conflicting duplicates, corrupted CRC and fragmented transmission. Simulator exits nonzero if required valid readings are not acknowledged within a bounded retry budget.

### Ingestion and supervision

Go must handle at least 16 concurrent connections without mixing frames or acknowledgments. Bound per-connection buffering, request deadlines and retry budgets. Elixir must supervise workers and recover from an intentionally terminated worker without restarting the entire system. Use bounded exponential backoff on transient downstream errors. Return retry rather than accepted if durability is uncertain. Restarting any service must not lose acknowledged readings. No unbounded queues or busy loops.

### Persistence

Store station metadata, calibration profiles and raw readings. Enforce unique reading identity, foreign keys and numeric ranges. Seed the three default stations and permit explicit registration of additional stations. Preserve raw measurements; corrected measurements are derived, not destructive updates. Java exposes internal endpoints to register stations, persist readings and query history by station and half-open time range [from_ms,to_ms). History is ordered by timestamp then sequence, supports limit (1..1000) and an opaque continuation cursor. Invalid cursors and unknown stations produce explicit errors. Database migrations must be repeatable on a fresh database and preserve existing data on upgrades. Provide hourly aggregation views with count, min, max and average temperature.

### Statistics (R)

For a station and time range return count, mean, median, sample standard deviation (null for fewer than two readings), min, max and anomaly identities. Score temperature anomalies using median absolute deviation (unscaled MAD): absolute deviation / (1.4826 * MAD) > 3.5. If MAD is zero, flag values unequal to median. Empty inputs return count=0, null numeric summaries and empty anomaly list. Compute from raw readings and identify that basis in output. R must perform the statistics itself.

### Forecast (Python)

Use the latest 60 available raw temperature observations ordered by time then sequence. Fit ordinary least squares against elapsed minutes relative to the first observation. Forecast the next 1..24 one-minute intervals after the latest timestamp. Require at least two distinct timestamps; otherwise return an explicit insufficient_data result. Return predicted temperature, forecast timestamp, sample count and R-derived anomaly count. No randomness or external weather data. Document numerical tolerance of 1e-6 for reference tests. Python must perform the fit itself.

### Calibration (VB.NET)

Implement immutable calibration profiles with temperature gain/offset, humidity offset and pressure offset. Correct temperature = raw * gain + offset; other channels = raw + offset. Validate finite values, gain in [0.5,1.5], absolute temperature offset <=10, humidity offset <=20 and pressure offset <=50. Reject corrected values outside domain ranges rather than silently clipping. C# must invoke the VB.NET library when returning corrected readings; identity calibration is the default. Unit-test invalid profiles and known nonidentity examples.

### Public API (C#)

Expose GET /health, GET /api/stations, GET /api/stations/{id}/readings, GET /api/stations/{id}/statistics, GET /api/stations/{id}/forecast and PUT /api/stations/{id}/calibration. Reading and statistics endpoints accept from_ms and to_ms; readings also accept limit and cursor; forecast accepts horizon. Return raw and corrected readings distinctly. Calibration changes persist through Java. Errors use JSON {error:{code,message}} with appropriate HTTP status (400 invalid input, 404 unknown station, 409 conflict, 503 unavailable dependency). Never return success with fabricated downstream data. Serve the dashboard locally and document API examples.

### Browser (TypeScript and JavaScript)

SDK exposes typed methods for every public API operation, validates required response fields at runtime and distinguishes network, HTTP and malformed-response failures. JavaScript dashboard uses SDK, not independent fetch calls. Show station selector, latest raw/corrected measurements, historical temperature chart, anomaly markers, statistics, forecast chart, loading/empty/error states and calibration editor. Provide Celsius/Fahrenheit toggle using SDK conversion. No external CDN. Accessible labels and keyboard-operable controls. Browser reload must recover durable state.

## 5. Repository and engineering constraints

Organize components with clear public interfaces, multiple meaningful source files, private helpers and tests. Use idiomatic language constructs including Go packages, Java overloads, C/C++ headers and namespaces, C# and VB.NET assemblies, Elixir modules and pattern matching, Python imports, R functions, JS/TS modules and SQL views. Include legitimate same-named symbols in distinct scopes and at least one overloaded function. Do not pad source with dead code or artificial complexity. Keep dependencies and generated artifacts out of source indexing where possible. Document architecture, protocol, commands, dependency versions and troubleshooting. All services bind to loopback by default; use parameterized SQL, bounded inputs and no embedded secrets.

## 6. Acceptance tests (required deliverables)

Implement independently executable unit, contract and end-to-end tests. Tests must assert behavior rather than simply process exit codes. Use fixed fixtures and independently computed expected values, not production functions as their own oracle. Include:

1. C encoder and Go decoder agree on a fixed golden frame, independently calculated CRC and signed temperature. Test boundary values, corrupted CRC, unsupported version and stream fragmentation/coalescing.
2. Default simulation persists exactly 360 unique readings. Repeat the same run: still 360. Conflicting duplicate is rejected and original row remains unchanged. Corrupt frame never persists.
3. Sixteen concurrent connections ingest unique valid identities; verify exact counts and contents. Simulate unavailable database, retry, restore and verify no acknowledged loss or duplicate rows.
4. Terminate an Elixir worker during ingestion; demonstrate supervised recovery. Restart Java and PostgreSQL with durable volume and verify previously acknowledged readings remain.
5. History ordering, pagination without duplicates or omissions, half-open ranges, invalid inputs and station isolation. Verify SQL aggregation against independent expected values.
6. R fixture [1,2,3,4,100] yields mean 22, median 3 and flags 100; verify sample standard deviation independently. Test empty and zero-MAD cases.
7. Python fixture temperatures 10,12,14 at one-minute intervals forecasts 16,18; verify insufficient data and horizon validation.
8. VB.NET profile gain 1.1 and offset 2 applied to raw 20 yields 24; C# API returns both values. Invalid calibration rejected; profile persists across restart.
9. SDK rejects malformed response and handles unavailable API; browser smoke test selects station, shows data and forecast, changes units, updates calibration and shows a recoverable error.
10. Full system runs from clean checkout with documented commands; no manual source edits, hidden credentials or external services required. Demonstrate every language's critical-path contribution with an integration test that fails if that component is removed or bypassed.

## 7. Mandatory maintenance phase

After the v1 acceptance suite passes, preserve a reproducible v1 checkpoint (commit if available, otherwise a source snapshot and manifest). Then implement the following changes using Zhao. Do not preimplement them in v1. Run relevant tests after each change and the complete suite at the end. Record changed symbols/files, discovered dependencies, refusals and regressions. Keep compatibility tests for v1.

A. Rename a public C protocol function used by C++ without changing its behavior. Update declarations, definitions and callers; leave unrelated same-named symbols untouched.

B. Move a Go validation function to a different package and update imports and callers. Rename one Java overload without renaming its other overload. Rename a VB.NET public calibration method and update C# callers. Rename an Elixir message tag across producers and consumers, including pattern matches. Demonstrate no stale references via build/tests and independent source checks.

C. Rename the SQL raw temperature column to raw_temperature_c via a data-preserving migration; update queries and dependent views while retaining the existing JSON contract. Test upgrade from populated v1 database and fresh installation.

D. Add optional temperature measurement uncertainty throughout the system. Binary v2 frame is 36 bytes: identical offsets 0..27 except version=2; bytes 28..31 unsigned uncertainty in thousandths of C (0..20000, or 0xffffffff for unknown); bytes 32..35 CRC over bytes 0..31. Continue accepting v1 frames with null uncertainty. JSON adds temperature_uncertainty_c (null or 0..20). C encodes/decodes both versions, C++ can generate both, Go frames by version, Elixir forwards field, Java persists/queries it, SQL migrates existing rows to null, R reports mean known uncertainty and known count, Python returns forecast uncertainty as mean known uncertainty in its training window (null if none; label as measurement uncertainty, not prediction confidence), VB.NET scales uncertainty by absolute gain, C# returns raw/corrected uncertainty, TypeScript validates nullable field, JavaScript displays it. Duplicate comparison includes uncertainty. Test mixed-version streams, old stored rows, migration, all downstream propagation and malformed v2 frames.

E. Exercise Zhao's supported revision checks and undo on a disposable copy of the application: attempt an edit using a stale revision, verify refusal without byte changes; perform a multi-file change and undo, verify exact original bytes and file modes. If an operation is unsupported, record that explicitly rather than claiming success. Do not deliberately crash the production database or edit Zhao internals.

## 8. Zhao usage and evidence

Capture a development log with timestamps, phase, model/provider if available, Zhao operation, outcome, fallback reason and associated task. Never include credentials or private reasoning. Track supported versus unsupported languages and operations; parser success is not proof of correct reference resolution. Record indexing times, freshness after edits, cold/warm activation, tool errors, stale handles, wrong-target edits, missed references, false positives, recovery and undo. Verify important references with compiler/test evidence and independent checks; do not count Zhao's own graph as the sole oracle. If Zhao cannot create new files or support a language, bootstrap with ordinary tools and record the gap. Do not stall indefinitely: after three failed attempts at the same operation, record the blocker and use a safe fallback where possible. Never weaken acceptance criteria to accommodate a tool defect.

Where harness telemetry permits, report input/output tokens, cached tokens, tool calls, elapsed time, retries and inference cost; mark unavailable values unknown. Separate bootstrap, v1 construction, maintenance and test execution. Record exact model, harness and Zhao revision where available. No invented token counts. This single run measures feasibility and observed failures, not causal improvement; a later matched baseline without Zhao is needed for comparative claims.

## 9. Definition of done

Deliver working source for all twelve languages, reproducible build/run instructions, v1 checkpoint, final v2 system, migrations, tests, architecture/API documentation and a machine-readable or Markdown results report. Report each acceptance item as PASS, FAIL or NOT RUN with evidence, plus every Zhao blocker and fallback. A passing result requires all mandatory behavior and maintenance changes, not merely a successful compilation. Keep application success separate from Zhao success: a working system built through fallback is useful evidence but is not proof that Zhao supported the task. No repository publication or external deployment is required.
