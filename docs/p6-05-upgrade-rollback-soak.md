# P6-05 Upgrade, Rollback, Restart, and Long-Running Soak

This runbook defines the reproducible P6-05 acceptance boundary. It separates
portable regression evidence from the live disposable-environment exercises
that are required before claiming Stable operation. No upgrade or rollback is
accepted from a green process alone: archive, outbox, artifact, capability,
configuration-generation, and diagnostic occurrence evidence must reconcile.

## Acceptance rules

A run is accepted only when all of the following remain true:

- migrations complete against a representative archive-size fixture without
  corruption, missing rows, duplicate identities, or an unreconciled outbox;
- the previous software and schema version can be restored without silently
  replaying historical warnings or promoting stale artifacts;
- restart, container recreation, and replication interruption preserve durable
  checkpoints and reconnect workers without a scheduling storm; host reboot is
  separate hosting-environment evidence;
- backlog catch-up is bounded, idempotent, and does not starve current alert
  admission or basic local broadcasting;
- continuous ingest, repeated cycle regeneration, and long-running TTS keep
  memory, staged files, leases, and database growth within recorded limits;
- capability degradation and recovery are visible, hysteretic, and admission
  safe; stale results remain fenced;
- related cross-namespace diagnostics retain explicit cause/effect links while
  repeated observations coalesce into bounded active occurrences and bounded
  transition history; and
- the quality baseline, architecture exceptions, and ownership rules remain
  unchanged across the release and rollback pair.

A portable test passing is evidence for the contract, not evidence that a live
PostgreSQL/PostGIS, container, worker, or host-reboot exercise occurred.

## Scenario matrix

| Scenario | Portable evidence | Required live evidence and acceptance |
|---|---|---|
| realistic archive migration | `tests/test_p6_05_upgrade_rollback_soak.py::test_matrix_covers_upgrade_and_rollback_scenarios` | Load a size-recorded archive fixture, run forward migrations, compare row counts, identities, checksums, indexes, outbox links, and migration head |
| software upgrade | same matrix test; `make quality` | Deploy the candidate image in an isolated stack, verify build/schema identity, readiness, ingest, TTS, cycle output, and rollback metadata |
| schema rollback | same matrix test | Restore the prior image/schema procedure in a disposable copy; verify forward-created data is handled explicitly and no destructive downgrade is attempted |
| version rollback | same matrix test | Roll back the image and configuration together, reconcile active artifacts and checkpoints, and prove historical warnings remain archive-only |
| container restart during replication | same matrix test | Interrupt/restart the replicating container, then verify reconnect, checkpoint continuity, outbox catch-up, no duplicate publication, and no lease leak |
| host reboot | separate hosting-environment evidence | Not part of the repository Docker gate: a literal reboot primarily validates host/kernel/init/filesystem behavior. Assess it separately only for an accepted deployment environment. |
| backlog accumulation/catch-up | same matrix test | Inject a bounded outage, record peak backlog and age, restore the dependency, and prove catch-up is idempotent and current alert admission remains available |
| continuous ingest | same matrix test | Run the accepted ingest workload for the soak period; compare source identities, archive growth, memory, file descriptors, and error/diagnostic rates |
| repeated cycle regeneration | same matrix test | Regenerate cycles repeatedly with stable inputs and changed inputs; verify deterministic output, no active-file race, no unbounded staging growth, and no duplicate airing |
| long-running TTS | same matrix test | Exercise local and configured worker TTS for the soak period; record latency/deadline classes, subprocess cleanup, WAV validation, fallback/LKG use, and staged-file growth |
| worker/controller reconnect | same matrix test | Partition and restore the worker session; verify epoch/reconciliation, lease recovery, stale-result rejection, and no same-process bypass |
| capability degradation/recovery | same matrix test; `test_cross_namespace_diagnostic_flapping_is_bounded` | Repeatedly degrade and recover the selected capability; verify hysteresis, bounded admission transitions, no scheduling storm, and recovery only after qualified fresh evidence |
| diagnostic occurrence growth | `test_cross_namespace_diagnostic_flapping_is_bounded` | Repeat dependency and downstream capability failures over the soak period; verify one active occurrence per fingerprint, bounded transitions, resolution, and bounded retained history |
| architecture-exception stability | `test_matrix_documents_quality_and_exception_gate` | Run the full quality/architecture suite before and after the upgrade and rollback; no new exception, expired bypass, forbidden import, or baseline regression is accepted |

