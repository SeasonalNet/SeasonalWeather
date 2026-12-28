// P2-01 declares the image matrix and shared provenance inputs.
// P2-02 and P2-03 provide the authoritative Dockerfiles for these targets.

variable "SW_PROJECT" { default = "seasonalweather" }
variable "SW_VERSION" { default = "0.0.0+unknown" }
variable "RUST_IMAGE" { default = "rust:1.100-bookworm" }
variable "SAMEDEC_VERSION" { default = "0.4.2" }
variable "DECTALK_SOURCE_URL" { default = "https://github.com/dectalk/dectalk/archive/refs/tags/2023-10-30.tar.gz" }
variable "DECTALK_SOURCE_SHA256" { default = "511c845e453917eea3a353cdbe8e0401360d8992dcfadfe2e9b4b83fde168f7e" }
variable "SW_BUILD_ID" { default = "unbuilt" }
variable "SW_BUILD_IDENTITY" { default = "seasonalweather-unknown" }
variable "SW_GIT_COMMIT" { default = "unknown" }
variable "SW_GIT_DESCRIBE" { default = "source" }
variable "SW_DIRTY_TREE" { default = "false" }
variable "SW_BUILD_SOURCE_TIMESTAMP" { default = "" }
variable "SW_BUILD_ENVIRONMENT" { default = "" }
variable "SW_SOURCE_DATE_EPOCH" { default = "" }
variable "SW_IMAGE_PROFILE" { default = "source" }
variable "SW_TARGET_PLATFORM" { default = "unknown" }
variable "SW_PYTHON_VERSION" { default = "unknown" }
variable "SW_PIPER_PYTHON_VERSION" { default = "3.14.11" }
variable "SW_PIPER_PYTHON_BASE" { default = "python:3.14-slim@sha256:f184ac0582d6fbb935f7398493e0e2dc0a378afb0ee0ce9fe9cf42529e419f76" }
variable "SW_VOICETEXT_PYTHON_BASE" { default = "python:3.15.3-slim-bookworm@sha256:d774b04182cb28e408cc2857045ca7de23fcd4e813e901ea7c7038c0f43c8017" }
variable "SW_SWWP_PROTOCOL_VERSIONS" { default = "1" }
variable "SW_JOB_PAYLOAD_SCHEMA_VERSIONS" { default = "1" }
variable "SW_JOB_RESULT_SCHEMA_VERSIONS" { default = "1" }
variable "SW_VALIDATION_PROTOCOL_VERSIONS" { default = "1" }
variable "SW_CONFIG_SCHEMA_MIN" { default = "1" }
variable "SW_CONFIG_SCHEMA_MAX" { default = "1" }
variable "SW_DIAGNOSTIC_SCHEMA_VERSION" { default = "1" }
variable "SW_DIAGNOSTIC_CATALOG_VERSION" { default = "1" }
variable "SW_CAPABILITY_MANIFEST_VERSION" { default = "1" }

group "default" {
  targets = ["controller"]
}

