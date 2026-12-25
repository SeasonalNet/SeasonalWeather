# Synthetic benchmark reference (not production evidence)

- UTC window: 2026-12-25T02:02:50.532688+00:00 to 2026-12-25T02:03:03.231547+00:00

## Workload profile

- `api_concurrency`: `8`
- `dataset`: `p7-06-synthetic-v1`
- `fanout`: `32`
- `fixture_sha256`: `4beb74105397e490f30ba01ac40c3283df8448fd94dca12000eeb800fd761b86`
- `operations`: `16`
- `warmup`: `8`
- `windows`: `5`

## Build

- `build_id`: `bld-a252e1f64cdc6b2d`
- `build_identity`: `seasonalweather-0.18.0a7.dev52+gb256fbf01.d20261221-4ce30475dc33-dirty`
- `build_source_timestamp`: `2026-12-25T01:42:31Z`
- `capability_manifest_version`: `1`
- `configuration_schema`: `{'minimum': 1, 'maximum': 1}`
- `diagnostic_catalog_version`: `1`
- `diagnostic_schema_version`: `1`
- `dirty_tree`: `True`
- `git_commit`: `4ce30475dc3351321bdee5748e3ade82577dd518`
- `git_describe`: `v0.18.0-alpha.6-71-g4ce30475`
- `image_profile`: `source`
- `job_payload_schema_versions`: `[1]`
- `job_result_schema_versions`: `[1]`
- `project`: `seasonalweather`
- `python_version`: `3.15.3`
- `schema_version`: `1`
- `software_version`: `0.18.0a7.dev52+gb256fbf01.d20261221`
- `source_date_epoch`: `1798162951`
- `swwp_protocol_versions`: `[1]`
- `target_platform`: `x86_64`
- `validation_protocol_versions`: `[1]`

## Configuration

- `reload_final_generation`: `88`
- `reload_initial_generation`: `0`
- `reload_measured_start_generation`: `8`
- `scope`: `disposable reload fixture`
- `tts_assignment_generation`: `1`

## Hardware

- `allowed_cpus`: `16`
- `architecture`: `x86_64`
- `cpu_model`: `AMD Ryzen 7 9800X3D 8-Core Processor`
- `logical_cpus`: `16`
- `memory_bytes`: `32726515712`

## Software

- `fastapi`: `0.139.0`
- `httpx2`: `2.12.0`
- `kernel`: `7.3.10-300.fc45.x86_64`
- `psycopg`: `3.3.6`
- `pydantic`: `2.13.4`
- `python`: `3.15.3`
- `pyyaml`: `6.0.3`
- `sqlalchemy`: `2.0.51`
- `sqlite`: `3.55.0`
- `starlette`: `1.6.0`
- `websockets`: `15.0.1`

## Measured operations

| Scenario | Ops/s | p50 ms | p95 ms |
|---|---:|---:|---:|
| api_load | 4513.29 | 1.1958 | 2.2643 |
| external_requests | 8846.18 | 0.1101 | 0.1252 |
| archive_writes | 4083.72 | 0.2350 | 0.2490 |
| spatial_queries | 48634.88 | 0.0199 | 0.0246 |
| tts_workers | 3439.80 | 0.2726 | 0.3211 |
| event_fanout | 120158.19 | 0.0081 | 0.0083 |
| configuration_reload | 7.09 | 136.5397 | 155.0001 |
| swwp | 1685.78 | 0.5875 | 0.6232 |