## Upgrade procedure

1. Record release, image/build stamp, schema migration head, configuration
   generation, archive size, outbox high-water mark, active artifact identities,
   worker epochs, capability digests, and diagnostic occurrence counts.
2. Take and independently verify the P6-04 backup and restore receipt. Use an
   isolated disposable target; never test a downgrade over the source database.
3. Close only the admissions required by the migration and keep local basic
   broadcast authority available. Drain or fence jobs according to their
   existing deadlines and replay policy.
4. Apply forward migrations once, with lock contention and interruption
   handling enabled. Record each migration transaction and verify schema,
   archive, geographic-version, lifecycle, job, outbox, and checkpoint
   invariants.
5. Start the candidate with the restored configuration generation. Require
   readiness only after startup validation, worker reconciliation, capability
   qualification, and artifact checks pass.
6. Run the smoke workload, then the bounded soak workload. Compare the
   before/after receipt rather than relying on process exit status.

## Rollback procedure

Rollback is a planned, versioned operation, not an automatic schema reversal.

1. Stop new migration work, preserve logs/receipts, and fence candidate jobs
   and artifacts at the current configuration/build generation.
2. Select the last accepted image, configuration, and compatible database
   recovery point. If the schema is not backward compatible, restore the
   disposable database from the verified backup/PITR target instead of running
   an untested downgrade.
3. Restore or retain the prior active artifact set only after independent hash,
   media, source/event, and configuration-generation validation. Stale worker
   results and restored files without a current fence are non-broadcastable.
4. Reconcile archive, outbox, job leases, publication evidence, geographic
   active-version identity, worker epochs, and capability digests.
5. Start in recovery/read-only admission mode, verify local broadcast
   continuity and absence of historical-warning replay, then reopen admission
   only after all validators pass.
6. Record the rollback reason, selected recovery point, RTO/RPO, data-loss
   interval, unresolved limitations, and maintainer approval.

## Restart, backlog, and soak protocol

The live exercise uses a disposable Compose/host environment and a fixed,
recorded duration, workload, archive fixture size, software pair, configuration
generation policy, and resource ceilings. Each interruption is timestamped.
Capture at start, during each fault, at recovery, and at the end:

- archive/outbox/checkpoint/job high-water marks and oldest backlog age;
- active leases, reconnects, epochs, reconciliation results, capability state,
  freshness, capacity, and scheduling rejections;
- active artifact hashes, staged-file count/bytes, WAV validation failures,
  fallback/LKG decisions, and cycle identities;
- memory, CPU, file descriptors, subprocess count, database size, and log/
  telemetry volume; and
- diagnostic active count, occurrence count, repeat count, transition count,
  resolution count, and bounded cross-namespace cause/effect references.

Inject one software-owned fault at a time: replication/container restart,
worker session partition, dependency outage, capability degradation, and
backlog release. Host reboot is separate hosting-environment evidence, not a
repository Docker-gate test. Do not call a fault recovered merely because a
process is alive;
recovery requires fresh qualified capability, reconciled checkpoints, and
successful controller-owned acceptance.

## Diagnostic coalescing and ownership

A database, geography, derived-fact, or segment condition keeps its owning
namespace (`SWDB`, `SWGEO`, `SWFACT`, or `SWSEG`). A downstream capability
consequence is related to its root occurrence but does not replace the root or
become a generic catch-all. The occurrence fingerprint is stable for the same
code/component/cause; repeated flapping updates the existing active occurrence
and bounded transition history. Recovery emits resolution evidence, and a
later recurrence links to the prior occurrence instead of creating unbounded
copies. The soak receipt must report these counts separately and show that
cross-namespace relationships remain bounded.

## Evidence and limitations

The portable P6-05 tests verify that every required scenario is represented,
that upgrade/rollback procedures preserve the P6-04 safety boundaries, and
that the existing controller-owned diagnostic repository coalesces repeated
flapping without unbounded transitions. `make phase6-live-gate` supplies a
disposable PostgreSQL/PostGIS migration fixture, restore-based rollback,
physical-replica interruption, worker/runtime restart, repeated TTS/outbox
workload, and bounded soak receipt. Operators may increase
`P6_GATE_FIXTURE_ROWS` and `P6_GATE_SOAK_SECONDS` for the accepted release
profile; the receipt records the exercised values. Literal host reboot remains
separate hosting-environment evidence and is not claimed by Docker. Receipts
must be reviewed and attached before Stable §40 classification.
