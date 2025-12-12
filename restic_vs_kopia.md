# Kopia vs Restic Behavioral Differences

## Repository Connection

| Aspect | Kopia | Restic |
|--------|-------|--------|
| Config | `--config-file /path/to/config` | `-r <repo>` flag on every command |
| Env var | `KOPIA_CONFIG_PATH` | `RESTIC_REPOSITORY` |
| Cloud | Built-in providers | Uses rclone backends (`rclone:remote:path`) |

## Password Management

| Aspect | Kopia | Restic |
|--------|-------|--------|
| Env var | `KOPIA_PASSWORD` or `KOPIA_PASSWORD_<REPO>` | `RESTIC_PASSWORD` or `RESTIC_PASSWORD_<REPO>` |
| File | N/A | `--password-file` flag or `RESTIC_PASSWORD_FILE` |
| Command | N/A | `--password-command` or `RESTIC_PASSWORD_COMMAND` |

## Snapshot/Backup

| Aspect | Kopia | Restic |
|--------|-------|--------|
| Create | `kopia snapshot create <path>` | `restic backup <path>` |
| List | `kopia snapshot list` | `restic snapshots` |
| Latest | Uses --last in older versions | Uses `--latest N` flag |
| JSON output | `--json` | `--json` |

## Retention/Policies

| Aspect | Kopia | Restic |
|--------|-------|--------|
| Model | Declarative (stored in repo) | Imperative (pass flags each time) |
| Set policy | `kopia policy set --keep-daily 7` | N/A (not stored) |
| Apply | Automatic on snapshot | `restic forget --keep-daily 7 --prune` |
| Prune | Separate `kopia maintenance` | Optional `--prune` flag with forget |

**Key difference**: Restic retention is imperative - you must store policies in your config and pass them to `forget` each time. This is handled by storing `retention:` in YAML.

## VSS (Windows Shadow Copy)

| Aspect | Kopia | Restic |
|--------|-------|--------|
| Enable | Policy flag `--enable-volume-shadow-copy` | `--use-fs-snapshot` per backup |
| Reliability | Known issues | Works well |
| Per-run | Policy-based | Command flag |

## File Search

| Aspect | Kopia | Restic |
|--------|-------|--------|
| Search | Manual iteration over snapshots | Native `restic find <pattern>` |
| Pattern | Custom | Glob patterns |
| Cross-snapshot | Script iterates | Native support |

**Key improvement**: Restic's native `find` command made the file search script much simpler.

## Cloud Sync

| Aspect | Kopia | Restic |
|--------|-------|--------|
| Built-in | `kopia repository sync-to rclone --flat` | N/A |
| Method | Built-in sync | Separate `rclone sync` or direct rclone backend |
| Direct cloud | Limited | `restic -r rclone:remote:path` works directly |

**Implementation**: We use either:
1. Local repo + `rclone sync` (sync-to in config)
2. Direct rclone backend as repo path

## Repository Integrity

| Aspect | Kopia | Restic |
|--------|-------|--------|
| Check | `kopia maintenance run` | `restic check` |
| Repair | Limited | `restic check --read-data` |

## Mount/Restore

| Aspect | Kopia | Restic |
|--------|-------|--------|
| Mount | Works on all platforms | Not supported on Windows |
| Restore | `kopia restore <snapshot> <dest>` | `restic restore <snapshot> --target <dest>` |

**Note**: Added `--restore` option to find-files.py for Windows users since mount doesn't work.
