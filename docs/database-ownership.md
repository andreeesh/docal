# Read-only MySQL source ownership

`scripts/db_ownership.py` validates the **current association** of an existing
MySQL container and its two volumes with a selected Docal site. It is an internal
Python API, independent of deletion, with no snapshot CLI or lifecycle commands.
It does not read SQL, create a marker, dump a database, publish a snapshot, repair
resources or authorize recovery. Existing manifests, volumes, Compose templates,
delete receipts and public commands remain unchanged.

## Trust and caller contract

The caller supplies an expected site UUID, expected Docker Engine ID and an
explicit local Unix socket. Obtain these from the caller's trusted site/engine
selection; blindly copying the inspected marker or `docker info` into these
arguments is not independent evidence. Missing expectations return `AMBIGUOUS`.
This component does not introduce an identity-enrollment or adoption workflow.
Sites that have never acquired a snapshot marker are not automatically enrolled.

The supported environment is a local Linux filesystem (including Linux storage
inside WSL2), owned by a trusted UID, with trusted Docker/Compose executables and
daemon administrators. The coordinator validates path components; site/config
files are opened through descriptors with no symlink following, checked for
ownership, regular type, single link, writable permissions and bounded size.
The snapshot marker retains SnapshotStore's stricter private-file/path-binding
contract. A marker copied to another path fails; a renamed/reinstalled site needs
an explicit identity/recovery design, never implicit adoption by this validator.

Compose labels are assertions by a trusted daemon, not signatures. Existing
volumes do not contain an immutable Docal UUID or owner/root label. Consequently,
`VALID` cannot prove who originally created the bytes, detect an administrator
forging all metadata, or distinguish an identical-site-path clone with copied
credentials/marker and deliberately recreated resources. A first observation is
**not** authenticated historical provenance. Cross-root collisions visible in
container paths, project files, expected identity or volume consumers fail closed.
Different UIDs are excluded by filesystem ownership; a privileged actor bypassing
those boundaries is outside the model. Bind aliases, daemon-host filesystem
aliases and unlisted host processes are not globally discoverable through Docker.

The optional `previous_binding` compares a prior observation's fingerprint with
the current site inode/configuration, identity, Engine, container/image IDs and
volume metadata. It detects visible replacements/configuration changes, not
changes to SQL contents. Docker volumes have no immutable UUID; matching creation
timestamps, names and labels cannot provide an anti-forgery guarantee.

## Validation sequence

1. Acquire `operation(sites_dir)` before resolving the site, reading its marker
   or issuing Docker queries. Join a verified inherited lock for nested calls.
2. Require a single safe slug immediately below the canonical sites root. Read
   `docker-compose.yml`, `.env` and the existing marker without changing them.
   Reject any Safe Start runtime until its normal explicit stop/cleanup finishes.
3. Pin the Unix endpoint, project directory, Compose file, env file, project name
   and all profiles. Ignore ambient `DOCKER_*`/`COMPOSE_*` selectors, preserving
   only Docker's configuration location for the trusted CLI/plugin installation.
   Compare the expected Engine ID and require a Linux Engine and absolute data root.
4. Read the effective configuration and service hashes. The supported layout is
   Docal's three services (`db`, `wordpress`, `wp-init`), two default local named
   volumes (`db-data`, `db-socket`) and external `docal-proxy`. Require the expected
   MySQL image reference, container names and service mount configuration.
5. List **all** containers, including stopped containers, and inspect them by real
   ID. Cross-check project, service, canonical working directory, exact Compose
   file, config hash, image reference/ID and mounts. Reject duplicate/unknown
   project services, conflicting expected names and extra project volumes.
6. Inspect both volumes, checking logical/project labels, name, local driver/scope,
   absence of driver options, creation metadata and the daemon's default volume
   mountpoint. Require db-data at `/var/lib/mysql` and db-socket at
   `/var/run/mysqld`, with the expected RW mounts. WordPress/wp-init may share only
   the socket volume. Reject any foreign consumer, including a stopped/read-only
   holder or bind mount exposing a volume path, ancestor or descendant.
7. Repeat the complete holder/resource inventory and configuration, Engine and
   identity checks. Changes, incomplete queries or unsupported evidence cannot
   produce `VALID`. Return only after lock-exit validation succeeds.

