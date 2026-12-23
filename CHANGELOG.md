# Changelog

## 2.4.0
- Running Jobs: new column "Current file" - the file the client is processing right now (shows the end of the path, full path in the tooltip) and the same in the job's General tab. Read from the `Processing file:` line of `status jobid`; if that is missing, from `status client=<name>` (cached for 10 s, at most 8 clients per refresh).

## 2.3.1
- Schedule/job changes that did not show up in Scheduler and Timeline: both views show what the director has *loaded*. The reload that follows every save is now checked (output evaluated, a warning is returned when the director does not confirm it), and Scheduler/Timeline warn when config files on disk are newer than the last reload (e.g. files edited by hand), with a "Reload director config" button (admin; new route `dirreload`, new read-only route `cfgstate`).

## 2.3.0
- Scheduler redesigned: summary cards (runs, jobs, schedules, Full/Differential/Incremental, busiest hour, next run), four tabs - Agenda (grouped by day and start time, coloured level chips), Load (job starts per hour/day as a stacked chart plus the busiest slots), By schedule (jobs, runs, next run, level sequence) and the classic Table; filters for period (24 h to 14 days), level, schedule, type and job; the top-right box searches jobs and schedules; the raw bconsole output button stays in the empty state.
- Richer demo scheduler data (14 days, several schedules).

## 2.2.0
- Storage Report moved from Storage to the Reports section.
- New report Reports → Jobs without data: successful runs that saved 0 bytes, per job (empty runs, share, last empty run, last run with data) and as a run list; filters for period, job, client and level.
- New "Times" switch in the title bar: dates absolute (2026-12-21 10:29) or relative (3 h ago / in 2 h); the absolute time stays in the tooltip. Logs are not converted.
- Demo data contains a few empty incremental runs.

## 2.1.0
- New view Storage → Storage Report: "Storage used" moved out of the Backup Report into its own section (the Backup Report keeps a link).
- More statistics: cards (used, volumes, append/full/purged, expired and recyclable, expiring within 7 days, errors/disabled), usage by pool (with limits), media type, volume status and age, storage devices with capacity, growth per day (30 days), top clients by data written, rough time until full, largest volumes and a needs-attention list.
- Filters: pool, media type, storage, status and a volume-name text filter; cards, table rows and the clear button work as filters; all numbers follow the filter.

## 2.0.0
- One interface instead of two: the separate NMC-style window is gone. The Bareos layout stays, and every menu entry and column header shows the NMC name beside the Bareos name ("Job  Workflow", "Volumes  Media"). A "Terms" switch in the title bar selects Bareos + NMC (default), NMC + Bareos (also NMC level and status wording) or Bareos only; the choice is remembered.
- Removed the "Switch to NMC view" button and the old NMC code.

## 1.9.0
- Timeline: new periods 14 days and 1 month (the catalog is queried by date range, not limited to the newest 500 jobs); upcoming runs are much more visible (purple boxes, tinted future area, legend and count); the planned period reaches 14 days ahead for the long views.
- New view Jobs → Analytics: KPI cards (runs, success rate, data, throughput, runtime), runs per day, data per day, start-time heat map (weekday x hour), top lists, automatic "Needs attention" findings (frequent failures, jobs getting slower or bigger) and a sortable per-job table with trends; a click on a row opens that job's history.
- Server: new read-only route `/api/jobrange?days=N`.

## 1.8.0
- New view Jobs → Timeline: Gantt-style chart of job runs (6 h to 7 days), one lane per job or client, colours by result, running jobs striped, planned runs from the scheduler as dashed boxes; filters for result and the text box; click a run for its details.

## 1.7.1
- Job History: the general job list only holds the newest 500 jobs of the whole catalog, so jobs with older runs could be missing. Picking a job in the filter now loads that job's full history (up to 500 runs) from the catalog, and the Job dropdown also lists jobs from the configuration that have no recent run.

## 1.7.0
- Job History: filter bar with Job, Client, Type, Level and Period (24 h / 7 / 30 / 90 days); combines with the status cards and the top-right text box; "Clear filter" button and a count of shown jobs.

## 1.6.7
- Scheduler: the `(disabled)` marker that Bareos prints behind a job is no longer shown as a job name; the disabled job is dropped.

## 1.6.6
- Scheduler: jobs with `Enabled = no` (and schedules with `Enabled = no`) are no longer listed.

## 1.6.5
- Scheduler: the Job column now shows real job names. The `Scheduler Jobs` section of `status scheduler` is read and every preview run is expanded to one row per job; Level comes from the schedule override, Type/Priority from the job config (JobDefs fallback).

## 1.6.4
- Scheduler view: tolerant parser for `status scheduler` (seconds in the time, 2/4-digit year, jobs without level); empty view explains why and can show the raw bconsole output.

## 1.6.3
- Running jobs: new column "Average throughput" next to the current rate (storage daemon AveBytes/sec, or bytes / elapsed time); also in the job details and the NMC view.

## 1.6.2
- Job log tab: running jobs show the newest line first (click the order link to switch; the choice is remembered).

## 1.6.1
- Failed config tests caused by the service user (catalog peer authentication, log/spool permissions) now come with a hint; README documents the pg_ident fix.

## 1.6.0
- Tape library wizard: Fibre Channel aware. Shows HBA cards/ports and the targets (zones) per port, merges multiple paths of the same drive/changer, groups drives by library partition, one path per drive (by-path or by-id), "Check drives" (mt status vs. library), configure several partitions one after the other.

## 1.5.1
- Reports: filter bars (result, client, FileSet, pool, level, folder type) plus the top-right text filter for Backup Report and FileSet Folders; summary cards are clickable filters.
- FileSet Folders: options (compression, signature, one fs), include/exclude patterns, schedule, pool, storage, job size and files, shared-FileSet count, detail panel with the whole FileSet, jobs using it and last runs; extended CSV.
- Enable / Disable buttons explain themselves (tooltip, confirmation text).

## 1.5.0
- Tape library wizard: scan for changers and drives, preview and create SD Autochanger/Device files and the director Storage; follow-ups update slots, label barcodes, restart SD. New options --sd-config-dir, --sd-test, --sd-restart. Unit: PrivateDevices=false, group tape.

## 1.4.2
- Fix: job summary lines were shown in red because of "Non-fatal FD errors: 0"; severity now follows the Termination status.

## 1.4.1
- Archive wizard: optional second copy on another pool and storage node (Next Pool, Copy job, optional RunScript), warning when both storages share a host. "Copy" column in Archived jobs.

## 1.4.0
- Archive section: archived jobs, archive pools, wizard for pool (N years), optional archive client and job.

## 1.3.x
- Experimental notice, dependency hint, enable/disable for job/client/schedule, bulk volume actions, FileSet structure editor, Messages wizard.
- Failed-job notifications (webhook, e-mail), Jobs navigation section, systemd credentials support.
- UI polish: contextual toolbar, collapsible navigation, sign-in dialog, toasts, keyboard shortcuts. Fix: token header on job status/log tabs.

## 1.2.0
- Run-job dialog (options, estimate, rerun), audit log, config history and rollback.

## 1.1.0
- Roles admin/operator/viewer, volume actions.

## 1.0.0
- Initial release: NMC/Bareos views, reports, config editor, wizards, restore, systemd deployment.
