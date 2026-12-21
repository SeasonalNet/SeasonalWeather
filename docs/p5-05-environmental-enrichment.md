# P5-05 observation, marine, river, and post-event enrichment

`build_environmental_enrichments()` is a pure controller handoff over explicit
P5-03 `BroadcastFact` results. It can return optional observation, marine, and
river narration candidates, or one post-event recap. It performs no archive or
geography query, source collection, synthesis, queueing, publication, cycle
placement, or airtime recording.

## Selection and quality gates

Callers provide an `EnvironmentalSelection` containing:

- the fact kinds supported by the available normalized source capability;
- an ordered list of observation kinds representing the caller's resolved
  hazard relevance;
- ordered, prevalidated observation-site, marine/offshore-zone, and river-gauge
  identities; and
- stable fact IDs proven to have aired, which are suppressed from repetition.

The builder does not infer hazard relevance, service-area geography, warning
identity, or marine/gauge crosswalks from raw labels or `areas`. Empty or invalid
capability and scope safely produce no candidate. Ordered identities and kinds
are selection inputs only; broader cycle priority and geographic profile
scoring remain outside this packet.

Every candidate is reproduced through P5-03 `compare_fact()`. That retains the
authoritative history gaps, material-change thresholds, confidence, freshness,
and expiry rules:

- temperature falling by at least 3 degrees Fahrenheit;
- pressure falling by at least 2 hectopascals;
- forecast marine wind increasing by at least 5 knots; and
- river level rising by at least 0.5 feet.

The first eligible observation kind and identity select the observation site.
Temperature and pressure statements may share one observation candidate only
when they derive from the exact same current/previous archive revision pair and
consistent current metadata. Marine and river selection each produce at most
one candidate. Equal-time competing revisions are omitted rather than resolved
with an arbitrary UUID. Rendering uses the fixed P5-03 templates, never raw
station, zone, gauge, event, or source labels.

Inputs are limited to eight facts and output to complete text of at most 512
characters. Current candidates preserve the selected facts' validity
intersection. Stale, premature, forged, out-of-scope, unsupported, ambiguous,
or already-aired evidence is omitted. Distinct fact IDs remain eligible, so a
real change can pass while an identical prior fact stays suppressed. Airtime
history and cooldown authority remain with the existing segment runtime; this
builder neither creates nor updates a parallel airing record.

## Post-event recaps

A recap additionally requires a `PostEventWindow` with an exact event identity,
start and end, the time a terminal state was observed, a terminal state of
`cancelled` or `expired`, and its authoritative `alert_lifecycle_versions`
archive reference. Other archive tables are not accepted as terminal event
evidence. Facts must have become effective during the supplied event window and
are revalidated at their original effective time. The recap becomes valid when
the terminal evidence is available and expires one hour later.

Recaps use observation and river facts only. `MARINE_WINDS_INCREASING` is a
forecast fact and is not presented as an observed event outcome. The fixed
`Post-event recap.` prefix does not assert an all-clear, safety, warning
cancellation authority, or a change to SAME/UGC targeting. Event identity and
terminal archive evidence are carried separately and are never spoken.

## Operational boundary and producer gaps

P5-03 accepts normalized `fact_evidence` for all supported kinds and can derive
temperature and pressure facts from compatible archived station observations.
The repository still has no automatic comparable-history producer for marine
forecast revisions or river gauges. P5-05 does not fabricate that history, add
a collector, or place optional database work in a required broadcast path.
Callers must provide explicit compatible P5-03 facts and prevalidated scope; if
they cannot, the existing baseline broadcast remains unchanged.

P5-06 owns generic cycle candidate metadata, full-cycle ordering, priority
profiles, and broader geographic relevance scoring. P5-05 returns optional,
traceable text only and does not automatically air it.
