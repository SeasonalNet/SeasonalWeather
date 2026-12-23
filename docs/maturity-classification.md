# Maturity classification and release evidence

P6-01 makes the Revision 11 §40 maturity decision reviewable. A maturity
claim is not a label or an informal judgment: every criterion has a status and
at least one linked evidence record. A link must resolve to a durable source
such as a test result, migration report, outage run, restore report, runbook,
or quality/architecture report.

The implementation is `seasonalweather.maturity`. `default_criteria()` is the
complete §40 checklist. `MaturityAssessment.assert_level()` rejects a claim
when a required criterion is not passing, has no evidence link, or links to an
unknown evidence record. Experimental and beta claims also require a non-empty
known-limitations list so unresolved behavior is visible to reviewers.

## Review levels

| Level | Required evidence and visible limitations |
| --- | --- |
| Experimental | Schema/rebuild status, default feature state, and recovery-development status; limitations must be recorded. |
| Beta | Experimental criteria plus tested forward migrations, reliable outbox replay, bounded backfill, stable deduplication, validated PostGIS imports, recurring outage tests, and a documented restore procedure; limitations must be recorded. |
| Stable | Every §40 Stable criterion, including long-running no-corruption evidence, broadcast continuity during PostgreSQL outage, reconnect/outbox catch-up, PITR, full restore, realistic migration upgrades, rollback, PostGIS rollback, forecast/alert comparisons, no unexpected historical-warning replay, monitoring, runbooks, quality/architecture gates, and known limitations. |

A criterion that is not applicable is not silently omitted: it remains in the
checklist with a linked review record explaining the accepted boundary. Stable
requires every mandatory software-owned criterion to pass. In this project,
**Technical Stable** means those software-owned criteria are validated by the
repository suite and disposable live developer gates. **Production-validated**
is a separate status requiring post-modernization evidence from live upstream
inputs and an accepted deployment environment; Technical Stable does not imply
that status. `evaluate()` exposes unmet keys so an incomplete assessment can be
reviewed without making a stable claim.

## Evidence record template

```text
Assessment: <release or review identifier>
Requested level: experimental | beta | stable
Known limitations:
- <visible limitation or accepted boundary>

Criterion: <criterion key>
Status: pass | fail | not_assessed
Evidence:
- <evidence-id>: <test/report/runbook path or release artifact>
Notes: <scope, date, dataset, or recovery boundary>
```

Evidence must be specific enough for another reviewer to locate and inspect it.
A passing quality command alone is not evidence for restore, outage, migration,
GIS, or long-running criteria; each criterion needs its own linked result.
