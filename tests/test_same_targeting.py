from __future__ import annotations

import asyncio
import shutil
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from seasonalweather.config import load_config
from seasonalweather.same import targeting


def test_zonecounty_backup_offloads_copy_before_replacement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ICECAST_SOURCE_PASSWORD", "test-source")
    monkeypatch.setenv("NWWS_JID", "changeme@nwws-oi.weather.gov")
    monkeypatch.setenv("NWWS_PASSWORD", "CHANGEME")
    cfg = load_config("config/config.yaml")
    url = "https://www.weather.gov/zonecounty.dbx"
    cfg = replace(
        cfg,
        paths=replace(cfg.paths, cache_dir=str(tmp_path)),
        zonecounty=replace(cfg.zonecounty, enabled=True, dbx_url=url),
    )
    resolver = targeting.SameTargetResolver(cfg=cfg, local_tz=ZoneInfo("UTC"), same_fips_allow_set=set())
    dbx_path = tmp_path / "zonecounty.dbx"
    incoming = b"new zone data\n" * 100
    _ = dbx_path.write_bytes(b"old zone data")
    loop_thread = threading.get_ident()

    def copy_backup(source: Path, dest: Path) -> None:
        assert threading.get_ident() != loop_thread
        assert source.read_bytes() == b"old zone data"
        _ = shutil.copy2(source, dest)

    async def get(candidate_url: str) -> SimpleNamespace:
        assert candidate_url == url
        return SimpleNamespace(status_code=200, content=incoming)

    async def client() -> SimpleNamespace:
        return SimpleNamespace(get=get)

    monkeypatch.setattr(targeting, "shutil", SimpleNamespace(copy2=copy_backup))
    monkeypatch.setattr(resolver, "_ensure_zone_client", client)
    monkeypatch.setattr(targeting._ugc, "parse_zonecounty_dbx", lambda _path: {"VAZ057": ["051099"]})
    asyncio.run(resolver._ensure_zonecounty_loaded())

    assert dbx_path.read_bytes() == incoming
    assert dbx_path.with_suffix(".lastgood").read_bytes() == b"old zone data"
    assert resolver._zonecounty_map == {"VAZ057": ["051099"]}
