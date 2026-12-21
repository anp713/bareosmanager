## BareosManager 2.3.0

Everything since 1.6.4:

**New views**
- **Scheduler** redesigned: summary cards, Agenda / Load / By schedule / Table tabs, filters; real job names (the `Scheduler Jobs` section of `status scheduler` is parsed); disabled jobs and schedules are hidden.
- **Timeline** of job runs, 6 hours to 1 month, upcoming runs from the scheduler highlighted.
- **Analytics** (Reports): KPIs, runs and data per day, start-time heat map, top lists, automatic "needs attention" findings, sortable per-job table with trends.
- **Storage Report** (Reports): usage by pool, media type, status, age and device, growth, top clients, rough time until full, filters.
- **Jobs without data** (Reports): successful runs that saved 0 bytes.

**Changes**
- One interface: Bareos terms with the NMC names beside them (switchable), the separate NMC window was removed.
- Absolute / relative time display.
- Job History filters and the full history of a single job (the general list only holds the newest 500 jobs).
- New read-only API routes `jobrange` and `jobhist`.

Upgrade: copy `server.py` and `static/index.html` to `/opt/bareosmanager/` (or re-run `sudo packaging/install.sh`) and `systemctl restart bareosmanager`. See `CHANGELOG.md` for details.
