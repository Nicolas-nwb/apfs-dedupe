# apfs-dedupe — reclaim disk space on APFS, safely

Your disk is full of duplicates. Same file, copied across projects, cached by tools, duplicated by backups. `apfs_dedupe.py` finds every byte-identical file in your folders and replaces them with **APFS clones** — transparent, copy-on-write references that share physical storage while keeping each file independent. No hard links, no symlinks, no data loss. Just space back.

## Install

```zsh
pip install git+https://github.com/neoroth/apfs-clone-dedupe
```

Then run:

```zsh
apfs-dedupe "$HOME/Documents"
```

```mermaid
flowchart LR
    subgraph BEFORE["Before: 2× the storage"]
        A["file_a.txt"] --- A1["📦 10 MB"]
        B["file_b.txt"] --- B1["📦 10 MB"]
    end
    subgraph AFTER["After apfs-dedupe: 10 MB freed"]
        A2["file_a.txt"] --- SHARED["📦 10 MB shared"]
        B2["file_b.txt"] --- SHARED
    end
    BEFORE -->|"apfs_dedupe.py"| AFTER
```

Each file keeps its own inode, permissions, timestamps, ACLs, and extended attributes. Write to one — the other stays untouched, thanks to APFS copy-on-write. Delete one — the other survives. The only thing that changes is the disk space they occupy.

## How it works

1. **Scan** — walks your folders, hashes every regular file (SHA-256), groups identical ones
2. **Verify** — byte-by-byte comparison within each group (hashes alone are not trusted)
3. **Clone** — replaces each duplicate with an APFS clone via `fclonefileat`, then proves the blocks are actually shared
4. **Restore** — copies back the original metadata (permissions, flags, ACLs, xattrs, resource fork)

The result is invisible to every application. Your files are exactly where you left them, with the same names, the same metadata, and the same behavior on write.

```mermaid
flowchart LR
    subgraph BEFORE["Before: 2 files, 1 copy on disk"]
        A["file_a.txt"] --> SHARED["📦 10 MB shared storage"]
        B["file_b.txt"] --> SHARED
    end
    subgraph AFTER["After editing file_a.txt"]
        A2["file_a.txt"] --> PRIVATE["2 MB private (changed blocks)"]
        A2 --> SHARED2["8 MB still shared"]
        B2["file_b.txt"] --> SHARED2
    end
    BEFORE -->|"edit file_a.txt"| AFTER
```

Only the blocks that actually changed are written separately. The rest stays shared — APFS copy-on-write at the block level, not the file level. This is what makes clones fundamentally different from copies: you don't pay the full price when you modify one side.

## Quick start

```zsh
python3 apfs_dedupe.py "$HOME/Documents/GITs"
```

Deduplicate across several folders on the same APFS volume:

```zsh
python3 apfs_dedupe.py "$HOME/Documents/GITs" "$HOME/Music" "$HOME/Photos"
```

All paths must be on the same APFS volume. If one path is contained within another, it is silently ignored.

## Subcommands

| Command | What it does |
|---|---|
| `audit <paths>` | Scan only — produces a JSON report, no writes |
| `apply <paths>` | Scan + deduplicate (default) |
| `recover <paths>` | Clean up after an interrupted run |

```zsh
# Preview only
python3 apfs_dedupe.py audit "$HOME/Documents" > audit.json

# Deduplicate
python3 apfs_dedupe.py apply "$HOME/Documents"

# Recover from a crash or Ctrl-C
python3 apfs_dedupe.py recover "$HOME/Documents"
```

## Safety first

This tool is built for the paranoid. Every write is a multi-check transaction:

- **No trust in hashes** — SHA-256 groups candidates, but every clone is confirmed by byte-by-byte comparison
- **Open-file detection** — `lsof` checks before every write; open files are never touched
- **Atomic swap** — `renameatx_np(RENAME_SWAP)` exchanges the clone and the original atomically. The original stays on disk until content and metadata are verified
- **File-descriptor safety** — every directory and file is held open by FD during the transaction. The current path is re-verified just before the swap; rollback uses the FD, never a path that could have been recreated elsewhere
- **Graceful interrupt** — a single `Ctrl-C` finishes the current transaction before stopping. No half-swapped files
- **Recovery** — `recover` re-verifies every pending temporary against the journal before cleaning up. If the target changed, it refuses and preserves the original

## Limitations

- **APFS only** — requires `fclonefileat` and `renameatx_np`. Other filesystems are ignored
- **Regular files only** — symlinks, existing hard links, sparse files, compressed files, and dataless files are skipped
- **Inactive tree** — close editors, builds, cloud sync, and containers before running. A micro-window between the last check and the rename cannot be closed by any userspace API
- **`com.apple.provenance`** — recent macOS versions may add this protected attribute to new clones. The tool never removes it and never disables SIP. The addition alone is tolerated for non-executable, non-bundle files (plain text, JS, PHP, etc.) when all other metadata matches exactly. Executables, `.app` bundles, `.dylib`, `.so`, and Mach-O/ELF/PE binaries are excluded from this exception
- **Not for Time Machine, Docker.raw, or managed volumes** — target only regular APFS bind mounts on the host

## Integration test

A disposable APFS volume test suite is included:

```zsh
tests/run_apfs_integration.sh /path/to/a/small/git/repo
```

Requires Docker (uses `alpine:3.21` by default). Creates a 1 GB APFS sparse bundle, copies a real Git tree twice, measures space savings, and runs the full test battery — copy-on-write, rollback, recovery, and Docker bind-mount isolation. The source Git tree is verified unchanged before and after.

## Contributing

Pull requests, issues, and ideas are welcome. Found a bug, have a use case this doesn't cover, or just want to make the tool better? Open an issue or submit a PR — every contribution is reviewed.

Before sending a pull request, make sure the existing tests pass:

```zsh
python3 -m unittest tests.test_apfs_dedupe
```

New features should include tests. The integration test suite requires macOS + Docker and is run separately.
