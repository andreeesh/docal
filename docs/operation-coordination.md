# Operation coordination

`scripts/operation_coordinator.py` provides cooperative exclusion for mutating
operations on one managed sites directory. It uses Linux `flock`, with no daemon
or third-party Python dependencies. This is the first coordination component;
it does not implement MySQL snapshots, recovery or restoration.

## Scope and lifecycle

The scope is the absolute, normalized sites root, including when that directory
or the destination site does not exist yet. Every existing path component is
opened with `O_DIRECTORY | O_NOFOLLOW`. Parent traversal, symlinks, unexpected
owners and writable non-sticky ancestors are rejected. `/tmp` is allowed as a
root-owned sticky parent. Repeated leading slashes normalize to a single slash.
Symlink aliases are rejected rather than creating a second lock domain.

All integrated operations using the same UID and root serialize, including
operations on different slugs. Different roots and different UIDs do **not**
serialize. A canonical path is a coordination key, not proof of site identity,
Docker ownership or snapshot membership. Renaming a live sites root, changing
mounts, changing configuration to another root, or changing users requires
quiescing operations first. Bind-mount aliases are outside this contract.

The lock is `/tmp/docal-operations-<uid>/<sha256(root)>.lock`. Its namespace is
fixed, independent of HOME, TMPDIR, XDG variables, checkout and Desktop launcher.
The directory must be owned by the current UID with mode `0700`; lock files must
be regular, singly linked, owned by that UID and mode `0600`. Lock metadata stores
format version 1 and the complete scope, so a hash collision or altered metadata
fails closed. Metadata is initialized under exclusion and fsynced. It contains
no SQL or credentials.

The lock directory must not overlap the sites root or `DOCAL_HOME`. Locks are
outside site deletion and normal Docal uninstall paths. Files are opened relative
to pinned directory descriptors with `O_NOFOLLOW` and `O_NONBLOCK`; FIFOs,
symlinks and unsafe files fail without waiting on a device. Ownership, modes and
inodes are checked before and after acquisition. The sites path is revalidated
after waiting. Replacement checks also run when a Python context exits.

Lock files are permanent and must **never be unlinked during operation**, including
after timeouts or crashes. All participants must share the same local Linux `/tmp`
and filesystem namespace. Do not mount these locks on NFS, SMB, Windows/DrvFS or
another filesystem without local Linux `flock` semantics. Keep them out of
automatic cleanup while Docal processes are alive. Reboot releases all kernel
locks; removing temporary lock state at reboot is safe once no processes survive.
This does not defend against malicious code running as the same UID/root that
can replace locks or deliberately bypass the coordinator.

Acquisition precedes Docker preflight, destination checks, confirmation prompts
and reservations. The holder remains responsible through subprocess completion
and cleanup. The default wait is 30 seconds, configurable with
`DOCAL_OPERATION_TIMEOUT` in the inclusive range 0–300 seconds. A timeout does
not check, create or delete a site, initialize config or contact Docker.

## Process handoff and API

Python callers use:

```python
from operation_coordinator import operation, child_options

with operation(sites_dir, timeout=30):
    # Validate current identity/resource ownership here, after acquisition.
    subprocess.run(command, check=True, **child_options())
```

`child_options(custom_env)` copies that environment and returns both `env` and
`pass_fds`. Omitting `pass_fds` would close the descriptor in Python subprocesses.
Safe Start's dump source and sink both receive it. Bash uses `lib-operation.sh`
to exec the coordinator and re-exec the original script before any mutation.

`DOCAL_OPERATION_FD` identifies an inherited open file description. It is not
an authorization boolean. Entry validates the descriptor's type, ownership,
mode, link count, inode and scope metadata against the canonical lock file,
then requires an exclusive kernel lock. A closed, forged or stale descriptor
fails; it never disables coordination. Nested calls duplicate the descriptor
and close only their own reference. They never issue `LOCK_UN`, which would
release exclusion for the parent as well.

Only one scope can be held by a logical operation. Reentrant calls in that scope
are allowed; nested calls changing scope fail instead of waiting. Future snapshot
mutators must acquire this operation lock **before** SnapshotStore's per-source
lock. Never acquire them in reverse order. SnapshotStore and read-only inventory
retain their existing API, format and behavior in this PR.

Python context state uses `ContextVar`, not global environment mutation. An
independent Desktop request must start with no inherited operation descriptor or
copied operation context; deliberate context/descriptor sharing means that work
belongs to the same operation. Keep operations synchronous within a context, or
use separate worker processes for independent requests. Do not pass the descriptor
to unrelated background services.

When the last holder exits, the OS releases the lock, including after SIGTERM,
SIGHUP or SIGKILL. A surviving child keeps the lock until it also exits. This
prevents releasing exclusion while a foreground child still runs. It also means
an arbitrary `exec`/WP-CLI child can keep the scope busy if it detaches and retains
the descriptor. Remote Docker workloads may survive their client process and
are **not** kept safe just by the kernel lock. No global operation journal or
automatic resume/rollback is provided here. Delete has a narrowly scoped,
durable resource receipt for explicit retries after partial removal.

## Coverage

Aliases follow the same policy as their primary command.

