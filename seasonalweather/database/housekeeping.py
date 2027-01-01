from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import logging
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from ..diagnostics.bindings import FOUNDATION_CODES
from ..jobs.maintenance import MaintenanceJobDelegator
from ..jobs.schemas import ReconcileTarget
from ..swwp.constants import DEFAULT_LIMITS, ProtocolLimits
from .assets import AudioAssetRepository
from .commands import CommandRepository
from .core import SeasonalDatabase
from .publications import PublicationLeaseRepository
from .segments import SegmentRepository

log = logging.getLogger("seasonalweather.database.housekeeping")

# Generated audio prefixes used by SeasonalWeather's render paths.  Files that
# do not match one of these patterns are left alone unless they live in tmp/.
_MAX_MAINTENANCE_RECORDS = 10_000

_GENERATED_AUDIO_GLOBS = (
    "alert_*.wav",
    "api_audio_alert_*.wav",
    "api_text_*.wav",
    "capupdate_*.wav",
    "capvoice_*.wav",
    "cycle_*.wav",
    "cycle_seg*.wav",
    "cycle_time*.wav",
    "ipawsvoice_*.wav",
    "insert_*.wav",
    "nwwsvoice_*.wav",
    "rebcast_*.wav",
)

_ZERO_RETENTION_STATS: dict[str, int] = {
    "artifact_retention_deleted_files": 0,
    "artifact_retention_deleted_bytes": 0,
    "artifact_retention_retired": 0,
    "artifact_retention_blocked": 0,
    "artifact_retention_staging_deleted": 0,
    "artifact_retention_blobs_deleted": 0,
}


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _to_utc_iso(value: dt.datetime) -> str:
    return value.astimezone(dt.UTC).replace(microsecond=0).isoformat()


def _safe_unlink(path: Path) -> bool:
    try:
        path.unlink(missing_ok=True)
        return True
    except Exception:
        log.exception("database housekeeping: failed to delete %s", path)
        return False


