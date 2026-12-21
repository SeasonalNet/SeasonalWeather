# P5-04 optional forecast and alert narration

The controller can pass up to eight typed P5-03 `BroadcastFact` results to
`build_audible_enrichment()` with an exact target and a timezone-aware evaluation
time. For forecasts, also supply the exact forecast valid period. The builder
returns separate, synthesis-ready text or `None`; it does not modify an
existing forecast or warning script. The output carries each fact ID and its
ordered current/previous archive references. Its validity is the intersection
of the included facts' validity windows (inclusive start, exclusive end).

Fixed templates cover a forecast precipitation start moving earlier or later,
a forecast wind-speed increase, and same-alert expiration extension or
coverage expansion/contraction. Dates and times are UTC. Expiration changes
that cannot be distinguished at the spoken minute precision are omitted.
Coverage statements report only strict containment of authoritative code sets;
they neither name areas nor assert anything about changed polygons. No
geometry lookup is required for this code-based claim. Mixed changes, source
labels and raw codes are not spoken. No statement implies a new warning,
cancellation, all-clear, or change to official targeting or expiration.

Stale, premature, out-of-scope and non-reproducible facts are omitted. Identical
facts collapse; conflicting or incompatible applicable revisions suppress the
supplement. Statements are ordered by fact kind and the whole result is omitted
if it exceeds 512 characters; no statement is cut short. Fact diagnostics and
source failures remain with their existing owners; ordinary omission does not
emit a second event.

## Operational boundary

This is an on-demand handoff, not an automatic broadcast feature. The builder
performs no archive or geography I/O, synthesis, prioritization, queueing,
publication, or airtime recording. Callers can use `BroadcastFactService` to
obtain facts from explicit archived revision pairs; required broadcast paths
never wait on that service. Current backfill archives zone metadata, not
comparable forecast revisions. Alert outbox snapshots are not guaranteed to
capture distinct revisions. Without compatible evidence, omit the supplement;
do not infer missing history. Existing forecast, warning, SAME/UGC, and cycle
behavior is unchanged.