`scripts/docker_readonly.py` owns the bounded query transport. Its private command
allowlist permits only `info`, `compose config`, container list/inspect and volume
list/inspect. Container projections omit Env, command arguments, health logs and
filesystem contents. Compose configuration necessarily contains interpolated
values in memory; raw output/errors/configuration are never returned or logged.
No registry digest resolution, build, pull, exec, preflight or daemon start occurs.
See Docker's [Compose config reference](https://docs.docker.com/reference/cli/docker/compose/config/)
for the normalization and service-hash queries.

Before invoking Compose, a conservative syntax gate accepts generated block YAML
or JSON and rejects external dependencies (`include`, `extends`, `env_file`,
`label_file`, configs/secrets, providers/models, volumes-from) and YAML indirection.
It is not a general YAML parser. Compose still performs parsing and normalization;
unsupported customizations return ambiguity instead of resolving external files
or fetching remote configuration. There is no new YAML/library dependency.
Modified db commands/entrypoints, custom drivers/options, alternate layouts,
remote Engine endpoints and multi-file Compose deployments are unsupported.

Queries share a 30-second deadline (configurable up to 120 seconds), a 4 MiB
combined stdout/stderr limit per process, at most 512 containers and 4096 volume
names. Exceeding these limits returns ambiguity, never a truncated valid inventory.
Failed queries and malformed/duplicate-key JSON have stable codes without raw
Docker diagnostics. Timeout cleanup kills only the private query client group,
never containers or the daemon.

## Structured API

```python
from db_ownership import validate_database_source

result = validate_database_source(
    managed_sites_root, selected_slug,
    expected_site_id=trusted_site_id,
    expected_engine_id=trusted_engine_id,
    docker_host=selected_local_unix_socket,
    previous_binding=prior_binding_or_none,
    lock_timeout=30,
    query_timeout=30,
)
response = result.to_dict()
```

The detached JSON response has `format_version: 1`, `status`, `code`, `readiness`,
`readiness_code` and `source`. `source` is null unless ownership is valid; otherwise
it contains the existing identity (`site_id`, `path_binding`), Engine/container/
image IDs, state and health, volume fingerprints and a binding fingerprint. No
absolute paths, raw labels, credentials, environment values, commands or SQL are
returned. Fingerprints are change detectors, not authentication or authorization.

| Status / readiness | Meaning |
| --- | --- |
| `VALID` | All required current-association evidence matches under the documented trust model |
| `INVALID` | A concrete identity, Engine, image, mount, volume or prior-binding discrepancy was found |
| `AMBIGUOUS` | Missing evidence, collision, unsupported layout, changing state, busy scope or inconclusive query |
| `READY` | Ownership valid; container is running, healthy, not paused/restarting/dead |
| `NOT_READY` | Ownership valid; MySQL stopped, unhealthy, starting or without a positive health signal |
| `UNKNOWN` | Ownership not established |

`READY` is only Docker's readiness signal. No SQL handshake, server-version query,
engine inventory or consistency check is made. It does not yet enable a producer.

