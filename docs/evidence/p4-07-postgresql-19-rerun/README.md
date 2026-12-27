# P4 PostgreSQL 19 Docker-gate rerun

This evidence note records the P4 half of the requester-run command
`make phase4-docker-gate && make phase6-live-gate` on 2026-12-25.

- Gate: `make phase4-docker-gate`
- PostgreSQL image: `postgis/postgis:19-3.7` (PostgreSQL 19.0)
- Disposable Compose project: `sw-p4-gate-vpu8ibys`
- Result: **PASS**, as shown in the requester-provided terminal output.

The output showed successful PostgreSQL/PostGIS provisioning, controller and
worker readiness, and decoded Icecast probes before the outage (440 Hz), during
the outage (550 Hz), with the SQLite outage snapshot pending (660 Hz), after a
cold controller restart (770 Hz), and after PostgreSQL recovery (880 Hz). The
same snapshot was archived and acknowledged after recovery; the controller did
not restart during PostgreSQL recovery. Repeat migration was a no-op, archive
row and checkpoint agreed and were non-broadcastable, and a separate logical
restore preserved migration history, outbox replay, checkpoint pairing, and
PostGIS SRID 4326.

The disposable gate cleaned its project and volumes. No P4 receipt path or
retained raw run bundle was present in the supplied terminal output, so this
note preserves the observed run summary rather than claiming a receipt-backed
artifact. The more detailed P4 acceptance record is
[`docs/p4-07-acceptance.md`](../../p4-07-acceptance.md).
