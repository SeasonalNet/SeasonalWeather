#!/usr/bin/env bash
# Run with bash; this gate uses only disposable Compose resources.
set -euo pipefail
cd -- "$(dirname -- "$0")/.."

ROOT=$PWD
PYTHON=${PYTHON:-.venv/bin/python}
RECEIPT_ROOT=${P6_GATE_RECEIPT_DIR:-$ROOT/build/p6-live-gate}
fixture_rows=${P6_GATE_FIXTURE_ROWS:-10000}
soak_seconds=${P6_GATE_SOAK_SECONDS:-60}
soak_interval=${P6_GATE_SOAK_INTERVAL_SECONDS:-10}
replica_wait_seconds=${P6_GATE_REPLICA_WAIT_SECONDS:-180}
for value in "$fixture_rows" "$soak_seconds" "$soak_interval" "$replica_wait_seconds"; do
    [[ $value =~ ^[0-9]+$ ]] || { printf 'P6 gate bounds must be integers\n' >&2; exit 2; }
done
(( fixture_rows >= 1000 && fixture_rows <= 1000000 )) || exit 2
(( replica_wait_seconds >= 30 && replica_wait_seconds <= 3600 )) || exit 2
(( soak_seconds >= 10 && soak_seconds <= 86400 )) || exit 2
(( soak_interval >= 1 && soak_interval <= soak_seconds )) || exit 2

mkdir -p "$RECEIPT_ROOT"
run_id=$(date -u +%Y%m%dT%H%M%SZ)-$$
receipt_dir=$RECEIPT_ROOT/$run_id
mkdir -p "$receipt_dir"
events_file=$receipt_dir/events.tsv
: >"$events_file"
work=$(mktemp -d "${TMPDIR:-/tmp}/sw-p6-gate.XXXXXXXX")
project="sw-p6-gate-${run_id,,}"
project=${project//[^a-z0-9_-]/-}
pitr_target_name="p6_gate_${run_id//[^a-zA-Z0-9]/_}"
db_password=$(openssl rand -hex 24)
started=0
result=0

record() {
    printf '%s\t%s\t%s\n' "$1" "$2" "${3//$'\t'/ }" >>"$events_file"
}

# Keep Compose isolated from ambient application configuration and credentials.
dc() {
    timeout --kill-after=5s "${compose_timeout:-90}s" env -i PATH="$PATH" HOME="$HOME" \
        DOCKER_HOST="${DOCKER_HOST:-}" DOCKER_CONTEXT="${DOCKER_CONTEXT:-}" \
        XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-}" \
        P4_GATE_DB_PASSWORD="$db_password" \
        P6_GATE_PITR_TARGET_NAME="$pitr_target_name" \
        SEASONALWEATHER_SECRET_DIR="$work" \
        SEASONALWEATHER_CONFIG_FILE="$work/config.yaml" \
        SEASONALWEATHER_ICECAST_CONFIG_FILE="$work/icecast.xml" \
        SEASONALWEATHER_ICECAST_PUBLISHED_PORT=127.0.0.1:0 \
        docker compose --env-file /dev/null -p "$project" --profile icecast --profile p6 \
        -f compose.yaml -f tools/p4_gate.compose.yaml -f tools/p6_gate.compose.yaml "$@"
}

gate_exec() {
    local service=$1 container
    shift
    container=$(dc ps -q "$service") || return
    [[ -n $container ]] || return 1
    timeout --kill-after=5s "${compose_timeout:-25}s" docker exec "$container" "$@" </dev/null
}

gate_exec_stdin() {
    local service=$1 container
    shift
    container=$(dc ps -q "$service") || return
    [[ -n $container ]] || return 1
    timeout --kill-after=5s "${compose_timeout:-120}s" docker exec -i "$container" "$@"
}

pg_service() {
    local service=$1 query=$2 database=${3:-p4gate}
    gate_exec "$service" env PGPASSWORD="$db_password" psql -X -Atq \
        -v ON_ERROR_STOP=1 -h 127.0.0.1 -U p4gate -d "$database" -c "$query"
}

pg() { pg_service postgres "$@"; }
pg_replica() { pg_service postgres-replica "$@"; }
pg_restore_db() { pg_service postgres-restore "$@"; }
pg_pitr() { pg_service postgres-pitr "$@"; }

service_healthy() {
    local container
    container=$(dc ps -q "$1") || return
    [[ -n $container ]] || return 1
    [[ $(timeout --kill-after=2s 5s docker inspect \
        --format '{{.State.Health.Status}}' "$container") == healthy ]]
}

ready() { gate_exec controller python -m seasonalweather health controller --mode readiness; }
worker_ready() { gate_exec routine-worker python -m seasonalweather health worker --mode readiness; }

wait_for() {
    local label=$1
    shift
    local deadline=$((SECONDS + ${P6_GATE_WAIT_SECONDS:-90})) compose_timeout
    printf 'Waiting up to %s seconds: %s\n' "${P6_GATE_WAIT_SECONDS:-90}" "$label"
    while (( SECONDS < deadline )); do
        compose_timeout=$((deadline - SECONDS))
        (( compose_timeout > 25 )) && compose_timeout=25
        if "$@"; then
            printf 'OK: %s\n' "$label"
            return 0
        fi
        (( SECONDS < deadline )) && sleep 2
    done
    printf 'Timed out: %s; see %s/compose.log\n' "$label" "$receipt_dir" >&2
    return 1
}

