# Build interface and provenance

P2-01 establishes one repository build interface for local development and CI.
The stable entrypoints are:

```text
make check
make phase2-gate
make phase3-gate
make image
make images
make compose-check
make release
make release-artifacts
make release-images
```

`make check` runs compilation, the repository quality gates, and the complete
test suite. `make phase2-gate` adds the complete image matrix and built-image
contract inspection used by CI. `make image` and `make images` invoke the
declarative `docker-bake.hcl` matrix through the thin
`tools.build_interface` wrapper. Each image target generates its own
profile-specific build record before the target is built. P2-02 owns the
non-root controller Dockerfile and its controller-only dependency group;
P2-03 owns `Dockerfile.worker`, the worker dependency groups, the worker
entrypoint, and the routine-worker, espeak, Piper, Festival, DECtalk,
legacy-TTS, VoiceText Paul, spfy, maintenance, and development profiles. The controller Dockerfile rejects non-controller
profiles, while worker definitions reject controller-only profiles and
dependencies.
`compose-check` validates the checked-in `compose.yaml` when Docker Compose is
available. The topology is defined by P3-01; it does not build images or
start services. Compose deployment still requires operator-provided
configuration, mode-0400 secret files, and compatible controller/worker image
references.
`phase3-gate` runs the repository check interface and then validates the
checked-in Compose graph. It is the source-side Phase 3 gate; staging reboot,
stream, rollback, and production migration evidence remain operator-owned
acceptance items documented in [`p3-08-production-migration.md`](p3-08-production-migration.md).

## Build record

`make build-info` writes the generated record to the ignored `build/` tree.
Image builds embed the same record at:

```text
/usr/share/seasonalweather/build-info.json
```

The record includes the software version, Git commit and description,
dirty-tree state, source timestamp, effective `SOURCE_DATE_EPOCH`, deterministic
build ID, image profile, target platform, Python version, SWWP and job/result
schema versions, validation protocol versions, configuration-schema range, and
diagnostic/capability versions. A build ID supplied through `BUILD_ID` is
accepted as an explicit controlled input; otherwise it is derived from the
record's other controlled fields.

Generated stamps also include a `build_environment` object: the hostname and
kernel release visible to the stamp generator, the UTC time it started
collecting this metadata (`build_date`), and a fixed set of tool versions
(Python, Git, Make, uv, Docker CLI, Buildx, Cargo, rustc and cc). Unavailable
tools are omitted. These values describe the machine or CI job that invokes
the build, not a remote BuildKit node or the toolchain inside a build stage.
The host Python version is separate from the target image's `python_version`.

The new fields go into the embedded JSON and are visible through the version
CLI and authenticated API. They do not change the source timestamp,
`SOURCE_DATE_EPOCH`, or the deterministic build ID. The metadata does change
the JSON and can change image digests across rebuilds. Use
`make image BUILD_ENVIRONMENT=0` (or `--no-build-environment` when generating
the stamp directly) to retain the source-only record or to avoid publishing
host and tool details. Direct Bake without a generated stamp does not
collect this information.

The unqualified Bake matrix defaults to the post-modernization release target
`0.18.0`; an explicit generated build-info record supplies the authoritative
version for controlled builds.

## Native SAME tool build

The controller target has a dedicated Rust BuildKit stage. It compiles the
repository-owned `tools/samegen` crate and installs the pinned `samedec` crate
release into the controller image as `/usr/local/bin/samegen` and
`/usr/local/bin/samedec`. The default inputs are exposed in
`docker-bake.hcl` as `RUST_IMAGE` and `SAMEDEC_VERSION`; the latter is kept in
step with the legacy installer default for migration compatibility.

Worker images intentionally do not receive these binaries. Their image
boundary removes controller-owned SAME, broadcast, persistence, and source
adapters, so native SAME encoding and ERN decoding remain controller
responsibilities. Python implementations remain available as configured
fallbacks.

Only these build-time metadata inputs are accepted by the build interface:

```text
SOURCE_DATE_EPOCH
BUILD_ID
BUILD_PROFILE
TARGET_PLATFORM
```

Arbitrary environment variables are not forwarded to Docker Buildx. Dirty
local source trees are marked explicitly. Release provenance requires an
explicit `SOURCE_DATE_EPOCH` and a clean tree.

`make release-artifacts` builds the PEP 517 source distribution and wheel into
`dist/release/` and writes a `SHA256SUMS` manifest. The Forgejo and GitHub
Release workflows invoke this target only after their CI, security, and
SemVer guardrail workflows pass for the tagged commit.

`make release-images` launches a build-and-push job for each of the 11 Bake
profiles before waiting for the results. Each profile uses its own build record
and an explicit release reference. The target requires `IMAGE_REPOSITORY_BASE`
and `IMAGE_TAG`. After every profile succeeds, it replaces
`IMAGE_REFERENCES_FILE` (by default
`dist/release/IMAGE-REFERENCES.txt`) with the profile-to-image mapping.
Forgejo publishes to Harbor and GitHub publishes to GHCR. Both use
profile-qualified release tags.

CI and release workflows use best-effort caches. UV downloads are cached under
`~/.cache/uv` using the lockfile and project metadata as the key; the cache is
kept outside the repository so static analysis does not scan dependency files.
The type-check configuration also excludes generated `.cache` content as a
defense in depth measure. Docker BuildKit layers are cached independently for
each image profile. GitHub uses the Actions cache backend. Forgejo intentionally
does not export BuildKit cache layers through the instance registry: the
deployment's proxy rejects some large cache blobs with HTTP 413, and a failed
export wastes build time even when it is configured as best effort. Forgejo
therefore relies on the local cache of its dedicated runner-provided Docker
daemon when that daemon persists between jobs. Replacing or cleaning that
daemon only causes a slower uncached build; it does not affect build
correctness. A missing or unavailable cache does not replace the normal
dependency installation or image build. The cache is an acceleration mechanism
only; quality, test, image inspection, and release publication gates still run.
The complete CI matrix is submitted as one Bake graph so shared dependency and
engine stages can be reused within a run. Volatile provenance is added after
those expensive stages. See [`ci-performance.md`](ci-performance.md) for the
cache families, changed-path gate, and measurement procedure.

Forgejo's automatic workflow token is sufficient for creating the Forgejo
release assets. The release workflow uses the `HARBOR_CI_USERNAME` and
`HARBOR_CI_PASSWORD` organization secrets to publish profile-qualified images
to the internal Harbor registry. GitHub publishes the corresponding image
matrix to GHCR using the workflow's package permission.

The runtime loads the embedded record when present and uses a bounded source
fallback for unbuilt checkouts. The same identity feeds `seasonalweather
version [--json]`, authenticated `GET /v1/version`, controller startup logs,
configuration validator stamps, and default SWWP registration fields.

## Runtime compatibility admission

Before normal controller work begins, the runtime compares the immutable build
record with the supported release contract. It requires the current software
release family, an overlapping SWWP, validation, job, configuration,
diagnostic, and capability schema version, and a role-appropriate image
profile. Controllers accept `controller` and the unbuilt `source` profile;
workers additionally require the embedded profile to match the selected worker
profile, with `source` retained as the development fallback.

A well-formed record that fails this comparison is rejected with
`SWBUILD2001` and startup does not proceed. A record that cannot be parsed or
validated remains `SWBUILD1001`. The check is implemented in
`seasonalweather.build_metadata.compatibility` and is shared by controller
and worker entrypoints.
