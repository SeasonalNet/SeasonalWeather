# P5-06 cycle composition policy

SeasonalWeather cycle selection is represented by immutable candidate metadata
and a deterministic policy in `seasonalweather/broadcast/cycle_policy.py`.
The policy is selection-only: fact creation remains with `SWFACT`, geographic
relevance inputs remain with `SWGEO`, and rendering/publication remain outside
this module.

## Candidate metadata

`SegmentCandidateMetadata` carries the segment key, fixed priority tier,
validity and change timestamps, last-airing time, minimum and maximum airing
intervals, bounded geographic relevance and change magnitude, duration, focus
eligibility, and repetition/hazard identities. Existing segment candidates use
backwards-compatible default metadata; the candidate key fills the metadata
key when no explicit policy metadata is supplied.

## Selection rules

`compose_cycle()` applies the following non-crossable order:

1. mandatory station material;
2. safety-critical warnings;
3. operationally urgent information;
4. due or overdue material;
5. geographic relevance;
6. change magnitude;
7. last-airing time;
8. optional information.

Expired, focus-ineligible, and minimum-interval candidates are omitted with a
bounded trace reason. A maximum interval promotes routine material only to the
due tier; it cannot cross a warning or mandatory tier. Repetition suppression
is disabled when history is unavailable and never suppresses a candidate with
a different distinct-hazard identity.

## Geographic profiles and inspection

`GeographicProfile` declares a stable profile key, title, service-area text,
enablement, default selection, and already-derived relevance overrides. Profile
selection is deterministic and does not compute geographic facts. Segment
cycle-plan and preview projections expose normalized `policy` metadata for
operator and test inspection without mutating runtime state.

A missing fact is not converted into a segment occurrence by this policy. A
caller must provide an independently meaningful candidate and explicit
metadata before selection can include it.
