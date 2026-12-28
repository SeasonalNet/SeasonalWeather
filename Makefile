.DEFAULT_GOAL := check

PYTHON ?= $(if $(wildcard .venv/bin/python),./.venv/bin/python,python3)
BUILD_INFO ?= build/build-info.json
BUILD_PROFILE ?= source
BUILD_ENVIRONMENT ?= 1
TARGET_PLATFORM ?= unknown
PYTEST_XDIST_ARGS ?= -n 4 --dist=loadfile

.PHONY: format-check lint typecheck basedpyright architecture-check dependency-check suppressions-check
.PHONY: dead-code-check security-check complexity-check image-boundaries-check container-security-check
.PHONY: exceptions-check diagnostics-check diagnostics-build diagnostics-export
.PHONY: quality test compile check phase2-gate phase2-images tts-image-smoke phase3-gate build-info version image images compose-check staging-check release release-artifacts release-images

DIAGNOSTICS_EXPORT_DIR ?= build/diagnostics
QUALITY_SUPPRESSIONS_BASE ?= HEAD

format-check:
	$(PYTHON) -m tools.quality.run_check format

lint:
	$(PYTHON) -m tools.quality.run_check lint

typecheck:
	$(PYTHON) -m tools.quality.run_check typecheck

basedpyright:
	$(PYTHON) -m tools.quality.run_check basedpyright

architecture-check:
	$(PYTHON) -m tools.quality.architecture_check
	$(PYTHON) -m pytest -q tests/test_architecture_check.py tests/test_quality_tooling.py tests/test_p1_23_decomposition.py

dependency-check:
	$(PYTHON) -m tools.quality.run_check dependency

suppressions-check:
	$(PYTHON) -m tools.quality.suppressions_check --base-ref "$(QUALITY_SUPPRESSIONS_BASE)"

dead-code-check:
	$(PYTHON) -m tools.quality.run_check dead-code

security-check:
	$(PYTHON) -m tools.quality.run_check security

complexity-check:
	$(PYTHON) -m tools.quality.run_check complexity

image-boundaries-check:
	$(PYTHON) -m tools.quality.image_boundaries_check

container-security-check:
	$(PYTHON) -m tools.quality.container_security_check

exceptions-check:
	$(PYTHON) -m tools.quality.validate_governance

diagnostics-check:
	$(PYTHON) -m seasonalweather.diagnostics.compiler check

diagnostics-build:
	$(PYTHON) -m seasonalweather.diagnostics.compiler build

diagnostics-export:
	$(PYTHON) -m seasonalweather diagnostics export --output $(DIAGNOSTICS_EXPORT_DIR)

quality: exceptions-check diagnostics-check format-check lint typecheck basedpyright architecture-check dependency-check suppressions-check dead-code-check security-check complexity-check image-boundaries-check container-security-check

test:
	$(PYTHON) -m pytest $(PYTEST_XDIST_ARGS)

compile:
	PYTHONPYCACHEPREFIX="$(CURDIR)/build/pycache" $(PYTHON) -m compileall -q seasonalweather tools tests

check: quality compile test

phase2-gate: check
	$(MAKE) phase2-images

phase2-images:
	$(MAKE) images
	$(PYTHON) -m tools.quality.phase2_exit_gate --images
	$(MAKE) tts-image-smoke

tts-image-smoke:
	bash ./tools/ci/tts_image_smoke.sh

phase3-gate: check compose-check

.PHONY: phase4-ci phase4-docker-gate phase6-live-gate
phase4-ci:
	$(PYTHON) -m pytest $(PYTEST_XDIST_ARGS) tests/test_p4_0*.py tests/test_postgresql_archive_diagnostics.py

phase4-docker-gate:
	bash tools/p4_gate.sh

phase6-live-gate: quality
	P6_GATE_QUALITY_VERIFIED=1 bash tools/p6_gate.sh

