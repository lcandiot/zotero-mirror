# zotero-mirror

Mirrors PDFs from Zotero's local storage into a collection-shaped folder tree
under `~/Documents/Science/Literature/`, which iCloud syncs. This gives you
cloud-backed PDFs without paying for Zotero file storage — Zotero's metadata
sync is free and unlimited, only file storage is not.

```
~/Documents/Science/Literature/
├── Geodynamics/       124 PDFs
├── Petrology/          79
├── Numerical Methods/  43
├── Tectonics/          26
├── _Unfiled/           22   # PDFs in no Zotero collection
└── ...
```

## Usage

```sh
python3 zotero_mirror.py              # mirror to the default destination
python3 zotero_mirror.py --dry-run    # show what would be copied
python3 zotero_mirror.py --dest DIR   # mirror somewhere else
python3 zotero_mirror.py --prune      # list stale files (add --yes to delete)
```

Standard library only — no dependencies.

## Scheduling

`launchd/com.lcandiot.zotero-mirror.plist` runs the mirror:

- when Zotero starts and when it quits (via `WatchPaths` on Zotero's `.parentlock`,
  which Zotero touches on both events; the file itself is never deleted)
- daily at 02:00 as a backstop; if the Mac is asleep, launchd runs it on wake

Install:

```sh
cp launchd/com.lcandiot.zotero-mirror.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$UID ~/Library/LaunchAgents/com.lcandiot.zotero-mirror.plist
```

Logs land in `~/Library/Logs/zotero-mirror.log`.

The plist hardcodes absolute paths, including the Zotero profile directory name
(`ovo26vrv.default`). If you create a new Zotero profile, update the `WatchPaths`
entry — otherwise the watch silently stops firing and only the 02:00 run remains.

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
