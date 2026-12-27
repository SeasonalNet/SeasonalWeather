# SeasonalWeather documentation

This index is organized by the question an operator or contributor is trying
to answer. The root [README](../README.md) is the short entry point; this page
points to the detailed contracts.

## Operators

- [Operator guide](operator-guide.md) — installation inputs, configuration,
  Compose commands, workers, TTS, logs, diagnostics, and recovery.
- [Build and provenance](build-and-provenance.md) — image targets, build
  records, compatibility, and native SAME tool compilation.
- [CI image performance](ci-performance.md) — shared image cache boundaries,
  changed-path gating, and timing measurement.
- [Production migration and Phase 3 gate](p3-08-production-migration.md) —
  reversible cutover, persistence, rollback, and acceptance evidence.
- [Staging operation](p3-07-staging.md) — isolated staging project and
  failure/soak boundaries.
- [Health and readiness](health-readiness.md)
- [Optional PostgreSQL preflight](p4-01-postgresql-preflight.md)
- [PostgreSQL migration framework and schema governance](p4-02-postgresql-migrations.md)
- [P4-07 disposable Docker gate](p4-07-docker-gate.md)
- [Phase 4 acceptance evidence](p4-07-acceptance.md)
- [P6-02 PostgreSQL and outbox failure matrix](p6-02-postgresql-outbox-failure-matrix.md)
- [P6-03 Backfill, GIS, and upstream failure matrix](p6-03-backfill-gis-upstream-failure-matrix.md)
- [P6-04 Backup, restore, and point-in-time recovery](p6-04-backup-restore-pitr.md)
- [P6-05 Upgrade, rollback, restart, and long-running soak](p6-05-upgrade-rollback-soak.md)
- [P6-06 Monitoring, runbooks, known limitations, and Stable gate](p6-06-monitoring-runbooks-stable-gate.md)
- [Lifecycle and shutdown](lifecycle-shutdown.md)
- [Runtime diagnostics](runtime-diagnostics.md)
- [Runtime wrappers](runtime-wrappers.md)

## Configuration and API

- [Configuration compiler](configuration-compiler.md)
- [Configuration validation](configuration-validation.md)
- [Configuration reload](configuration-reload.md)
- [Command and job contracts](command-job-contracts.md)
- [Durable job repository](durable-job-repository.md)
- [Quality and CI](quality-and-ci.md)

## Deployment architecture

- [Compose topology](p3-01-compose-topology.md)
- [Authority-separated volumes](p3-02-authority-separated-volumes.md)
- [Local-only TTS](p3-03-local-only-tts.md)
- [seasonal-ttsd integration](p3-04-seasonal-ttsd.md)
- [OpenAI-compatible TTS](p3-05-openai-compatible.md)
- [Filesystem and network boundaries](p2-04-filesystem-network.md)
- [Container security](p2-05-container-security.md)
- [Health/lifecycle image contract](p2-06-health-lifecycle.md)
- [Observability](p2-07-observability.md)
- [P7-01 measurement schema and cardinality policy](p7-01-measurement-schema.md)
- [P7-06 benchmark methodology and dashboards](p7-06-benchmark-methodology.md)
- [P7-07 production evidence collection](p7-07-production-evidence.md)
- [Phase 2 exit gate](p2-09-exit-gate.md)

## Runtime and protocol reference

- [Known bugs and operational risks](BUGS.md)
- [Aggressive review targets](REVIEW.md)
- [Worker runtime](worker-runtime.md)
- [SWWP](swwp.md)
- [Worker capabilities](worker-capabilities.md)
- [Artifact staging](artifact-staging.md)
- [Generated-audio policy](generated-audio-policy.md)
- [Segment registry](segment-registry.md)
- [Segment behavior](p1-20-segments.md)
- [Derived broadcast facts](p5-03-broadcast-facts.md)
- [Optional forecast and alert narration](p5-04-audible-enrichment.md)
- [Observation, marine, river, and post-event enrichment](p5-05-environmental-enrichment.md)
- [Cycle composition policy and geographic profiles](p5-06-cycle-policy.md)
- [Phase 5 exit gate](phase-5-exit-gate.md)
- [Formatter subsystem](formatter-subsystem.md)
- [NWWS source adapter](nwws-source-adapter.md)
- [OFFNT2](offnt2.md)
- [Diagnostic catalog](diagnostic-catalog.md)
- [Diagnostic namespaces](diagnostic-namespaces.md)

## Historical and contributor material

- [Installer reference](INSTALLER.md) — legacy systemd/bare-metal deployment.
- [State machine](STATE_MACHINE.md)
- [JSON persistence migration](json-persistence-migration.md)
- [Quality baseline](quality-baseline-v0.17.0.md)
- [Release notes](RELEASES.md)
- [Project notes](NOTES.md)
- [Contributing](../CONTRIBUTING.md)