stream() {
    local label=$1 frequency=$2 compose_timeout=120
    printf 'Listening up to 120 seconds: %s\n' "$label"
    gate_exec controller python -c "$(<tools/p4_gate_probe.py)" "$frequency"
    printf 'OK: %s\n' "$label"
}

cleanup() {
    local exit_code=$?
    trap - EXIT INT TERM
    if (( started )); then
        local containers=()
        dc ps -a >"$receipt_dir/compose-ps.txt" 2>&1 || true
        dc logs --no-color >"$receipt_dir/compose.log" 2>&1 || true
        mapfile -t containers < <(dc ps -q)
        if (( ${#containers[@]} )); then
            docker stats --no-stream --format \
                '{{.Name}} {{.MemUsage}} {{.PIDs}}' "${containers[@]}" \
                >"$receipt_dir/docker-stats.txt" 2>&1 || true
        fi
        dc down --volumes --remove-orphans >/dev/null 2>&1 || exit_code=1
    fi
    (( exit_code != 0 )) && result=1
    "$PYTHON" tools/p6_gate_receipt.py \
        --output "$receipt_dir/receipt.json" \
        --run-id "$run_id" \
        --project "$project" \
        --events "$events_file" \
        --result "$result" \
        --receipt-dir "$receipt_dir"
    rm -rf -- "$work"
    if (( result )); then
        printf 'P6 LIVE GATE: FAIL (receipt: %s/receipt.json)\n' "$receipt_dir" >&2
    else
        printf 'P6 LIVE GATE: PASS; maintainer review still required (receipt: %s/receipt.json)\n' \
            "$receipt_dir"
    fi
    exit "$result"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

docker info --format '{{.ServerVersion}}' >/dev/null
record preflight passed "disposable Compose project $project"
record live-gate-configuration passed \
    "fixture_rows=$fixture_rows soak_seconds=$soak_seconds soak_interval=$soak_interval"
if [[ ${P6_GATE_QUALITY_VERIFIED:-0} == 1 ]]; then
    record quality-and-architecture passed 'make quality completed before the live gate'
else
    record quality-and-architecture not_run 'invoke through make phase6-live-gate'
    printf 'Run this gate through make phase6-live-gate.\n' >&2
    exit 1
fi

for secret in ICECAST_SOURCE_PASSWORD SEASONAL_API_TOKEN SEASONAL_WORKER_TOKEN; do
    openssl rand -hex 24 >"$work/$secret"
done
"$PYTHON" - "$work/ICECAST_SOURCE_PASSWORD" tools/p4_gate.icecast.xml \
    "$work/icecast.xml" <<'PY'
from pathlib import Path
import sys
secret_path, template_path, output_path = map(Path, sys.argv[1:])
placeholder = "p4gate-disposable-ICECAST_SOURCE_PASSWORD"
template = template_path.read_text(encoding="utf-8")
assert template.count(placeholder) == 1
output_path.write_text(template.replace(placeholder, secret_path.read_text().strip()), encoding="utf-8")
PY

missing_targets=()
if ! docker image inspect seasonalweather:standard >/dev/null 2>&1; then missing_targets+=(controller); fi
if ! docker image inspect seasonalweather-worker:standard >/dev/null 2>&1; then missing_targets+=(routine-worker); fi
if (( ${#missing_targets[@]} )); then
    printf 'Building missing gate images: %s\n' "${missing_targets[*]}"
    "$PYTHON" -m seasonalweather.build_metadata --output "$work/build-info.json" \
        --repo-root "$ROOT" --profile controller
    for target in "${missing_targets[@]}"; do
        "$PYTHON" -m tools.build_interface image --build-info "$work/build-info.json" \
            --target "$target"
    done
fi

# Disable external sources and point every durable dependency at this stack.
docker run --rm -i --network none --entrypoint python seasonalweather:standard -c 'import json, sys, yaml
cfg = yaml.safe_load(sys.stdin)
for section in ("nwws", "cap", "ern", "tests", "zonecounty", "mareas"):
    cfg[section]["enabled"] = False
cfg["now"]["api_backfill"]["enabled"] = False
cfg["api"]["allow_remote"] = True
cfg["station"]["name"] = "Disposable P6 Developer Gate"
cfg["stream"]["icecast_host"] = "icecast"
cfg["tts"]["local"].update(engine="espeak-ng", voice="en-us")
cfg["tts"].update(voice="en-us", rate_wpm=165)
cfg["network"]["liquidsoap"]["host"] = "liquidsoap"
cfg["network"]["postgresql"].update(enabled=True, address="postgres", database="p4gate", tls=False)
cfg["database"]["postgres"]["schema"] = "p4archive"
json.dump(cfg, sys.stdout)' <config/config.yaml >"$work/config.yaml"
cp "$work/config.yaml" "$receipt_dir/config.snapshot.json"

dc config --quiet
started=1
dc up -d postgres
wait_for 'PostgreSQL readiness' service_healthy postgres
pg 'CREATE EXTENSION IF NOT EXISTS postgis WITH SCHEMA public; CREATE SCHEMA p4archive AUTHORIZATION p4gate; ALTER ROLE p4gate WITH REPLICATION; ALTER ROLE p4gate IN DATABASE p4gate SET search_path TO p4archive, public;'
gate_exec postgres bash -ec 'line="host replication p4gate all scram-sha-256"; grep -qxF "$line" "$PGDATA/pg_hba.conf" || echo "$line" >>"$PGDATA/pg_hba.conf"'
pg 'SELECT pg_reload_conf();'
[[ $(pg 'SHOW wal_level') == replica ]]
[[ $(pg 'SHOW archive_mode') == on ]]
record postgres-provisioning passed 'PostGIS, WAL archive, and replication access provisioned'

dc run --rm --no-deps -T --interactive=false gate-secrets >/dev/null
dc up -d controller routine-worker liquidsoap icecast
wait_for 'controller readiness' ready
wait_for 'worker readiness' worker_ready
record stack-start passed 'controller, worker, Liquidsoap, Icecast, and PostgreSQL ready'

gate_exec controller python -c 'from seasonalweather.config import load_config
from seasonalweather.database.postgresql_migrations import PostgresMigrationRunner
cfg = load_config("/etc/seasonalweather/config.yaml")
print(PostgresMigrationRunner(configuration=cfg.database.postgres, network=cfg.network.postgresql).apply_startup_migrations())'
archive_ready() { [[ $(pg "SELECT to_regclass('p4archive.alert_lifecycle_versions') IS NOT NULL") == t ]]; }
wait_for 'archive migration' archive_ready
record archive-migration passed 'controller-owned archive migration is present in p4archive'

"$PYTHON" -m pytest -q tests/test_p6_0*.py
record portable-p6-tests passed 'P6-01 through P6-06 tests passed'

# Persist a real synthesis artifact for backup/hash validation. Use the worker's
# writable staging volume: rootless Docker cannot reliably copy from tmpfs /tmp.
worker_probe=/var/lib/seasonalweather/artifacts/worker-artifacts/staging/p6-probe.wav
gate_exec routine-worker python -c 'from pathlib import Path
from seasonalweather.tts.tts import TTS
from seasonalweather.worker.handlers import _assigned_local_capability
engine = TTS(backend="local", local_engine="espeak-ng", voice="en-us", rate_wpm=165,
             volume=1.0, sample_rate=48000, capability_check=_assigned_local_capability)
engine.synth_to_wav("Seasonal Weather P6 live gate.", Path("/var/lib/seasonalweather/artifacts/worker-artifacts/staging/p6-probe.wav"), purpose="routine")'
worker_container=$(dc ps -q routine-worker)
docker cp "$worker_container:$worker_probe" "$receipt_dir/p6-probe.wav" >/dev/null
"$PYTHON" -c 'import sys, wave
with wave.open(sys.argv[1]) as wav:
    assert wav.getnframes() > 0 and wav.getframerate() == 48000' "$receipt_dir/p6-probe.wav"
record tts-worker-path passed 'worker-local synthesis produced a retained valid WAV artifact'
stream 'Icecast stream before faults' 440
record broadcast-before-faults passed 'decoded live Icecast audio before interruption'

# Compute deterministic forecast and alert facts through production repositories.
gate_exec_stdin controller python - <<'PY'
from datetime import UTC, datetime, timedelta
from uuid import UUID
from seasonalweather.broadcast.fact_models import FactKind, FactStatus
from seasonalweather.broadcast.fact_service import BroadcastFactService
from seasonalweather.broadcast.fact_speech import render_fact
from seasonalweather.config import load_config
from seasonalweather.database.fact_storage import ArchiveRef, PostgresFactCandidateRepository
from seasonalweather.database.postgresql_archive import ArchiveOrigin, ArchiveRecord, ArchiveTable, PostgresArchiveRepository
cfg = load_config("/etc/seasonalweather/config.yaml")
archive = PostgresArchiveRepository(cfg.database.postgres, cfg.network.postgresql)
now = datetime.now(UTC)
ids = {name: UUID(value) for name, value in {
    "forecast_previous": "00000000-0000-0000-0000-00000000f001",
    "forecast_current": "00000000-0000-0000-0000-00000000f002",
    "alert_previous": "00000000-0000-0000-0000-00000000a001",
    "alert_current": "00000000-0000-0000-0000-00000000a002",
    "historical": "00000000-0000-0000-0000-00000000a099",
}.items()}
def evidence(kind: FactKind, measured: datetime, valid: datetime, value: str) -> dict[str, object]:
    payload: dict[str, object] = {"version": 1, "kind": kind.value, "identity": "P6-GATE",
        "areas": ["P6"], "measured_at": measured.isoformat(),
        "valid_until": valid.isoformat(), "value": value}
    if kind is FactKind.FORECAST_WIND_INCREASED:
        payload.update(period_start=now.isoformat(), period_end=(now + timedelta(hours=4)).isoformat())
    return {"fact_evidence": payload}
records = (
    ArchiveRecord(table=ArchiveTable.FORECAST_SNAPSHOTS, id=ids["forecast_previous"],
        origin=ArchiveOrigin.LIVE, recorded_at=now - timedelta(hours=1),
        payload=evidence(FactKind.FORECAST_WIND_INCREASED, now - timedelta(hours=1),
                         now + timedelta(hours=3), "10")),
    ArchiveRecord(table=ArchiveTable.FORECAST_SNAPSHOTS, id=ids["forecast_current"],
        origin=ArchiveOrigin.LIVE, recorded_at=now,
        payload=evidence(FactKind.FORECAST_WIND_INCREASED, now, now + timedelta(hours=3), "15")),
    ArchiveRecord(table=ArchiveTable.ALERT_LIFECYCLE_VERSIONS, id=ids["alert_previous"],
        origin=ArchiveOrigin.LIVE, recorded_at=now - timedelta(hours=1),
        payload=evidence(FactKind.ALERT_EXPIRATION_EXTENDED, now - timedelta(hours=1),
                         now + timedelta(hours=1), (now + timedelta(hours=1)).isoformat())),
    ArchiveRecord(table=ArchiveTable.ALERT_LIFECYCLE_VERSIONS, id=ids["alert_current"],
        origin=ArchiveOrigin.LIVE, recorded_at=now,
        payload=evidence(FactKind.ALERT_EXPIRATION_EXTENDED, now,
                         now + timedelta(hours=2), (now + timedelta(hours=2)).isoformat())),
    ArchiveRecord(table=ArchiveTable.ALERT_LIFECYCLE_VERSIONS, id=ids["historical"],
        origin=ArchiveOrigin.HISTORICAL_IMPORT, recorded_at=now,
        payload={"status": "expired", "warning": True}),
)
archive.insert_many(records)
service = BroadcastFactService(PostgresFactCandidateRepository(archive))
comparisons = (
    (FactKind.FORECAST_WIND_INCREASED, ArchiveTable.FORECAST_SNAPSHOTS,
     ids["forecast_current"], ids["forecast_previous"],
     "Forecast wind speed increased from 10 to 15 miles per hour."),
    (FactKind.ALERT_EXPIRATION_EXTENDED, ArchiveTable.ALERT_LIFECYCLE_VERSIONS,
     ids["alert_current"], ids["alert_previous"], None),
)
for kind, table, current, previous, expected_speech in comparisons:
    args = (kind, "P6-GATE", ArchiveRef(table, current), ArchiveRef(table, previous))
    result = service.compute(*args, as_of=now)
    assert result.status is FactStatus.READY and result.fact is not None
    speech = render_fact(result.fact)
    if expected_speech is not None:
        assert speech == expected_speech
    assert service.compute(*args, as_of=now) == result
PY
comparison_digest=$(pg "SELECT md5(string_agg(id::text || ':' || payload::text, ',' ORDER BY id)) FROM (SELECT id, payload FROM p4archive.forecast_snapshots WHERE id IN ('00000000-0000-0000-0000-00000000f001','00000000-0000-0000-0000-00000000f002') UNION ALL SELECT id, payload FROM p4archive.alert_lifecycle_versions WHERE id IN ('00000000-0000-0000-0000-00000000a001','00000000-0000-0000-0000-00000000a002')) AS compared")
[[ -n $comparison_digest ]]
record forecast-alert-computation passed 'production fact service produced and idempotently persisted both comparisons'

# PostgreSQL outage and outbox replay through the normal application authority.
id=$(gate_exec controller python -c 'from seasonalweather.database.core import SeasonalDatabase
from seasonalweather.database.outbox import append_alert_snapshot
with SeasonalDatabase(path="/var/lib/seasonalweather/state/seasonalweather.sqlite3").transaction() as conn:
    append_alert_snapshot(conn, [])
    print(conn.execute("SELECT id FROM archive_outbox ORDER BY sequence DESC LIMIT 1").fetchone()[0])')
dc stop postgres
wait_for 'controller remains ready during PostgreSQL outage' ready
stream 'Icecast stream during PostgreSQL outage' 550
record postgres-outage passed 'controller and decoded basic broadcast stayed available'
dc start postgres
wait_for 'PostgreSQL recovery' service_healthy postgres
snapshot_archived() {
    [[ $(pg "SELECT count(*) FROM p4archive.alert_lifecycle_versions WHERE id = '$id' AND origin = 'local_outbox_replay' AND NOT broadcastable") == 1 ]]
}
wait_for 'outbox replay after PostgreSQL recovery' snapshot_archived
record outbox-replay passed "snapshot $id replayed and acknowledged"

history=$(pg 'SELECT row_to_json(m) FROM p4archive.seasonalweather_schema_metadata m ORDER BY version')
gate_exec controller python -c 'from seasonalweather.config import load_config
from seasonalweather.database.postgresql_migrations import PostgresMigrationRunner
cfg = load_config("/etc/seasonalweather/config.yaml")
result = PostgresMigrationRunner(configuration=cfg.database.postgres, network=cfg.network.postgresql).apply_pending()
assert not result.applied_versions, result'
[[ $(pg 'SELECT row_to_json(m) FROM p4archive.seasonalweather_schema_metadata m ORDER BY version') == "$history" ]]
record migration-idempotence passed 'repeat migration was a no-op'

# Run a measured v1-to-head migration and restore-based rollback on a separate DB.
gate_exec postgres createdb -U p4gate -T template0 p6gate_migration
pg 'CREATE EXTENSION postgis WITH SCHEMA public; CREATE SCHEMA p4archive AUTHORIZATION p4gate;' p6gate_migration
gate_exec_stdin controller python - p6gate_migration <<'PY'
from dataclasses import replace
import sys
from seasonalweather.config import load_config
from seasonalweather.database.postgresql_migrations import POSTGRES_MIGRATIONS, PostgresMigrationRunner
cfg = load_config("/etc/seasonalweather/config.yaml")
network = replace(cfg.network.postgresql, database=sys.argv[1])
PostgresMigrationRunner(configuration=cfg.database.postgres, network=network,
                        migrations=POSTGRES_MIGRATIONS[:1]).apply_pending()
PY
pg "INSERT INTO p4archive.forecast_snapshots (id, origin, recorded_at, payload, broadcastable) SELECT md5('forecast-' || value)::uuid, 'historical_import', now(), jsonb_build_object('sequence', value, 'kind', 'forecast'), false FROM generate_series(1, $fixture_rows) AS value; INSERT INTO p4archive.alert_lifecycle_versions (id, origin, recorded_at, payload, broadcastable) SELECT md5('alert-' || value)::uuid, 'local_outbox_replay', now(), jsonb_build_object('sequence', value, 'kind', 'alert'), false FROM generate_series(1, $fixture_rows) AS value;" p6gate_migration
migration_digest=$(pg "SELECT md5(string_agg(id::text || md5(payload::text), '' ORDER BY id)) FROM (SELECT id,payload FROM p4archive.forecast_snapshots UNION ALL SELECT id,payload FROM p4archive.alert_lifecycle_versions) fixture" p6gate_migration)
compose_timeout=120 gate_exec postgres pg_dump -U p4gate -d p6gate_migration \
    --format=custom >"$receipt_dir/migration-v1.dump"
gate_exec_stdin controller python - p6gate_migration <<'PY'
from dataclasses import replace
import sys
from seasonalweather.config import load_config
from seasonalweather.database.postgresql_migrations import PostgresMigrationRunner
cfg = load_config("/etc/seasonalweather/config.yaml")
network = replace(cfg.network.postgresql, database=sys.argv[1])
result = PostgresMigrationRunner(configuration=cfg.database.postgres, network=network).apply_pending()
assert result.current_version >= 4, result
PY
[[ $(pg "SELECT count(*) FROM p4archive.forecast_snapshots" p6gate_migration) == "$fixture_rows" ]]
[[ $(pg "SELECT count(*) FROM p4archive.alert_lifecycle_versions" p6gate_migration) == "$fixture_rows" ]]
[[ $(pg "SELECT md5(string_agg(id::text || md5(payload::text), '' ORDER BY id)) FROM (SELECT id,payload FROM p4archive.forecast_snapshots UNION ALL SELECT id,payload FROM p4archive.alert_lifecycle_versions) fixture" p6gate_migration) == "$migration_digest" ]]
gate_exec postgres createdb -U p4gate -T template0 p6gate_migration_rollback
compose_timeout=120 gate_exec_stdin postgres pg_restore -U p4gate \
    -d p6gate_migration_rollback --exit-on-error --single-transaction \
    <"$receipt_dir/migration-v1.dump"
[[ $(pg 'SELECT max(version) FROM p4archive.seasonalweather_schema_metadata' p6gate_migration_rollback) == 1 ]]
[[ $(pg 'SELECT count(*) FROM p4archive.forecast_snapshots' p6gate_migration_rollback) == "$fixture_rows" ]]
[[ $(pg 'SELECT count(*) FROM p4archive.alert_lifecycle_versions' p6gate_migration_rollback) == "$fixture_rows" ]]
rollback_digest=$(pg "SELECT md5(string_agg(id::text || md5(payload::text), '' ORDER BY id)) FROM (SELECT id,payload FROM p4archive.forecast_snapshots UNION ALL SELECT id,payload FROM p4archive.alert_lifecycle_versions) fixture" p6gate_migration_rollback)
[[ $rollback_digest == "$migration_digest" ]]
record realistic-archive-migration passed "$((fixture_rows * 2)) archive rows preserved through v1-to-head migration"
record restore-based-migration-rollback passed 'pre-upgrade archive restored at migration version 1'

# Use the production geographic repository for promotion and transactional rollback.
gate_exec_stdin controller python - <<'PY'
from datetime import UTC, datetime, timedelta
from uuid import UUID
from seasonalweather.config import load_config
from seasonalweather.database.geographic import GeographicDatasetRepository, GeographicDatasetType, GeographicFeature, GeographicImportPipeline, GeographicImportRequest
from seasonalweather.database.postgresql_archive import ArchiveOrigin, ArchiveRecord, ArchiveTable, PostgresArchiveRepository
cfg = load_config("/etc/seasonalweather/config.yaml")
repo = GeographicDatasetRepository(cfg.database.postgres, cfg.network.postgresql)
pipeline = GeographicImportPipeline(repo)
base = datetime.now(UTC)
import_ids = (
    UUID("00000000-0000-0000-0000-00000000c001"),
    UUID("00000000-0000-0000-0000-00000000c002"),
)
PostgresArchiveRepository(cfg.database.postgres, cfg.network.postgresql).insert_many(tuple(
    ArchiveRecord(table=ArchiveTable.IMPORT_ORIGINS, id=import_id,
        origin=ArchiveOrigin.HISTORICAL_IMPORT, recorded_at=base,
        payload={"source": "p6-gate:counties", "sequence": sequence})
    for sequence, import_id in enumerate(import_ids, start=1)
))
first = GeographicImportRequest(dataset_type=GeographicDatasetType.COUNTIES,
    source_identity="p6-gate:counties", source_version="v1",
    import_id=import_ids[0], imported_at=base,
    coordinate_srid=4326, features=(
        GeographicFeature(source_feature_id="001", geometry_wkt="POINT (-75 40)", properties={"version": 1}),
        GeographicFeature(source_feature_id="002", geometry_wkt="POINT (-76 41)", properties={"version": 1}),))
v1 = pipeline.stage(first)
assert pipeline.validate(v1.id, expected_feature_count=2, expected_srid=4326).valid
pipeline.promote(v1.id)
second = GeographicImportRequest(dataset_type=GeographicDatasetType.COUNTIES,
    source_identity="p6-gate:counties", source_version="v2",
    import_id=import_ids[1], imported_at=base + timedelta(seconds=1),
    coordinate_srid=4326, previous_version_id=v1.id, features=(
        GeographicFeature(source_feature_id="001", geometry_wkt="POINT (-74 39)", properties={"version": 2}),
        GeographicFeature(source_feature_id="002", geometry_wkt="POINT (-73 38)", properties={"version": 2}),))
v2 = pipeline.stage(second)
assert pipeline.validate(v2.id, expected_feature_count=2, expected_srid=4326).valid
pipeline.promote(v2.id)
pipeline.rollback_to(v1.id)
active = repo.active_version(GeographicDatasetType.COUNTIES)
assert active == v1.id
assert repo.feature_count(v1.id) == 2
assert {feature.properties["version"] for feature in repo.query_active_features(GeographicDatasetType.COUNTIES)} == {1}
PY
record geographic-rollback passed 'validated v1 and v2, promoted both, then transactionally reactivated v1'

# Physical replica interruption and exact catch-up to a captured commit LSN.
dc up -d postgres-replica
P6_GATE_WAIT_SECONDS="$replica_wait_seconds" wait_for \
    'physical replica readiness' service_healthy postgres-replica
replica_streaming() { [[ $(pg "SELECT count(*) FROM pg_stat_replication WHERE state = 'streaming'") -ge 1 ]]; }
wait_for 'physical replication streaming' replica_streaming
dc stop postgres-replica
pg "INSERT INTO p4archive.forecast_snapshots (id, origin, recorded_at, payload, broadcastable) VALUES ('00000000-0000-0000-0000-00000000f099', 'live', now(), '{\"replica\": \"catch-up\"}', false);"
replica_target_lsn=$(pg 'SELECT pg_current_wal_lsn()')
dc start postgres-replica
replica_caught_up() {
    [[ $(pg_replica "SELECT count(*) FROM p4archive.forecast_snapshots WHERE id = '00000000-0000-0000-0000-00000000f099'") == 1 ]] &&
        [[ $(pg_replica "SELECT pg_last_wal_replay_lsn() >= '$replica_target_lsn'::pg_lsn") == t ]]
}
wait_for 'replica catch-up after interruption' replica_caught_up
record replication-interruption passed "replica replayed through $replica_target_lsn"

# PITR from a physical base backup to a named restore point.
pitr_seed_log=$receipt_dir/pitr-basebackup.log
: >"$pitr_seed_log"
set +e
dc run --no-deps -T -d --entrypoint /bin/bash -e PGPASSWORD="$db_password" \
    postgres-pitr -ec "set -x; install -d -o postgres -g postgres -m 0700 \"\$PGDATA\"; \
        rm -rf \"\$PGDATA\"/*; \
        chown postgres:postgres \"\$PGDATA\"; \
        gosu postgres pg_basebackup -h postgres -U p4gate \
        -D \"\$PGDATA\" -X stream --checkpoint=fast --progress --verbose; \
        chown -R postgres:postgres \"\$PGDATA\"; \
        chmod 0700 \"\$PGDATA\"; \
        printf '%s\\n' 'PITR seed post-processing complete'" >>"$pitr_seed_log" 2>&1
pitr_seed_create_status=$?
set -e
if (( pitr_seed_create_status != 0 )); then
    printf 'PITR seed compose-run create status: %s\\n' "$pitr_seed_create_status" >>"$pitr_seed_log"
    cat "$pitr_seed_log" >&2
    exit 1
fi
pitr_seed_container=$(dc ps -aq postgres-pitr | tail -n 1)
if [[ -z $pitr_seed_container ]]; then
    printf '%s\\n' 'PITR seed container ID was not discoverable' >>"$pitr_seed_log"
    cat "$pitr_seed_log" >&2
    exit 1
fi
printf 'PITR seed container: %s\\n' "$pitr_seed_container" >>"$pitr_seed_log"
set +e
pitr_seed_status=$(timeout --kill-after=5s 120s docker wait "$pitr_seed_container")
pitr_seed_wait_status=$?
docker logs "$pitr_seed_container" >>"$pitr_seed_log" 2>&1
set -e
printf 'PITR seed container exit status: %s\\n' "$pitr_seed_status" >>"$pitr_seed_log"
if (( pitr_seed_wait_status != 0 || pitr_seed_status != 0 )); then
    printf 'PITR seed wait status: %s\\n' "$pitr_seed_wait_status" >>"$pitr_seed_log"
    cat "$pitr_seed_log" >&2
    exit 1
fi
pitr_setup_log=$receipt_dir/pitr-setup.log
printf '%s\n' 'PITR: inserting pre-target row' >>"$pitr_setup_log"
if ! pg "INSERT INTO p4archive.alert_lifecycle_versions (id, origin, recorded_at, payload, broadcastable) VALUES ('00000000-0000-0000-0000-00000000a010', 'live', now(), '{\"pitr\": \"included\"}', false);" \
    >>"$pitr_setup_log" 2>&1; then
    cat "$pitr_setup_log" >&2
    exit 1
fi
printf '%s\n' 'PITR: creating named restore point' >>"$pitr_setup_log"
if ! pitr_target_lsn=$(pg "SELECT pg_create_restore_point('$pitr_target_name')" \
    2>>"$pitr_setup_log"); then
    cat "$pitr_setup_log" >&2
    exit 1
fi
printf 'PITR: target LSN=%s\n' "$pitr_target_lsn" >>"$pitr_setup_log"
printf '%s\n' 'PITR: inserting post-target row and switching WAL' >>"$pitr_setup_log"
if ! pg "INSERT INTO p4archive.alert_lifecycle_versions (id, origin, recorded_at, payload, broadcastable) VALUES ('00000000-0000-0000-0000-00000000a011', 'historical_import', now(), '{\"pitr\": \"excluded\"}', false); SELECT pg_switch_wal();" \
    >>"$pitr_setup_log" 2>&1; then
    cat "$pitr_setup_log" >&2
    exit 1
fi
if ! pitr_wal=$(pg "SELECT pg_walfile_name('$pitr_target_lsn'::pg_lsn)" \
    2>>"$pitr_setup_log"); then
    cat "$pitr_setup_log" >&2
    exit 1
fi
printf 'PITR: target WAL=%s\n' "$pitr_wal" >>"$pitr_setup_log"
wal_archived() { gate_exec postgres test -f "/wal-archive/$pitr_wal"; }
wait_for 'target WAL archived' wal_archived
dc up -d postgres-pitr
wait_for 'PITR PostgreSQL readiness' service_healthy postgres-pitr
pitr_recovered() {
    [[ $(pg_pitr 'SELECT NOT pg_is_in_recovery()') == t ]] &&
        [[ $(pg_pitr "SELECT count(*) FROM p4archive.alert_lifecycle_versions WHERE id = '00000000-0000-0000-0000-00000000a010'") == 1 ]] &&
        [[ $(pg_pitr "SELECT count(*) FROM p4archive.alert_lifecycle_versions WHERE id = '00000000-0000-0000-0000-00000000a011'") == 0 ]]
}
wait_for 'named-target PITR validation' pitr_recovered
record wal-pitr passed "restored to named target $pitr_target_name at $pitr_target_lsn"

# Abrupt runtime-wide interruption with durable state preserved.
dc kill -s SIGKILL controller routine-worker liquidsoap postgres
dc start postgres controller routine-worker liquidsoap icecast
wait_for 'PostgreSQL recovery after runtime-wide interruption' service_healthy postgres
wait_for 'controller recovery after runtime-wide interruption' ready
wait_for 'worker reconnect after runtime-wide interruption' worker_ready
[[ $(pg 'SELECT row_to_json(m) FROM p4archive.seasonalweather_schema_metadata m ORDER BY version') == "$history" ]]
stream 'Icecast stream after runtime-wide interruption' 660
record runtime-wide-interruption passed 'all runtime participants recovered with persistent state and decoded audio'

# Independent PostgreSQL/PostGIS, SQLite, config, and artifact restore evidence.
compose_timeout=120 gate_exec postgres pg_dump -U p4gate -d p4gate --format=custom \
    >"$receipt_dir/postgres.dump"
sqlite_backup_path=/var/lib/seasonalweather/state/p6-state-backup.sqlite3
gate_exec controller python -c 'import sqlite3
source = sqlite3.connect("/var/lib/seasonalweather/state/seasonalweather.sqlite3")
target = sqlite3.connect("/var/lib/seasonalweather/state/p6-state-backup.sqlite3")
with target:
    source.backup(target)
assert target.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
target.close(); source.close()'
controller_container=$(dc ps -q controller)
docker cp "$controller_container:$sqlite_backup_path" \
    "$receipt_dir/state-backup.sqlite3" >/dev/null
"$PYTHON" -c 'import sqlite3, sys
source = sqlite3.connect(sys.argv[1]); restored = sqlite3.connect(sys.argv[2])
with restored: source.backup(restored)
assert restored.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
source.close(); restored.close()' "$receipt_dir/state-backup.sqlite3" \
    "$receipt_dir/state-restored.sqlite3"
dc up -d postgres-restore
wait_for 'independent restore PostgreSQL readiness' service_healthy postgres-restore
gate_exec postgres-restore env PGPASSWORD="$db_password" \
    dropdb -h 127.0.0.1 -U p4gate -f p4gate
gate_exec postgres-restore env PGPASSWORD="$db_password" \
    createdb -h 127.0.0.1 -U p4gate -T template0 p4gate
compose_timeout=120 gate_exec_stdin postgres-restore env PGPASSWORD="$db_password" \
    pg_restore -h 127.0.0.1 -U p4gate -d p4gate --exit-on-error --single-transaction \
    <"$receipt_dir/postgres.dump"
[[ $(pg_restore_db 'SELECT EXISTS (SELECT 1 FROM public.spatial_ref_sys WHERE srid = 4326)') == t ]]
[[ $(pg_restore_db 'SELECT row_to_json(m) FROM p4archive.seasonalweather_schema_metadata m ORDER BY version') == "$history" ]]
restored_digest=$(pg_restore_db "SELECT md5(string_agg(id::text || ':' || payload::text, ',' ORDER BY id)) FROM (SELECT id, payload FROM p4archive.forecast_snapshots WHERE id IN ('00000000-0000-0000-0000-00000000f001','00000000-0000-0000-0000-00000000f002') UNION ALL SELECT id, payload FROM p4archive.alert_lifecycle_versions WHERE id IN ('00000000-0000-0000-0000-00000000a001','00000000-0000-0000-0000-00000000a002')) AS compared")
[[ $restored_digest == "$comparison_digest" ]]
tar -C "$receipt_dir" -cf "$receipt_dir/config-artifact-backup.tar" \
    config.snapshot.json p6-probe.wav
mkdir -p "$work/restored-bundle"
tar -C "$work/restored-bundle" -xf "$receipt_dir/config-artifact-backup.tar"
cp "$work/restored-bundle/config.snapshot.json" "$receipt_dir/config.restored.json"
cp "$work/restored-bundle/p6-probe.wav" "$receipt_dir/p6-probe-restored.wav"
cmp "$work/config.yaml" "$receipt_dir/config.restored.json"
cmp "$receipt_dir/p6-probe.wav" "$receipt_dir/p6-probe-restored.wav"
"$PYTHON" -c 'import sys, wave
with wave.open(sys.argv[1]) as wav:
    assert wav.getnframes() > 0 and wav.getframerate() == 48000' \
    "$receipt_dir/p6-probe-restored.wav"
record forecast-alert-comparison passed "source and restored forecast/alert digest $comparison_digest matched"
record full-restore passed 'PostgreSQL/PostGIS, SQLite, config, and WAV artifact restored and validated'

[[ $(pg_restore_db "SELECT count(*) FROM p4archive.alert_lifecycle_versions WHERE id = '00000000-0000-0000-0000-00000000a099' AND origin = 'historical_import' AND NOT broadcastable") == 1 ]]
"$PYTHON" -c 'import sqlite3, sys
with sqlite3.connect(sys.argv[1]) as db:
    assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    for table in ("alerts", "archive_outbox"):
        columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        if "id" in columns:
            assert db.execute(f"SELECT count(*) FROM {table} WHERE id = ?", ("00000000-0000-0000-0000-00000000a099",)).fetchone()[0] == 0' "$receipt_dir/state-restored.sqlite3"
record no-historical-warning-replay passed 'historical warning remained archive-only and non-broadcastable after restore'

# Accepted bounded soak: repeated outbox, TTS, readiness, and integrity work.
soak_deadline=$((SECONDS + soak_seconds))
soak_iterations=0
while (( SECONDS < soak_deadline )); do
    soak_id=$(gate_exec controller python -c 'from seasonalweather.database.core import SeasonalDatabase
from seasonalweather.database.outbox import append_alert_snapshot
with SeasonalDatabase(path="/var/lib/seasonalweather/state/seasonalweather.sqlite3").transaction() as conn:
    append_alert_snapshot(conn, [])
    print(conn.execute("SELECT id FROM archive_outbox ORDER BY sequence DESC LIMIT 1").fetchone()[0])')
    soak_archived() { [[ $(pg "SELECT count(*) FROM p4archive.alert_lifecycle_versions WHERE id = '$soak_id'") == 1 ]]; }
    wait_for "soak outbox replay $soak_iterations" soak_archived
    gate_exec routine-worker python -c 'from pathlib import Path
from tempfile import TemporaryDirectory
from seasonalweather.tts.tts import TTS
from seasonalweather.worker.handlers import _assigned_local_capability
with TemporaryDirectory() as root:
    TTS(backend="local", local_engine="espeak-ng", voice="en-us", rate_wpm=165,
        volume=1.0, sample_rate=48000, capability_check=_assigned_local_capability).synth_to_wav(
        "P6 soak iteration.", Path(root) / "probe.wav", purpose="routine")'
    ready >/dev/null
    worker_ready >/dev/null
    soak_iterations=$((soak_iterations + 1))
    (( SECONDS < soak_deadline )) && sleep "$soak_interval"
done
(( soak_iterations >= 1 ))
gate_exec controller python -c 'import sqlite3
with sqlite3.connect("/var/lib/seasonalweather/state/seasonalweather.sqlite3") as db:
    assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"'
[[ $(pg 'SELECT count(*) FROM p4archive.seasonalweather_schema_metadata') -ge 4 ]]
stream 'Icecast stream after soak' 770
record long-running-soak passed "$soak_iterations workload iterations over ${soak_seconds}s without integrity failure"

record host-reboot out_of_scope 'literal host/kernel/init/filesystem reboot is outside the software-owned Docker gate'
record stable-evaluation passed 'all software-owned P6 live scenarios passed; maintainer review remains required'
printf 'All software-owned P6 live scenarios passed; Stable classification still requires maintainer review.\n'
