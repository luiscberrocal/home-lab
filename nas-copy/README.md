# nas-copy

Copies a folder from this Mac to a mounted NAS share, with a progress bar.
Unlike a Finder copy, it can be interrupted: run the same command again and
it skips everything that already arrived.

## Requirements

- [`uv`](https://docs.astral.sh/uv/), which installs the Python dependencies
  on the first run.
- The NAS share mounted in Finder (*Go → Connect to Server*, for example
  `smb://192.168.1.50/media`). It then appears under `/Volumes`:

  ```bash
  ls /Volumes
  ```

## Quick start

Run these from the root of the repository.

```bash
# 1. Preview: lists what would be copied and writes nothing
uv run --script nas-copy/copy_to_nas.py ~/Movies/Family /Volumes/media --dry-run

# 2. Copy
uv run --script nas-copy/copy_to_nas.py ~/Movies/Family /Volumes/media
```

The folder itself goes inside the destination, as in Finder: this creates
`/Volumes/media/Family`. The destination (`/Volumes/media`) must already
exist; the script never creates it.

Quote paths that contain spaces: `"/Volumes/media/Home Videos"`.

### Finishing a copy that Finder started

1. Stop the Finder copy, so that two programs don't write the same files.
2. Use the folder you dropped the files into as the destination.
3. Run with `--dry-run`. "Already on the NAS" should show what Finder
   finished. If it shows 0 files, the destination is probably wrong.
4. Run it without `--dry-run`. Answer `y` if it asks to replace files that
   Finder left half-copied.

## Options

| Option | Effect |
|---|---|
| `-n`, `--dry-run` | List what would be copied, then stop |
| `-y`, `--yes` | Replace differing files on the NAS without asking |
| `--keep-newer` / `--no-keep-newer` | Keep, or replace, differing NAS files that are newer than the Mac's |
| `--help` | Show the help |

## What happens to files already on the NAS

| File on the NAS | Result |
|---|---|
| Same size and modified time | Skipped |
| Different, and newer, with `--keep-newer` | Kept, and listed with both sizes |
| Different, in any other case | Replaced, after asking once for all of them |
| Not on the Mac | Left alone |

Answering no to the question stops the run before anything is copied.

## Configuration

The settings are optional. They save you from typing the same paths every
time, and adjust the script to your NAS and network.

```bash
cp nas-copy/.env.example nas-copy/.env     # then edit nas-copy/.env
uv run --script nas-copy/copy_to_nas.py    # uses the paths from .env
```

`.env` is git-ignored, so your paths stay out of the repository. When a
value is set in more than one place, the first of these wins:

1. The command line
2. A variable in the shell: `NAS_COPY_RETRIES=5 uv run --script ...`
3. `nas-copy/.env`
4. The default in `settings.py`

### Paths

| Variable | Default | Meaning |
|---|---|---|
| `NAS_COPY_SOURCE` | none | Folder on the Mac to copy |
| `NAS_COPY_DESTINATION` | none | Existing NAS folder that will contain it |

Set both if you copy the same folder regularly. Otherwise leave them out
and pass the paths on the command line. To give only a destination on the
command line you must give the source too, because the first path is always
the source.

### What to copy

| Variable | Default | Meaning |
|---|---|---|
| `NAS_COPY_EXCLUDE` | `[".DS_Store"]` | File and folder names to skip |
| `NAS_COPY_KEEP_NEWER` | `false` | Same as `--keep-newer` |
| `NAS_COPY_MTIME_TOLERANCE` | `2.0` | Seconds two modified times may differ and still count as equal |

- **`NAS_COPY_EXCLUDE`**: use it to leave out files you can recreate, such as
  caches or `node_modules`. It is a JSON list, so use double quotes inside
  the brackets and single quotes around them. Patterns such as `*.tmp` are
  allowed. They match names at any depth, not paths, and upper and lower
  case matter. Your list replaces the default, so include `.DS_Store` again.
- **`NAS_COPY_KEEP_NEWER`**: set it to `true` if you also edit files directly
  on the NAS, so the Mac's older version doesn't overwrite them. Leave it
  off when finishing a Finder copy: a half-copied file can look newer and
  would be kept. If a listed file looks too small on the NAS, delete that
  copy and run again.
- **`NAS_COPY_MTIME_TOLERANCE`**: some network shares round times. Raise it
  slightly if files that were just copied are offered again on the next run.
  A high value can hide a real change that leaves the size the same.

### Speed and reliability

| Variable | Default | Meaning |
|---|---|---|
| `NAS_COPY_CHUNK_MIB` | `4` | MiB read and written at a time |
| `NAS_COPY_RETRIES` | `2` | Extra attempts for a file that fails |
| `NAS_COPY_RETRY_DELAY` | `5.0` | Seconds to wait between attempts |

- **`NAS_COPY_CHUNK_MIB`**: the default is fine for most networks. You can
  try 8 or 16 for large files on fast Ethernet. A smaller value makes the
  progress bar move more often on slow Wi-Fi.
- **`NAS_COPY_RETRIES`** and **`NAS_COPY_RETRY_DELAY`**: raise them if
  individual files fail with brief errors. They don't help when the share is
  unmounted, because the script then stops at once.

## Examples

A regular copy of one folder, in `.env`:

```bash
NAS_COPY_SOURCE="~/Pictures/Exports"
NAS_COPY_DESTINATION="/Volumes/personal/Photos"
```

Code projects, without the folders that can be rebuilt:

```bash
NAS_COPY_SOURCE="~/Projects"
NAS_COPY_DESTINATION="/Volumes/personal"
NAS_COPY_EXCLUDE='[".DS_Store", "node_modules", ".venv", "__pycache__", "*.tmp"]'
```

A folder you also edit on the NAS, over unreliable Wi-Fi:

```bash
NAS_COPY_SOURCE="~/Documents/Shared"
NAS_COPY_DESTINATION="/Volumes/personal"
NAS_COPY_KEEP_NEWER=true
NAS_COPY_RETRIES=5
NAS_COPY_RETRY_DELAY=15
```

Change a setting for one run only:

```bash
NAS_COPY_RETRIES=10 uv run --script nas-copy/copy_to_nas.py
uv run --script nas-copy/copy_to_nas.py --no-keep-newer
```

## If something goes wrong

| Message | What to do |
|---|---|
| `... is not mounted` | Reconnect the share in Finder and run the command again |
| `Destination folder not found` | Check the path with `ls /Volumes`, or create the folder on the NAS |
| `Give SOURCE and DESTINATION` | Pass both paths, or set both in `.env` |
| `Invalid settings` | Fix the value it names; `NAS_COPY_EXCLUDE` must be a valid JSON list |
| `Failed (N)` at the end | Read the error for each file, then run again to retry them |
| `the file changed while it was being copied` | Close the program that is writing the file and run again |

Exit codes: `0` everything is fine, `1` an error, a declined question, or
files that were not copied, `2` wrong arguments, `130` stopped with Ctrl-C.

## Limits

- Files are compared by size and modified time, not by their contents. Keep
  this in mind before deleting the originals.
- An interrupted file starts again from its beginning; finished files don't.
- Finder tags and other Mac-only metadata are not copied. Don't use this for
  Apple Photos libraries, Time Machine backups or apps.
- Symbolic links are not copied. They are listed at the end.
- The script keeps the Mac from idle sleeping, but closing the lid can still
  interrupt the copy.
