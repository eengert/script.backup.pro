# Live SQLite main-DB race — 0.9.36 Shield failure diagnosis (2026-10-01)

Read-only diagnosis. No production code changed, no device touched, no
release. Failure: `local archive verification failed: archive member size
does not match manifest: <root>/addon_data/plugin.video.themoviedb.helper/database_07/itemqueries.db`
(Shield, scheduled and manual; Example Room scheduled succeeded).

## 0. Shield evidence (read-only adb, 2026-10-01 ~18:55 EDT)

Pulled `kodi.log` (Kodi 21.2, Backup Pro 0.9.36, started 09-28) and
`stat`ed the TMDb Helper `database_07` directory. Nothing was written to
the device.

- **The scheduled run did not fail on this file.** 05:00 scheduled
  backup: planning, manifest and ZIP build completed, local ZIP
  verification **passed**, then the SMB upload failed (`Create - Error(
  Connection timed out )`, `SMBFile->Open ... Connection timed out`,
  destination 192.0.2.10). That is the known destination/SMB
  connectivity failure class, unrelated to the SQLite file.
- **Only one run hit the size mismatch**: the 11:29 backup
  (`20261001112914`, process T:9912; manual per the Eric report). Log
  shows `Backup planned set IDs` 11:29:28 and `Local ZIP verification
  failed ... itemqueries.db` 11:31:27 (the build/verify window).
- **TMDb Helper was active mid-backup**: at 11:29:43 TMDb Helper
  `play_player` started S03E04 playback (Red Light scrape, MDBList sync
  also running at 11:28-11:29); Kodi began playing at 11:29:51.
- **The file on disk is `ItemQueries.db`** (error path is casefolded by
  the verifier). Header = `SQLite format 3\0`, bytes 18/19 = 2/2 =>
  **WAL mode**. Sizes: main 413,696 B, `-wal` 815,792 B, `-shm` 32,768 B.
- **Main-file mtime = 2026-10-01 11:29:55.05** — inside the backup
  window, ~12 s after TMDb Helper playback began and long after the
  plan. It has not changed since (next writes go to the WAL), i.e. the
  main file was rewritten by a WAL checkpoint during the backup. Sibling
  `MDbList.db` also changed at 11:29:41 mid-backup (no mismatch, by
  luck of read order); `ItemDetails.db` (13.7 MB main + 16.8 MB WAL) is
  at similar risk on every backup.
- No later attempt appears in the log, so "subsequent manual failed on
  the same file" is not separately observable: only one verification
  failure exists. (`Backup plan:` is INFO and not in the log; sidecar
  exclusion detail therefore not visible, but sidecars exist on disk and
  are excluded by design.)

**Conclusion**: confirmed to ~95% — a WAL-mode SQLite main database was
checkpointed (size changed) between manifest hashing and ZIP read, driven
by TMDb Helper activity at 11:29:43-55. Not a scheduler issue; the
scheduled failure was an independent SMB timeout. The "persistent
read-path" alternative below is effectively ruled out (mtime inside
window). Still unprovable from logs: exact sizes A/B and which side of
the manifest read the checkpoint fell on; diagnostics in §2 remain
worthwhile. A passing raw backup of this DB would also be stale relative
to its excluded `-wal` (committed rows only in the WAL are lost) — the
snapshot design fixes both.

## 1. Exact current code path

Scheduled (`scheduler.py:243/245`) and manual (`default.py:241`) both call
`XbmcBackup.backup()` -> `_runBackup()`. Nothing between them differs.

1. **Plan** — `_collectBackupFiles()` -> `FileManager.walkTree()` (`planning.py`).
   `addFile()` stats size via `xbmcvfs.File.size()` for the plan/progress
   totals only. Sidecars (`-shm/-wal/-journal`) are dropped here
   (`_sqlite_sidecar_rule`); main `.db` files are kept. Planning sizes are
   *not* used for the manifest.
2. **Manifest** — `_createValidationFile()` -> `archive.build_manifest()`
   reads **every file in full** through `xbmcvfs.File.readBytes` to compute
   `sha256` and `size` (the size is the number of bytes hashed). This is
   measurement #2 and the one verification compares against.
