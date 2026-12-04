# zotero-mirror

Mirrors PDFs from Zotero's local storage into a folder tree shaped like your
Zotero collections. Put that tree in an iCloud-synced folder (anything under
`~/Documents` with iCloud Drive's "Desktop & Documents" on) and you get
cloud-backed PDFs without paying for Zotero file storage — Zotero's metadata
sync is free and unlimited, only file storage is not.

```
~/Documents/Zotero PDFs/
├── Geodynamics/       124 PDFs
├── Petrology/          79
├── Numerical Methods/  43
├── _Unfiled/           22   # PDFs in no Zotero collection
└── ...
```

## Requirements

- macOS (the background job uses launchd; notifications use `osascript`)
- Zotero desktop, with its data in the default `~/Zotero` or passed via `--zotero-data`
- Python 3.9+ — the `/usr/bin/python3` that ships with macOS' command line tools
  is enough. Standard library only, no dependencies.

The script only ever reads Zotero's data; it never writes to the database or
to Zotero's storage folder.

## Setup

```sh
git clone https://github.com/lcandiot/zotero-mirror.git
cd zotero-mirror
python3 zotero_mirror.py --dry-run --dest ~/Documents/"Zotero PDFs"   # preview
/usr/bin/python3 zotero_mirror.py --install --dest ~/Documents/"Zotero PDFs"   # run in background
```

Use the system `/usr/bin/python3` for `--install`: the job keeps running
whichever Python installed it, and a pyenv/venv/conda one can later vanish.

`--install` writes `~/Library/LaunchAgents/zotero-mirror.plist` with your
`--dest` and `--zotero-data`, finds your Zotero profile, and starts the job.
It runs the mirror once straight away, then:

- whenever Zotero starts or quits (it watches Zotero's `.parentlock`, which
  Zotero touches on both)
- daily at 02:00 as a backstop; if the Mac is asleep, launchd runs it on wake

You get a macOS notification when PDFs are copied or a run fails (a Focus mode
hides the banner; it still lands in Notification Center). Each run logs to
`~/Library/Logs/zotero-mirror.log`.

Re-run `--install` to change locations, or after moving this folder or creating
a new Zotero profile. To remove the job:

```sh
launchctl bootout gui/$UID/zotero-mirror
rm ~/Library/LaunchAgents/zotero-mirror.plist
```

## Manual use

```sh
python3 zotero_mirror.py --dest DIR           # mirror once
python3 zotero_mirror.py --dest DIR --prune   # list stale files (add --yes to delete)
```

Without `--dest`, the destination is `~/Documents/Zotero PDFs`.

## How it works

Zotero holds an `EXCLUSIVE` lock on `zotero.sqlite` while running, so it cannot
be opened read-only and `sqlite3`'s backup API cannot read it either. The script
copies the database and its journal to a temp dir, opens the copy read-write so
SQLite can perform rollback recovery there, and reads from that. The live
database is never opened.

PDFs are copied with APFS clones (`cp -c`), so mirroring consumes **no extra
local disk** as long as the destination is on the same volume. iCloud still
uploads the full size against your quota.

## Behaviour worth knowing

- **Additive only.** Nothing is ever deleted, including when you move a paper
  between collections — the old copy stays. Run `--prune` to reconcile.
- **My Library only.** Group libraries are skipped; trashed items and trashed
  collections are excluded.
- A paper in two collections is copied into both. Filename collisions within one
  collection are disambiguated with the attachment key, e.g. `Title [9DGXAYK2].pdf`.
- If Zotero has an item whose PDF was never downloaded, the run logs
  `missing in storage` and skips it. Open it once in Zotero and the next run
  picks it up.
