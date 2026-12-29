from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import final

import pytest

from seasonalweather.broadcast.segment_store import SegmentCommitAmbiguousError, SegmentCommitResult, SegmentStore
from seasonalweather.database.core import SeasonalDatabase
from seasonalweather.database.segments import SegmentRepository
from seasonalweather.tts.audio import write_silence_wav


@final
class _SilentSynthesis:
    configuration_generation: int = 0

    def availability(self) -> tuple[bool, str]:
        return True, "available"

    async def synthesize(self, text: str, output_path: Path, **_options: object) -> None:
        assert text
        await asyncio.to_thread(write_silence_wav, output_path, 0.05, 8000)


def test_cancelled_commit_finishes_off_loop_without_exposing_provisional_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = SeasonalDatabase(path=str(tmp_path / "segments.sqlite3"))
    store = SegmentStore(tmp_path / "work", tmp_path / "audio", database=database)
    write_silence_wav(store.audio_path_for("obs"), 0.05, 8000)
    release_persist = threading.Event()
    publication_lock = threading.RLock()
    persist = SegmentRepository.replace_entries

    async def scenario() -> None:
        audio_path = store.audio_path_for("obs")
        await store.update("obs", "Observations", "old", audio_path, 0.05, 60)
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()
        persist_entered = asyncio.Event()
        committed: list[SegmentCommitResult] = []

        def fence() -> None:
            assert threading.get_ident() != loop_thread
            assert publication_lock.acquire(blocking=False)

        def persist_blocked(repository: SegmentRepository, entries: Iterable[Mapping[str, object]]) -> None:
            assert threading.get_ident() != loop_thread
            _ = loop.call_soon_threadsafe(persist_entered.set)
            assert release_persist.wait(5)
            persist(repository, entries)

        def finish(result: SegmentCommitResult) -> None:
            publication_lock.release()
            committed.append(result)

        monkeypatch.setattr(SegmentRepository, "replace_entries", persist_blocked)
        refresh = asyncio.create_task(
            store.synth_and_update(
                _SilentSynthesis(),
                key="obs",
                title="Observations",
                text="new",
                refresh_interval_s=60,
                sample_rate=8000,
                publication_fence=fence,
                publication_committed=finish,
                publication_aborted=publication_lock.release,
            )
        )
        try:
            _ = await asyncio.wait_for(persist_entered.wait(), timeout=5)
            visible = store.get("obs")
            assert visible is not None and visible.text == "old"
            assert store.is_ready("obs")
            assert not publication_lock.acquire(blocking=False)
            for _ in range(2):
                assert refresh.cancel()
                await asyncio.sleep(0)
                assert not refresh.done()
        finally:
            release_persist.set()
        with pytest.raises(asyncio.CancelledError):
            _ = await refresh

        assert len(committed) == 1 and committed[0].entry is store.get("obs")
        assert committed[0].entry.text == "new"
        assert publication_lock.acquire(blocking=False)
        publication_lock.release()
        assert not list(audio_path.parent.glob(".segment-*"))

    asyncio.run(scenario())
    reopened = SegmentStore(tmp_path / "work", tmp_path / "audio", database=database)
    assert reopened.load() == 1
    entry = reopened.get("obs")
    assert entry is not None and entry.text == "new"


def test_ambiguous_commit_releases_gate_on_its_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = SegmentStore(tmp_path / "work", tmp_path / "audio")
    publication_lock = threading.RLock()
    aborted = threading.Event()

    def fence() -> None:
        assert publication_lock.acquire(blocking=False)

    def fail_to_mark_publication(**_kwargs: object) -> None:
        raise OSError("publication witness unavailable")

    def abort() -> None:
        publication_lock.release()
        aborted.set()

    monkeypatch.setattr(store, "_mark_publication_won", fail_to_mark_publication)

    async def scenario() -> None:
        with pytest.raises(SegmentCommitAmbiguousError):
            _ = await store.synth_and_update(
                _SilentSynthesis(),
                key="obs",
                title="Observations",
                text="new",
                refresh_interval_s=60,
                sample_rate=8000,
                publication_fence=fence,
                publication_aborted=abort,
            )
        assert aborted.is_set()
        assert publication_lock.acquire(blocking=False)
        publication_lock.release()
        entry = store.get("obs")
        assert entry is not None and entry.text == "new"
        assert store.is_ready("obs")

    asyncio.run(scenario())
