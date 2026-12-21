# BareosManager

*yet another Bareos WebUI — view, manage, configure*

> **⚠ Experimental software.** BareosManager can change your Bareos configuration files and catalog
> (jobs, volumes, config resources). Try it on a test system first, keep backups of `/etc/bareos` and the
> catalog database, and use it at your own risk. There is no warranty (see `LICENSE`).

A single-file web console for the Bareos director. Python 3 standard library only on the server,
plain JavaScript in the browser, no build step, no database of its own. It talks to the director through `bconsole`.

## What it does

| Area | Features |
|---|---|
| **View** | one interface with Bareos terms and the NMC names beside them (switchable: Bareos + NMC, NMC + Bareos, Bareos only) and absolute or relative times; running jobs with SD reconciliation and average throughput, job history with filters (job, client, type, level, period) and the full history of any single job, job log (newest line first for running jobs), alerts, **scheduler** (agenda, load per hour, by schedule, table), **timeline** of job runs (6 h to 1 month, upcoming runs highlighted), messages |
| **Reports** | backup report with filters (every saved path in its own row, duration bars), FileSet folders incl. excluded ones, **analytics** (success rate, data and throughput, runs per day, start-time heat map, slowest/biggest/failing jobs, trends), **storage report** (usage by pool/media type/status/age/device with filters, growth, top clients, rough time until full, volumes needing attention), **jobs without data** (successful runs that saved 0 bytes), success/failure |
| **Storage** | storages, pools, volumes with usage, expiry and filters (paged, handles 50 000+ volumes) |
| **Run** | run with level/pool/storage/client/FileSet/start time/priority, estimate, rerun, cancel, enable/disable job, client, schedule |
| **Restore** | restore wizard (file browser, point-in-time, target client and path) |
| **Configure** | form editor and text editor for every resource, structure editor for FileSets (Include/Exclude/Options), wizards for Job, FileSet, Schedule, Client, Pool, Storage, JobDefs, Messages, clone and delete with dependency check, dependency graph |
| **Tape** | wizard scans this host for tape libraries and drives (`mtx`, sysfs), shows slots and barcodes, writes the SD Autochanger/Device files and the director Storage, then update slots / label barcodes |
| **Archive** | long-term archives for a variable number of years: wizard creates the archive pool, an optional dedicated archive client and the archive job; views for archived jobs (keep-until date, time left) and archive pools |
| **Volumes** | set status/pool/retention/size/recycle/enabled, prune, purge, truncate, delete, label new volumes, bulk actions |
| **Safety** | three roles, typed confirmation for destructive actions, `bareos-dir -t` before every reload with automatic rollback, backups (`.bak-*`, `.deleted-*`) and a one-click restore of old versions, audit log |
| **Alerts** | optional webhook (Slack/Mattermost compatible) or e-mail when a job fails |

Everything that writes is **off by default** and must be switched on with command line options.

## Requirements

* Bareos director 22 or newer (developed against director 25.1 / SD 23.0), `bconsole` on the same host
* Python 3.8+ (no extra packages)
* For editing: the service user needs write access to the director config directory (the installer sets this up with a `bareos` group, setgid and ACLs)

## Screenshots

| | |
|---|---|
| ![Running jobs](docs/screenshots/running-jobs.png) | ![Job history](docs/screenshots/job-history.png) |
| ![Scheduler agenda](docs/screenshots/scheduler.png) | ![Scheduler load](docs/screenshots/scheduler-load.png) |
| ![Timeline](docs/screenshots/timeline.png) | ![Analytics](docs/screenshots/analytics.png) |
| ![Backup report](docs/screenshots/backup-report.png) | ![Storage report](docs/screenshots/storage-report.png) |
| ![Jobs without data](docs/screenshots/jobs-without-data.png) | ![Volume actions](docs/screenshots/volume-actions.png) |
| ![Dependencies](docs/screenshots/dependencies.png) | ![FileSet editor](docs/screenshots/fileset-editor.png) |
| ![Archive wizard](docs/screenshots/archive-wizard.png) | |

## Display options

