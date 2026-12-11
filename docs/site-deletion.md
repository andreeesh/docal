# Verified site deletion

`docal delete <site>` holds the shared operation lock and requires the user to
type the site slug. `scripts/delete_resources.py` verifies Docker ownership and
removal before Bash removes certificates, the site directory or its snapshot
identity. A successful Compose exit is necessary but insufficient: Compose can
return **0** while reporting `Resource is still in use` for a named volume.

## Preconditions and ownership

The helper pins the canonical project directory, `docker-compose.yml`, `.env`,
project name and all profiles explicitly. Ambient `COMPOSE_*` selectors and
implicit override files do not select deletion targets. Its supported layout is
the existing Docal template: `db`, `wordpress`, `wp-init`, local named volumes
`db-data` and `db-socket`, and external network `docal-proxy`. Custom layouts,
external volumes, anonymous mounts and unexpected project resources fail closed.
This changes no templates, volume layout or snapshot identity format.

Before invoking `down -v`, it obtains successful, complete container and volume
inventories, including stopped containers. Both resources selected by Compose
project labels and collisions at the configured container/volume names are
checked. Container inspection must provide an exact ID, Compose project,
service, config hash, working directory, config-file path and mounts matching
the resolved configuration. A matching slug alone is insufficient. Named volumes
must have matching project/logical-volume labels, local driver/scope, creation
time, mountpoint and no driver options. Each present volume must also be mounted
by a verified container, or match a prior deletion receipt exactly.

Containers from another directory with the same project name, unlabelled name
collisions and volumes without verified provenance block deletion. Successful
enumeration with no containers or volumes is valid, including sites that never
finished provisioning. An inspect failure is not treated as absence.

The shared external `docal-proxy` network is never a site deletion target. The
helper neither removes foreign containers holding a volume nor runs forced
cleanup, `--remove-orphans`, image removal or Docker prune.

If `.docal-safe-runtime` exists, delete stops before cleanup with
`DELETE_SAFE_RUNTIME`. Run `docal stop <site>` and inspect its result first. This
explicit prerequisite keeps preview files intact if normal deletion later fails;
delete no longer performs early Safe Start cleanup. Safe Start's own start/stop
implementation and database isolation are unchanged.

## Partial deletion and retry

Compose volume labels do not bind a volume to a site path. After containers have
been removed, those labels alone cannot safely authorize a second deletion.
Before any Docker removal, the helper durably publishes a private receipt in
`DOCAL_HOME/delete-receipts/<sha256(canonical-site-path-as-JSON)>.json`.

The receipt binds version 1, Docker Engine ID, canonical site path and directory
device/inode, hashes of `.env` and Compose input, a hash of resolved configuration,
original container IDs and verified volume metadata. It contains no SQL,
container environment or credentials. Directory descriptors, no-follow opens, file type, owner, mode and
single-link checks reject unsafe state. The directory is `0700`, receipts are
`0600`; publication uses an exclusive temporary file, file fsync, no-overwrite
hard-link publication, temporary-link removal and directory fsync. No removal
runs if publication fails. An interrupted publication may require inspection;
it never authorizes deletion with incomplete evidence.

Receipts are outside site files so a failed deletion leaves the site unchanged.
An overlap between the receipt directory and the site, in either direction,
is rejected before creating receipt state, including with custom Docal paths.
They are evidence for this one deletion, not a global operation journal,
snapshot ownership registry, recovery authorization or automatic rollback.

The helper rechecks inputs, daemon identity and resource metadata before running
Compose. Afterwards it requires a successful exit and fresh inventories showing
no expected project containers, no original container IDs and neither named
volume. An error, timeout, remnant or inconclusive query returns nonzero before
file/certificate removal. Diagnostics identify pending resources and explicitly
say that files and identity were preserved. Docker may already have removed
other resources; they are not recreated automatically.

Once a retaining container has been independently inspected and its mount
released by its owner, run the same confirmed `docal delete` again with the same
site, `DOCAL_HOME`, configuration and Docker Engine. The receipt proves the
remaining volume's prior association without requiring surviving containers.
Previously removed resources need not reappear. A verified successful removal
retires the receipt and permits the existing site/certificate cleanup.

Moved/recreated sites, new containers, replaced volumes, changed configurations
or engine, missing receipts or unsafe/corrupt receipts fail conservatively when provenance cannot
be established. Do not delete receipts to bypass these checks. There is no
automatic repair, reassociation or cleanup command; inspect the state manually.
In particular, starting/reconfiguring a partially deleted site can replace a
volume and invalidate its receipt. Resolve deletion before resuming other work.

## Errors and limits

The helper returns nonzero and emits a JSON error with `code` and `message` on
stderr. The Bash CLI adds the preservation diagnostic and returns 1.

| Code | Meaning |
| --- | --- |
| `DELETE_INCOMPLETE` | Compose failed or managed resources remain, including exit 0 with remnants |
| `DELETE_DOCKER_UNAVAILABLE` | A query failed or a Docker invocation timed out |
| `DELETE_UNVERIFIED` | Invalid/ambiguous ownership, configuration, inventory, receipt or filesystem state |
| `DELETE_SAFE_RUNTIME` | Explicit Safe Start stop is required before deletion |

This is cooperative local-Linux coordination. External Docker/Compose clients,
different roots/users and old Docal versions do not honor the lock. Repeated
inspection detects observed changes but is not an atomic Docker transaction.
Do not run those writers concurrently. Docker administrators or malicious code
with the same UID can forge labels/state; this is not a security boundary against
them. Docker volumes expose no immutable object ID: retry compares the full
recorded creation/driver/label/location metadata and cannot distinguish a
deliberately recreated, identical metadata record. No resources are selected
solely by human names, and uncertainty blocks automatic deletion.

The guarantee is that Docal does not delete site files, identity or certificates
before conclusive resource checks. It cannot prevent WordPress/external writers
from changing content, and it does not make the subsequent filesystem cleanup
transactional. See [operation coordination](operation-coordination.md) for the
remaining prerequisites before a real MySQL snapshot producer.

`tests/test_delete_resources.py` uses temporary synthetic sites and a stateful
Docker executable with explicit exit-0/remnant outcomes. It covers both volumes,
containers, nonzero exits, incomplete/unavailable inspection, collisions,
unwitnessed volumes, empty sites, partial retries, replaced volumes/engines,
unsafe receipts, Safe Start gating and preservation of files/identity/certificates.