target "common" {
  context = "."
  dockerfile = "Dockerfile"
  args = {
    RUST_IMAGE = RUST_IMAGE
    SAMEDEC_VERSION = SAMEDEC_VERSION
    DECTALK_SOURCE_URL = DECTALK_SOURCE_URL
    DECTALK_SOURCE_SHA256 = DECTALK_SOURCE_SHA256
    SW_PROJECT = SW_PROJECT
    SW_VERSION = SW_VERSION
    SW_BUILD_ID = SW_BUILD_ID
    SW_BUILD_IDENTITY = SW_BUILD_IDENTITY
    SW_GIT_COMMIT = SW_GIT_COMMIT
    SW_GIT_DESCRIBE = SW_GIT_DESCRIBE
    SW_DIRTY_TREE = SW_DIRTY_TREE
    SW_BUILD_SOURCE_TIMESTAMP = SW_BUILD_SOURCE_TIMESTAMP
    SW_BUILD_ENVIRONMENT = SW_BUILD_ENVIRONMENT
    SW_SOURCE_DATE_EPOCH = SW_SOURCE_DATE_EPOCH
    SW_IMAGE_PROFILE = SW_IMAGE_PROFILE
    SW_TARGET_PLATFORM = SW_TARGET_PLATFORM
    SW_PYTHON_VERSION = SW_PYTHON_VERSION
    SW_SWWP_PROTOCOL_VERSIONS = SW_SWWP_PROTOCOL_VERSIONS
    SW_JOB_PAYLOAD_SCHEMA_VERSIONS = SW_JOB_PAYLOAD_SCHEMA_VERSIONS
    SW_JOB_RESULT_SCHEMA_VERSIONS = SW_JOB_RESULT_SCHEMA_VERSIONS
    SW_VALIDATION_PROTOCOL_VERSIONS = SW_VALIDATION_PROTOCOL_VERSIONS
    SW_CONFIG_SCHEMA_MIN = SW_CONFIG_SCHEMA_MIN
    SW_CONFIG_SCHEMA_MAX = SW_CONFIG_SCHEMA_MAX
    SW_DIAGNOSTIC_SCHEMA_VERSION = SW_DIAGNOSTIC_SCHEMA_VERSION
    SW_DIAGNOSTIC_CATALOG_VERSION = SW_DIAGNOSTIC_CATALOG_VERSION
    SW_CAPABILITY_MANIFEST_VERSION = SW_CAPABILITY_MANIFEST_VERSION
  }
  labels = {
    "org.opencontainers.image.title" = SW_PROJECT
    "org.opencontainers.image.version" = SW_VERSION
    "org.opencontainers.image.revision" = SW_GIT_COMMIT
    "org.opencontainers.image.created" = SW_BUILD_SOURCE_TIMESTAMP
    "org.opencontainers.image.ref.name" = SW_GIT_DESCRIBE
    "io.seasonalweather.build.id" = SW_BUILD_ID
    "io.seasonalweather.build.identity" = SW_BUILD_IDENTITY
    "io.seasonalweather.build.dirty" = SW_DIRTY_TREE
    "io.seasonalweather.build.profile" = SW_IMAGE_PROFILE
    "io.seasonalweather.build.target-platform" = SW_TARGET_PLATFORM
    "io.seasonalweather.build.source-date-epoch" = SW_SOURCE_DATE_EPOCH
    "io.seasonalweather.schema.swwp" = SW_SWWP_PROTOCOL_VERSIONS
    "io.seasonalweather.schema.job-payload" = SW_JOB_PAYLOAD_SCHEMA_VERSIONS
    "io.seasonalweather.schema.job-result" = SW_JOB_RESULT_SCHEMA_VERSIONS
    "io.seasonalweather.schema.validation" = SW_VALIDATION_PROTOCOL_VERSIONS
    "io.seasonalweather.schema.configuration" = "${SW_CONFIG_SCHEMA_MIN}-${SW_CONFIG_SCHEMA_MAX}"
    "io.seasonalweather.schema.diagnostics" = SW_DIAGNOSTIC_SCHEMA_VERSION
    "io.seasonalweather.schema.catalog" = SW_DIAGNOSTIC_CATALOG_VERSION
    "io.seasonalweather.schema.capability-manifest" = SW_CAPABILITY_MANIFEST_VERSION
  }
}

target "controller" {
  inherits = ["common"]
  args = { SW_IMAGE_PROFILE = "controller" }
  labels = { "io.seasonalweather.build.profile" = "controller" }
  tags = ["seasonalweather:standard"]
}

target "routine-worker" {
  inherits = ["common"]
  dockerfile = "Dockerfile.worker"
  args = {
    SW_IMAGE_PROFILE = "routine-worker"
    SW_RUNTIME_FAMILY = "espeak"
  }
  labels = { "io.seasonalweather.build.profile" = "routine-worker" }
  tags = ["seasonalweather-worker:standard"]
}