3. **ZIP creation** — `_copyFiles()` -> `ZipFileSystem.put()` reads every
   file **a second time** (1 MiB chunks) into the staging ZIP. It records
   whatever bytes it got; it does not compare with the manifest.
4. **Local verification** — `verify_zip_archive()` ->
   `verify_archive_payload()` -> `validate_archive_layout()` compares each
   ZIP central-directory size to the manifest size **first** (this is the
   exact message seen); only if sizes match does it stream-hash members
   (`archive payload checksum mismatch`).
5. **Failure handling** — `ArchiveValidationError` is caught in
   `_runBackup`, `backup_success=False`, `_failure_reason` set, staging
   ZIP removed (`xbmc_vfs.rmfile(zip_name)`), nothing uploaded
   (`remote_artifact` still None), `_finalizeBackup(False)` shows the
   failure dialog. Fail-closed is intact; no partial artifact survives.

### How the mismatch occurs
Time window = from the moment `itemqueries.db` is hashed in step 2 until
it is read again in step 3. For a ZIP backup that spans the *entire*
hashing pass over all selected files plus the ZIP writing of everything
sorted before it — typically minutes. If the writer changes the file's
**length** in that window, the verifier reports the *size* message. If it
changes content at the same length it would instead report
`payload checksum mismatch` (so the message type already tells us the
length changed, not just bytes).

The proposed sequence (A at manifest, writer modifies, B archived, strict
verification rejects) is the **most likely** explanation. Note the
planning-time size is not part of it: the manifest size is the hashed
size, and plan stat is a third, irrelevant measurement.

### Alternative explanations to rule out
- **Persistent, not racy, discrepancy**: both Shield attempts failed on
  the same file. A writer that is continuously active (TMDb Helper
  service/widgets) explains it; so would a deterministic difference
  between two reads of the same unchanged file (a VFS/FUSE/SAF quirk on
  Android). Need the actual numbers to separate these: if archived size
  B differs *consistently* by the same delta, or the file is unchanged on
  disk (stat equal before/after), suspect the read path, not a writer.
- Case-collision handling (`collapse_identical_case_collisions`) — affects
  which alias is kept, not a member's size; effectively ruled out by the
  path and by sidecar-style logic being independent.
- Sidecar handling — sidecars are excluded from both manifest and ZIP, so
  they cannot cause a size mismatch on the main file directly; but see
  §3 (a WAL checkpoint changes the main file's length).
- Scheduler/0.9.36 changes — see §6.
- Short read / partial read in `readBytes` loop — `sha256_reader` and
  `put` both loop to EOF; a read error would raise (`Unable to write ZIP
  member`), not silently shorten. Low likelihood.

**Confidence (before §0 evidence)**: ~85% that the cause is a source file whose length changes
between manifest hashing and ZIP read; ~15% reserved for a persistent
read-path discrepancy. Not provable from current logs (§2).

## 2. Are existing logs sufficient?

No. What exists: `Local ZIP verification failed: <msg>` (WARNING, path is
casefolded, **no expected/actual byte counts**); `Backup plan: {json}`
(aggregate bucket sizes per top-level dir, not per file); verbose-only
`Add file:` / `Writing file:` lines with **no sizes or mtimes**; no
log of sidecar presence beyond the aggregate exclusion list in the plan
JSON (which *does* list excluded paths with sizes — so `-wal`/`-shm`
presence for this DB is provable from the plan JSON if it was present at
planning time).

Provable today: which file; that it was a *size* (not checksum) mismatch;
whether sidecars existed at planning time; elapsed time between the
`Backup plan:` line and the failure line (window upper bound).
Not provable: planned vs archived size, delta, mtime, whether the file
was changing continuously.

**Minimum privacy-safe additions** (paths already logged; only numbers):
1. Include expected and actual byte counts (and checksum prefix, 8 hex)
   in `ArchiveValidationError` messages for size/checksum mismatch.
2. In `ZipFileSystem.put()` return/log bytes written; in `_copyFiles` log
   a WARNING when bytes written != manifest size for that member, with
   source `xbmcvfs.Stat(...).st_mtime()` at manifest time vs at ZIP time.
3. Record `(size, mtime)` per file at manifest hashing into an in-memory
   map (no log) and emit only for files that later mismatch.
These are trivial and independent of the fix; not added in this task.

## 3. SQLite analysis

`itemqueries.db` is, by name/location, a TMDb Helper `database_07`
database. **Not verified to be SQLite** without reading the file (needs a
read-only header check on the Shield: first 16 bytes `SQLite format 3\0`;
byte 18/19 == 2 means WAL). I do not assume; Backup Pro must detect by
magic header, not name.

A plain file copy of a live SQLite database guarantees **only
byte-at-a-time reads of whatever the file is at that instant**. No
snapshot, no atomicity across the multi-megabyte read:
- *Rollback-journal mode*: writer takes an exclusive lock, writes pages
  in place (journal `-journal` holds originals). A copy mid-commit can
  contain a mix of old/new pages = **torn, possibly corrupt**; the file
  can also grow (new pages appended) or, after `VACUUM`, be rewritten.
- *WAL mode*: committed data lives in `-wal` until checkpoint; the main
  file alone is a **stale-but-consistent** state *unless* a checkpoint is
  running, in which case the main file is being overwritten in place
  (torn) and may grow. Excluding `-wal` (current policy) discards
  committed-but-uncheckpointed transactions; this is acceptable for
  "last checkpoint" semantics only if no checkpoint is mid-flight.
- *Active writer*: any of the above, with arbitrary size changes.
- Checking size/mtime before and after only *detects* some changes; it is
  not a guarantee and says nothing about same-length rewrites.

Consequence: today's design (include main DB raw, exclude sidecars,
verify against a manifest) is **safe (never produces a bad archive)** but
**unreliable for any DB with a writer**, and for WAL DBs even a
*passing* raw copy is only a best-effort state. The 0.9.34 sidecar
exclusion fixed a symptom of the same class.

