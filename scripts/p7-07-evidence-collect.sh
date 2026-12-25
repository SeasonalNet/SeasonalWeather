#!/bin/sh
# P7-07 production evidence collector sidecar loop.
#
# Periodically scrapes the controller /metrics endpoint and atomically
# commits each successful capture into the evidence directory as a
# UTC-timestamped *.prom snapshot. Failed scrapes write nothing: a
# missing capture is an honest gap, never a fabricated sample.
#
# Designed to run inside the compose `evidence-collector` service
# (curlimages/curl base image) with the operator-owned evidence
# directory bind-mounted at /evidence. Environment:
#
#   EVIDENCE_COLLECTOR_EVIDENCE_DIR      evidence directory (default /evidence)
#   EVIDENCE_COLLECTOR_METRICS_URL       controller metrics URL
#                                        (default http://controller:9080/metrics)
#   EVIDENCE_COLLECTOR_INTERVAL_SECONDS  capture interval in seconds
#                                        (default 900; positive integer)
#
# Each capture is staged in <evidence-dir>/.collector-staging and moved
# into <evidence-dir>/samples only after a complete successful scrape, so
# the P7-07 validator never observes a partial snapshot. The sidecar
# never writes manifest.json or receipt.json; those remain operator- and
# validator-owned.

set -eu

EVIDENCE_DIR="${EVIDENCE_COLLECTOR_EVIDENCE_DIR:-/evidence}"
METRICS_URL="${EVIDENCE_COLLECTOR_METRICS_URL:-http://controller:9080/metrics}"
INTERVAL_SECONDS="${EVIDENCE_COLLECTOR_INTERVAL_SECONDS:-900}"
SAMPLES_DIR="$EVIDENCE_DIR/samples"
STAGING_DIR="$EVIDENCE_DIR/.collector-staging"

case "$INTERVAL_SECONDS" in
    ''|*[!0-9]*)
        printf 'invalid EVIDENCE_COLLECTOR_INTERVAL_SECONDS: %s\n' "$INTERVAL_SECONDS" >&2
        exit 64
        ;;
esac
if [ "$INTERVAL_SECONDS" -lt 1 ]; then
    printf 'EVIDENCE_COLLECTOR_INTERVAL_SECONDS must be at least 1\n' >&2
    exit 64
fi

mkdir -p "$SAMPLES_DIR" "$STAGING_DIR"

printf 'evidence collector started; interval=%ss url=%s\n' \
    "$INTERVAL_SECONDS" "$METRICS_URL"

while :; do
    timestamp="$(date -u +%Y%m%dT%H%M%SZ)"
    target="$SAMPLES_DIR/$timestamp.prom"
    pending="$STAGING_DIR/$timestamp.prom"
    if [ -e "$target" ]; then
        printf 'snapshot %s already exists; skipping capture\n' "$timestamp"
    elif curl --fail --silent --show-error --max-time 30 \
        --output "$pending" "$METRICS_URL"; then
        mv "$pending" "$target"
        printf 'captured %s\n' "$target"
    else
        rm -f "$pending"
        printf 'capture failed for %s; no snapshot written\n' "$timestamp" >&2
    fi
    sleep "$INTERVAL_SECONDS"
done