build-info:
	$(PYTHON) -m seasonalweather.build_metadata \
		--output "$(BUILD_INFO)" \
		--repo-root "$(CURDIR)" \
		--profile "$(BUILD_PROFILE)" \
		--target-platform "$(TARGET_PLATFORM)" \
		$(if $(SOURCE_DATE_EPOCH),--source-date-epoch "$(SOURCE_DATE_EPOCH)") \
		$(if $(BUILD_ID),--build-id "$(BUILD_ID)") \
		$(if $(filter 0,$(BUILD_ENVIRONMENT)),--no-build-environment)

version:
	$(PYTHON) -m seasonalweather version --json

image:
	$(MAKE) BUILD_PROFILE=controller build-info
	$(PYTHON) -m tools.build_interface image --build-info "$(BUILD_INFO)" --target controller

images:
	$(MAKE) BUILD_PROFILE=controller build-info
	$(PYTHON) -m tools.build_interface image --build-info "$(BUILD_INFO)" --all

compose-check:
	$(PYTHON) -m tools.build_interface compose-check

staging-check:
	$(PYTHON) -m tools.staging_interface config

release:
	@test -n "$(SOURCE_DATE_EPOCH)" || (echo "SOURCE_DATE_EPOCH is required for release provenance" >&2; exit 1)
	@test -z "$$(git status --porcelain)" || (echo "release requires a clean working tree" >&2; exit 1)
	$(MAKE) BUILD_PROFILE=release build-info

release-artifacts:
	@test -z "$$(git status --porcelain)" || (echo "release artifacts require a clean working tree" >&2; exit 1)
	uv build --clear --no-create-gitignore --sdist --wheel --out-dir dist/release
	sha256sum dist/release/* > dist/release/SHA256SUMS

IMAGE_REPOSITORY_BASE ?=
IMAGE_TAG ?=
IMAGE_REFERENCES_FILE ?= dist/release/IMAGE-REFERENCES.txt

release-images:
	@test -n "$(IMAGE_REPOSITORY_BASE)" || (echo "IMAGE_REPOSITORY_BASE is required" >&2; exit 1)
	@test -n "$(IMAGE_TAG)" || (echo "IMAGE_TAG is required" >&2; exit 1)
	@test -z "$$(git status --porcelain)" || (echo "release images require a clean working tree" >&2; exit 1)
	@mkdir -p "$$(dirname "$(IMAGE_REFERENCES_FILE)")"
	@set -eu; \
	base="$${IMAGE_REPOSITORY_BASE%/}"; \
	work=$$(mktemp -d "$$(dirname "$(IMAGE_REFERENCES_FILE)")/.release-images.XXXXXX"); \
	trap 'rm -rf "$$work"' EXIT; \
	publish() { \
		profile="$$1"; \
		info="$$work/$$profile.json"; \
		$(MAKE) PYTHON="$(PYTHON)" BUILD_INFO="$$info" BUILD_PROFILE="$$profile" \
			TARGET_PLATFORM="$(TARGET_PLATFORM)" SOURCE_DATE_EPOCH="$(SOURCE_DATE_EPOCH)" build-info && \
		$(PYTHON) -m tools.build_interface image --build-info "$$info" \
			--target "$$profile" --push --image-reference "$$2"; \
	}; \
	pids=; \
	for profile in controller routine-worker espeak piper festival dectalk legacy-tts voicetext-paul spfy maintenance development; do \
		case "$$profile" in \
			controller|development) repository="$$base" ;; \
			*) repository="$${base}-worker" ;; \
		esac; \
		image_reference="$$repository:$(IMAGE_TAG)-$$profile"; \
		printf '%s\t%s\n' "$$profile" "$$image_reference" >> "$$work/references"; \
		publish "$$profile" "$$image_reference" & \
		pids="$$pids $$!"; \
	done; \
	status=0; \
	for pid in $$pids; do wait "$$pid" || status=$$?; done; \
	test "$$status" -eq 0 || exit "$$status"; \
	mv "$$work/references" "$(IMAGE_REFERENCES_FILE)"