## 4. Fix options

| # | Approach | Consistency | Kodi/Android/tvOS | Restore | Perf | Failure | General | Schema-free |
|---|----------|-------------|-------------------|---------|------|---------|---------|-------------|
| 1 | Retry whole backup/file on change | None per attempt; success only by luck | all (pure Python) | fine if passes | doubles time; unbounded if writer persistent | eventually fails closed | yes | yes |
| 2 | Raw byte-copy after stable size/mtime window | Heuristic; misses same-size rewrites; torn copy still possible | all | usually fine, can be torn | waits; busy DBs never stabilize | fails after timeout | yes | yes |
| 3 | SQLite backup API snapshot into staging | **Transactionally consistent** point-in-time DB | needs `sqlite3` in Kodi Python (bundled in Kodi's Python on desktop/Android/tvOS builds; add-ons import it routinely — must be runtime-probed, not assumed) | **Best**: a valid standalone DB, WAL state folded in | one extra read + write of each DB, needs staging disk space | BUSY/locked -> bounded retry -> fail closed | yes (header detection) | yes (page-level, no schema) |
| 4 | Main + sidecars as a set | Not atomic (3 separate reads); stale `-wal` vs new main = corruption on restore | all | **risky** (salt/frame mismatch) | cheap | silent corruption | yes | yes — rejected |
| 5 | Quiesce/close add-on or DB | Strong if achievable | Kodi offers no general API to stop an add-on's service or force a DB close; Kodi core DBs are held open | fine | disruptive | n/a | no | n/a — rejected (and forbidden: don't modify Kodi state) |
| 6 | Exclude known volatile DBs | Avoids race, loses data | all | data loss for persistent DBs (can't tell cache from state by name) | best | silent data loss | **no** — per-add-on list | n/a |
| 7 | Superior? | Option 3 + bounded fallbacks below is the best general design | | | | | | |

Option 3 also repairs the WAL case in §3 (backup API reads through the
WAL; destination is a self-contained, checkpoint-equivalent DB).
Option 1 is a useful, cheap *complement* (one bounded whole-operation
retry) but cannot be the fix on its own.

## 5. Database classification

A generic mechanism beats an app-specific list. Detection by **file
header** classifies "is SQLite" without semantics. Kodi core DBs
(`MyVideos*`, `MyMusic*`, `Addons*`, `TV*`, `Epg*`, `Textures*`,
`ViewModes*`) and add-on DBs are indistinguishable by mechanism;
persistent vs cache is a *policy* question with no safe name heuristic
(e.g. `Textures13.db` is rebuildable, `MyVideos131.db` is not;
`itemqueries.db` could be either). Recommendation: snapshot **all**
detected SQLite DBs uniformly; keep the existing explicit, user-visible
exclusion adapters (TMDb image cache) only for proven-rebuildable
non-DB content. Do not auto-classify DBs as disposable.

## 6. Scheduler relevance

None found. The 0.9.36 change only affects admission/recovery of a due
schedule on tvOS (`scheduler.py`, `tvos_settings_guard.py`). The Shield
run got past admission, planning, manifest, ZIP build, and into
`verify_zip_archive()`, which is where the file-concurrency failure lives.
Scheduled and manual take the identical `_runBackup` path. Shield-vs-
Apple-TV difference is explained by data/activity (a live writer, larger
window on a bigger backup), not code. Evidence points to source-file
concurrency (with the §1 "persistent read-path" caveat).

## 7. Preserving the 0.9.31+ architecture (Task F)

A snapshot stage must (a) read **no settings** after admission — it
consumes only the already-materialized plan and its own path constants;
(b) happen **before** manifest hashing so the staged copy is the single
source for both manifest and ZIP; (c) leave `verify_*` untouched and
strict; (d) stay fail-closed; (e) keep the staged file in a
Backup-Pro-private directory so it is immutable for the rest of the
operation.

## 8. Recommended design (smallest robust general fix)

**SQLite-aware staging, fail closed.**

- **Detect**: after `walkTree`, for each included regular file ≥ 100
  bytes, read the first 16 bytes via `xbmcvfs.File`; `SQLite format 3\0`
  => SQLite DB (extension-independent; skips non-SQLite files at the cost
  of one 16-byte read per file; non-SQLite files take the existing path
  byte-for-byte).
- **When**: in `_collectBackupFiles()`, right after planning/collision
  collapse and before `build_manifest`, so planned sizes, manifest, and
  ZIP all see the staged copy. Skin-config group is unaffected (already
  has its own staged-bytes mechanism).
- **Where**: `utils.data_dir() + 'staging-<restore_point>/'`
  mirroring relative paths (local, not the backup destination), created
  fresh per operation; stale `staging-*` removed at start of the next
  operation and always in `_closeVFS()`/finally.
- **How**: `sqlite3.connect('file:<path>?mode=ro', uri=True, timeout=…)`
  -> `src.backup(dst, pages=…, sleep=…)` (Python ≥3.7; Kodi 19+ ships
  3.8+, matching `xbmc.python 3.0.0`). Only translated **local** paths;
  non-local VFS sources are not snapshotted (they take the existing
  path). Probe `import sqlite3` at runtime and log capability once.
  After the copy run `PRAGMA quick_check` on the staging copy (cheap
  guard against a bad snapshot) and optionally `integrity_check` size
  permitting.
- **Busy/locked**: backup API retries internally on `SQLITE_BUSY`/
  `LOCKED` when stepped with a `sleep`; bound overall time per DB (e.g.
  15 s) and attempts (e.g. 3 with 1–2 s backoff). Honor
  `progressBar.checkCancel()` between steps. On exhaustion **fail
  closed** with a precise reason naming the file; no raw-copy fallback
  for a header-confirmed SQLite DB (a raw copy of a DB we could not
  snapshot is exactly the bug). If `sqlite3` is unavailable or the header
  check passes but sqlite refuses to open it (encrypted/corrupt), choose
  explicitly: recommended fail closed with a dedicated message; consider
  an opt-in setting later, not now.
- **Manifest**: the file item gets the staged path as its read source
  while its archive path/restore path stay the original relative path
  (`build_manifest` currently derives the member path from
  `item['file']`; needs an `archive_path`/`read_path` split, plus
  `ZipFileSystem.put`/`_copyFiles` using the read path). Manifest size and
  sha256 describe the **staged** bytes, so verification is unchanged.
  Optional metadata flag `snapshot: "sqlite-backup-api"` per file for
  restore/diagnostics (additive manifest field; check `validate_manifest`
  strictness).
- **Sidecars**: keep excluding `-wal/-shm/-journal`; with a snapshot the
  exclusion becomes *correct by construction* (WAL content already folded
  in).
- **Logging**: per snapshot, one INFO line: relative path, source size,
  snapshot size, attempts, elapsed ms, journal mode — no content/schema.
  WARNING on retry/failure with sqlite error code. Add §2 diagnostics.
- **Restore**: snapshot is a normal SQLite file; restore path unchanged.
  Verify a WAL-flagged snapshot restores and opens (header byte 18/19).
- **Disk/perf**: needs free space ≈ sum of snapshot sizes (largest Kodi
  video DBs can be hundreds of MB); check free space in staging first and
  fail closed with a message; delete each staged file after the ZIP put
  where possible to cap peak usage (stage-per-file lazily at put time
  would lower peak but moves snapshotting after the manifest hash —
  acceptable only if manifest hashing also reads the staged file, i.e.
  stage lazily *and* hash the stage; simplest is eager staging first).
- **Complement (optional, separate)**: one bounded whole-operation retry
  for *non-SQLite* mismatches is not recommended now; leave strict
  fail-closed.

### Implementation scope
`resources/lib/` new `sqlite_snapshot.py` (detect, snapshot, cleanup; pure
and unit-testable with an injected opener), small edits to `backup.py`
(`_collectBackupFiles`, `_closeVFS`, put path), `archive.py`
(`build_manifest` read-path/archive-path split; message detail),
`vfs.py` (put by read path), docs + changelog + strings for the new
failure reasons. No scheduler/settings/guard changes.

## 9. Test plan

Pure-Python tests with real `sqlite3` files in temp dirs:
1. Live DB grows (writer thread appends pages) during backup -> snapshot
   consistent, backup succeeds, verification passes.
2. Same-size content change mid-backup -> snapshot consistent; raw
   control case still produces `payload checksum mismatch` (proves
   verification stays strict).
3. WAL-mode DB with uncheckpointed rows -> snapshot contains them;
   `-wal/-shm` excluded; restore opens and rows present.
4. Rollback-journal DB -> snapshot passes `integrity_check`.
5. Active writer holding a write transaction -> bounded wait then
   success (or fail closed after timeout).
6. Locked/busy (exclusive lock held) -> fail closed with named file,
   no raw fallback, no artifact, staging cleaned.
7. Snapshot success: manifest size/hash match staged bytes; archive
   member path equals original relative path.
8. Snapshot failure/`sqlite3` import missing/non-openable SQLite header
   -> fail closed, specific reason.
9. Non-SQLite file with `.db` name and SQLite file without `.db` name:
   detection by header only; ordinary files byte-identical to today.
10. Sidecar exclusion still works (planning tests unchanged).
11. Verification strictness: tampered manifest size/hash still rejected
    (existing `test_archive.py` untouched).
12. Scheduled vs manual parity: both entry points go through
    `_runBackup` — test via `scheduler.py` and `default.py` fakes that
    snapshot stage runs in both; operation-snapshot tests show no
    settings read in the stage.
13. Cleanup: staging removed on success, failure, cancel, revocation.
14. Free-space check failure.

## 10. Needed from Eric before implementation (read-only) — SATISFIED, see §0

From the Shield `kodi.log` for both failed runs: the `Backup plan:` JSON
line, the `Local ZIP verification failed:` line, and timestamps of each
(window length); `verbose_logging` on if a reproducible rerun is
acceptable. Optionally, read-only via adb: `stat` of
`.../addon_data/plugin.video.themoviedb.helper/database_07/` (itemqueries.db
size/mtime, any `-wal/-shm/-journal`), repeated twice a few seconds apart
(is it changing continuously?), and the first 20 bytes of the file
(`head -c 20 | xxd`) to confirm SQLite and WAL flag. If the file is
*unchanged* between stats while the archive size differs, escalate: it is
then a read-path issue, not a writer race, and the design changes.

## 11. Exact next task

"Implement generic SQLite-aware staging for backups (design §8): add the
size/checksum detail to verification errors and mismatch diagnostics
first (small, standalone commit), then `sqlite_snapshot.py` + manifest
read-path split + tests §9, fail closed, no verification changes, no
publish." Gate it on the §10 logs if available; if the logs show an
unchanging file, first task becomes a read-path investigation instead.

## 12. Implementation status (2026-10-01, unreleased)

Implemented per §8: `resources/lib/sqlite_snapshot.py` (header detection,
`sqlite3` backup API snapshot, bounded retry, `SqliteStager`), wired in
`backup._collectBackupFiles()` after case-collision collapse and before
the manifest. Items gain `read_path` (staged file); `build_manifest()` and
`_copyFiles()` read from it while the logical archive path is unchanged.
Failure raises `SqliteSnapshotError` -> normal backup-failure path (no
live-file fallback); cleanup in `backup()`'s `finally`. Policy: one
read-only connection, `pages=-1` (single consistent read transaction),
busy timeout 10 s per attempt, 3 attempts, 1 s apart, 120 s total budget,
free-space check, `wal_checkpoint(TRUNCATE)` + `quick_check` on the staged
copy (WAL header flag preserved; no sidecars left). Tests:
`tests/test_sqlite_snapshot.py`. Needs live-device acceptance (§ report).

## 13. Disposable-Mac live acceptance (2026-10-01; no real device touched)

Harness: `tools/kodi-test`, project-local `.kodi-test/` profile only (real
profile files unchanged, dated 2026-09-22). Kodi 21.1 macOS x86-64,
Python 3.11.7, SQLite 3.39.4, `sqlite3.Connection.backup` present and
working (including `mode=ro` URI, WAL source). Inventory: seven Kodi core
DBs (`Addons33`, `Epg16`, `MyMusic83`, `MyVideos131`, `TV46`, `Textures13`,
`ViewModes6`, all rollback-journal, 20 KiB-1.9 MiB) plus fixtures
(WAL `wal_small.db`, rollback `rollback.db`, extension-less WAL `bigdb`
growing 0.58 -> 2.2 GB) with an external writer committing continuously
and PASSIVE-checkpointing every 8 s throughout.

- **Backup under live writes**: all 10 SQLite files detected, snapshotted
  and logged (INFO); archive verified; staging removed. Archives contain
  no `-wal/-shm/-journal`; every archived DB opens, `quick_check` ok,
  row ids contiguous and within [committed-before-start, committed-by-end]
  (WAL data included). Non-SQLite `fake.db`/`settings.xml` stored as-is.
- **Restore** into a fresh disposable profile: restored DBs byte-identical
  to the archive, `quick_check` ok, rows present, no sidecars or staging
  restored, Kodi restarted cleanly on that profile.
- **Timings**: warm 2.14-2.23 GB DB: 12.4-14.5 s, whole stage ~13.6-15.5 s
  (about 150 MB/s); 1.36 GB DB under heavy writer: 28 s. Peak staging
  space = sum of staged files (no transient doubling); ZIP (incompressible
  fixture) is built concurrently, ~2.2-2.3 GB.
- **Failures** (all via the real backup path): corrupt SQLite header -> 3
  bounded attempts ~1 s apart, backup fails; exclusive lock -> ~10.3 s per
  attempt x 3, fails; user cancel -> stops without retry (even mid-copy).
  In every case: failure dialog, no archive accepted, no
  `sqlite-staging-*` left (removed before the dialog). A 22-byte empty
  `xbmc_backup_temp.zip` remains after early failures — pre-existing
  behavior, cleared at the next backup start.

Defects found and fixed during acceptance (commits after `da2d382`):
1. Progress callback ran for the final copy step; a copy longer than the
   10 s busy timeout would have been reported as "busy". Deadline now
   applies only to BUSY/LOCKED statuses.
2. Idle WAL database with no sidecars cannot be opened `mode=ro`; added a
   fallback to a plain connection for *open* failures only (live main file
   byte-identical afterwards).
3. Free-space estimate counted only the main file; now main + `-wal`
   (a staged copy can exceed the main file; measured +8 MB over main with
   a 42 MB WAL).
4. 120 s total budget counted copy time across databases; now bounds only
   cumulative *waiting* (failed attempts + retry delays).
5. Locked DBs waited twice per attempt (probe + step); now once.
6. Staging is released right after the copy loop (before verification and
   upload) and before failure dialogs; snapshot logs raised to INFO,
   failures to WARNING, with source/WAL sizes.

Cancellation inside the single backup step is honored only when SQLite
invokes the progress callback; between databases it is always checked.