class DatabaseHousekeeper:
    def __init__(
        self,
        cfg: Any,
        db: SeasonalDatabase,
        diagnostic_sink: object | None = None,
        publication_probe: Callable[[set[int]], Mapping[str, object] | None] | None = None,
        publication_finished: Callable[[dict[str, object]], None] | None = None,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self._diagnostic_sink = diagnostic_sink
        self._assets = AudioAssetRepository(db)
        self._commands = CommandRepository(db)
        self._segments = SegmentRepository(db)
        self._publications = PublicationLeaseRepository(db)
        self._publication_probe = publication_probe
        self._publication_finished = publication_finished
        self._stop = asyncio.Event()
        artifact_root = str(getattr(cfg.paths, "artifact_dir", "") or "").strip() or cfg.paths.work_dir
        temporary_root = str(getattr(cfg.paths, "temporary_dir", "") or "").strip()
        self._uploads_dir = Path(artifact_root) / "api" / "uploads"
        self._audio_dir = Path(cfg.paths.audio_dir)
        self._tmp_dir = Path(temporary_root) / "seasonalweather" if temporary_root else Path(cfg.paths.work_dir) / "tmp"
        self._maintenance: MaintenanceJobDelegator | None = None
        self._alert_tracker: Any | None = None
        self._retention: Any | None = None

    def bind_maintenance(
        self,
        job_service: object,
        *,
        configuration_generation: int = 0,
        generation_provider: Callable[[], int] | None = None,
        availability_provider: Callable[[], bool] | None = None,
        protocol_limits: ProtocolLimits = DEFAULT_LIMITS,
    ) -> None:
        repository = getattr(job_service, "repository", None)
        payload_max_bytes = getattr(repository, "payload_max_bytes", None)
        self._maintenance = MaintenanceJobDelegator(
            job_service=job_service,
            configuration_generation=configuration_generation,
            generation_provider=generation_provider,
            availability_provider=availability_provider,
            payload_max_bytes=int(payload_max_bytes) if payload_max_bytes is not None else 65_536,
            protocol_limits=protocol_limits,
        )

    def bind_alert_tracker(self, alert_tracker: object) -> None:
        self._alert_tracker = alert_tracker

    def bind_retention(self, retention: object) -> None:
        self._retention = retention

    def _available_maintenance(self) -> MaintenanceJobDelegator | None:
        maintenance = self._maintenance
        if maintenance is None or not maintenance.available():
            return None
        return maintenance

    def stop(self) -> None:
        self._stop.set()

    def _enabled(self) -> bool:
        return bool(getattr(self.cfg.database.housekeeping, "enabled", True))

    def _interval_seconds(self) -> int:
        return max(60, int(getattr(self.cfg.database.housekeeping, "interval_seconds", 900) or 900))

    def _startup_delay_seconds(self) -> int:
        return max(0, int(getattr(self.cfg.database.housekeeping, "startup_delay_seconds", 45) or 45))

    def _audio_asset_grace_seconds(self) -> int:
        return max(60, int(getattr(self.cfg.database.housekeeping, "audio_asset_grace_seconds", 900) or 900))

    def _generated_audio_retention_seconds(self) -> int:
        # This is solely a crash/race grace for files whose durable reference
        # has not appeared yet. Reference reachability, not age, is authority.
        return max(
            60,
            int(getattr(self.cfg.database.housekeeping, "generated_audio_retention_seconds", 300) or 300),
        )

    def _generated_audio_max_bytes(self) -> int:
        return max(0, int(getattr(self.cfg.database.housekeeping, "generated_audio_max_bytes", 1073741824) or 0))

    def _tmp_file_grace_seconds(self) -> int:
        return max(60, int(getattr(self.cfg.database.housekeeping, "tmp_file_grace_seconds", 900) or 900))

    def _api_command_retention_days(self) -> int:
        return max(1, int(getattr(self.cfg.database.housekeeping, "api_command_retention_days", 14) or 14))

    def _wal_checkpoint_enabled(self) -> bool:
        return bool(getattr(self.cfg.database.housekeeping, "wal_checkpoint", True))

    async def run_forever(self) -> None:
        if not self._enabled():
            log.info("Database housekeeping disabled")
            return

        startup_delay = self._startup_delay_seconds()
        if startup_delay > 0:
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=float(startup_delay))
                return
            except TimeoutError:
                pass

        log.info(
            "Database housekeeping enabled (interval=%ss command_retention=%sd asset_grace=%ss generated_audio_retention=%ss generated_audio_max=%s tmp_grace=%ss)",
            self._interval_seconds(),
            self._api_command_retention_days(),
            self._audio_asset_grace_seconds(),
            self._generated_audio_retention_seconds(),
            self._generated_audio_max_bytes(),
            self._tmp_file_grace_seconds(),
        )

        while not self._stop.is_set():
            try:
                publication_snapshot: Mapping[str, object] | None = None
                if self._publication_probe is not None:
                    try:
                        request_ids = self._publications.active_request_ids()
                        publication_snapshot = await asyncio.to_thread(self._publication_probe, request_ids)
                    except Exception:
                        log.exception("database housekeeping: failed to probe Liquidsoap publication")
                cycle_refs = await self._delegate_cycle_reconciliation()
                active_refs = await self._delegate_active_alerts()
                audio_refs = await self._delegate_audio_housekeeping()
                stats = await asyncio.to_thread(
                    self._run_once,
                    publication_snapshot,
                    cycle_refs=cycle_refs,
                    active_refs=active_refs,
                    audio_refs=audio_refs,
                )
                if any(v for v in stats.values()):
                    log.info("Database housekeeping: %s", ", ".join(f"{k}={v}" for k, v in sorted(stats.items()) if v))
                if stats.get("segment_placeholders_marked", 0):
                    self._diagnose(
                        FOUNDATION_CODES["database.reconciliation_required"],
                        "Database reconciliation marked missing segment artifacts as placeholders.",
                    )
            except Exception as exc:
                log.exception("Database housekeeping: pass failed")
                self._diagnose(
                    FOUNDATION_CODES["database.operation_failed"],
                    "Database housekeeping failed within the bounded maintenance pass.",
                    exc,
                )

            try:
                await asyncio.wait_for(self._stop.wait(), timeout=float(self._interval_seconds()))
                break
            except TimeoutError:
                continue

    def _diagnose(self, code: str, message: str, exception: BaseException | None = None) -> None:
        sink = self._diagnostic_sink
        emit = getattr(sink, "emit", None)
        if not callable(emit):
            return
        emit(
            code,
            component="database-housekeeping",
            message=message,
            operational_effect="Database maintenance is degraded; canonical state remains controller-owned.",
            recovery_action="Inspect the bounded database failure and allow the next maintenance pass to retry.",
            exception=exception,
            source_id="sqlite",
        )

    def run_once(self) -> dict[str, int]:
        publication_snapshot = (
            self._publication_probe(self._publications.active_request_ids())
            if self._publication_probe is not None
            else None
        )
        return self._run_once(publication_snapshot)

    async def _delegate_cycle_reconciliation(self) -> set[str] | None:
        maintenance = self._available_maintenance()
        if maintenance is None:
            return None
        try:
            entries = self._segments.load_entries()[:_MAX_MAINTENANCE_RECORDS]
            records = [
                {
                    "record_ref": str(entry.get("segment_key") or entry.get("key") or "segment_unknown"),
                    "changed": not bool(entry.get("is_placeholder", False))
                    and (
                        not str(entry.get("audio_path") or "").strip()
                        or not Path(str(entry.get("audio_path"))).exists()
                    ),
                }
                for entry in entries
            ]
            result = await maintenance.reconcile(target=ReconcileTarget.CYCLE_SEGMENTS, records=records)
            return set(result.changed_refs) if result is not None else set()
        except Exception:
            log.exception("database housekeeping: cycle maintenance delegation failed; using local reconciliation")
            return None

    async def _delegate_active_alerts(self) -> set[str] | None:
        maintenance = self._available_maintenance()
        if maintenance is None or self._alert_tracker is None:
            return None
        now = _utc_now()
        alert_ids = self._alert_tracker.expired_ids(now)[:_MAX_MAINTENANCE_RECORDS]
        records = [{"record_ref": self._opaque_ref("alert", alert_id), "changed": True} for alert_id in alert_ids]
        try:
            result = await maintenance.reconcile(target=ReconcileTarget.ACTIVE_ALERTS, records=records)
            return set(result.changed_refs) if result is not None else set()
        except Exception:
            log.exception("database housekeeping: active-alert maintenance delegation failed; using local purge")
            return None

    async def _delegate_audio_housekeeping(self) -> set[str] | None:
        maintenance = self._available_maintenance()
        if maintenance is None:
            return None
        try:
            now = _utc_now()
            candidates = self._generated_audio_housekeeping_candidates(now)[:_MAX_MAINTENANCE_RECORDS]
            records = [{"record_ref": self._opaque_ref("audio", str(path)), "changed": True} for path in candidates]
            result = await maintenance.reconcile(target=ReconcileTarget.AUDIO_HOUSEKEEPING, records=records)
            return set(result.changed_refs) if result is not None else set()
        except Exception:
            log.exception("database housekeeping: audio maintenance delegation failed; using local cleanup")
            return None

    @staticmethod
    def _opaque_ref(namespace: str, value: str) -> str:
        return f"{namespace}_{hashlib.sha256(value.encode()).hexdigest()[:32]}"

    def _run_once(
        self,
        publication_snapshot: Mapping[str, object] | None,
        *,
        cycle_refs: set[str] | None = None,
        active_refs: set[str] | None = None,
        audio_refs: set[str] | None = None,
    ) -> dict[str, int]:
        now = _utc_now()
        stats: dict[str, int] = {}
        stats["publications_reconciled"] = self._reconcile_publications(now, publication_snapshot)
        stats["api_commands_pruned"] = self._prune_api_commands(now)
        asset_stats = self._prune_audio_assets(now)
        stats.update(asset_stats)
        if active_refs is not None and self._alert_tracker is not None:
            alert_ids = self._alert_ids_for_refs(active_refs, now)
            stats["active_alerts_purged"] = self._alert_tracker.purge_expired(now, alert_ids=alert_ids)
        generated_stats = self._cleanup_generated_audio(now, allowed_refs=audio_refs)
        stats.update(generated_stats)
        stats.update(self._run_artifact_retention(now))
        stats["tmp_files_deleted"] = self._cleanup_tmp_directory(now)
        stats["segment_placeholders_marked"] = self._reconcile_segments(allowed_refs=cycle_refs)
        if self._wal_checkpoint_enabled():
            stats["wal_checkpointed"] = self._wal_checkpoint()
        return stats

    def _run_artifact_retention(self, now: dt.datetime) -> dict[str, int]:
        retention = self._retention
        if retention is None:
            return dict(_ZERO_RETENTION_STATS)
        try:
            active_root = self._path_key(Path(retention.paths.active))
            protected = {key for key in self._protected_audio_paths(now) if key.startswith(active_root + "/")}
        except Exception:
            # A partial reference inventory is not deletion authority.
            log.exception("database housekeeping: failed to load protected artifact paths")
            return dict(_ZERO_RETENTION_STATS)
        try:
            return dict(retention.run(protected_paths=protected))
        except Exception:
            log.exception("database housekeeping: worker artifact retention pass failed")
            return dict(_ZERO_RETENTION_STATS)

    def _reconcile_publications(self, now: dt.datetime, publication_snapshot: Mapping[str, object] | None) -> int:
        if publication_snapshot is None:
            return 0
        try:
            updated_at = _to_utc_iso(now)
            reconciled = 0
            last_publication = str(publication_snapshot.get("last") or "").strip()
            if last_publication:
                observed = self._publications.reconcile_output(last_publication, updated_at)
                if self._publication_finished is not None:
                    for item in observed:
                        self._publication_finished(item)
                reconciled += len(observed)
            prior_epoch = self._publications.runtime_epoch()
            current_epoch = str(publication_snapshot.get("epoch") or "").strip()
            inventory_reconciled = self._publications.reconcile_inventory(publication_snapshot, updated_at)
            self._diagnose_publication_restart(prior_epoch, current_epoch)
            return reconciled + inventory_reconciled
        except Exception:
            log.exception("database housekeeping: failed to reconcile Liquidsoap publication")
            return 0

    def _diagnose_publication_restart(self, prior_epoch: str | None, current_epoch: str) -> None:
        if prior_epoch and current_epoch and prior_epoch != current_epoch:
            self._diagnose(
                FOUNDATION_CODES["liquidsoap.publication_reconciliation"],
                "Liquidsoap restarted; active publication leases were retained as unknown for reconciliation.",
            )

    def _prune_api_commands(self, now: dt.datetime) -> int:
        cutoff = _to_utc_iso(now - dt.timedelta(days=self._api_command_retention_days()))
        return self._commands.prune_terminal_before(cutoff)

    def _prune_audio_assets(self, now: dt.datetime) -> dict[str, int]:
        expired = self._assets.list_expired_assets(_to_utc_iso(now))
        removed_rows = 0
        removed_files = 0
        expired_ids: list[str] = []
        for item in expired:
            asset_id = str(item.get("asset_id") or "").strip()
            if asset_id:
                expired_ids.append(asset_id)
            wav_path = str(item.get("wav_path") or "").strip()
            if wav_path:
                removed_files += 1 if _safe_unlink(Path(wav_path)) else 0
            if asset_id:
                removed_files += 1 if _safe_unlink(self._uploads_dir / f"{asset_id}.json") else 0
        if expired_ids:
            removed_rows = self._assets.delete_assets(expired_ids)

        dir_stats = self._cleanup_upload_directory(now)
        return {
            "audio_assets_pruned": removed_rows,
            "upload_files_deleted": removed_files + dir_stats,
        }

    def _cleanup_upload_directory(self, now: dt.datetime) -> int:
        if not self._uploads_dir.exists():
            return 0
        grace_cutoff = now - dt.timedelta(seconds=self._audio_asset_grace_seconds())
        grace_ts = grace_cutoff.timestamp()
        live_assets = self._assets.list_live_assets(_to_utc_iso(now))
        keep_wavs = {str(item.get("wav_path") or "") for item in live_assets if str(item.get("wav_path") or "").strip()}

        deleted = 0

        for meta_path in sorted(self._uploads_dir.glob("aud_*.json")):
            if meta_path.stat().st_mtime <= grace_ts:
                deleted += 1 if _safe_unlink(meta_path) else 0

        for wav_path in sorted(self._uploads_dir.glob("aud_*.wav")):
            if str(wav_path) in keep_wavs:
                continue
            if wav_path.stat().st_mtime <= grace_ts:
                deleted += 1 if _safe_unlink(wav_path) else 0

        for tmp_path in sorted(self._uploads_dir.glob("aud_*.upload.wav")):
            if tmp_path.stat().st_mtime <= grace_ts:
                deleted += 1 if _safe_unlink(tmp_path) else 0
        return deleted

    def _generated_audio_housekeeping_candidates(self, now: dt.datetime) -> list[Path]:
        if not self._audio_dir.exists():
            return []
        try:
            keep_paths = self._protected_audio_paths(now)
        except Exception:
            log.exception("database housekeeping: failed to load protected audio paths")
            return []
        cutoff_ts = (now - dt.timedelta(seconds=self._generated_audio_retention_seconds())).timestamp()
        candidates: list[Path] = []
        for path in self._generated_audio_candidates():
            if self._path_key(path) in keep_paths:
                continue
            try:
                if path.stat().st_mtime <= cutoff_ts:
                    candidates.append(path)
            except (FileNotFoundError, OSError):
                continue
        return candidates

    def _audio_candidate_allowed(self, wav_path: Path, allowed_refs: set[str] | None) -> bool:
        return allowed_refs is None or self._opaque_ref("audio", str(wav_path)) in allowed_refs

    def _cleanup_generated_audio(
        self,
        now: dt.datetime,
        *,
        allowed_refs: set[str] | None = None,
    ) -> dict[str, int]:
        if not self._audio_dir.exists():
            return {"generated_audio_deleted": 0, "generated_audio_bytes_deleted": 0}

        try:
            keep_paths = self._protected_audio_paths(now)
        except Exception:
            # A partial reference inventory is not deletion authority.  Leave
            # every candidate in place and retry on the next maintenance pass.
            log.exception("database housekeeping: failed to load protected audio paths")
            return {"generated_audio_deleted": 0, "generated_audio_bytes_deleted": 0}
        cutoff_ts = (now - dt.timedelta(seconds=self._generated_audio_retention_seconds())).timestamp()
        candidates = self._generated_audio_candidates()

        deleted = 0
        bytes_deleted = 0
        for wav_path in candidates:
            keep_key = self._path_key(wav_path)
            if keep_key in keep_paths:
                continue
            try:
                st = wav_path.stat()
            except FileNotFoundError:
                continue
            except Exception:
                log.exception("database housekeeping: failed to stat generated audio %s", wav_path)
                continue
            size = int(st.st_size)
            if st.st_mtime <= cutoff_ts and self._audio_candidate_allowed(wav_path, allowed_refs):
                if _safe_unlink(wav_path):
                    deleted += 1
                    bytes_deleted += size
                continue

        return {
            "generated_audio_deleted": deleted,
            "generated_audio_bytes_deleted": bytes_deleted,
        }

    def _cleanup_tmp_directory(self, now: dt.datetime) -> int:
        if not self._tmp_dir.exists():
            return 0
        cutoff_ts = (now - dt.timedelta(seconds=self._tmp_file_grace_seconds())).timestamp()
        deleted = 0
        for path in sorted(self._tmp_dir.rglob("*"), reverse=True):
            try:
                if path.is_dir():
                    # Only remove empty directories after their contents have been handled.
                    try:
                        path.rmdir()
                        deleted += 1
                    except OSError:
                        pass
                    continue
                if path.stat().st_mtime <= cutoff_ts:
                    deleted += 1 if _safe_unlink(path) else 0
            except FileNotFoundError:
                continue
            except Exception:
                log.exception("database housekeeping: failed to clean tmp path %s", path)
        return deleted

    def _generated_audio_candidates(self) -> list[Path]:
        candidates: dict[str, Path] = {}
        for pattern in _GENERATED_AUDIO_GLOBS:
            for path in self._audio_dir.glob(pattern):
                if path.is_file():
                    candidates[self._path_key(path)] = path
        return sorted(candidates.values(), key=lambda p: str(p))

    def _protected_audio_paths(self, now: dt.datetime) -> set[str]:
        keep: set[str] = set()
        now_iso = _to_utc_iso(now)

        publication_paths = self._publications.protected_paths(
            now=now_iso,
            grace_cutoff=_to_utc_iso(now - dt.timedelta(seconds=self._generated_audio_retention_seconds())),
        )
        for path in publication_paths:
            self._add_audio_path(keep, path)

        for item in self._segments.load_entries():
            self._add_audio_path(keep, item.get("audio_path"))

        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT audio_path FROM active_alerts WHERE audio_path IS NOT NULL AND expires_at >= ?",
                (now_iso,),
            ).fetchall()
            for row in rows:
                self._add_audio_path(keep, row["audio_path"])

            feed_rows = conn.execute(
                "SELECT payload_json FROM station_feed_alerts WHERE expires_at >= ?",
                (now_iso,),
            ).fetchall()
            for row in feed_rows:
                self._add_station_feed_audio_paths(keep, str(row["payload_json"] or "{}"))

            insert_rows = conn.execute(
                """
                SELECT audio_path FROM cycle_inserts
                WHERE audio_path IS NOT NULL
                  AND status = 'active'
                  AND expires_at >= ?
                """,
                (now_iso,),
            ).fetchall()
            for row in insert_rows:
                self._add_audio_path(keep, row["audio_path"])

        for item in self._assets.list_live_assets(now_iso):
            self._add_audio_path(keep, item.get("wav_path"))

        return keep

    def _add_station_feed_audio_paths(self, keep: set[str], payload_json: str) -> None:
        try:
            payload = json.loads(payload_json)
        except Exception:
            return
        if not isinstance(payload, dict):
            return
        links = payload.get("links")
        if isinstance(links, dict):
            self._add_audio_path(keep, links.get("wav"))
            self._add_audio_path(keep, links.get("audio"))
        self._add_audio_path(keep, payload.get("audio_path"))

    def _add_audio_path(self, keep: set[str], raw_path: Any) -> None:
        raw = str(raw_path or "").strip()
        if not raw:
            return
        path = Path(raw)
        if not path.is_absolute():
            path = self._audio_dir / path
        keep.add(self._path_key(path))

    @staticmethod
    def _path_key(path: Path) -> str:
        return str(path.expanduser().absolute())

    @staticmethod
    def _reconcile_segment_entry(entry: dict[str, Any]) -> bool:
        audio_path = str(entry.get("audio_path") or "").strip()
        needs_placeholder = (not audio_path or not Path(audio_path).exists()) and not bool(
            entry.get("is_placeholder", False)
        )
        if not needs_placeholder:
            return False
        entry["is_placeholder"] = True
        entry["duration_s"] = 0.0
        entry["last_updated_ts"] = 0.0
        return True

    def _reconcile_segments(self, *, allowed_refs: set[str] | None = None) -> int:
        entries = self._segments.load_entries()
        changed = 0
        for entry in entries:
            entry_ref = str(entry.get("segment_key") or entry.get("key") or "segment_unknown")
            if allowed_refs is None or entry_ref in allowed_refs:
                changed += int(self._reconcile_segment_entry(entry))
        if changed:
            self._segments.replace_entries(entries)
        return changed

    def _alert_ids_for_refs(self, refs: set[str], now: dt.datetime) -> list[str]:
        if not refs or self._alert_tracker is None:
            return []
        return [
            alert_id for alert_id in self._alert_tracker.expired_ids(now) if self._opaque_ref("alert", alert_id) in refs
        ]

    def _wal_checkpoint(self) -> int:
        try:
            with self.db.connect() as conn:
                conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
            return 1
        except Exception:
            log.exception("Database housekeeping: WAL checkpoint failed")
            return 0