* **Terms** (title bar): Bareos names with the NMC names beside them (default), NMC names first (also NMC level and status wording), or Bareos names only.
* **Times** (title bar): absolute (`2026-12-21 10:29`) or relative (`3 h ago`, `in 9 h`); the exact time stays in the tooltip. Log text is never converted.
* Both choices are stored in the browser.

## Quick start (try it without risk)

```bash
python3 server.py --demo --port 8080        # fake data, nothing is touched
```

## Install on Rocky / Alma / RHEL

```bash
git clone https://github.com/anp713/bareosmanager.git
cd bareosmanager
sudo packaging/install.sh
sudo cat /etc/bareosmanager.env # tokens were generated for you
```

The installer creates the user `bareosgui` (group `bareos`), installs to `/opt/bareosmanager` (owned by root),
writes `/etc/bareosmanager.env`, a hardened systemd unit and enables the service. Re-running it is safe and keeps your tokens.
Afterwards: `systemctl status bareosmanager`, `journalctl -u bareosmanager -f`.

## Options

| Option | Meaning |
|---|---|
| `--host`, `--port` | listen address (default 127.0.0.1:8080) |
| `--bconsole "bconsole -c /etc/bareos/bconsole.conf"` | how to start bconsole |
| `--allow-restore` | enable the restore wizard (writes files on clients!) |
| `--allow-config` | enable the new-job wizard (`configure add job`) |
| `--allow-edit` | enable config editor, wizards, clone/delete, rollback and volume actions; needs `--token` |
| `--config-dir`, `--dir-test` | director config directory (default `/etc/bareos/bareos-dir.d`) and the test command (`bareos-dir -t`) |
| `--token`, `--operator-token`, `--viewer-token` | role tokens (env: `BAREOS_GUI_TOKEN`, `BAREOS_GUI_OPERATOR_TOKEN`, `BAREOS_GUI_VIEWER_TOKEN`) |
| `--audit-file` | keep the audit log across restarts (the packaged unit uses `/var/lib/bareosmanager/audit.log`; with your own unit also set `StateDirectory=bareosmanager`, otherwise the directory does not exist and the file is silently not written. The file appears with the first logged action; reading pages is not logged) |
| `--notify-webhook URL`, `--notify-mail ADDR` | alert on failed jobs (`--smtp-host`, `--mail-from`, `--notify-interval`) |
| `--demo` | fake data |

### Roles and tokens

There are three tokens, one per role. The old single `GUI_TOKEN` of earlier versions is the **admin** token.

| Token | Can do | Cannot do |
|---|---|---|
| **admin** | Everything: edit, create, clone and delete config resources, config history and rollback, all volume actions (including bulk), audit log, new-job wizard, plus everything an operator can do | nothing is blocked |
| **operator** | Run jobs (with options), estimate, rerun, cancel, enable/disable jobs, clients and schedules, restore wizard | any config change, volume action, audit log, config history (these views are hidden) |
| **viewer** | Look at everything: jobs, logs, reports, storages, pools, volumes, config text | anything that changes something (run, cancel and restore buttons are hidden) |

Passwords inside config resources are masked for everyone except the admin.

Typical use: **admin** for the backup administrators, **operator** for whoever starts and watches jobs every day, **viewer** for managers, auditors or helpdesk who only need the status.

Without any token the console is open (as with `bconsole` on the same host: do not do that on a network).
With only `--token` set, everybody may read but only the admin may write. With `--viewer-token` set, reading needs a token too.
Click the role badge in the title bar to switch tokens.

## Put HTTPS in front

The built-in server speaks plain HTTP and tokens are sent in headers. Keep it on `127.0.0.1` and publish it through a reverse proxy with TLS.

**nginx**
```nginx
server {
  listen 443 ssl;
  server_name backup.example.com;
  ssl_certificate     /etc/pki/tls/certs/backup.crt;
  ssl_certificate_key /etc/pki/tls/private/backup.key;
  location / {
    proxy_pass http://127.0.0.1:8080;
    proxy_read_timeout 600s;            # estimates and bulk actions can take minutes
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $remote_addr;
  }
}
```
SELinux: `setsebool -P httpd_can_network_connect 1`.

**Caddy**
```
backup.example.com {
  reverse_proxy 127.0.0.1:8080
}
```