| Stable code or family | Meaning |
| --- | --- |
| `DB_OWNERSHIP_VALID` | Current ownership evidence matches |
| `DB_READY`, `DB_NOT_RUNNING`, `DB_NOT_HEALTHY`, `DB_NOT_VERIFIED` | Separate readiness codes |
| `DB_EXPECTATION_REQUIRED`, `DB_ARGUMENT_INVALID`, `DB_QUERY_ARGUMENT_INVALID` | Missing trusted anchors or invalid API arguments |
| `DB_IDENTITY_MISSING`, `DB_SITE_INPUT_MISSING` | Required identity/configuration unavailable; no creation |
| `DB_IDENTITY_MISMATCH`, `DB_IDENTITY_INVALID`, `DB_SITE_IDENTITY_MISMATCH` | Expected UUID, marker format or path binding mismatch |
| `DB_UNSAFE_SITE`, `DB_INPUT_LIMIT`, `DB_SAFE_RUNTIME_ACTIVE` | Unsafe/bounded input or outstanding Safe Start runtime |
| `DB_ENGINE_MISMATCH`, `DB_ENGINE_UNSUPPORTED` | Wrong Engine or unsupported platform/data root |
| `DB_COMPOSE_UNSUPPORTED`, `DB_CONFIG_MISMATCH`, `DB_CONFIG_HASH_MISMATCH`, `DB_MYSQL_CONFIGURATION` | Unsupported or inconsistent effective configuration |
| `DB_VOLUME_CONFIGURATION`, `DB_VOLUME_MISMATCH`, `DB_MOUNT_MISMATCH`, `DB_CONTAINER_MISMATCH`, `DB_IMAGE_MISMATCH` | Configuration and resource evidence disagree |
| `DB_RESOURCES_MISSING`, `DB_RESOURCE_COLLISION`, `DB_VOLUME_SHARED` | Missing resources, ambiguous project/paths or foreign volume consumers |
| `DB_STATE_CHANGED`, `DB_SOURCE_REPLACED` | Changed during inspection or different from a prior binding |
| `DB_METADATA_INCOMPLETE`, `DB_INVENTORY_INCOMPLETE`, `DB_INSPECTION_INCOMPLETE` | Malformed/incomplete metadata or filesystem inspection |
| `DB_QUERY_FAILED`, `DB_QUERY_TIMEOUT`, `DB_QUERY_LIMIT`, `DB_QUERY_FORBIDDEN` | Query failure, deadline, limit or forbidden command |

Coordinator errors retain the existing `OPERATION_*` codes and return ambiguity.
Other SnapshotStore identity errors retain their existing code prefixed with
`DB_`; unavailable inputs are ambiguous, rejected identity metadata is invalid.
This API returns structured observations, with no new process exit-code contract.

## Coordination and limits

The operation lock is acquired first. The validator never acquires SnapshotStore's
inner archive lock, so there is no reversed lock order. Query subprocesses inherit
the verified descriptor. The coordinator's permanent private lock directory and
metadata are the only intentional persistent writes; site, identity, snapshot
store, Docker configuration and resources are read-only. Ordinary filesystem
access-time accounting by Compose/OS is not a no-write guarantee at block level.

Exclusion is cooperative for a UID and canonical sites root. External Docker,
legacy clients, other roots/users, host processes and SQL/WordPress writers remain
outside it. Two scans detect many changes, but cannot make daemon queries atomic
or rule out changes immediately afterwards. A returned observation is **not a
lease**. A future producer must keep the outer operation lock, revalidate its
trusted selection and binding immediately before use, pin real IDs and verify
again around critical work. Container deletion/recreation, engine changes or
unverifiable evidence must abort rather than silently selecting a replacement.

No delete logic was extracted or changed: deletion's resource receipt and retry
contract remain separate. Its historical volume evidence is not an ownership
shortcut for snapshots. There is no public CLI initialization or backend service.

## Tests and producer prerequisites

[The test runner](../tests/test_db_ownership.sh) uses synthetic temporary fixtures
and a Docker executable mock with no real-daemon fallback. Tests cover missing/
copied/corrupt identity, unsafe files, traversal, both volumes and foreign holders,
cross-root/project collisions, replacement/change detection, incomplete queries,
bounded output/timeouts, stopped/unhealthy sources and secret-free responses.
Independent processes verify exclusion against delete, start and Safe Start before
Docker preflight, contention in the other direction, and nested lock inheritance.
Existing snapshot, coordinator, delete, Safe Start and Mailpit tests remain intact.

Real QA must use a separate disposable Engine, synthetic sites and inventories
before/after each observation. It must include valid and foreign-holder/collision
cases, with only verified QA resources removed afterwards. Mocks cannot substitute
for unavailable isolated Docker QA.

Before real MySQL snapshots are enabled:

1. **P0:** define trusted identity/Engine enrollment and continuity across rename,
   reinstall or orphan recovery; never infer permission from a slug, copied marker
   or a first valid observation. Recovery still requires a new isolated target.
2. **P1:** keep coordination around the producer and revalidate exact source IDs;
   explicitly gate remaining legacy/external mutation paths and interrupted work.
3. **P1:** establish server/version and SQL connectivity checks, dump consistency,
   nontransactional-engine policy and treatment of active writers.
4. **P1:** verify process/stream completion, disk capacity, cancellation, private
   staging, safe cleanup and durable publication before exposing any snapshots.