| Entry point | Coordination |
| --- | --- |
| `create`, `delete`, `start` normal and `--safe`, `stop` including Safe Start cleanup | Entire mutating command, before preflight/checks/confirmation |
| `import`, `pull` without `--dry-run`, `import-db`, `import-wpress` | Entire acquisition/import operation including nested setup and SQL children |
| `restart`, `rebuild`, `fix-rewrites`, `replace-url` | Entire command |
| `export-db` | Entire command; it can start MySQL and writes a dump |
| `wp`, `exec` | Entire foreground command; arbitrary actions are conservatively treated as mutations |
| `mail start/stop/enable/disable`, `proxy start/stop/restart`, `clean-certs` | Entire command within the selected sites scope |
| `config set`, `install`, `update`, `uninstall` | Selected sites scope only; not a global configuration/installer transaction |
| Direct `setup-wordpress.sh`, `safe_start()`/`safe_stop()`, `restore()`, non-dry `pull()` and their Python CLIs | Same coordinator, before destination checks; inherited calls join the parent |
| `help`, `version`, `list`, `info`, `logs`, `lint`, `doctor`, config reads, `mail status/url`, `proxy status`, `pull --dry-run` | No lock and no automatic Docker install/start preflight |
| `tunnel` mutations | **Not integrated**; background cloudflared/PID lifecycle needs separate coordination |
| Direct auxiliary scripts (`start-proxy.sh`, `mailpit-site.py`, permission/rewrite helpers, shell import libraries), `install.sh` | **Not independently integrated**; calls from protected foreground commands inherit their parent's lock |
| External Compose/Docker, older Docal versions, manually sourced libraries, WordPress/DB clients | **Not coordinated** |
| Internal `validate_database_source()` | Read-only observation under the same operation lock, before site/Engine resolution; no SnapshotStore lock |

Read-only scope resolution no longer persists default/legacy configuration;
the first coordinated mutation performs that initialization. `config get
sites_dir` still reports the inferred default when no explicit value or env
override exists. `config list/show` no longer creates an empty configuration.
Read commands may observe intermediate state; a lock-free listing is not a
transactional inventory. `pull --dry-run` still executes its documented remote
read-only probes, without reserving a local destination.

The scope excludes Docker-global resources shared by different roots, including
slug-derived container/volume names, Mailpit and Traefik. This PR does not change
those resources, labels, templates or volume layouts. Do not interpret protected
Mailpit/proxy commands as exclusion against a different sites root or user.

## Errors and interrupted operations

The Python API raises `OperationError` with `code`, `exit_code` and `as_dict()`.
The exec adapter emits this shape on stderr, with no command arguments or secrets:

```json
{"error":{"code":"OPERATION_BUSY","message":"Another Docal operation holds this sites root; retry after it finishes"}}
```

Existing Python command adapters retain human-readable stderr, include the stable
code and return its exit status. Desktop can use `as_dict()` directly.

| Code | Exit | Meaning |
| --- | --- | --- |
| `OPERATION_BUSY` | 75 | Deadline expired; no operation body executed |
| `OPERATION_UNSAFE_PATH` | 73 | Unsafe scope/directory, permissions, ownership or overlap |
| `OPERATION_LOCK_INVALID` | 73 | Invalid inherited descriptor, unsafe or replaced lock file |
| `OPERATION_SCOPE_MISMATCH` | 73 | Metadata/collision or nested scope mismatch |
| `OPERATION_IO` | 74 | Cannot safely acquire/validate filesystem lock state |
| `OPERATION_INVALID_ARGUMENT` | 64 | Invalid/nonfinite/unbounded timeout or missing command |

Underlying open failures, including rejected symlinks and inaccessible paths,
can be reported as `OPERATION_IO`; no operation proceeds on that error. An
interrupted initial metadata write can leave a permanent invalid lock file.
Do not automatically remove or repair it. Administrative repair requires first
quiescing all participants and verifying the directory, owner and scope.

`delete` retains its typed site-name confirmation. It verifies exact resource
ownership before `docker compose down -v` and disappearance afterwards, even
when Compose exits 0. Failure or uncertainty preserves site files, identity and
certificates. A private receipt binds verified volumes to the site/engine for
explicit retries after partial removal. Safe Start runtime must be stopped
explicitly before delete; delete does not remove its files early. See
[verified site deletion](site-deletion.md) for supported configurations,
postconditions, error codes, receipt lifecycle and limits.

## Validation and remaining prerequisites

`tests/test_operation_coordinator.py` uses independent processes, temporary sites
and a Docker mock that cannot fall through to a real daemon. It covers lock
contention before a UUID/destination exists, create/delete in both directions,
import/setup/delete handoff, Safe Start versus stop/delete, timeouts, signals,
surviving children, nested Bash/Python execution, wrong ownership/modes,
symlinks/FIFOs/hardlinks, scope collisions and altered metadata, read-only
commands, and deletion failure preserving identity/files/certificates. Owner and
I/O failure cases use injected stat/fsync failures; they do not require privileged
filesystem changes. Existing Safe Start tests cover its disposable DB isolation;
the 67 snapshot tests continue to cover SnapshotStore and orphan inventory.

Before enabling a real MySQL snapshot producer:

1. **P0** — Establish trusted site/Engine selection and continuity. The internal
   [source validator](database-ownership.md) now checks current identity and exact
   container/volume association under coordination, including visible cross-root
   collisions. It does not authenticate historical provenance or enroll identities.
   Slugs, paths, copied markers and checksums alone do not prove ownership.
2. **P1** — Complete or explicitly gate remaining mutating entry points, shared
   proxy/config lifecycle and legacy clients. A cooperative lock cannot prevent
   an external Compose command, SQL client or WordPress writer.
3. **P1** — Detect interrupted operations and Docker work surviving its client;
   design a journal/revalidation protocol before destructive recovery.
4. **P1** — Establish dump consistency, nontransactional-engine policy, health
   and version checks, exit/stream validation, disk limits and durable snapshot
   publication. A held lock alone does not make a dump consistent.

Orphan recovery still requires explicit confirmation into a new isolated target
with an empty, ownership-verified volume. The coordinator grants neither recovery
authorization nor permission to overwrite an existing installation.