target "piper" {
  inherits = ["common"]
  dockerfile = "Dockerfile.worker"
  args = {
    SW_IMAGE_PROFILE = "piper"
    SW_WORKER_DEPENDENCY_SET = "piper"
    SW_RUNTIME_FAMILY = "espeak"
    SW_PYTHON_VERSION = SW_PIPER_PYTHON_VERSION
    PYTHON_BASE = SW_PIPER_PYTHON_BASE
  }
  labels = { "io.seasonalweather.build.profile" = "piper" }
  tags = ["seasonalweather-worker:piper"]
}

target "espeak" {
  inherits = ["common"]
  dockerfile = "Dockerfile.worker"
  args = {
    SW_IMAGE_PROFILE = "espeak"
    SW_RUNTIME_FAMILY = "espeak"
  }
  labels = { "io.seasonalweather.build.profile" = "espeak" }
  tags = ["seasonalweather-worker:espeak"]
}

target "festival" {
  inherits = ["common"]
  dockerfile = "Dockerfile.worker"
  args = {
    SW_IMAGE_PROFILE = "festival"
    SW_RUNTIME_FAMILY = "festival"
  }
  labels = { "io.seasonalweather.build.profile" = "festival" }
  tags = ["seasonalweather-worker:festival"]
}

target "dectalk" {
  inherits = ["common"]
  dockerfile = "Dockerfile.worker"
  args = {
    SW_IMAGE_PROFILE = "dectalk"
    SW_ENGINE_PAYLOAD = "dectalk"
    SW_RUNTIME_FAMILY = "dectalk"
  }
  labels = { "io.seasonalweather.build.profile" = "dectalk" }
  tags = ["seasonalweather-worker:dectalk"]
}

target "legacy-tts" {
  inherits = ["common"]
  dockerfile = "Dockerfile.worker"
  args = {
    SW_IMAGE_PROFILE = "legacy-tts"
    SW_RUNTIME_FAMILY = "festival"
  }
  labels = { "io.seasonalweather.build.profile" = "legacy-tts" }
  tags = ["seasonalweather-worker:legacy-tts"]
}

target "voicetext-paul" {
  inherits = ["common"]
  dockerfile = "Dockerfile.worker"
  args = {
    SW_IMAGE_PROFILE = "voicetext-paul"
    SW_ENGINE_PAYLOAD = "voicetext-paul"
    SW_RUNTIME_FAMILY = "voicetext-paul"
    PYTHON_BASE = SW_VOICETEXT_PYTHON_BASE
  }
  labels = { "io.seasonalweather.build.profile" = "voicetext-paul" }
  tags = ["seasonalweather-worker:voicetext-paul"]
}

target "spfy" {
  inherits = ["common"]
  dockerfile = "Dockerfile.worker"
  args = {
    SW_IMAGE_PROFILE = "spfy"
    SW_ENGINE_PAYLOAD = "spfy"
    SW_RUNTIME_FAMILY = "spfy"
  }
  labels = { "io.seasonalweather.build.profile" = "spfy" }
  tags = ["seasonalweather-worker:spfy"]
}

target "maintenance" {
  inherits = ["common"]
  dockerfile = "Dockerfile.worker"
  args = { SW_IMAGE_PROFILE = "maintenance" }
  labels = { "io.seasonalweather.build.profile" = "maintenance" }
  tags = ["seasonalweather-worker:maintenance"]
}

target "development" {
  inherits = ["common"]
  dockerfile = "Dockerfile.worker"
  args = {
    SW_IMAGE_PROFILE = "development"
    SW_RUNTIME_FAMILY = "espeak"
  }
  labels = { "io.seasonalweather.build.profile" = "development" }
  tags = ["seasonalweather:development"]
}
