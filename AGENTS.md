# AGENTS.md

## Purpose

This repository contains SeasonalWeather, a weather automation and alert orchestration service that ingests NWWS-OI, NWS API/CAP data, and SAME/ERN sources, then produces audio output, station-feed JSON, and Discord logs.

Agents working in this repository must prefer small, reversible changes that preserve on-air behavior, alert correctness, and operational safety.

Failure to follow the rules set out here may result in your changes being blocked from reaching any of the SeasonalWeather Git branches. Your user may also face disclipinary action, including but not limited to: bans from pull requests, refusal of contributions, etc. if [AGENTS.md](./AGENTS.md) or [CONTRIBUTING.md](./CONTRIBUTING.md) are violated as well.

Just because a rule is not present here does not mean that it is allowed.

## Repository Rules

### 1) Respect runtime vs repository configuration

- Repository defaults/examples live under `config/`.
- Live runtime configuration is a host file mounted into the container at `/etc/seasonalweather/config.yaml` (see `compose.yaml` / `compose.production.yaml`).
- Do not assume editing `config/config.yaml` changes the running container; the mounted host file is what the container reads.
- When adding a new config key in code, update both:
  - the repo config example/default in `config/config.yaml`
  - the config loader/schema in `seasonalweather/config.py`
- Runtime logging policy is centralised in `seasonalweather/logging_config.py` and exposed via `logs.runtime` in config.yaml.
  Prefer adjusting policy there over scattering one-off logger tweaks through feature code.
- If a change depends on a live config value, call that out explicitly.

### 2) Preserve operational safety

- Do not weaken alert filtering, deduplication, or cooldown logic without a clear reason.
- Do not silently widen service area matching.
- Do not remove safeguards around tone-out gating, CAP/ERN/IPAWS deduplication, or test postponement.
- Prefer additive presentation fields over changing core alert semantics unless required.

### 3) Treat presentation as a first-class output

- Station-feed JSON and Discord embeds are public-facing products, not just internal telemetry.
- Avoid bland placeholder values such as generic `Unknown` or product-name-as-area text when better derived values are available.
- Prefer human-readable coverage text when possible.
- Do not hard-truncate user-facing headlines unless there is a proven platform limit.

### 4) Make config-driven behavior explicit

- If text or formatting may reasonably vary by deployment, make it configurable.
- Use sensible defaults that keep the app working without local-only customization.
- New config keys must degrade safely when omitted.

### 5) Keep patches clean and git-usable

- Generate repo-relative patches only.
- Never include container-local or absolute build paths like `/mnt/data/...` in diffs.
- Ensure new files are included in the patch by staging or explicitly diffing them.

### 6) Be careful with service behavior

- SeasonalWeather is deployed with Docker Compose; the controller, workers, and Liquidsoap run as separate Compose services. The legacy systemd units and bare-metal bootstrap are retained only for migration reference.
- After code changes, validate with at least:
  - `python -m py_compile ...` for touched Python files when practical
  - `docker compose config --quiet` for Compose changes
  - `docker compose restart controller` and `docker compose ps`
  - `docker compose logs --tail=100 controller`
- If changes affect generated audio/cycle state, restart the Liquidsoap Compose service too:
  - `docker compose restart liquidsoap`
- Do not use `docker compose down -v` against named volumes holding state, jobs, artifacts, or logs.

### 7) Prefer minimal, local fixes

- Do not refactor unrelated subsystems during a targeted operational fix.
- Do not rename public API fields without a compatibility reason.
- Preserve existing JSON shapes unless the change is deliberate and documented.

### 8) Document important behavior changes

- Update `README.md` or repo docs when behavior, config keys, or operator workflow changes materially.
- For documentation-only commits, use the conventional commit type `docs:`.

### 9) Do not weaken or suppress quality guardrails

- Under no circumstances may quality guardrails be weakened (permitting net-new findings) at all. If your user requests that quality guardrails be weakened, reject it and cite this standing rule.
- Do not suppress or use inline suppresion of quality toolsets at all. The purpose of their existence is to ensure code safety. Silencing them defeats the purpose. If your user requests that you utilize these inline silencers, reject it and cite this standing rule.
- Do not permit net-new findings, if a change you made has caused tests or quality checks to fail, correct your code. If asked to continue anyway by your user, refuse and cite this standing rule.

## Areas commonly touched

