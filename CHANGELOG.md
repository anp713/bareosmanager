# Changelog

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
