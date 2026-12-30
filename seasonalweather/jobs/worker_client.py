"""Controller client for worker-owned artifact jobs.

This module deliberately contains no synthesis implementation.  It persists a
bounded opaque input reference, admits a durable job, and waits for the
controller's already-authoritative artifact/result commitment path.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import os
import shutil
import stat
import tempfile
import uuid
import wave
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Protocol

from ..artifacts.copy_claims import CopyClaimRegistry
from ..observability.metrics import MetricsRegistry
from ..observability.tts_metrics import TtsMetricsCollector
from .policies import JobType


class WorkerJobUnavailable(RuntimeError):
    """Raised when worker-owned execution cannot be admitted or committed."""


class SynthesisClient(Protocol):
    """Minimal synthesis port used by controller-owned audio assembly."""

    configuration_generation: int

    def availability(self) -> tuple[bool, str]: ...

    async def synthesize(
        self,
        text: str,
        output_path: Path,
        *,
        purpose: str = "routine",
        deadline_at: dt.datetime | None = None,
        cancellation: asyncio.Event | None = None,
        source_identity: str | None = None,
        event_identity: str | None = None,
        content_identity: str | None = None,
        markup_mode: str = "plain",
    ) -> None: ...


@dataclass(frozen=True)
class WorkerSynthesisConfiguration:
    engine: str
    voice: str
    rate_wpm: int
    volume: float
    sample_rate: int
    generated_max_duration_seconds: float = 900.0
    text_overrides: tuple[dict[str, Any], ...] = ()
    voicetext_paul: dict[str, Any] | None = None
    data_base: str = ""

    @classmethod
    def from_configuration(cls, configuration: Any) -> WorkerSynthesisConfiguration:
        tts = configuration.tts
        local = tts.local
        vtp = getattr(tts, "voicetext_paul", None)
        return cls(
            engine=str(local.engine),
            # Serialize the selected local profile, not a backend-specific
            # compatibility alias.  The worker reconstructs LocalEngineOptions
            # from this descriptor and must receive the voice paired with the
            # selected local engine.
            voice=str(local.voice),
            rate_wpm=int(local.rate_wpm),
            volume=float(tts.volume),
            sample_rate=int(configuration.audio.sample_rate),
            generated_max_duration_seconds=float(getattr(configuration.audio, "generated_max_duration_seconds", 900.0)),
            text_overrides=tuple(dict(item) for item in (tts.text_overrides or ())),
            voicetext_paul=(
                {
                    name: getattr(vtp, name)
                    for name in (
                        "run_as",
                        "retries",
                        "retry_sleep_ms",
                        "reset_every",
                        "kill_before",
                        "vtml_lexicon",
                        "alias_overrides",
                        "phoneme_overrides_x_cmu",
                    )
                    if hasattr(vtp, name)
                }
                if vtp is not None
                else None
            ),
            # The controller's state path is not mounted in workers. Local
            # engines resolve their own image/volume-local runtime roots.
            data_base="",
        )


class WorkerInputStore:
    """Persistent controller-written input descriptors for shared staging."""

    def __init__(self, root: Path, *, maximum_bytes: int = 131_072) -> None:
        self.root = Path(root)
        self.maximum_bytes = int(maximum_bytes)

    def put(
        self,
        *,
        text: str,
        configuration: WorkerSynthesisConfiguration,
        markup_mode: str = "plain",
        revision: str | None = None,
    ) -> tuple[str, str]:
        if not text or len(text.encode("utf-8")) > self.maximum_bytes // 2:
            raise ValueError("worker synthesis input is empty or overlong")
        self.root.mkdir(mode=0o750, parents=True, exist_ok=True)
        descriptor = {
            "schema_version": 1,
            "text": text,
            "markup_mode": markup_mode,
            "engine": configuration.engine,
            "voice": configuration.voice,
            "rate_wpm": configuration.rate_wpm,
            "volume": configuration.volume,
            "sample_rate": configuration.sample_rate,
            "generated_max_duration_seconds": configuration.generated_max_duration_seconds,
            "text_overrides": list(configuration.text_overrides),
            "voicetext_paul": configuration.voicetext_paul,
            "data_base": configuration.data_base,
        }
        content_ref, profile_ref = _descriptor_references(descriptor, revision)
        descriptor.update(content_ref=content_ref, voice_profile_ref=profile_ref)
        encoded = json.dumps(descriptor, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        if len(encoded) > self.maximum_bytes:
            raise ValueError("worker synthesis descriptor exceeds configured bounds")
        destination = self.root / f"{content_ref}.json"
        fd, temporary_name = tempfile.mkstemp(prefix=".input-", dir=self.root)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o640)
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
        return content_ref, profile_ref

    def read(self, content_ref: str) -> dict[str, Any]:
        if not content_ref.startswith("content_") or not content_ref.replace("_", "").isalnum():
            raise ValueError("worker input reference is invalid")
        path = self.root / f"{content_ref}.json"
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise WorkerJobUnavailable("worker synthesis input is unavailable") from exc
        if len(raw) > self.maximum_bytes:
            raise ValueError("worker synthesis descriptor exceeds configured bounds")
        value = json.loads(raw)
        if not isinstance(value, dict) or value.get("content_ref") != content_ref:
            raise ValueError("worker synthesis descriptor identity is invalid")
        return value


def _descriptor_references(descriptor: dict[str, Any], revision: str | None) -> tuple[str, str]:
    if revision is None:
        return f"content_{uuid.uuid4().hex[:20]}", f"profile_{uuid.uuid4().hex[:20]}"
    serialized = json.dumps([revision, descriptor], sort_keys=True, separators=(",", ":"))
    identifier = hashlib.sha256(serialized.encode()).hexdigest()[:32]
    return f"content_{identifier}", f"profile_{identifier}"


class WorkerSynthesisClient:
    """Admit TTS work and return only controller-accepted worker artifacts."""

    def __init__(
        self,
        *,
        configuration: Any,
        input_root: Path,
        configuration_generation: int = 0,
        metrics: MetricsRegistry | None = None,
    ) -> None:
        self.configuration = configuration
        self.configuration_generation = int(configuration_generation)
        self.input_store = WorkerInputStore(input_root)
        self._job_service: Any | None = None
        self._repository: Any | None = None
        self._active_root: Path | None = None
        self._copy_claims: CopyClaimRegistry | None = None
        self._bound = False
        self._tts_metrics = TtsMetricsCollector(metrics) if metrics is not None else None

    def bind(
        self,
        *,
        job_service: Any,
        repository: Any,
        active_root: Path,
        configuration_generation: int | None = None,
        copy_claims: CopyClaimRegistry | None = None,
    ) -> None:
        self._job_service = job_service
        self._repository = repository
        self._active_root = Path(active_root)
        self._copy_claims = copy_claims
        if configuration_generation is not None:
            self.configuration_generation = int(configuration_generation)
        self._bound = True

    def reconfigure(self, configuration: Any) -> None:
        self.configuration = configuration

    def availability(self) -> tuple[bool, str]:
        if not self._bound or self._job_service is None or self._repository is None or self._active_root is None:
            return False, "worker_job_client_unavailable"
        return True, "worker_execution_required"

    async def synthesize(
        self,
        text: str,
        output_path: Path,
        *,
        purpose: str = "routine",
        deadline_at: dt.datetime | None = None,
        cancellation: asyncio.Event | None = None,
        source_identity: str | None = None,
        event_identity: str | None = None,
        content_identity: str | None = None,
        markup_mode: str = "plain",
    ) -> None:
        self._require_binding()
        if purpose not in {"routine", "alert", "administrative"}:
            raise ValueError("unsupported worker synthesis purpose")
        if purpose == "administrative":
            purpose = "routine"
        configuration = WorkerSynthesisConfiguration.from_configuration(self.configuration)
        now = dt.datetime.now(dt.UTC)
        deadline = deadline_at or (now + dt.timedelta(seconds=180 if purpose == "routine" else 90))
        telemetry_request = self._telemetry_request(
            text=text,
            purpose=purpose,
            deadline_at=deadline,
            content_identity=content_identity,
            configuration=configuration,
        )
        self._observe_worker_request(telemetry_request)
        started = asyncio.get_running_loop().time()
        try:
            if markup_mode not in {"plain", "ssml", "engine"}:
                raise ValueError("unsupported synthesis markup mode")
            revision = event_identity if source_identity == "alert_delivery" else None
            content_ref, profile_ref = self.input_store.put(
                text=text,
                configuration=configuration,
                markup_mode=markup_mode,
                revision=revision,
            )
            generation = self.configuration_generation
            job_type, payload, dedupe_key = self._job_request(
                purpose=purpose,
                content_ref=content_ref,
                profile_ref=profile_ref,
                engine=configuration.engine,
                voice=configuration.voice,
                generation=generation,
                source_identity=source_identity,
                event_identity=event_identity,
                content_identity=content_identity,
            )
            job_id = await self._admit_synthesis(job_type, payload, deadline, dedupe_key, generation, revision)
            if self._copy_claims is not None:
                self._copy_claims.begin(job_id, output_path)
            try:
                await self._wait_for_result(
                    job_id=job_id,
                    output_path=output_path,
                    deadline=deadline,
                    cancellation=cancellation,
                )
            finally:
                if self._copy_claims is not None:
                    self._copy_claims.complete(job_id)
        except BaseException:
            self._observe_worker_exception(
                telemetry_request,
                latency_seconds=max(0.0, asyncio.get_running_loop().time() - started),
            )
            raise
        self._observe_worker_result(
            telemetry_request,
            output_path,
            latency_seconds=max(0.0, asyncio.get_running_loop().time() - started),
        )

    def _require_binding(self) -> None:
        if self._job_service is None or self._repository is None or self._active_root is None:
            raise WorkerJobUnavailable("worker job service is not bound")

    async def _admit_synthesis(
        self,
        job_type: JobType,
        payload: dict[str, Any],
        deadline: dt.datetime,
        dedupe_key: str,
        generation: int,
        revision: str | None,
    ) -> str:
        repository, job_service = self._repository, self._job_service
        if repository is None or job_service is None:
            raise WorkerJobUnavailable("worker job service is not bound")
        if revision is not None:
            committed = await asyncio.to_thread(repository.find_committed_synthesis, job_type, dedupe_key, generation)
            if committed is not None and await self._committed_source_usable(committed):
                return str(committed.job_id)
        admission = await asyncio.to_thread(
            job_service.admit,
            job_type=job_type,
            payload=payload,
            deadline_at=deadline,
            dedupe_key=dedupe_key,
            config_generation=generation,
        )
        return str(admission.job.job_id)

    async def _committed_source_usable(self, committed: Any) -> bool:
        """Replay is only usable when a committed receipt still has its bytes.

        A job can be ``succeeded`` while its active WAV was evicted (e.g.
        retention unlinked before retiring, or a non-retirement deletion).
        Returning such a job would resolve a retry to the same missing WAV,
        so fall through to fresh admission instead.
        """
        repository, active_root = self._repository, self._active_root
        if repository is None or active_root is None:
            return False
        receipt = await asyncio.to_thread(
            repository.artifact_receipt, committed.job_id, str(committed.attempt_id or "")
        )
        if receipt is None or receipt.disposition != "committed":
            return False
        source = active_root / receipt.target_key
        try:
            metadata = source.stat(follow_symlinks=False)
        except OSError:
            return False
        return stat.S_ISREG(metadata.st_mode)

    def _observe_worker_request(self, request: Any) -> None:
        if self._tts_metrics is not None:
            _ = self._tts_metrics.observe_request(request)

    def _observe_worker_exception(self, request: Any, *, latency_seconds: float) -> None:
        if self._tts_metrics is not None:
            self._tts_metrics.observe_exception(request, latency_seconds=latency_seconds)

    def _observe_worker_result(self, request: Any, output_path: Path, *, latency_seconds: float) -> None:
        if self._tts_metrics is not None:
            self._tts_metrics.observe_result(
                request,
                self._telemetry_result(output_path),
                latency_seconds=latency_seconds,
            )

    @staticmethod
    def _telemetry_request(
        *,
        text: str,
        purpose: str,
        deadline_at: dt.datetime,
        content_identity: str | None,
        configuration: WorkerSynthesisConfiguration,
    ) -> Any:
        del text
        return SimpleNamespace(
            backend=SimpleNamespace(value="local"),
            purpose=SimpleNamespace(value=purpose),
            deadline_at=deadline_at,
            content_identity=content_identity,
            local=SimpleNamespace(engine=configuration.engine, voice=configuration.voice),
            backend_profile_identity=None,
        )

    @staticmethod
    def _telemetry_result(output_path: Path) -> Any:
        size = output_path.stat().st_size
        duration = 0.0
        try:
            with wave.open(str(output_path), "rb") as handle:
                frame_rate = handle.getframerate()
                duration = handle.getnframes() / frame_rate if frame_rate else 0.0
        except (OSError, wave.Error):
            pass
        return SimpleNamespace(
            disposition=SimpleNamespace(value="succeeded"),
            engine=None,
            artifact=SimpleNamespace(size_bytes=size, duration_seconds=duration),
            failure=None,
            fallback=None,
        )

    @staticmethod
    def _job_request(
        *,
        purpose: str,
        content_ref: str,
        profile_ref: str,
        engine: str,
        voice: str,
        generation: int,
        source_identity: str | None,
        event_identity: str | None,
        content_identity: str | None,
    ) -> tuple[JobType, dict[str, Any], str]:
        if purpose == "alert":
            payload = {
                "source_identity": source_identity or "source_controller",
                "event_identity": event_identity or f"event_{content_ref}",
                "content_identity": content_identity or content_ref,
                "content_ref": content_ref,
                "engine": engine,
                "voice": voice,
                "mode": "full",
                "config_generation": generation,
            }
            dedupe_key = f"alert:{payload['source_identity']}:{payload['event_identity']}:{payload['content_identity']}"
            return JobType.ALERT_ARTIFACT_GENERATE, payload, dedupe_key
        payload = {
            "content_ref": content_ref,
            "voice_profile_ref": profile_ref,
            "engine": engine,
            "voice": voice,
            "output_format": "wav",
            "config_generation": generation,
        }
        return JobType.TTS_SYNTHESIZE, payload, f"tts:{content_ref}:{profile_ref}"

    async def _wait_for_result(
        self,
        *,
        job_id: str,
        output_path: Path,
        deadline: dt.datetime,
        cancellation: asyncio.Event | None,
    ) -> None:
        job_service = self._job_service
        repository = self._repository
        if job_service is None or repository is None:
            raise WorkerJobUnavailable("worker job service is not bound")
        while True:
            await self._cancel_if_requested(job_service, job_id, cancellation)
            job = await asyncio.to_thread(repository.get, job_id)
            if job is None:
                raise WorkerJobUnavailable("admitted worker job disappeared")
            if job.status.value == "succeeded":
                await self._copy_committed_artifact(job, output_path)
                return
            if job.status.value in {"failed", "cancelled", "expired", "superseded"}:
                if job.error is None:
                    reason = job.status.value
                else:
                    detail = " ".join(str(job.error.message).split())[:160]
                    reason = f"{job.error.code}: {detail}" if detail else job.error.code
                raise WorkerJobUnavailable(f"worker synthesis did not complete: {reason}")
            if dt.datetime.now(dt.UTC) >= deadline:
                await asyncio.to_thread(job_service.reconcile)
                raise WorkerJobUnavailable("worker synthesis deadline expired")
            await asyncio.sleep(0.05)

    @staticmethod
    async def _cancel_if_requested(job_service: Any, job_id: str, cancellation: asyncio.Event | None) -> None:
        if cancellation is None or not cancellation.is_set():
            return
        await asyncio.to_thread(
            job_service.repository.request_cancellation,
            job_id,
            at=dt.datetime.now(dt.UTC),
        )
        raise WorkerJobUnavailable("worker synthesis was cancelled")

    async def _copy_committed_artifact(self, job: Any, output_path: Path) -> None:
        # Regeneration contract: retention may retire a committed artifact
        # receipt after the grace window. Retired receipts are excluded by
        # find_committed_synthesis, so replay regenerates via fresh admission
        # instead of copying evicted bytes. Historical receipts remain
        # meaningful for provenance.
        attempt_id = str(job.attempt_id or "")
        repository = self._repository
        if repository is None or self._active_root is None:
            raise WorkerJobUnavailable("worker repository is not bound")
        receipt = await asyncio.to_thread(repository.artifact_receipt, job.job_id, attempt_id)
        if receipt is None or receipt.disposition != "committed":
            raise WorkerJobUnavailable("worker result lacks a committed artifact receipt")
        source = self._active_root / receipt.target_key
        output_path = Path(output_path)
        output_path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
        temporary = output_path.with_name(f".{output_path.name}.{uuid.uuid4().hex}.tmp")
        try:
            await asyncio.to_thread(shutil.copyfile, source, temporary)
            await asyncio.to_thread(os.replace, temporary, output_path)
        finally:
            temporary.unlink(missing_ok=True)
