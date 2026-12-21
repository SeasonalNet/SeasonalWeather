# Phase 5 exit gate

Revision 11 P5-07 verifies that optional geographic and enrichment features remain
bounded, traceable, and independently owned. PostgreSQL/PostGIS is still an
optional capability; the baseline broadcast path does not depend on it.

## Geographic dataset contract

The versioned PostGIS boundary admits these dataset types:

- `counties`
- `forecast_zones`
- `fire_weather_zones`
- `marine_zones`
- `offshore_zones`
- `alert_polygons`
- `service_areas`
- `transmitters`
- `coverage_models`
- `observation_sites`
- `river_gauges`
- `reference_points`

Imports are staged, validated, promoted, and rolled back as separate lifecycle
operations. Invalid or incomplete geometry is rejected or omitted safely. A
failed database/PostGIS operation leaves the candidate pending and cannot
replace the last active dataset.

## Ownership and traceability

The exit gate keeps the following boundaries separate:

1. **spatial ingestion** owns bounded dataset staging and feature persistence;
2. **geographic validation/capability** owns geometry checks and optional lookup;
3. **derived-fact computation** owns exact archive comparisons and history
   sufficiency;
4. **selection** owns cycle priority, geographic profiles, cooldowns, and
   repeated-content policy;
5. **rendering** owns fixed, human-readable narration templates and carries
   fact/archive evidence;
6. **publication** owns synthesis, airtime, station-feed output, and external
   broadcast side effects.

Every optional statement carries fact identity and source archive references.
Missing history, stale evidence, unavailable capability, and inconsistent
revisions disable the optional statement rather than inventing one. The
renderers do not alter official alert expiration, SAME/UGC targeting, or source
ownership.

SAME/UGC remains authoritative. Geometry errors and empty GIS results cannot
weaken code-based targeting; GIS is only a final optional enrichment/fallback
boundary.

## Diagnostic chaining

The Revision 11 diagnostic chain is causal, not fan-out telemetry:

- database/storage failures remain `SWDB` findings; a materially degraded
  geographic capability may additionally expose `SWGEO`, while preserving the
  database cause;
- source or archive evidence failures remain with the source/database owner;
  only an admitted fact invariant or insufficient-history condition uses
  `SWFACT`;
- `SWFACT` evidence is handed to selection/rendering without turning ordinary
  omission into an `SWSEG` occurrence;
- segment/runtime and publication failures remain `SWSEG` findings.

Related catalog codes document recovery and escalation paths inside each owning
namespace. One root failure is not duplicated as an occurrence at every
optional layer.

## Validation evidence

Portable coverage is provided by the P5-01 through P5-06 tests plus
`tests/test_p5_07_phase5_exit_gate.py`, which exercises lifecycle/fallback
contracts, renderer evidence, insufficient-history disablement, deterministic
profiles and cycle traces, and diagnostic ownership. The normal acceptance
commands are:

```text
make diagnostics-check
make quality
python -m pytest -q tests/test_p5_01_geographic_data.py tests/test_p5_02_geographic_validation.py tests/test_p5_03_broadcast_facts.py tests/test_p5_04_audible_enrichment.py tests/test_p5_05_environmental_enrichment.py tests/test_p5_06_cycle_policy.py tests/test_p5_07_phase5_exit_gate.py
```

Real PostGIS execution remains an infrastructure-level check; portable tests
assert the transaction, validation, promotion, rollback, and safe-fallback
contracts without mutating a live database.