## The config test needs catalog access

Before every reload BareosManager runs `bareos-dir -t` as the service user. That test also opens the catalog database. With the default
PostgreSQL setup (peer authentication on the Unix socket) only the OS user `bareos` may log in, so the test fails for `bareosgui` with
*"Peer authentication failed for user bareos"* and the GUI rolls the change back ("The director rejected the new configuration").
Allow the service user through an ident map (back up both files first):

```
# /var/lib/pgsql/data/pg_ident.conf
bareosmap  bareos     bareos
bareosmap  bareosgui  bareos

# /var/lib/pgsql/data/pg_hba.conf  (above the generic "local all all peer" line)
local   bareos   bareos   peer map=bareosmap
```

then `systemctl reload postgresql` and check with `sudo -u bareosgui bareos-dir -t`. This gives the service user access to the catalog
database, so protect it like an admin account. If the test still complains about `/var/log/bareos/bareos.log` or the mail spool, give the
unit `ReadWritePaths=-/var/lib/bareos -/var/log/bareos` and group write access to the log.

## Tape libraries

*Storage → + Add tape library...* scans the host for medium changers and tape drives, lets you map drive index ↔ device, previews the generated
SD resources (`Autochanger`, one `Device` per drive) and the director `Storage`, and creates them with a syntax test and automatic rollback.

The scan also understands **Fibre Channel** setups: it lists the HBA cards and ports with their WWPNs and the targets (zones) each port sees,
merges the several paths of one drive or changer into a single entry (matched by serial number), groups the drives by **library partition**
(each partition has its own changer) and lets you pick exactly one path per drive. *Check drives* runs `mt status` on each chosen device and
compares "tape loaded" with what the library reports for that drive index, which catches a wrong index-to-device mapping.
After finishing one partition the wizard offers the next one.

Requirements and notes:
* `dnf install mt-st` for the drive check (in addition to `mtx`).
* Run BareosManager on the **storage daemon host** (the scan looks at local devices). For a remote SD use the preview and copy the SD files by hand.
* `dnf install mtx` for the slot list. The service user needs read access to `/dev/sg*` and `/dev/nst*` (the unit adds group `tape`, `PrivateDevices=false`).
* Writing the SD files is optional: `SD_EDIT=1 sudo ./install.sh` gives group `bareos` write access to `/etc/bareos/bareos-sd.d`
  (that directory holds the director password: keep it `0750`). Options: `--sd-config-dir`, `--sd-test "bareos-sd -t"`, `--sd-restart "sudo systemctl restart bareos-sd"` (optional).
* The storage daemon has to be **restarted** to load new devices; running jobs on it are interrupted.
* Check the drive order after creating: a wrong *Drive Index* loads tapes into the wrong drive.

## Archives (keep data for N years)

*Archive → + New archive...* sets up a long-term archive in three steps: what to archive (client, FileSet), how long (1–99 years) and where (storage, new or existing pool), then a review of every resource before anything is written.

It creates:

* **Pool** `Archive-<name>-<years>y` with `Volume Retention = <years> years`, `Auto Prune = no`, `Recycle = no`, so the volumes are never reused automatically.
* **Client** `<client>-archive` (optional, recommended): a copy of the client with `Job Retention` and `File Retention` of the same length and `Auto Prune = no`. Without it the normal client retention would remove the file list from the catalog long before the volume expires and a restore from the catalog would no longer work.
* **Job** `archive-<name>`: Full backup into that pool (`Full Backup Pool` is set too, so a JobDefs cannot redirect it). It has no schedule by default; start it with *Run job...* or choose a schedule in the wizard.

If a step fails the earlier ones are removed again. The views *Archived jobs* and *Archive pools* list everything in pools whose name contains "archive" (or with Pool Type Archive), with the date until which each job is kept.
Think about the media: after 10+ years the hardware and file formats must still be readable. The wizard shows a reminder for 10 years and more.

### Second copy on another storage node

In step 2 of the wizard, *Second copy* writes every archive twice: first into the archive pool, then a **Copy job** copies it to a second pool on a second storage daemon.