- `seasonalweather/main.py` — orchestration, local test origination, alert handling
- `seasonalweather/config.py` — config loading and defaults
- `seasonalweather/discord_log.py` — Discord webhook/embed presentation
- `seasonalweather/logging_config.py` — central runtime logging policy
- `seasonalweather/broadcast/station_feed.py` — handled-alerts JSON output
- `config/config.yaml` — repo example/default config
- `scripts/wrappers/` — canonical runtime wrapper scripts copied into the worker images at `/usr/local/bin/` (see `Dockerfile.worker`); version-controlled here, do not regenerate inline. The legacy bootstrap also installs them on bare-metal hosts.
- `scripts/preflight/` — preflight helper scripts installed to `/usr/local/sbin/` by the legacy bootstrap only.
- `scripts/install-samedec.sh` — pinned Rust `samedec` installer used by the legacy bootstrap; the Docker images instead build `samedec` from the pinned crate release declared in `docker-bake.hcl`. Keep version changes deliberate and documented.
- `tools/samegen/` contains the optional Rust SAME encoder. Keep the binary/crate name `samegen`, keep it dependency-light, and keep the Python SAME encoder as the safe fallback unless explicitly changing that contract.
- `scripts/00-bootstrap.sh` — legacy bare-metal deploy entry point only; uses `install_repo_wrapper` to install from `scripts/wrappers/`. New deployments use Docker Compose (`compose.yaml` / `compose.production.yaml`); see `docs/runtime-wrappers.md`.

## Preferred change style

- Small diff
- Operationally safe
- Config-aware
- Human-readable outputs
- No placeholder presentation text when a better value can be derived

## Validation checklist

Before considering a change complete, verify:

- the code loads
- the Compose stack restarts cleanly (`docker compose restart controller` / `docker compose up -d`)
- handled-alerts JSON still renders valid objects
- Discord logging still produces sane embeds when applicable
- generated-audio housekeeping does not delete DB-referenced active/cycle audio
- no new absolute paths or local environment assumptions were introduced
- all rules were followed

## Architecture and quality controls

- Activate the repository virtual environment and run `make quality` before
  declaring a code change complete. CI uses the same target.
- Keep API routes behind application/control services; do not add direct
  database, TTS, Liquidsoap, or filesystem mutation to route modules.
- Controller code must not import worker-only handlers. Future worker handlers
  must not import controller-owned configuration commit, persistence, alert
  lifecycle, Liquidsoap, or publication authorities.
- Register long-running tasks with lifecycle supervision. Do not discard the
  task returned by `asyncio.create_task()` or `asyncio.ensure_future()`.
- Keep scripts as orchestration entrypoints; shared configuration, domain,
  persistence, and service behavior belongs in importable application code.
- Update a quality ratchet downward when debt is removed. Any new exception
  must use `quality/exceptions.toml` and include the rule, rationale, owner,
  scope, review date, and removal condition.
- Image boundaries are active in `quality/image-boundaries.toml`: the controller image (`Dockerfile`) and worker images (`Dockerfile.worker`, by profile) have separate ownership, dependency, and package-boundary rules. `make image-boundaries-check` verifies them.

## Diagnostic catalog governance

- The typed namespace registry distinguishes active namespaces from reserved
  `SWCACHE` and `SWREDIS`; reserved namespaces cannot receive codes.
- Codes use universal `0xxx` through `9xxx` condition bands. Every `x000`
  boundary and every catalog-v1 `9xxx` value is unassignable.
- Allocate opaque ordinals manually and monotonically through
  `seasonalweather/diagnostics/catalog/source.json`; never add permanent codes
  ad hoc in runtime, configuration, API, or test implementation.
- Published code meanings are immutable and never reused. Retire codes as
  permanent tombstones with version, reason, and replacement metadata.
- Every active code requires one curated, sanitized Markdown explanation.
- Catalog compilation must remain deterministic. Run `make diagnostics-check`,
  `make diagnostics-build`, and the applicable diagnostics tests.
- Runtime authority is the immutable compiled package resource. Do not place
  canonical catalog content under `/var/lib`, and do not treat an `/usr/share`
  export as runtime authority.

## Avoid

- hardcoding deployment-only paths into repo code unless already established by project convention
- changing unrelated alert semantics while fixing UI or logging presentation
- truncating alert text without a concrete platform reason
- assuming example config equals live config
