# Pullarr reliability review · 21 December 2026

Reviewed GitHub main at `086e505`, including [#31](https://github.com/KiranTheRam/Pullarr/pull/31) and [#32](https://github.com/KiranTheRam/Pullarr/pull/32). Those changes addressed trade lines, incomplete source dates and overlapping packs. The recurring risk is that Pullarr can turn a weak title or number match into a download, then treat that download as proof of ownership. A second risk is that a partial or failed check can look like a successful search with nothing to do.

This review follows the code paths and exercises them with isolated databases, files, source responses and clients. It does not measure the frequency of these problems on a running installation.

## What changed

| Area | Failure mode | Change on this branch |
| --- | --- | --- |
| Source linking | Searching Secret Wars could link Secret Wars Journal if the spin-off came first. The fallback accepted the first 12 characters. | Removed prefix guessing. Link by normalized title or alias, otherwise keep the requested title as the search term. Existing user links stay intact. |
| Dates and editions | A 2013–2015 pack could pass as a 2006 run. A newer undated card could beat an exact-year release. | Read full publication spans from titles and Year fields. Use the same title rules in GetComics and the worker. Rank eligible direct releases by year evidence within each result set. Keep the one-year tolerance for cover dates. |
| Issue identity | Repeated labels could overwrite a different ComicVine record, and a merged or recreated record has a new ID for an issue already owned. An untracked #1A or #999 could be filed as the requested regular issue. | Preserve distinct provider IDs and move a retired ID's row to its replacement. Normalize padded variant labels and decline forced numbering when the file supplies conflicting evidence. Unnumbered files can still use the requested issue, as can a file whose number agrees when several tracked issues share it. |
| Searches | The first five gaps could monopolize targeted lookups indefinitely. An irrelevant Torznab result could hide a good result under the next template. | Persist a rotating starting position. Skip redundant lookups when an earlier result supplied a pack. Try the next template after unusable hits. Check publication years on automatic torrent matches. |
| Repeat downloads | A pack that lacked an issue its title promised finished as imported, then was fetched again on every monitor pass. Resolving an unmatched download had the same effect. | Record the advertised issues each finished release did not provide and skip that release for them. Other releases stay eligible. An issue the release did provide can still be restored after its file is deleted. Interactive search can fetch any release again. |
| Queue | Repeated requests could grab an active direct release twice. An unmatched import could be downloaded again on every pass. | Reject duplicate active grabs for the same series, source and payload. Suppress releases awaiting manual mapping while keeping alternatives eligible. A partial batch retains the unsubmitted selection. |
| Scans and jobs | A failed scan could lead to grabs. One exception could stop later series. Library scans could stay running after an unexpected error. | Stop grabs after a scan failure, isolate each series, and record partial failures. Serialize scheduled and requested background work for a series. Check for active work before single-series deletion as well as bulk operations. |
| Activity | Recurring work was invisible. An absent torrent looked like a live transfer. A stale removal could mark a finished import as cancelled. | Show schedules, check times, outcomes and monitor counts with up to three problem examples. Explain missing transfers, confirm deletion of active torrent data and ignore terminal rows during removal. |
| Wanted | Only the first 100 matches were reachable. Every refresh loaded the entire missing list before filtering dates. | Filter by release date in SQLite, sort ties by ID and page all three scopes. |

## What runs without a click

**Activity → Jobs** shows the four recurring tasks. Their next check is a scheduled opportunity. A long-running task skips overlapping ticks and does not start another copy of itself. The latest result is held in memory, while monitor passes are also saved in **Monitor history**. A successful queue check means the worker completed its pass. Look in **Queue**, **Failed** and **History** for the individual transfers.

| Task | Trigger and controls | Recommendation |
| --- | --- | --- |
| Series monitor | Every 60 minutes by default. **Settings → Automation** controls the switch and interval. Pausing stops subsequent series after the current one. Saving unrelated settings preserves the next tick. | Keep enabled for normal use. Pause it while investigating a wrong run or reorganizing folders. Manual searches still work. |
| Direct downloads | Every 10 seconds. Drains ready releases sequentially. Retries are part of this worker. The default is four retries with exponential backoff and a shared ten-minute cooldown after transient source failures. | Keep the single worker. The short interval keeps new grabs responsive. Routine scheduler start and finish messages now require debug logging. |
| Torrent sync | Every 20 seconds when at least one client is enabled. Checks each tracked transfer with its original client. A missing torrent remains queued so a temporary outage can recover. | Keep it separate from the direct queue. Disable unused clients after their transfers finish. With both clients disabled the schedule pauses. |
| Quarantine cleanup | Hourly while retention is positive. The default is two days. Zero pauses automatic expiry. Only eligible staging folders under the current DDL directory are considered. | Keep cleanup with a visible retention control. Set zero before extended manual recovery. A new failed attempt for the same ID can replace its previous quarantine even when expiry is off. |

Metadata refresh and finished-series checks happen **inside the monitor**. Finished or cancelled series with every issue owned are normally revisited after seven days. Their metadata is due every 30 days, as it is for incomplete finished runs. Other series, including announced runs, become due for metadata after 24 hours. The monitor scans each due series before looking for gaps. Undated issues remain eligible. The five-issue limit applies to fallback searches per source or indexer, not the number of downloads or HTTP requests.

**Startup** closes interrupted jobs as failed and exposes interrupted direct attempts for manual retry. Queued downloads and retry times survive. Enabled torrent clients reconcile their tracked transfers. The next interval starts from scheduler startup. An overdue hourly pass is not automatically replayed.

**On demand** adds, library imports, refreshes, searches and whole-library scans create job records. Bulk refreshes and imports process each batch in order. Search missing on the series page considers all released gaps, even if unmonitored. The library editor's bulk search respects monitoring. Folder tools, interactive release searches and individual file actions run on request.

**After an import** optional webhook delivery and Kavita scans run independently. Kavita groups requests after 15 quiet seconds, caps the initial wait at one minute and throttles repeat scans for five minutes. These notifications are best effort. Restarting can lose pending work. Browser polling for progress only reads state while the relevant views are open.

## Remaining priorities

1. **Make uncertain matches reviewable before import.** Show the normalized title, year evidence, issue range, file identity and rejection reason together. Preserve the source evidence with imported files. A plain numbered archive from a different run can still look valid if source dates and embedded metadata are absent. Until then, inspect **Edit sources** for existing incorrect links and compare previously imported files manually. This branch does not relabel, replace or delete earlier downloads.
2. **Separate expensive disk reconciliation from routine searches.** Measure scan duration and file counts per series first. Cache unchanged archive metadata and retain a periodic full scan with the existing mount checks. Avoid skipping the pre-grab check for missing files. A slow share can still make an hourly pass run past its next tick.
3. **Preview and history of monitor passes. Done.** Activity → Jobs previews the next pass with the same matching code and saves the last 50 passes. Keep failure history and explicit release blocks independent of this pruning.
4. **Consolidate job execution.** Move submission, cancellation and restart handling behind one worker interface. The current process-local locks assume one application process. Separate batches can run concurrently and a restart interrupts them. Split search, import and torrent reconciliation out of `jobs/tasks.py` as those boundaries become testable.
5. **Make destructive operations explicit.** Offer separate actions to detach a torrent, remove it with data, or block future grabs. The existing client removal operation still deletes its data after confirmation. A cancelled release remains eligible for future automation unless blocked.

## Upgrade and verification

The additive SQLite migration creates `series.search_offset` with a zero default and `downloads.undelivered` with an empty list. Finished downloads from before the upgrade have no such record, so a short pack can be fetched once more before it is remembered. A new `monitor_runs` table holds the pass history and starts empty. Monitoring remains enabled by default and existing intervals are preserved. Use the normal appdata backup procedure before upgrading. No new external service or dependency is required.

The regression suite covers repeated migration, scheduler startup and settings changes, wrong-run releases, source aliases, failed scans, backlog rotation, duplicate requests, queue removal, partial batches and Wanted pagination. Browser checks cover phone, landscape and desktop navigation. Live providers, real torrent clients and production library contents were outside the local test environment.

### Local results

| Check | Outcome |
| --- | --- |
| Backend before changes | 1,138 passed, one Linux-only address-space test skipped on macOS |
| Backend after changes | 1,179 passed, same skip |
| Frontend unit tests | 30 passed |
| TypeScript and Vite production build | Passed |
| Playwright with fixture API | 45 passed, five device-specific skips |
| FastAPI with temporary appdata | Authenticated schedule read and settings update passed. The real direct queue tick completed while the other schedules were paused and created no job history row. |
