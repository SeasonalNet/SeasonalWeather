from pathlib import Path

from seasonalweather.config import load_config


def test_ipaws_ern_dedupe_window_overrides_legacy_cooldown(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ICECAST_SOURCE_PASSWORD", "test-source")
    source = Path("config/config.yaml").read_text(encoding="utf-8")
    config = source.replace("ern_dedup_ttl_seconds: 360", "ern_dedup_ttl_seconds: 420", 1)
    candidate = tmp_path / "config.yaml"
    candidate.write_text(config, encoding="utf-8")

    assert load_config(str(candidate)).ipaws.ern_dedup_ttl_seconds == 420


def test_legacy_ern_cooldown_is_used_when_ipaws_window_is_absent(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ICECAST_SOURCE_PASSWORD", "test-source")
    source = Path("config/config.yaml").read_text(encoding="utf-8")
    config = source.replace("ipaws:\n  ern_dedup_ttl_seconds: 360\n\n", "", 1)
    candidate = tmp_path / "legacy-config.yaml"
    candidate.write_text(config, encoding="utf-8")

    assert load_config(str(candidate)).ipaws.ern_dedup_ttl_seconds == 360


def test_default_alert_focus_policy_inherits_toneout_without_tests(monkeypatch) -> None:
    monkeypatch.setenv("ICECAST_SOURCE_PASSWORD", "test-source")
    cfg = load_config("config/config.yaml")

    assert cfg.ipaws.ern_dedup_ttl_seconds == 360
    assert "TOR" in cfg.cycle.alert_focus.hold_event_codes
    assert "EAN" in cfg.cycle.alert_focus.hold_event_codes
    assert "TRA" in cfg.cycle.alert_focus.hold_event_codes
    assert "RWT" not in cfg.cycle.alert_focus.hold_event_codes
    assert "PNS_CYCLE" in cfg.cycle.alert_focus.excluded_sources
    assert "SMW" in cfg.cycle.alert_focus.marine_hold_event_codes
    assert "GLW" in cfg.cycle.alert_focus.marine_event_codes
