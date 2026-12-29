from __future__ import annotations

import datetime as dt
import logging
from types import SimpleNamespace
from typing import Any

from ..alerts.active import ActiveAlert
from ..same.events import label_or_code as _same_label_or_code
from ..same.locations import is_national_same_location, is_national_scope_event_code
from .alert_delivery import AlertInterrupt
from .formatters import FormatterSubsystem
from .station_feed_runtime import note_ern as _station_feed_note_ern

log = logging.getLogger("seasonalweather")


class ErnRelayRuntime:
    """Runtime consumer for ERN/GWES SAME relay events.

    The host object is the orchestrator for now; pass 5 moves the source
    consumer out of main.py without changing ERN relay policy, dedupe, audio,
    active-alert, station-feed, or Discord behavior.
    """

    def __init__(self, host: Any, formatters: FormatterSubsystem) -> None:
        self.host = host
        self.formatters = formatters

    async def run(self) -> None:
        host = self.host
        while True:
            ev = await host.ern_queue.get()

            if ev.kind == "header":
                log.info(
                    "ERN SAME header: org=%s event=%s sender=%s conf=%.3f same=%s text=%s",
                    ev.org,
                    ev.event,
                    (ev.sender or "").strip(),
                    ev.confidence,
                    ",".join(ev.locations[:12]) + ("..." if len(ev.locations) > 12 else ""),
                    ev.text,
                )

                try:
                    if (
                        ev.event
                        and ev.event in host.cfg.policy.toneout_product_types
                        and ev.event not in {"RWT", "RMT"}
                    ):
                        host.ern_last_tone_at = dt.datetime.now(tz=host._tz)
                except Exception:
                    pass
            else:
                log.info("ERN SAME EOM: conf=%.3f text=%s", ev.confidence, ev.text)

            if host.cfg.ern.dryrun:
                continue
            if not host.cfg.ern.relay.enabled:
                continue
            if ev.kind != "header":
                continue

            code = (ev.event or "").strip().upper()
            national = is_national_scope_event_code(code) and any(
                is_national_same_location(location) for location in (ev.locations or ())
            )
            if not national and code not in {e.strip().upper() for e in host.cfg.ern.relay.events if e.strip()}:
                continue

            conf = float(getattr(ev, "confidence", 0.0) or 0.0)
            if conf < host.cfg.ern.relay.min_confidence:
                log.info(
                    "ERN relay: confidence too low (%.3f < %.3f) event=%s sender=%s",
                    conf,
                    host.cfg.ern.relay.min_confidence,
                    code,
                    ev.sender,
                )
                continue

            senders = {s.strip().upper() for s in host.cfg.ern.relay.senders if s.strip()}
            sender_u = (ev.sender or "").strip().upper()
            if senders and sender_u not in senders:
                log.info("ERN relay: sender not allowed (sender=%s allowed=%s)", ev.sender, ",".join(sorted(senders)))
                continue

            now = dt.datetime.now(tz=host._tz)
            in_area_locs = host.target_resolver._filter_same_locations_to_service_area(
                getattr(ev, "locations", None),
                allow_national=True,
                event_code=code,
            )
            if not in_area_locs:
                log.info(
                    "ERN relay: no in-area SAME locations after filtering; skipping event=%s sender=%s decoded=%s",
                    code,
                    ev.sender,
                    ",".join(getattr(ev, "locations", [])[:12])
                    + ("..." if len(getattr(ev, "locations", [])) > 12 else ""),
                )
                continue

            dedupe_window = host.cfg.ipaws.ern_dedup_ttl_seconds
            if host.alert_tracker.has_recent_authoritative_match(
                code=code,
                same_locs=in_area_locs,
                now=now,
                within_seconds=dedupe_window,
            ):
                log.info(
                    "ERN relay skipped (recent authoritative match) event=%s same=%s window_s=%d",
                    code,
                    ",".join(in_area_locs),
                    dedupe_window,
                )
                continue

            # SAME has no global event ID. JJJHHMM + TTTT distinguish later alerts
            # with the same code and area while retaining exact-repeat suppression.
            loc_sig = ",".join(sorted(set(in_area_locs)))[:1200]
            header_identity = "|".join(
                (
                    loc_sig,
                    str(getattr(ev, "jjjhhmm", "") or "").strip(),
                    str(getattr(ev, "tttt", "") or "").strip(),
                )
            )
            keys = [f"ERNRELAY:{code}:{host._sha1_12(header_identity)}"]

            sf_ev = ev
            area_text = ""
            try:
                area_text = await host.target_resolver._sf_area_text_from_same_codes(in_area_locs)
                if area_text:
                    try:
                        sf_ev.area = area_text
                    except Exception:
                        try:
                            sf_ev = SimpleNamespace(**getattr(ev, "__dict__", {}))
                            sf_ev.area = area_text
                        except Exception:
                            sf_ev = ev
            except Exception:
                area_text = ""

            script = self.formatters.ern_relay_script(
                ev,
                same_locations=in_area_locs,
                area_text=area_text,
                tz=host._tz,
            )
            dummy = SimpleNamespace(product_type=code, awips_id=None, wfo="ERN", raw_text="")

            event_label = _same_label_or_code(code)
            title = host._np_alert_title("ern", event=event_label)
            meta = host._np_meta(
                title=title,
                kind="alert",
                extra={
                    "sw_alert_source": "ern",
                    "sw_alert_mode": "full",
                    "sw_event_code": code,
                    "sw_event": event_label,
                    "sw_sender": (ev.sender or "").strip(),
                },
            )

            async def _render_ern_full():
                return await host.audio_originator.render_alert_audio(
                    dummy,
                    script,
                    same_locations=in_area_locs,
                )

            ok, hit = await host._dedupe_reserve(keys, ttl_seconds=dedupe_window)
            if not ok:
                log.info(
                    "ERN relay skipped (dedupe hit=%s) event=%s sender=%s same=%s",
                    hit,
                    code,
                    ev.sender,
                    loc_sig[:160],
                )
                continue

            # Acceptance is independent of audio delivery: persist the
            # accepted relay and its handled-feed projection before rendering,
            # so a synthesis/push outage cannot suppress lifecycle state.
            relay_id = ""
            service = getattr(host, "alert_delivery", None)
            accepted = False
            try:
                relay_id = "ERN:%s:%s" % (
                    code,
                    host._sha1_12(
                        "|".join(
                            [
                                (ev.sender or "").strip().upper(),
                                ",".join(sorted(set(in_area_locs))),
                                str(getattr(ev, "jjjhhmm", "") or ""),
                                str(getattr(ev, "tttt", "") or ""),
                            ]
                        )
                    ),
                )
                alert_entry = ActiveAlert(
                    id=relay_id,
                    source="ERN",
                    event=event_label,
                    code=code,
                    vtec=[],
                    headline=f"ERN relay: {event_label}",
                    script_text=script,
                    audio_path=None,
                    expires=host._alert_expires_from_ern(ev),
                    issued=dt.datetime.now(dt.UTC).isoformat(),
                    same_locs=in_area_locs,
                    cycle_only=True,
                    watch_number=None,
                )
                if service is not None:
                    accepted = await service.accept_async(
                        alert_entry,
                        AlertInterrupt(
                            source="ern-full",
                            key=keys[0],
                            full=True,
                            meta=meta,
                            event_code=code,
                            same_locations=tuple(in_area_locs),
                            dedupe_keys=tuple(keys),
                            dedupe_ttl=dedupe_window,
                        ),
                    )
                else:
                    await host.alert_tracker.add_or_update_async(alert_entry)
                    log.info("AlertTracker: accepted ERN relay id=%s code=%s (audio pending)", relay_id, code)
            except Exception:
                log.exception("AlertTracker: failed to accept ERN relay event=%s sender=%s", code, ev.sender)
                if service is not None:
                    await host._dedupe_release(keys)
                    continue
            if service is not None:
                if accepted:
                    host.last_product_desc = f"ERN {code}"
                    _station_feed_note_ern(sf_ev, same_locations=in_area_locs, out_wav="")
                continue
            _station_feed_note_ern(sf_ev, same_locations=in_area_locs, out_wav="")

            try:
                out_wav = await host._render_and_push_interrupt_audio(
                    source="ern-full",
                    full=True,
                    render=_render_ern_full,
                    meta=meta,
                )
            except Exception:
                await host._dedupe_release(keys)
                log.exception(
                    "ERN relay accepted but audio delivery failed event=%s sender=%s; lifecycle state retained",
                    code,
                    ev.sender,
                )
                continue

            host.last_product_desc = f"ERN {code}".strip()
            if relay_id:
                try:
                    await host.alert_tracker.update_audio_path_async(relay_id, str(out_wav))
                    await host.alert_tracker.mark_aired_async(relay_id)
                except Exception:
                    log.exception("AlertTracker: failed to confirm ERN airing id=%s", relay_id)
            else:
                log.exception("ERN relay audio delivered but acceptance id was unavailable")
            host._schedule_cycle_refill("post-ern-relay")
            log.info(
                "ERN ACTION: aired relay event=%s sender=%s same_locs=%d audio=%s",
                code,
                ev.sender,
                len(in_area_locs),
                out_wav,
            )
            # _ERN_DL_
            host.discord.alert_aired(
                code=code,
                event=_same_label_or_code(code),
                source=f"ERN/GWES ({(ev.sender or '').strip() or 'unknown'})",
                mode="full",
                area=area_text,
                same_codes=in_area_locs,
                is_ern=True,
            )
            _station_feed_note_ern(sf_ev, same_locations=in_area_locs, out_wav=str(out_wav), delivery_state="delivered")