* New **pool of the copy** (`<pool>-copy`) with the same retention, `Auto Prune = no`, `Recycle = no`, on the storage you choose; or an existing pool.
* The first pool gets `Next Pool = <copy pool>` (an existing first pool is edited, with the change shown in the review).
* New **Copy job** `archive-<name>-copy` with `Selection Type = PoolUncopiedJobs`: it copies every archive job that has no copy yet.
* Optionally the archive job gets a `RunScript` that starts the copy job automatically when it has finished successfully.
* The wizard warns when both storages are the same or have the same host address, because then a failure of that node would lose both copies.

Copies appear in *Archived jobs* with a "copy" marker. To restore from the second copy, pick the job in the copy pool in the restore wizard, or take the first pool offline.

## Keep the tokens encrypted (systemd credentials)

Instead of plain tokens in `/etc/bareosmanager.env` you can store them encrypted with `systemd-creds` (systemd 250+, i.e. Rocky/Alma/RHEL 9 or newer; not on 8).
The service reads `admin-token`, `operator-token` and `viewer-token` from its credential directory.

```bash
mkdir -p /etc/credstore.encrypted
printf '%s' 'your-admin-token'    | systemd-creds encrypt --name=admin-token    - /etc/credstore.encrypted/bareosmanager.admin-token
printf '%s' 'your-operator-token' | systemd-creds encrypt --name=operator-token - /etc/credstore.encrypted/bareosmanager.operator-token
printf '%s' 'your-viewer-token'   | systemd-creds encrypt --name=viewer-token   - /etc/credstore.encrypted/bareosmanager.viewer-token

systemctl edit bareosmanager      # add:
#   [Service]
#   LoadCredentialEncrypted=admin-token:/etc/credstore.encrypted/bareosmanager.admin-token
#   LoadCredentialEncrypted=operator-token:/etc/credstore.encrypted/bareosmanager.operator-token
#   LoadCredentialEncrypted=viewer-token:/etc/credstore.encrypted/bareosmanager.viewer-token

sed -i '/^BAREOS_GUI_.*TOKEN=/d' /etc/bareosmanager.env   # remove the plain tokens
systemctl restart bareosmanager
```
The files are encrypted with the host key (`/var/lib/systemd/credential.secret`) or the TPM2 chip if present (`--with-key=tpm2`), so they only work on this machine.
This protects the tokens at rest (backups, copied files); a root user on the host can still read them from the running service.
The passwords inside the Bareos configuration (`Password = ...`) are a different matter: Bareos needs them in its own files and cannot read systemd credentials.

## How changes are made safely

1. The text is validated, the file is backed up as `<file>.bak-<time>` (deletions keep `<file>.deleted-<time>`).
2. The new file is written atomically and `bareos-dir -t` checks it. If the director rejects it the old file is put back.
3. Only then `reload` is sent to the director.
4. Every action is logged (`journalctl -u bareosmanager`, and the *Audit log* view).
5. *Config history* shows each old copy as a diff and restores it with the same test-and-rollback procedure.

Volume commands are run through bconsole after names are checked against the configuration; purge, truncate, delete and bulk actions need a typed confirmation.

## Known limits

* Enable/disable is a runtime switch of the director (not written to the config files).
* The editor handles one resource at a time; resources in shared files are cut out and put back by name.
* Passwords in the config are shown only to the admin.
* Tested with Bareos 25.1 director and 23.0 SD. Output of `estimate`/`rerun`/`label` is detected from bconsole text, which may differ in other versions.
* Not covered: multi-director setups, tape library slot management, catalog maintenance.

## Uninstall

```bash
systemctl disable --now bareosmanager
rm -rf /opt/bareosmanager /etc/systemd/system/bareosmanager.service /etc/bareosmanager.env /var/lib/bareosmanager
userdel bareosgui
```
Backup copies of configuration files (`*.bak-*`, `*.deleted-*`) stay in `/etc/bareos/bareos-dir.d`; remove them if you do not need them.

## About

This project was developed at [Helmholtz Munich – German Research Center for Environmental Health (HMGU)](https://www.helmholtz-munich.de/).

Questions, bug reports and ideas: [GitHub Issues](https://github.com/anp713/bareosmanager/issues)
