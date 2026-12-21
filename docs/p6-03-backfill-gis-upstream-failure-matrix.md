# P6-03 Backfill, GIS, and upstream failure matrix

This matrix records the Revision 11 recovery and ownership contract for bounded
NWS backfills, CAP/GIS admission, optional PostGIS validation, stale datasets,
and geographic rollback. It extends the P4-06, P5-01, P5-02, and P5-03
contracts; it does not create a second targeting or fact authority.

## Scenario evidence

| Scenario | Automated evidence | Owner / diagnostic | Recovery and fallback |
|---|---|---|---|
| `backfill-api-failure` | `tests/test_p4_06_recent_backfill.py::test_recovery_retries_then_continues` | upstream / `SWCAP3001` when the CAP source fails; archive recovery remains local | Two attempts per resource, then continue; retry the next bounded pass |
| `backfill-throttling` | `tests/test_p4_06_recent_backfill.py::test_recovery_retries_then_continues` | upstream; no `SWGEO` or `SWFACT` fan-out | Bounded 0.5/1.0 second attempts and at most 32 resources per pass |
| `malformed-cap-geometry` | `tests/test_p5_01_geographic_data.py::test_geographic_import_distinguishes_postgis_parser_rejection_from_other_internal_errors` | source/GIS admission / `SWGEO1001` | Reject the malformed feature; retain code-based SAME/UGC targeting |
| `invalid-gis-update` | `tests/test_p5_02_geographic_validation.py::test_promotion_rejects_invalid_candidate_without_active_mutation` | `SWGEO` / `SWGEO2001` | Keep the invalid candidate inactive and preserve the active version |
| `missing-postgis-extension` | `tests/test_p4_01_postgresql_preflight.py::test_postgis_preflight_diagnostic` | database capability / `SWDB2001` | Mark optional GIS unavailable; use code-based targeting |
| `stale-dataset` | `tests/test_p5_02_geographic_validation.py::test_validation_compares_against_current_active_predecessor` | GIS validation / `SWGEO2001` | Compare against the current active predecessor; do not promote stale data |
| `interrupted-import` | `tests/test_p5_01_geographic_data.py::test_geographic_import_rolls_back_all_rows_on_feature_failure` | `SWGEO` admission/storage boundary; database failures remain `SWDB` | Roll back the whole import; retry from the source without a partial version |
| `feature-count-anomaly` | `tests/test_p5_02_geographic_validation.py::test_staged_validation_blocks_bad_geometry_srid_and_implausible_counts` | GIS validation / `SWGEO1001` and `SWGEO2001` | Persist bounded invalid evidence; candidate cannot become active |
| `rollback-to-prior-geography` | `tests/test_p5_02_geographic_validation.py::test_rollback_reactivates_retained_version_transactionally` | GIS lifecycle / `SWGEO2001` on policy rejection | Reactivate the retained prior version transactionally |
| `insufficient-enrichment-history` | `tests/test_p5_03_broadcast_facts.py::test_archive_computation_replay_and_diagnostic_boundaries` | facts / `SWFACT4001` | Omit the optional fact; do not turn missing history into a GIS or database failure |
| `cap-source-failure` | `tests/test_runtime_diagnostic_emission.py::test_cap_poll_failure_promotes_source_diagnostic` | CAP source / `SWCAP3001` | Keep the service running and retry the source boundary |

The matrix test verifies that each referenced function remains present, so the
inventory cannot silently become documentary-only.

## Contract

### Bounded and resumable backfills

Backfill is archive-only recovery. `recover_recent()` processes at most 32
resources serially, gives each resource two attempts with 0.5 and 1.0 second
delays, records successful snapshots and checkpoints transactionally using
stable IDs, and continues after an exhausted resource. NWS selection further
bounds forecast zones and stations to eight each and the product index to five
items. Malformed indexes, rows, old products, and empty product text are
rejected or skipped rather than activated.

### Geographic admission and activation

Malformed WKT, invalid metadata, unsafe provenance, invalid SRIDs, and import
bounds are rejected as `SWGEO1001` or `SWGEO2001`. Imports are staged in one
transaction. Validation compares geometry validity, SRID, and feature counts
against the current active predecessor and persists only bounded evidence. A
candidate is never active while pending or invalid; promotion is the only
activation boundary.

A PostGIS extension, storage, or validation failure belongs to `SWDB` when it
is a database capability/operation failure (`SWDB2001` or `SWDB3001`). It does
not become a geographic data finding. When GIS is unavailable, the existing
code-based SAME/UGC path remains authoritative.

### Facts and upstream ownership

A source transport or CAP API failure is `SWCAP3001`; it is not a GIS or fact
failure. A missing comparable history is `SWFACT4001` and disables only the
optional derived fact. `SWFACT5001` remains reserved for an actual fact
invariant violation. No namespace is used as a generic catch-all for another
subsystem.

### Rollback and live boundary

Prior geographic versions are retained as rollback targets. Rollback and
promotion are transactional and reject non-retained or invalid candidates
without mutating the active version. Portable tests cover admission,
transaction boundaries, validation, ownership, and fallback. They do not
replace a live PostGIS extension/storage fault-injection or upstream throttling
run. The repository-provided infrastructure gate remains:

```text
make phase4-docker-gate
```
