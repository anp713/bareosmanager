#!/usr/bin/env python3
"""Bareos Management Console (NMC-style web GUI) - backend.

Pure stdlib. Talks to Bareos through `bconsole` (JSON API mode).
  python3 server.py                 -> live mode, uses `bconsole`
  python3 server.py --demo          -> demo mode with generated data
  python3 server.py --bconsole "/usr/sbin/bconsole -c /etc/bareos/bconsole.conf" --port 8080
"""
import argparse, collections, hmac, json, os, random, re, shlex, socket, subprocess, sys, time, zlib
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
START_T = time.time()

_BC_SEM = threading.BoundedSemaphore(3)     # the director limits console connections: never open more than 3 at once


def _srun(*a, **kw):
    with _BC_SEM:
        return subprocess.run(*a, **kw)

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
VERSION = "2.5.0"
APP_NAME = "BareosManager"

CFG = {"demo": False, "bconsole": "bconsole", "token": None, "allow_restore": False, "allow_config": False, "allow_edit": False, "config_dir": "/etc/bareos/bareos-dir.d", "operator_token": None, "viewer_token": None, "dir_test": "bareos-dir -t"}
SAFE = re.compile(r"^[A-Za-z0-9_.\- ]{1,128}$")


# ---------------------------------------------------------------- bconsole
def bconsole(cmds, timeout=60):
    """Run commands, return list of parsed JSON results (one per command)."""
    stdin = ".api json\n" + "\n".join(cmds) + "\nquit\n"
    try:
        p = _srun(shlex.split(CFG["bconsole"]), input=stdin, capture_output=True,
                           text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"bconsole did not answer within {timeout}s ({cmds[0][:40]})")
    except FileNotFoundError:
        raise RuntimeError("bconsole not found: use --bconsole '/full/path/bconsole -c /etc/bareos/bconsole.conf'")
    if p.returncode != 0 and not p.stdout.strip():
        raise RuntimeError("bconsole failed: " + (p.stderr.strip() or "exit %d" % p.returncode))
    dec, out, s, i = json.JSONDecoder(), [], p.stdout, 0
    while i < len(s):
        j = s.find("{", i)
        if j < 0:
            break
        try:
            obj, i = dec.raw_decode(s, j)
            if isinstance(obj, dict) and ("result" in obj or "error" in obj):
                out.append(obj)
        except ValueError:
            i = j + 1
    if len(out) < len(cmds):
        raise RuntimeError("no JSON from bconsole (check director connection/permissions). Output: " + p.stdout[:300].replace("\n", " "))
    res = []
    # skip the result of ".api json" itself; ignore the trailing result of "quit"
    start = 1 if out and out[0].get("result") == {"api": 2} else 0
    for o in out[start:start + len(cmds)]:
        if "error" in o:
            raise RuntimeError("bareos error: " + json.dumps(o["error"])[:300])
        res.append(o["result"])
    return res


EVENTS = collections.deque(maxlen=600)


def _flat(x):
    if isinstance(x, str):
        return [x]
    if isinstance(x, list):
        return [t for i in x for t in _flat(i)]
    if isinstance(x, dict):
        return [t for v in x.values() for t in _flat(v)]
    return []


_SEEDED = [0]
MSG_RE = re.compile(r"^(\d{1,2}-[A-Za-z]{3})\s+(\d{1,2}:\d{2}(?::\d{2})?)\s+(\S+)\s+(.*)$")


def _sev(text):
    m = re.search(r"Termination:\s*(.+?)(?:\s{2,}|$)", text)
    if m and "Job triggered by" in text:  # job summary: judge by the termination line, not by counters like "Errors: 0"
        t = m.group(1)
        if re.search(r"OK -- with warnings|Warning", t, re.I):
            return "warning"
        return "info" if re.match(r"(Backup|Restore|Copy|Migrate|Verify|Admin|Archive)\s+OK", t, re.I) else "error"
    text = re.sub(r"(non-fatal\s+)?(fd\s+|sd\s+)?errors?:\s*0\b|non-fatal", "", text, flags=re.I)
    if re.search(r"error|fatal|failed|cannot|refused", text, re.I):
        return "error"
    return "warning" if re.search(r"warn", text, re.I) else "info"


def _msg_time(d, t):
    y = datetime.now().year
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M"):
        try:
            return datetime.strptime(f"{d}-{y} {t}", fmt).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _parse_messages(out):
    msgs, last = [], None
    for line in out.splitlines():
        m = MSG_RE.match(line)
        if m:
            d, t, src, text = m.groups()
            last = {"time": _msg_time(d, t), "source": src, "text": text.strip()}
            msgs.append(last)
        elif last is not None and line[:1] in (" ", "\t") and line.strip():
            last["text"] += " " + line.strip()
    for x in msgs:
        x["severity"] = _sev(x["text"])
    return msgs


def _seed_events():
    """The director queue only holds new messages, so start with the logs of the latest jobs."""
    ids = sorted((int(j["jobid"]) for j in live("jobs") if str(j.get("jobid", "")).isdigit()), reverse=True)[:8]
    for jid in sorted(ids):
        EVENTS.extend(joblog_rows(jid)[-30:])


def events():
    """`messages` drains the director queue, so keep our own ring buffer."""
    if not EVENTS and _SEEDED[0] < 5:      # retry a few times if the first seeding failed
        _SEEDED[0] += 1
        try:
            _seed_events()
        except Exception:
            pass
    p = _srun(shlex.split(CFG["bconsole"]), input="messages\nquit\n",
                       capture_output=True, text=True, timeout=30)
    EVENTS.extend(_parse_messages(p.stdout))
    return sorted(EVENTS, key=lambda e: e["time"], reverse=True)[:300]


def joblog_rows(jid):
    r = bconsole([f"list joblog jobid={int(jid)}"])[0]
    lst = next((v for v in r.values() if isinstance(v, list)), []) if isinstance(r, dict) else r
    rows = []
    for x in lst:
        if not isinstance(x, dict):
            continue
        text = str(x.get("logtext", "")).strip()
        m = re.match(r"^(\S+-(?:dir|sd|fd))\s+(.*)$", text)
        src, body = (m.group(1), m.group(2)) if m else ("bareos-dir", text)
        rows.append({"time": str(x.get("time", "")), "source": src, "severity": _sev(body), "text": body})
    return rows


def joblog(jid):
    return [f"{r['time']}  {r['source']} {r['text']}" for r in joblog_rows(jid)]


UNIT = {"": 1, "K": 2**10, "M": 2**20, "G": 2**30, "T": 2**40, "P": 2**50}
RUN_RE = re.compile(r"^\s*(\d+)\s+(\S+)\s+(\S+)\s+([\d.,]+)\s+([\d.,]+)\s*([KMGTP]?)B?\s+(\S+)\s+(.*)$")


def running_stats():
    """Live files/bytes of running jobs. The catalog only gets them at job end,
    so read the 'Running Jobs' table of `status director` (text output)."""
    p = _srun(shlex.split(CFG["bconsole"]), input="status director\nquit\n",
                       capture_output=True, text=True, timeout=60)
    out, on = {}, False
    for line in p.stdout.splitlines():
        if re.match(r"\s*Running Jobs:", line):
            on = True
            continue
        if on and re.match(r"\s*(Terminated Jobs|Scheduled Jobs|Last Jobs)", line):
            break
        m = RUN_RE.match(line) if on else None
        if m:
            jid, _t, _l, files, num, suf = m.group(1, 2, 3, 4, 5, 6)
            try:
                out[int(jid)] = {"jobfiles": int(re.sub(r"[.,]", "", files)),
                                 "jobbytes": int(float(num.replace(",", "")) * UNIT[suf]),
                                 "dirstatus": m.group(8).strip()}
            except ValueError:
                pass
    return out


def jobstatus_text(jid):
    """Raw text output of `status jobid=N`, without the bconsole connect banner."""
    cmd = f"status jobid={int(jid)}"
    p = _srun(shlex.split(CFG["bconsole"]), input=cmd + "\nquit\n",
                       capture_output=True, text=True, timeout=30)
    lines = p.stdout.splitlines()
    if cmd in [l.strip() for l in lines]:
        lines = lines[[l.strip() for l in lines].index(cmd) + 1:]
    while lines and lines[-1].strip() in ("", "quit"):
        lines.pop()
    return "\n".join(lines) or "(no output - job may have finished)"


def demo_jobstatus(jid):
    j = next((x for x in D["jobs"] if x["jobid"] == jid), None)
    if not j:
        return "(unknown job)"
    return (f"JobId={jid} Job={j['name']}.{j['starttime'][:10]}_{j['starttime'][11:].replace(':', '.')}_05\n"
            f"    Backup Job started: {j['starttime']}\n"
            f"    Files={j['jobfiles']:,} Bytes={j['jobbytes']:,} AveBytes/sec={j.get('jobrate_avg', 0):,} LastBytes/sec={j.get('jobrate', 0):,}\n"
            f"    Files Examined={j['jobfiles']:,}\n    Processing file: /var/lib/data/file{j['jobfiles']}.dat\n"
            f"    SDReadSeqNo=5 fd=5 SDtls=1\n")


JOBSTAT_RE = re.compile(r"Files=([\d.,]+)\s+Bytes=([\d.,]+)\s+(?:Ave)?Bytes/sec=([\d.,]+)(?:\s+LastBytes/sec=([\d.,]+))?", re.I)


def _num(x):
    return int(re.sub(r"[.,]", "", x))


VOL_RE = re.compile(r'Volume="([^"]*)"')
POOL_RE = re.compile(r'pool="([^"]*)"')
DEV_RE = re.compile(r'device="([^"]*)"')
HDR_RE = re.compile(r"JobId=\d+\s+Level=(?P<level>\S+)\s+Type=(?P<type>\S+)\s+Name=(?P<name>\S+)\s+Status=(?P<status>\S+)")
LEVEL_CODE = {"Full": "F", "Incremental": "I", "Differential": "D", "VirtualFull": "F", "Base": "B"}


def parse_job_blocks(text):
    """The storage daemon part of `status jobid=N` is a 'Job inventory' with one block per running job:
         JobId=10876 Level=Full Type=Backup Name=... Status=Running
         Writing: Volume="..."   /   pool="..." device="..."
         Files=121,225 Bytes=... AveBytes/sec=... LastBytes/sec=...
    Every line is assigned to the JobId mentioned last above it -> {jobid: stats}.
    Lines before any JobId are stored under the key None."""
    out, cur = {}, None
    for line in text.splitlines():
        m = re.search(r"JobId[= ]\s*(\d+)", line)
        if m:
            cur = int(m.group(1))
            h = HDR_RE.search(line)
            if h:                                   # inventory header of a job the storage daemon is working on
                out.setdefault(cur, {})["_hdr"] = h.groupdict()
        t = line.strip()
        if not t:
            continue
        mm = JOBSTAT_RE.search(t)
        if mm:
            d = out.setdefault(cur, {})
            if "AveBytes/sec" in t or "livestatus" not in d:       # prefer the storage-daemon line
                avg = _num(mm.group(3))
                last = _num(mm.group(4)) if mm.group(4) else None
                d.update(jobfiles=_num(mm.group(1)), jobbytes=_num(mm.group(2)),
                         jobrate=last if last is not None else avg, jobrate_avg=avg,
                         livestatus=t[mm.start():].strip())
        pf = re.match(r"Processing file:\s*(.+)$", t)
        if pf and cur is not None:                  # the file the client is working on right now
            out.setdefault(cur, {})["jobfile"] = pf.group(1).strip()
        for rx, key in ((VOL_RE, "jobvolume"), (POOL_RE, "jobpool"), (DEV_RE, "jobdevice")):
            r = rx.search(t)
            if r and cur is not None:
                out.setdefault(cur, {})[key] = r.group(1)
    return out


def jobid_stats_map(jid):
    """Stats of every job found in the output of `status jobid=<jid>` (one call serves a whole storage daemon)."""
    p = _srun(shlex.split(CFG["bconsole"]), input=f"status jobid={int(jid)}\nquit\n",
                       capture_output=True, text=True, timeout=30)
    return parse_job_blocks(p.stdout)


def jobid_stats(jid):
    jid = int(jid)
    m = jobid_stats_map(jid)
    if jid in m:
        return m[jid]
    return m.get(None) if set(m) == {None} else None    # output names no job at all: it can only be this one


WAIT_CODES = "CFSmMcdtpj"   # created/queued and the "waiting for ..." states


def queue_reason(jid):
    """Why is a queued job not running? Lines of `status jobid=N` about waiting/queueing.
    For a section header such as 'Jobs waiting to reserve a drive:' the lines below it
    that belong to this job are appended."""
    jid = int(jid)
    p = _srun(shlex.split(CFG["bconsole"]), input=f"status jobid={jid}\nquit\n",
                       capture_output=True, text=True, timeout=30)
    lines = p.stdout.splitlines()
    skip = ("Connecting", "status jobid", "You are connected", "Enter a period", "quit")
    pat = re.compile(r"waiting|queued|not yet|created|priority|reserve|max(imum)? .*jobs", re.I)
    mine = re.compile(rf"JobId[= ]{jid}\b")
    out, used = [], set()
    for i, l in enumerate(lines):
        t = l.strip()
        if not t or t.startswith(skip) or t.startswith("====") or t in used:
            continue
        if not pat.search(t):
            continue
        if t.endswith(":"):
            below = []
            for n in lines[i + 1:i + 9]:
                u = n.strip()
                if not u or u.startswith("===="):
                    break
                if u.endswith(":") and not mine.search(u):
                    break
                below.append(u)
            pick = [u for u in below if mine.search(u)]      # only lines about this job
            used.update(pick)
            t = t.rstrip(":") + (": " + " ; ".join(pick) if pick else "")
        out.append(t)
    return " | ".join(dict.fromkeys(out))[:400]


def client_files(client):
    """`status client=X` -> {jobid: file being processed} (10 s cache; empty when the client is unreachable)."""
    def go():
        p = _srun(shlex.split(CFG["bconsole"]), input=f"status client={client}\nquit\n",
                  capture_output=True, text=True, timeout=25)
        return {k: v["jobfile"] for k, v in parse_job_blocks(p.stdout).items() if k is not None and v.get("jobfile")}
    return cached("clfiles:" + client, 10, go)


def _merge_live(jobs):
    run = [j for j in jobs if str(j.get("jobstatus")) == "R"]
    wait = [j for j in jobs if str(j.get("jobstatus")) in WAIT_CODES and j.get("jobstatus")]
    if not run and not wait:
        return
    try:
        st = running_stats()
    except Exception:
        st = {}
    got = {}
    for j in run[:30]:
        try:
            jid = int(j.get("jobid"))
        except (TypeError, ValueError):
            continue
        if jid not in got:                  # one call returns all jobs of that storage daemon
            try:
                m = jobid_stats_map(jid)
                if set(m) == {None}:        # output names no job at all: it can only be this one
                    m = {jid: m[None]}
                for k, v in m.items():
                    if k is not None:
                        got.setdefault(k, v)
            except Exception:
                pass
        v = got.get(jid) or st.get(jid)
        if v:
            j.update({a: b for a, b in v.items() if a != "_hdr"})
            if v.get("jobdevice"):
                j.setdefault("storage", v["jobdevice"])
            if v.get("jobvolume"):
                j.setdefault("volume", v["jobvolume"])
    # file currently processed: normally part of `status jobid`; otherwise ask the client itself
    if not CFG["demo"]:
        miss = {}
        for j in run[:30]:
            if not j.get("jobfile") and j.get("client") and str(j.get("type", "B")) in ("B", "Backup"):
                miss.setdefault(j["client"], []).append(j)
        for cl, js in list(miss.items())[:8]:
            try:
                fm = client_files(cl)
            except Exception:
                continue
            for j in js:
                try:
                    f = fm.get(int(j["jobid"]))
                except (TypeError, ValueError):
                    f = None
                if f:
                    j["jobfile"] = f
    # The storage daemon is the authority on what is really writing: a job it reports as Running that the
    # director list shows as finished/failed (or does not list at all) is shown as running, with a note.
    byid = {str(j.get("jobid")): j for j in jobs}
    for k, v in got.items():
        h = v.get("_hdr")
        if not h or h.get("status") != "Running" or not str(h.get("type", "")).startswith("Backup"):
            continue
        j = byid.get(str(k))
        if j is None:
            cl = next((x.get("client") for x in jobs if x.get("name") == h["name"] and x.get("client")), "")
            j = {"jobid": str(k), "name": h["name"], "client": cl, "type": "B",
                 "level": LEVEL_CODE.get(h["level"], h["level"][:1]), "starttime": "", "endtime": "",
                 "jobstatus": "R", "jobfiles": 0, "jobbytes": 0, "joberrors": 0}
            jobs.append(j)
            j["dirnote"] = "not listed by the director"
        elif str(j.get("jobstatus")) != "R":
            j["dirnote"] = "director says '%s'" % j.get("jobstatus")
            j["jobstatus"] = "R"
            j["endtime"] = ""
        else:
            continue
        j.update({a: b for a, b in v.items() if a != "_hdr"})
        run.append(j)
    seen = collections.Counter((j.get("jobfiles"), j.get("jobbytes")) for j in run if j.get("jobbytes"))
    for j in run:                          # identical numbers on different jobs = mis-attributed
        if j.get("jobbytes") and seen[(j.get("jobfiles"), j.get("jobbytes"))] > 1:
            for k in ("jobfiles", "jobbytes", "jobrate", "jobrate_avg", "livestatus", "jobfile"):
                j.pop(k, None)
            j["jobfiles"] = j["jobbytes"] = 0
    for j in wait[:20]:
        try:
            jid = int(j.get("jobid"))
        except (TypeError, ValueError):
            continue
        reason = ""
        try:
            reason = queue_reason(jid)
        except Exception:
            pass
        reason = reason or (st.get(jid) or {}).get("dirstatus", "")
        if reason:
            j["livestatus"] = reason


CFG_TYPES = ("all", "jobs", "jobdefs", "clients", "filesets", "schedules", "storages", "pools",
             "messages", "catalogs", "directors", "consoles", "users", "profiles")
CFG_CACHE = {}
SECRET_RE = re.compile(r"^(\s*\w*(?:password|secret|key|token)\w*\s*=\s*).*$", re.I | re.M)


def config_blocks(kind):
    """Director configuration from `show <kind>`, split into one block per resource."""
    c = CFG_CACHE.get(kind)
    if c and time.time() - c[0] < 10:
        return c[1]
    p = _srun(shlex.split(CFG["bconsole"]), input=f"show {kind}\nquit\n",
                       capture_output=True, text=True, timeout=60)
    blocks, cur = [], None
    for line in p.stdout.splitlines():
        m = re.match(r"^(\w+)\s*\{\s*$", line)
        if m and cur is None:
            cur = {"type": m.group(1), "lines": [line]}
            continue
        if cur is not None:
            cur["lines"].append(line)
            if line.rstrip() == "}":
                text = SECRET_RE.sub(r'\1"********"', "\n".join(cur["lines"]))
                nm = re.search(r'^\s*Name\s*=\s*"?([^"\n]*?)"?\s*$', text, re.M)
                blocks.append({"type": cur["type"], "name": nm.group(1) if nm else cur["type"], "text": text})
                cur = None
    CFG_CACHE[kind] = (time.time(), blocks)
    return blocks


def _blk(t, name, fields):
    body = "".join(f"  {k} = {v}\n" for k, v in [("Name", f'"{name}"')] + fields)
    return {"type": t, "name": name, "text": f"{t} {{\n{body}}}"}


def demo_config(kind):
    out = list(_demo_config(kind))
    ed = D.get("cfgedit", {})
    for rt, nm, tx in D.get("cfgadded", []):
        if kind in ("all", rt.lower() + "s", rt.lower()):
            out.append({"type": rt, "name": nm, "text": tx})
    out = [x for x in out if (x["type"], x["name"]) not in D.get("cfgdeleted", set())]
    for b in out:
        if (b["type"], b["name"]) in ed:
            b["text"] = ed[(b["type"], b["name"])]
    return out


def _demo_config(kind):
    out, cl = [], D["clients"]
    if kind in ("directors", "all"):
        out.append(_blk("Director", "bareos-dir", [("QueryFile", '"/usr/lib/bareos/scripts/query.sql"'), ("Maximum Concurrent Jobs", "10"), ("Password", '"********"'), ("Messages", '"Daemon"')]))
    if kind in ("jobs", "all"):
        for c in cl:
            out.append(_blk("Job", "backup-" + c["name"], [("Type", "Backup"), ("JobDefs", '"DefaultJob"'), ("Client", f'"{c["name"]}"'), ("FileSet", '"%s"' % {"Windows": "WindowsAll", "VMware": "VMwareAll"}.get(c["uname"], "LinuxAll")), ("Schedule", '"WeeklyCycle"'), ("Messages", '"Standard"'), ("Pool", '"Incremental"')] + ([] if c["enabled"] else [("Enabled", "no")])))
    if kind in ("jobs", "all"):
        for kv in D.get("newjobs", []):
            out.append(_blk("Job", dict(kv)["Name"], [(k, v if k in ("Priority", "Enabled", "Type") else '"%s"' % v) for k, v in kv if k != "Name"]))
    if kind in ("jobdefs", "all"):
        for j in D["jobdefs"]:
            out.append(_blk("JobDefs", j["name"], [("Type", "Backup"), ("Level", "Incremental"), ("Storage", f'"{D["storages"][0]["name"]}"'), ("Messages", '"Standard"'), ("Pool", '"Incremental"'), ("Priority", "10")]))
    if kind in ("clients", "all"):
        for c in cl:
            out.append(_blk("Client", c["name"], [("Address", f'"{c["name"]}.example.com"'), ("Password", '"********"'), ("FileRetention", c["fileretention"]), ("JobRetention", c["jobretention"]), ("AutoPrune", "yes"), ("Catalog", '"MyCatalog"')]))
    if kind in ("filesets", "all"):
        for f in D["filesets"]:
            inc, exc = {"LinuxAll": (["/etc", "/home", "/var/lib/mysql", "/opt/app"], ["/proc", "/tmp"]),
                        "WindowsAll": (["C:/Users", "D:/Data"], ["C:/Windows/Temp"]),
                        "VMwareAll": (["[datastore1] vm-esx"], []),
                        "Catalog": (["/var/lib/bareos/bareos.sql"], []),
                        "MySQLDump": (["/var/lib/mysql-dumps"], [])}.get(f["name"], (["/"], []))
            body = "".join(f'    File = "{x}"\n' for x in inc)
            ex = ("  Exclude {\n" + "".join(f'    File = "{x}"\n' for x in exc) + "  }\n") if exc else ""
            out.append({"type": "FileSet", "name": f["name"], "text": f'FileSet {{\n  Name = "{f["name"]}"\n  Include {{\n    Options {{\n      Signature = XXH128\n      Compression = LZ4\n    }}\n{body}  }}\n{ex}}}'})
    if kind in ("schedules", "all"):
        for sc in D["schedules"]:
            out.append({"type": "Schedule", "name": sc["name"], "text": f'Schedule {{\n  Name = "{sc["name"]}"\n  Run = Full 1st Sat at 21:00\n  Run = Differential 2nd-5th Sat at 21:00\n  Run = Incremental Mon-Fri at 21:00\n}}'})
    if kind in ("storages", "all"):
        for st in D["storages"]:
            out.append(_blk("Storage", st["name"], [("Address", '"bareos-sd.example.com"'), ("Password", '"********"'), ("Device", f'"{st["device"]}"'), ("Media Type", f'"{st["type"]}"')]))
    if kind in ("pools", "all"):
        for pl in D["pools"]:
            out.append(_blk("Pool", pl["name"], [("Pool Type", pl["pooltype"]), ("Volume Retention", pl["volretention"]), ("Maximum Volumes", pl["maxvols"]), ("Maximum Volume Bytes", 107374182400), ("Label Format", f'"{pl["name"][:3]}-"'), ("Storage", f'"{D["storages"][0]["name"]}"')]))
    if kind in ("messages", "all"):
        out.append(_blk("Messages", "Standard", [("MailCommand", '"/usr/bin/bsmtp -h localhost -f bareos -s Bareos %r"'), ("Mail", "root = all, !skipped, !saved"), ("Console", "all, !skipped, !saved")]))
    if kind in ("catalogs", "all"):
        out.append(_blk("Catalog", "MyCatalog", [("dbname", '"bareos"'), ("dbuser", '"bareos"'), ("dbpassword", '"********"')]))
    if kind in ("consoles", "all"):
        out.append(_blk("Console", "bareos-mon", [("Password", '"********"'), ("CommandACL", "status, .status")]))
    if kind in ("users", "all"):
        out.append(_blk("User", "admin", [("Profile", '"webui-admin"')]))
    if kind in ("profiles", "all"):
        out.append(_blk("Profile", "webui-admin", [("CommandACL", "!.bvfs_clear_cache, *all*"), ("JobACL", "*all*")]))
    return out


DEV_CACHE = {"t": 0, "v": []}
DEVHDR = re.compile(r'^Device\s+"?([^"(]+?)"?\s+\(([^)]*)\)\s+is\s+(.*?)\s*[:.]?\s*$')
RUNLN = re.compile(r'^\s*(Writing|Reading):.*?JobId=(\d+)\s+Volume="([^"]*)"\s+pool="([^"]*)"\s+device="([^"]+)"', re.I)
AVE = re.compile(r"Files=([\d.,]+)\s+Bytes=([\d.,]+)\s+AveBytes/sec=([\d.,]+)", re.I)
KV = re.compile(r"^\s*(Volume|Pool|Media type):\s*(.*?)\s*$")


def human(n):
    n = float(n)
    for u in ("B", "KB", "MB", "GB", "TB", "PB"):
        if n < 1024 or u == "PB":
            return f"{n:.0f} {u}" if (n >= 100 or u == "B") else f"{n:.1f} {u}"
        n /= 1024


def parse_storage_status(storage, text):
    devs, run, cur, lastdev = {}, {}, None, None
    for line in text.splitlines():
        s = line.strip()
        m = DEVHDR.match(s)
        if m:
            name, path, st = m.groups()
            cur = {"storage": storage, "name": name.strip(), "device": path, "mediatype": "", "volume": "",
                   "pool": "", "message": "",
                   "state": "Mounted" if "mounted" in st else ("Idle" if "not open" in st else st)}
            devs[cur["name"]] = cur
            continue
        if s.startswith("Used Volume status"):
            cur = None
            continue
        w = RUNLN.match(line)
        if w:
            kind, _j, vol, pool, dev = w.groups()
            r = run.setdefault(dev, {"kind": kind.capitalize(), "vol": vol, "pool": pool, "n": 0, "bytes": 0, "rate": 0})
            r["n"] += 1
            lastdev = dev
            continue
        a = AVE.search(line)
        if a and lastdev in run:
            run[lastdev]["bytes"] += _num(a.group(2))
            run[lastdev]["rate"] += _num(a.group(3))
            continue
        k = KV.match(line)
        if k and cur is not None:
            cur[{"Volume": "volume", "Pool": "pool", "Media type": "mediatype"}[k.group(1)]] = k.group(2)
        elif cur is not None and s.startswith("Device is"):
            cur["message"] = s
    for name, d in devs.items():
        r = run.get(name)
        if r:
            d["state"] = r["kind"]
            d["volume"] = r["vol"] or d["volume"]
            d["pool"] = r["pool"] or d["pool"]
            d["message"] = f"{r['kind'].lower()} at {human(r['rate'])}/s, {human(r['bytes'])}, {r['n']} session{'s' if r['n'] != 1 else ''}"
    return list(devs.values())


def devices_live():
    if time.time() - DEV_CACHE["t"] < 4:
        return DEV_CACHE["v"]
    seen = {}
    for st in _live("storages")[:20]:
        name = st.get("name")
        if not name or not SAFE.match(str(name)):
            continue
        p = _srun(shlex.split(CFG["bconsole"]), input=f'status storage="{name}"\nquit\n',
                           capture_output=True, text=True, timeout=30)
        m = re.search(r"Version:\s*(\S+)", p.stdout)
        j = re.search(r"Daemon started\s+(.+?)\.\s+Jobs:\s+run=(\d+),\s*running=(\d+)", p.stdout)
        STORAGE_INFO[name] = {"version": m.group(1) if m else "", "started": j.group(1) if j else "",
                              "run": int(j.group(2)) if j else "", "running": int(j.group(3)) if j else ""}
        for d in parse_storage_status(name, p.stdout):
            key = (d["name"], d["device"])
            if key not in seen or (d["volume"] and not seen[key]["volume"]):
                seen[key] = d
    DEV_CACHE.update(t=time.time(), v=list(seen.values()))
    return DEV_CACHE["v"]


SCHED_DATE = re.compile(r"\b(\w{3})\s+(\d{1,2})-(\w{3})-(\d{2,4})\s+(\d{1,2}:\d{2}(?::\d{2})?)\b")


def _sched_dt(m):
    for fmt in ("%d-%b-%y %H:%M:%S", "%d-%b-%y %H:%M", "%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M"):
        try:
            return datetime.strptime(f"{m.group(2)}-{m.group(3)}-{m.group(4)} {m.group(5)}", fmt)
        except ValueError:
            pass
    return None


def parse_sched_jobs(text):
    """'Scheduler Jobs:' section -> {schedule: [jobs]} (schedule at column 0, jobs indented below it)."""
    res, cur, on = {}, None, False
    for line in text.splitlines():
        low = line.strip().lower()
        if low.startswith("scheduler jobs"):
            on, cur = True, None
            continue
        if low.startswith("scheduler preview"):
            on, cur = False, None
            continue
        if not on or not low or set(low) <= set("=-"):
            continue
        if low.startswith("schedule") and "jobs" in low and "trigger" in low:
            continue
        toks = line.split()
        if not line[:1].isspace():
            cur = toks[0]
            res.setdefault(cur, [])
            toks = toks[1:]
        if cur is None:
            continue
        # a "(disabled)" marker belongs to the job before it: drop that job
        for t in toks:
            if t.strip("()").lower() == "disabled":
                if res[cur] and not line[:1].isspace() or res[cur]:
                    res[cur].pop() if res[cur] else None
            else:
                res[cur].append(t)
    return res


def _job_info(name, blocks, defs):
    def val(txt, key):
        m = re.search(r"(?im)^\s*" + key + r"\s*=\s*\"?([^\"\n#]+?)\"?\s*$", txt)
        return m.group(1).strip() if m else ""
    b = blocks.get(name)
    if not b:
        return {}
    d = defs.get(val(b, "JobDefs"), "")
    r = {k: (val(b, k) or val(d, k)) for k in ("Type", "Level", "Priority", "Enabled")}
    r["off"] = r["Enabled"].lower() in ("no", "false", "0", "off")
    return r


def parse_scheduler(text, blocks=None, defs=None, off_sched=()):
    """Parse `status scheduler`. Two layouts: (a) classic lines 'Level Type Pri Scheduled Job Schedule';
    (b) 'Scheduler Preview' lines 'Date Schedule Overrides' plus a 'Scheduler Jobs' section that maps
    schedule -> jobs; then every run is expanded to one row per job."""
    sj = parse_sched_jobs(text)
    blocks, defs = blocks or {}, defs or {}
    out, seen = [], set()
    for line in text.splitlines():
        m = SCHED_DATE.search(line)
        if not m:
            continue
        left, right = line[:m.start()].split(), line[m.end():].split()
        if not right:
            continue
        dt = _sched_dt(m)
        if not dt:
            continue
        ds = dt.strftime("%Y-%m-%d %H:%M:%S")
        if not left and sj:
            sched, ov = right[0], " ".join(right[1:])
            lv = re.search(r"Level=(\w+)", ov)
            if sched in off_sched:
                continue
            for job in sj.get(sched, []):
                if (job, dt) in seen:
                    continue
                inf = _job_info(job, blocks, defs)
                if inf.get("off"):
                    continue
                seen.add((job, dt))
                out.append({"name": job, "level": lv.group(1) if lv else inf.get("Level", ""),
                            "type": inf.get("Type", ""), "priority": _n(inf.get("Priority")),
                            "schedule": sched, "date": ds})
            continue
        pri = int(left.pop()) if left and left[-1].isdigit() else 0
        typ = left.pop() if left else ""
        level = left.pop() if left else ""
        job, sched = right[0], (right[1] if len(right) > 1 else "")
        if (job, dt) in seen or _job_info(job, blocks, defs).get("off"):
            continue
        seen.add((job, dt))
        out.append({"name": job, "level": level, "type": typ, "priority": pri, "schedule": sched, "date": ds})
    out.sort(key=lambda r: r["date"])
    return out


def scheduler():
    """`status scheduler` gives no JSON on some versions, so parse the text table."""
    p = _srun(shlex.split(CFG["bconsole"]), input="status scheduler days=14\nquit\n",
                       capture_output=True, text=True, timeout=60)
    blocks, defs, off = {}, {}, set()
    try:
        for bl in config_blocks("schedules"):
            if re.search(r"(?im)^\s*Enabled\s*=\s*\"?(no|false|0)\b", bl["text"]):
                off.add(bl["name"])
        for bl in config_blocks("jobs"):
            blocks[bl["name"]] = bl["text"]
        for bl in config_blocks("jobdefs"):
            defs[bl["name"]] = bl["text"]
    except Exception:
        pass
    return parse_scheduler(p.stdout, blocks, defs, off)


# ---------------------------------------------------------------- pools / volumes / storages: more detail
def _n(v, d=0):
    try:
        return int(float(str(v).replace(",", "")))
    except (TypeError, ValueError):
        return d


def _ts(v):
    try:
        return datetime.strptime(str(v)[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def enrich_volumes(vols, pools):
    pname = {str(p.get("poolid")): p.get("name") for p in pools}
    now = datetime.now()
    pcase = {str(p.get("name", "")).lower(): p.get("name") for p in pools}
    for v in vols:
        if not v.get("pool") and v.get("_poolkey") is not None:
            v["pool"] = pcase.get(str(v["_poolkey"]).lower(), v["_poolkey"])
        if not v.get("pool") and v.get("poolid") is not None:
            v["pool"] = pname.get(str(v["poolid"]), str(v["poolid"]))
        for k in ("volbytes", "volfiles", "voljobs", "volmounts", "volerrors", "volwrites", "maxvolbytes", "volretention",
                  "volusedur", "maxvoljobs", "maxvolfiles", "slot"):
            if k in v:
                v[k] = _n(v[k])
        for k in ("recycle", "enabled", "inchanger"):
            if k in v:
                v[k] = 1 if str(v[k]).lower() in ("1", "yes", "true") else 0
        lw = _ts(v.get("lastwritten"))
        v["expires"] = ""
        if lw and v.get("volretention") and v.get("volstatus") in ("Full", "Used", "Append"):
            e = lw + timedelta(seconds=v["volretention"])
            v["expires"] = e.strftime("%Y-%m-%d %H:%M:%S")
            v["expired"] = 1 if e < now else 0
        v["usedpct"] = round(v["volbytes"] * 100 / v["maxvolbytes"]) if v.get("maxvolbytes") else None
    return vols


def enrich_pools(pools, vols):
    for p in pools:
        mine = [v for v in vols if v.get("pool") == p.get("name")]
        st = collections.Counter(v.get("volstatus", "?") for v in mine)
        p["vols_append"], p["vols_full"], p["vols_used"], p["vols_purged"] = (st.get(k, 0) for k in ("Append", "Full", "Used", "Purged"))
        p["vols_error"] = st.get("Error", 0) + st.get("Disabled", 0)
        p["vols_total"] = len(mine)
        p["stored"] = sum(v.get("volbytes", 0) for v in mine)
        p["purgedbytes"] = sum(v.get("volbytes", 0) for v in mine if v.get("volstatus") == "Purged")
        lw = [v["lastwritten"] for v in mine if v.get("lastwritten") and not str(v["lastwritten"]).startswith("0000")]
        p["lastwritten"] = max(lw) if lw else ""
        ex = [v["expires"] for v in mine if v.get("expires")]
        p["nextexpiry"] = min(ex) if ex else ""
        p["usagepct"] = round(len(mine) * 100 / _n(p.get("maxvols"))) if _n(p.get("maxvols")) else None
        for k in ("volretention", "voluseduration", "maxvols", "maxvoljobs", "maxvolfiles", "maxvolbytes", "numvols"):
            if k in p:
                p[k] = _n(p[k])
        for k in ("recycle", "autoprune", "enabled", "usecatalog"):
            if k in p:
                p[k] = 1 if str(p[k]).lower() in ("1", "yes", "true") else 0
    return pools


STORAGE_INFO = {}   # storage name -> {version, started, run, running}


def enrich_storages(sts, vols):
    try:
        cfg = {b["name"]: b["text"] for b in (demo_config("storages") if CFG["demo"] else config_blocks("storages"))}
    except Exception:
        cfg = {}
    if not CFG["demo"]:
        try:
            devs = devices_live()
        except Exception:
            devs = []
    else:
        devs = []
    for st in sts:
        mine_dev = [d for d in devs if d.get("storage") == st.get("name")]
        if mine_dev:
            st["devices"] = len(mine_dev)
            st["writing"] = sum(1 for d in mine_dev if d.get("state") in ("Writing", "Reading"))
            st["state"] = "Writing" if st["writing"] else ("Mounted" if any(d.get("volume") for d in mine_dev) else "Idle")
            st["devicelist"] = "; ".join(f"{d['name']}: {d.get('volume') or 'no volume'}" + (f" ({d['pool']})" if d.get("pool") else "") for d in mine_dev)
        txt = cfg.get(st.get("name"), "")
        for key, fld in (("Address", "address"), ("Port", "port"), ("Device", "device_cfg"), ("Media Type", "mediatype"),
                         ("Maximum Concurrent Jobs", "maxjobs"), ("Auto Changer", "autochanger"), ("Enabled", "enabled_cfg"),
                         ("Description", "description")):
            m = re.search(r'^\s*' + key.replace(" ", r"\s*") + r'\s*=\s*"?([^"\n#]*?)"?\s*(?:#.*)?$', txt, re.M | re.I)
            if m and not st.get(fld):
                st[fld] = m.group(1)
        if st.get("device_cfg") and not st.get("device"):
            st["device"] = st["device_cfg"]
        mine = [v for v in vols if st.get("mediatype") and v.get("mediatype") == st["mediatype"]] or \
               [v for v in vols if v.get("storage") == st.get("name")]
        stc = collections.Counter(v.get("volstatus") for v in mine)
        st["volumes"] = len(mine)
        st["stored"] = sum(v.get("volbytes", 0) for v in mine)
        st["vols_full"] = stc.get("Full", 0)
        st["vols_append"] = stc.get("Append", 0)
        st["vols_purged"] = stc.get("Purged", 0)
        info = STORAGE_INFO.get(st.get("name"), {})
        for k in ("version", "started", "running", "run"):
            if info.get(k) not in (None, "") and st.get(k) in (None, ""):
                st[k] = info[k]
    return sts


_CACHE, _LOCKS = {}, collections.defaultdict(threading.Lock)


def cached(key, ttl, fn):
    """Run fn at most once per ttl seconds; concurrent callers wait for the same result."""
    with _LOCKS[key]:
        c = _CACHE.get(key)
        if c and time.time() - c[0] < ttl:
            return c[1]
        v = fn()
        _CACHE[key] = (time.time(), v)
        return v


VOLX = {"t": 0, "busy": False, "rows": {}}   # (unused for the list any more, kept for on-demand details)
_SWR_BUSY = set()


def cached_swr(key, ttl, fn):
    c = _CACHE.get(key)
    if c and time.time() - c[0] < ttl:
        return c[1]
    if c:                                    # stale: answer now, refresh in the background
        if key not in _SWR_BUSY:
            _SWR_BUSY.add(key)

            def run():
                try:
                    v = fn()
                    _CACHE[key] = (time.time(), v)
                except Exception as e:
                    print("refresh failed:", key, e, file=sys.stderr)
                finally:
                    _SWR_BUSY.discard(key)
            threading.Thread(target=run, daemon=True).start()
        return c[1]
    return cached(key, ttl, fn)
     # extra volume fields from `llist volumes` (slow on big catalogs)


def _volx_refresh():
    try:
        r = bconsole(["llist volumes"], timeout=900)
        rows = next((v for v in r[0].values() if isinstance(v, list)), []) if r and isinstance(r[0], dict) else (r[0] if r else [])
        VOLX["rows"] = {str(x.get("volumename")): x for x in rows if isinstance(x, dict)}
    except Exception as e:
        print("llist volumes failed:", e, file=sys.stderr)
    VOLX.update(t=time.time(), busy=False)


def volx_kick():
    if not VOLX["busy"] and time.time() - VOLX["t"] > 900:
        VOLX["busy"] = True
        threading.Thread(target=_volx_refresh, daemon=True).start()


def volumes_all():
    """Every volume of the catalog (can be tens of thousands), enriched; refreshed in the background."""
    if CFG["demo"]:
        return demo("volumes")

    def build():
        pools = cached("raw_pools", 30, lambda: _live("pools"))
        v = _live("volumes")
        enrich_volumes(v, pools)
        return v
    return cached_swr("vol_all", 120, build)


def volume_summary(vols=None):
    vols = volumes_all() if vols is None else vols
    pools, media = {}, {}
    for v in vols:
        b = _n(v.get("volbytes"))
        a = pools.setdefault(v.get("pool") or "(unknown)", {"name": v.get("pool") or "(unknown)", "n": 0, "bytes": 0, "full": 0, "purged": 0})
        a["n"] += 1
        a["bytes"] += b
        a["full"] += v.get("volstatus") == "Full"
        a["purged"] += b if v.get("volstatus") == "Purged" else 0
        m = media.setdefault(v.get("mediatype") or "(unknown)", {"mediatype": v.get("mediatype") or "(unknown)", "n": 0, "bytes": 0})
        m["n"] += 1
        m["bytes"] += b
    return {"total": len(vols), "pools": list(pools.values()), "media": list(media.values())}


def volumes_page(q):
    vols = volumes_all()
    f = lambda k: (q.get(k, [""])[0] or "").strip()
    pool, status, text, media, stor = f("pool"), f("status"), f("q").lower(), f("mediatype"), f("storage")
    rows = [v for v in vols if (not pool or v.get("pool") == pool) and (not status or v.get("volstatus") == status)
            and (not media or v.get("mediatype") == media) and (not stor or v.get("storage") == stor)
            and (not text or text in str(v.get("volumename", "")).lower())]
    rows.sort(key=lambda v: str(v.get("lastwritten") or ""), reverse=True)
    lim = min(max(_n(f("limit"), 1000), 1), 20000)
    return {"total": len(vols), "matched": len(rows), "rows": [{k: x for k, x in v.items() if k != "_poolkey"} for v in rows[:lim]],
            "pools": sorted({v.get("pool") or "" for v in vols if v.get("pool")}),
            "statuses": sorted({v.get("volstatus") or "" for v in vols if v.get("volstatus")})}


def volume_detail(name):
    if not SAFE.match(name):
        raise ValueError("invalid volume name")
    if CFG["demo"]:
        return next((v for v in D["volumes"] if v["volumename"] == name), {})
    r = bconsole([f'llist volume="{name}"'], timeout=60)
    rows = _flat_rows(r[0] if r else [])
    return next((x for x in rows if isinstance(x, dict) and x.get("volumename") == name), {})


RELOAD = {"t": 0.0, "ok": None, "msg": ""}   # last reload done through this GUI


def _reload_warn(r):
    """Warning text when the director did not confirm the reload (empty when it looks fine)."""
    txt = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
    bad = r.returncode != 0 or re.search(r"(?i)\b(error|failed|not allowed|denied|unable|cannot)\b", txt)
    RELOAD.update(t=time.time(), ok=not bad, msg=txt[-300:])
    if not bad:
        return ""
    last = [x for x in txt.splitlines() if x.strip()][-1:] or ["no answer"]
    return ("The director did not confirm the reload (" + last[0].strip()[:160] + "). "
            "Scheduler and Timeline show the configuration the director has loaded, so they stay unchanged until a reload succeeds.")


def dir_reload(handler=None):
    if CFG["demo"]:
        RELOAD.update(t=time.time(), ok=True, msg="demo")
        return {"ok": True, "warning": "", "output": "reloaded (demo)"}
    r = _srun(shlex.split(CFG["bconsole"]), input="reload\nquit\n", capture_output=True, text=True, timeout=60)
    w = _reload_warn(r)
    CFG_CACHE.clear()
    _CACHE.clear()
    if handler:
        audit(handler, "reload director configuration -> " + ("ok" if not w else "FAILED"))
    return {"ok": not w, "warning": w, "output": ((r.stdout or "") + (r.stderr or "")).strip()[-2000:]}


def cfg_state():
    """Newest config file vs. the last reload done by this GUI (to explain 'my change does not show up')."""
    def scan():
        newest, nf = 0.0, ""
        for root, _d, files in os.walk(CFG["config_dir"]):
            for f in files:
                if f.endswith(".conf"):
                    try:
                        m = os.path.getmtime(os.path.join(root, f))
                    except OSError:
                        continue
                    if m > newest:
                        newest, nf = m, os.path.join(root, f)
        return newest, nf
    newest, nf = cached("cfgscan", 5, scan) if not CFG["demo"] else (0.0, "")
    fmt = lambda t: datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M:%S") if t else ""
    stale = bool(newest) and newest > (RELOAD["t"] or START_T) + 2
    return {"newest": fmt(newest), "file": os.path.relpath(nf, CFG["config_dir"]) if nf else "",
            "reload": fmt(RELOAD["t"]), "reload_ok": RELOAD["ok"], "stale": stale, "since_start": not RELOAD["t"]}


def job_history(name):
    """Full history of ONE job. The general job list only holds the newest 500 jobs of all jobs together,
    so a job that runs rarely (or a busy catalog) can be missing there."""
    if not SAFE.match(name or ""):
        raise ValueError("invalid job name")
    if CFG["demo"]:
        return [j for j in D["jobs"] if j["name"] == name]
    r = bconsole([f'list jobs jobname="{name}" limit=500', f'llist jobs jobname="{name}" limit=500'], timeout=90)
    lst = [x for x in _flat_rows(r[0] if r else []) if isinstance(x, dict)]
    for x in _flat_rows(r[1] if len(r) > 1 else []):
        if isinstance(x, dict):
            for e in (x.get("realendtime"), x.get("endtime")):
                if e and not str(e).startswith("0000"):
                    ENDT[str(x.get("jobid"))] = e
                    break
    for j in lst:
        if not j.get("endtime") and str(j.get("jobid")) in ENDT:
            j["endtime"] = ENDT[str(j.get("jobid"))]
    return lst


DIRV = {"t": 0.0, "v": {}}


def dir_version():
    """Version of the Bareos director, taken from the bconsole login banner (cached for an hour)."""
    if CFG["demo"]:
        return {"dirversion": "25.1.3", "dirdate": "24 November 2026"}

    d = DIRV
    age = time.time() - d["t"]
    if d["v"] and age < 3600 or not d["v"] and age < 60:
        return d["v"]
    with _LOCKS["dirver"]:
        try:
            p = _srun(shlex.split(CFG["bconsole"]), input="quit\n", capture_output=True, text=True, timeout=10)
            m = re.search(r"bareos-dir Version:\s*(\S+)(?:\s*\(([^)]*)\))?", (p.stdout or "") + (p.stderr or ""))
            d["v"] = {"dirversion": m.group(1), "dirdate": m.group(2) or ""} if m else {}
        except Exception:
            d["v"] = {}
        d["t"] = time.time()
    return d["v"]


def job_range(days):
    """All jobs of the last N days (the general list is limited to the newest 500)."""
    days = max(1, min(int(days), 365))
    if CFG["demo"]:
        lim = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        return [j for j in D["jobs"] if j["starttime"] >= lim]

    def go():
        r = bconsole([f"list jobs days={days} limit=5000", f"llist jobs days={days} limit=5000"], timeout=180)
        lst = [x for x in _flat_rows(r[0] if r else []) if isinstance(x, dict)]
        for x in _flat_rows(r[1] if len(r) > 1 else []):
            if isinstance(x, dict):
                for e in (x.get("realendtime"), x.get("endtime")):
                    if e and not str(e).startswith("0000"):
                        ENDT[str(x.get("jobid"))] = e
                        break
        for j in lst:
            if not j.get("endtime") and str(j.get("jobid")) in ENDT:
                j["endtime"] = ENDT[str(j.get("jobid"))]
        return lst
    return cached(f"jobrange{days}", 60, go)


def live(kind):
    if kind == "volumes":                   # the full catalog can hold tens of thousands: only the newest rows here
        return volumes_page({})["rows"]
    if kind in ("pools", "storages"):
        return cached("enr_" + kind, 30, lambda: _live_enriched(kind))
    return _live(kind)


def _live_enriched(kind):
    r = _live(kind)
    try:
        vols = volumes_all()
        if kind == "pools":
            enrich_volumes([], r)
            enrich_pools(r, vols)
        else:
            enrich_storages(r, vols)
    except Exception as e:
        print("enrich failed:", e, file=sys.stderr)
    return r


def _flat_rows(res):
    """JSON results hold the rows as {"jobs": [...]} or, for volumes, grouped as {"volumes": {"<pool>": [...]}}."""
    if isinstance(res, dict):
        for v in res.values():
            if isinstance(v, list):
                return v
        for v in res.values():
            if isinstance(v, dict):
                rows = []
                for k, lst in v.items():
                    if isinstance(lst, list):
                        for x in lst:
                            if isinstance(x, dict):
                                x.setdefault("_poolkey", k)
                                rows.append(x)
                if rows or any(isinstance(l, list) for l in v.values()):
                    return rows
        return []
    return res if isinstance(res, list) else []


def _live(kind):
    if kind == "messages":
        return events()
    if kind == "scheduled":
        return scheduler()
    if kind == "devices":
        return devices_live()
    cmds = {
        "scheduled": "status scheduler",
        "jobs": "list jobs last limit=500",
        "clients": "list clients",
        "pools": "llist pools",
        "volumes": "list volumes",
        "storages": ".storages",
        "jobdefs": ".jobdefs",
        "filesets": ".filesets",
        "schedules": ".schedule",
        "messages": "messages",
        "running": "list jobs jobstatus=R",
    }
    if kind == "jobs":      # "last" can leave out long-running jobs: ask for the running ones explicitly as well
        try:
            r = bconsole([cmds[kind], "list jobs jobstatus=R"])
        except RuntimeError:
            r = bconsole([cmds[kind]])
    else:
        r = bconsole([cmds[kind]])
        if kind == "pools" and not any(isinstance(x, dict) for x in _flat_rows(r[0] if r else [])):
            r = bconsole([cmds[kind].replace("llist", "list")])      # fall back to the short listing

    def rows_of(res):
        res = _flat_rows(res)
        return [{"name": x} if isinstance(x, str) else x for x in res] if isinstance(res, list) else []

    lst = rows_of(r[0] if r else [])
    if kind == "jobs" and len(r) > 1:
        have = {str(j.get("jobid")) for j in lst if isinstance(j, dict)}
        lst += [j for j in rows_of(r[1]) if isinstance(j, dict) and str(j.get("jobid")) not in have]
    if kind in ("jobs", "running"):
        _merge_live(lst)
    if kind == "jobs":
        _fill_endtimes(lst)
    return lst


ENDT = {}   # jobid -> endtime of finished jobs (never changes once set)


def _fill_endtimes(lst):
    """`list jobs` has no end time; `llist jobs` does. Ask only when a finished job still lacks it."""
    fin = [j for j in lst if str(j.get("jobstatus", "")) not in ("R", "C", "F", "S", "m", "M", "s", "j", "c", "d", "t", "p")]
    if any(str(j.get("jobid")) not in ENDT and not j.get("endtime") for j in fin):
        try:
            r = bconsole(["llist jobs last limit=500"])
            res = r[0] if r else []
            rows = next((v for v in res.values() if isinstance(v, list)), []) if isinstance(res, dict) else res
            for x in rows if isinstance(rows, list) else []:
                if isinstance(x, dict):
                    for e in (x.get("realendtime"), x.get("endtime")):
                        if e and not str(e).startswith("0000"):
                            ENDT[str(x.get("jobid"))] = e
                            break
        except Exception:
            pass
    for j in lst:
        if not j.get("endtime") and str(j.get("jobid")) in ENDT and str(j.get("jobstatus", "")) != "R":
            j["endtime"] = ENDT[str(j.get("jobid"))]


def live_action(action, arg):
    if not SAFE.match(str(arg)):
        raise ValueError("invalid argument")
    cmd = {"run": f'run job="{arg}" yes', "cancel": f"cancel jobid={int(arg)} yes",
           "enable": f'enable job="{arg}"', "disable": f'disable job="{arg}"'}[action]
    r = bconsole([cmd])
    return {"ok": True, "result": r[0] if r else None}


# ---------------------------------------------------------------- demo data
random.seed(7)
NOW = datetime.now()
D = {}


def build_demo():
    clients = [("srv-db01", "Linux"), ("srv-db02", "Linux"), ("srv-web01", "Linux"),
               ("srv-web02", "Linux"), ("srv-ad01", "Windows"), ("srv-fs01", "Windows"),
               ("srv-mail01", "Linux"), ("esx-vc01", "VMware"), ("srv-app01", "Linux")]
    D["clients"] = [{"clientid": i + 1, "name": n, "uname": f"{os}", "autoprune": 1,
                     "fileretention": 5184000, "jobretention": 15552000,
                     "enabled": 1 if n != "srv-web02" else 0}
                    for i, (n, os) in enumerate(clients)]
    D["storages"] = [{"name": "File-Disk01", "type": "File", "device": "FileStorage",
                      "state": "Idle", "capacity": 8 * 2**40, "used": 5.2 * 2**40, "address": "sd01.example.com", "mediatype": "File", "maxjobs": 10, "autochanger": "no", "version": "23.0.4", "started": "04-Nov-26 11:08", "running": 0, "run": 176},
                     {"name": "File-Disk02", "type": "File", "device": "FileStorage2",
                      "state": "Writing", "capacity": 8 * 2**40, "used": 2.1 * 2**40, "address": "sd01.example.com", "mediatype": "File2", "maxjobs": 4, "autochanger": "no", "version": "23.0.4", "started": "04-Nov-26 11:08", "running": 2, "run": 176},
                     {"name": "Tape-LTO8", "type": "Tape", "device": "/dev/nst0",
                      "state": "Idle", "capacity": 12 * 2**40, "used": 7.9 * 2**40, "address": "tape01.example.com", "mediatype": "LTO-8", "maxjobs": 2, "autochanger": "yes", "version": "23.0.4", "started": "20-Nov-26 07:30", "running": 0, "run": 31},
                     {"name": "S3-Cloud", "type": "Cloud", "device": "S3Bucket",
                      "state": "Idle", "capacity": 0, "used": 3.4 * 2**40, "address": "s3gw.example.com", "mediatype": "S3", "maxjobs": 20, "autochanger": "no", "version": "23.0.4", "started": "20-Nov-26 07:30", "running": 0, "run": 12}]
    D["pools"] = [{"poolid": 1, "name": "Full", "pooltype": "Backup", "numvols": 12, "volretention": 7776000, "maxvols": 100,
                   "voluseduration": 0, "maxvoljobs": 0, "maxvolbytes": 53687091200, "recycle": 1, "autoprune": 1, "labelformat": "Full-", "enabled": 1, "nextpool": ""},
                  {"poolid": 2, "name": "Differential", "pooltype": "Backup", "numvols": 8, "volretention": 2592000, "maxvols": 50,
                   "voluseduration": 0, "maxvoljobs": 0, "maxvolbytes": 53687091200, "recycle": 1, "autoprune": 1, "labelformat": "Diff-", "enabled": 1, "nextpool": ""},
                  {"poolid": 3, "name": "Incremental", "pooltype": "Backup", "numvols": 20, "volretention": 1209600, "maxvols": 100,
                   "voluseduration": 604800, "maxvoljobs": 50, "maxvolbytes": 53687091200, "recycle": 1, "autoprune": 1, "labelformat": "Inc-", "enabled": 1, "nextpool": "Full"},
                  {"poolid": 4, "name": "Scratch", "pooltype": "Scratch", "numvols": 3, "volretention": 0, "maxvols": 0,
                   "voluseduration": 0, "maxvoljobs": 0, "maxvolbytes": 0, "recycle": 0, "autoprune": 0, "labelformat": "", "enabled": 1, "nextpool": ""}]
    vols = []
    for i in range(1, 41):
        pool = random.choice(["Full", "Differential", "Incremental"])
        vols.append({"mediaid": i, "volumename": f"{pool[:3]}-{i:04d}", "pool": pool,
                     "volstatus": random.choice(["Full", "Full", "Append", "Used", "Purged"]),
                     "volbytes": random.randint(1, 50) * 2**30, "volfiles": random.randint(1, 40),
                     "mediatype": "File" if i % 4 else "LTO-8",
                     "lastwritten": (NOW - timedelta(days=random.randint(0, 60))).strftime("%Y-%m-%d %H:%M:%S"),
                     "volretention": 7776000, "maxvolbytes": 53687091200 if i % 4 else 12 * 2**40,
                     "voljobs": random.randint(1, 60), "volmounts": random.randint(1, 30), "volerrors": random.choice([0] * 12 + [1, 3]),
                     "recycle": 1, "slot": 0 if i % 4 else i // 4, "inchanger": 0 if i % 4 else 1, "enabled": 1,
                     "storage": "File-Disk01" if i % 4 else "Tape-LTO8",
                     "firstwritten": (NOW - timedelta(days=random.randint(61, 200))).strftime("%Y-%m-%d %H:%M:%S"),
                     "labeldate": (NOW - timedelta(days=random.randint(201, 300))).strftime("%Y-%m-%d %H:%M:%S")})
    D["pools"].append({"poolid": 5, "name": "Archive-finance-7y", "pooltype": "Backup", "numvols": 2, "volretention": 7 * 365 * 86400, "maxvols": 0,
                       "voluseduration": 0, "maxvoljobs": 0, "maxvolbytes": 53687091200, "recycle": 0, "autoprune": 0, "labelformat": "Archive-finance-", "enabled": 1, "nextpool": ""})
    D["pools"].append({"poolid": 6, "name": "Archive-finance-7y-copy", "pooltype": "Backup", "numvols": 1, "volretention": 7 * 365 * 86400, "maxvols": 0,
                       "voluseduration": 0, "maxvoljobs": 0, "maxvolbytes": 53687091200, "recycle": 0, "autoprune": 0, "labelformat": "Archive-finance-copy-", "enabled": 1, "nextpool": ""})
    for i in (41, 42):
        vols.append({"mediaid": i, "volumename": f"Archive-finance-{i - 40:04d}", "pool": "Archive-finance-7y", "volstatus": "Full" if i == 41 else "Append",
                     "volbytes": (40 if i == 41 else 12) * 2**30, "volfiles": 9, "mediatype": "File", "lastwritten": (NOW - timedelta(days=40 if i == 42 else 400)).strftime("%Y-%m-%d %H:%M:%S"),
                     "volretention": 7 * 365 * 86400, "maxvolbytes": 53687091200, "voljobs": 1, "volmounts": 2, "volerrors": 0, "recycle": 0, "slot": 0, "inchanger": 0, "enabled": 1,
                     "storage": "File-Disk01", "firstwritten": (NOW - timedelta(days=401)).strftime("%Y-%m-%d %H:%M:%S"), "labeldate": (NOW - timedelta(days=402)).strftime("%Y-%m-%d %H:%M:%S")})
    D["volumes"] = vols
    D["jobdefs"] = [{"name": "DefaultJob"}, {"name": "LinuxJob"}, {"name": "WindowsJob"}]
    D["filesets"] = [{"name": "LinuxAll"}, {"name": "WindowsAll"}, {"name": "VMwareAll"}, {"name": "Catalog"}, {"name": "MySQLDump"}]
    D["schedules"] = [{"name": "WeeklyCycle"}, {"name": "WeeklyCycleAfterBackup"}, {"name": "Monthly"}]
    jobs, jid = [], 1
    for day in range(30, -1, -1):
        for c in clients:
            if random.random() < 0.15:
                continue
            level = "F" if day % 7 == 0 else "I"
            st = random.choices(["T", "T", "T", "T", "W", "E", "f", "A"], k=1)[0]
            start = NOW - timedelta(days=day, hours=random.randint(0, 4))
            dur = random.randint(60, 5400)
            jobs.append({"jobid": jid, "name": f"backup-{c[0]}", "client": c[0], "type": "B",
                         "level": level, "jobstatus": st, "jobfiles": random.randint(500, 900000),
                         "jobbytes": random.randint(1, 400) * 2**28 if level == "F" else random.randint(1, 20) * 2**28,
                         "starttime": start.strftime("%Y-%m-%d %H:%M:%S"),
                         "endtime": (start + timedelta(seconds=dur)).strftime("%Y-%m-%d %H:%M:%S"),
                         "joberrors": 0 if st in "TW" else random.randint(1, 9),
                         "pool": "Full" if level == "F" else "Incremental"})
            jid += 1
    for n, c, pct in [("backup-srv-db01", "srv-db01", 63), ("backup-srv-fs01", "srv-fs01", 21)]:
        jobs.append({"jobid": jid, "name": n, "client": c, "type": "B", "level": "I", "jobstatus": "R",
                     "jobfiles": 14500, "jobbytes": 12 * 2**30, "pool": "Incremental",
                     "starttime": (NOW - timedelta(minutes=42)).strftime("%Y-%m-%d %H:%M:%S"),
                     "endtime": "", "joberrors": 0, "pct": pct})
        jid += 1
    jobs.append({"jobid": jid, "name": "backup-esx-vc01", "client": "esx-vc01", "type": "B", "level": "F",
                 "jobstatus": "C", "jobfiles": 0, "jobbytes": 0, "pool": "Full",
                 "starttime": NOW.strftime("%Y-%m-%d %H:%M:%S"), "endtime": "", "joberrors": 0})
    jobs.append({"jobid": jid + 1, "name": "backup-srv-web01", "client": "srv-web01", "type": "B", "level": "I",
                 "jobstatus": "p", "jobfiles": 0, "jobbytes": 0, "pool": "Incremental",
                 "starttime": NOW.strftime("%Y-%m-%d %H:%M:%S"), "endtime": "", "joberrors": 0})
    # one client without a recent backup, so the report has a "stale" example
    jobs = [j for j in jobs if not (j["client"] == "srv-mail01" and
                                    (NOW - datetime.strptime(j["starttime"], "%Y-%m-%d %H:%M:%S")).days < 4)]
    for k, d in enumerate((400, 399, 398)):     # a retired job: still in the catalog, no longer configured
        st = NOW - timedelta(days=d)
        jobs.append({"jobid": 9001 + k, "name": "backup-srv-old01", "client": "srv-old01", "type": "B", "level": "I",
                     "jobstatus": "T", "jobfiles": 1200, "jobbytes": 3 * 2**30, "pool": "Incremental", "storage": "File-Disk01",
                     "starttime": st.strftime("%Y-%m-%d %H:%M:%S"), "endtime": (st + timedelta(minutes=20)).strftime("%Y-%m-%d %H:%M:%S"),
                     "joberrors": 0})
    for k, d in enumerate((1100, 400, 40)):
        st = NOW - timedelta(days=d)
        jobs.append({"jobid": 9101 + k, "name": "archive-finance", "client": "srv-fs01", "type": "B", "level": "F", "jobstatus": "T", "jobfiles": 80000 + k * 3000,
                     "jobbytes": (30 + k * 5) * 2**30, "pool": "Archive-finance-7y", "storage": "File-Disk01", "starttime": st.strftime("%Y-%m-%d %H:%M:%S"),
                     "endtime": (st + timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S"), "joberrors": 0})
    for k, d in enumerate((400, 40)):
        st = NOW - timedelta(days=d, hours=-4)
        jobs.append({"jobid": 9111 + k, "name": "archive-finance", "client": "srv-fs01", "type": "c", "level": "F", "jobstatus": "T", "jobfiles": 83000 + k * 3000,
                     "jobbytes": (35 + k * 5) * 2**30, "pool": "Archive-finance-7y-copy", "storage": "Tape-LTO8", "starttime": st.strftime("%Y-%m-%d %H:%M:%S"),
                     "endtime": (st + timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S"), "joberrors": 0})
    D["newjobs"] = [[("Name", "archive-finance"), ("Type", "Backup"), ("Level", "Full"), ("Client", "srv-fs01"), ("FileSet", "WindowsAll"), ("Pool", "Archive-finance-7y"), ("Messages", "Standard")]]
    for j in jobs:      # a few successful but empty runs (unchanged incrementals)
        if j.get("jobstatus") == "T" and j.get("level") == "I" and j.get("jobid", 0) % 7 == 0:
            j["jobbytes"], j["jobfiles"] = 0, 0
    D["jobs"] = jobs
    for j in jobs:
        j["storage"] = "File-Disk02" if j["jobstatus"] == "R" else random.choice(["File-Disk01", "File-Disk02", "Tape-LTO8"])
    for st in D["storages"]:
        if st["state"] == "Writing":
            st.update(volume="Inc-0007", pool="Incremental", message="writing at 49 MB/s, 2.1 TB, 2 sessions")
    D["messages"] = [{"time": (NOW - timedelta(minutes=m)).strftime("%Y-%m-%d %H:%M:%S"), "severity": s, "text": t}
                     for m, s, t in [
        (3, "info", "Job backup-srv-db01.%d started, level Incremental" % (jid - 2)),
        (11, "warning", "Volume Inc-0007 is 92% full on storage File-Disk02"),
        (25, "error", "srv-web02: Fatal error: Network error connecting to client (connection refused)"),
        (47, "warning", "Tape-LTO8: cleaning cartridge requested"),
        (90, "info", "Pruned 14 expired volumes from pool Incremental"),
        (130, "error", "Backup of srv-ad01 terminated with errors: 3 files could not be read")]]


def demo(kind):
    if kind == "running":
        return [j for j in D["jobs"] if j["jobstatus"] == "R"]
    if kind == "jobs":
        for j in D["jobs"]:
            if j["jobstatus"] == "C":
                j["livestatus"] = f"JobId {j['jobid']} Job {j['name']} is waiting execution"
            elif j["jobstatus"] == "p":
                j["livestatus"] = f"JobId {j['jobid']} Job {j['name']} is waiting for higher priority jobs to finish"
            if j["jobstatus"] == "R":
                j["jobbytes"] += random.randint(5, 40) * 2**20
                j["jobfiles"] += random.randint(10, 300)
                j["jobrate"] = random.randint(30, 60) * 2**20
                j["jobrate_avg"] = random.randint(40, 55) * 2**20
                j["jobfile"] = f"/data/projects/{j['name'].split('-')[-1]}/run{random.randint(1, 99)}/results/part-{random.randint(0, 9999):05d}.parquet"
                j["livestatus"] = (f"Files={j['jobfiles']:,} Bytes={j['jobbytes']:,} "
                                   f"AveBytes/sec={j['jobrate_avg']:,} LastBytes/sec={j['jobrate']:,}")
    if kind == "devices":
        out = []
        for st in D["storages"]:
            tape = st["type"] == "Tape"
            vols = [v for v in D["volumes"] if v["mediatype"] == ("LTO-8" if tape else "File")]
            v = vols[sum(map(ord, st["name"])) % len(vols)] if vols else {"volumename": "", "pool": ""}
            w = st["state"] == "Writing"
            out.append({"storage": st["name"], "name": st["device"], "mediatype": "LTO-8" if tape else st["type"],
                        "device": "/dev/nst0" if tape else "/var/lib/bareos/" + st["device"],
                        "state": "Writing" if w else "Mounted",
                        "volume": st.get("volume") or v["volumename"], "pool": st.get("pool") or v["pool"],
                        "message": st.get("message", "")})
        return out
    if kind == "scheduled":
        out = []
        for day in range(0, 15):
            base = NOW.replace(hour=21, minute=0, second=0, microsecond=0) + timedelta(days=day)
            if base < NOW:
                continue
            lvl = "Full" if base.weekday() == 6 else "Differential" if base.weekday() == 5 else "Incremental"
            for i, c in enumerate(D["clients"]):
                if c["enabled"]:
                    t = base + timedelta(minutes=(i // 4) * 5)
                    out.append({"name": "backup-" + c["name"], "level": lvl, "type": "Backup", "priority": 10,
                                "schedule": "WeeklyCycle", "date": t.strftime("%Y-%m-%d %H:%M:%S")})
            out.append({"name": "BackupCatalog", "level": "Full", "type": "Backup", "priority": 11,
                        "schedule": "WeeklyCycleAfterBackup", "date": (base + timedelta(minutes=70)).strftime("%Y-%m-%d %H:%M:%S")})
            if base.day == 1 or day == 3:
                out.append({"name": "archive-finance", "level": "Full", "type": "Copy", "priority": 20,
                            "schedule": "Monthly-Archive", "date": (base + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")})
            out.append({"name": "backup-srv-db01-log", "level": "Incremental", "type": "Backup", "priority": 5,
                        "schedule": "Hourly-DB", "date": (base - timedelta(hours=9)).strftime("%Y-%m-%d %H:%M:%S")})
        return [r for r in out if r["date"] >= NOW.strftime("%Y-%m-%d %H:%M:%S")]
    if kind in ("pools", "volumes", "storages"):
        enrich_volumes(D["volumes"], D["pools"])
        if kind == "pools":
            enrich_pools(D["pools"], D["volumes"])
        elif kind == "storages":
            enrich_storages(D["storages"], D["volumes"])
    return D[kind]


def demo_joblog(jid):
    j = next((x for x in D["jobs"] if x["jobid"] == jid), None)
    if not j:
        return []
    st = j["starttime"]
    lines = [f"{st}  {CFG_DIR()} JobId {jid}: Start Backup JobId {jid}, Job={j['name']}",
             f"{st}  JobId {jid}: Connected Storage daemon at bareos00:9103",
             f"{st}  JobId {jid}: Using Device \"FileStorage\" to write.",
             f"{st}  JobId {jid}: Connected Client: {j['client']}-fd at {j['client']}:9102",
             f"{st}  JobId {jid}: Encryption: TLS_CHACHA20_POLY1305_SHA256 (TLSv1.3)",
             f"{st}  JobId {jid}: Backup level {j['level']}, {j['jobfiles']} files so far"]
    if j["joberrors"]:
        lines.append(f"{st}  JobId {jid}: Warning: {j['joberrors']} file(s) could not be read")
    if j["jobstatus"] == "R":
        lines.append("  ... job in progress")
    elif j["endtime"]:
        lines.append(f"{j['endtime']}  JobId {jid}: Bareos Backup OK: {j['jobfiles']} files, {j['jobbytes']} bytes")
    return lines


def CFG_DIR():
    return "bareos-dir"


def demo_action(action, arg):
    if action == "run":
        global NOW
        j = max(D["jobs"], key=lambda x: x["jobid"])["jobid"] + 1
        c = arg.replace("backup-", "")
        D["jobs"].append({"jobid": j, "name": arg, "client": c, "type": "B", "level": "I",
                          "jobstatus": "R", "jobfiles": 0, "jobbytes": 0, "pool": "Incremental",
                          "starttime": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                          "endtime": "", "joberrors": 0, "pct": 1})
    elif action == "cancel":
        for j in D["jobs"]:
            if j["jobid"] == int(arg):
                j["jobstatus"] = "A"
                j["endtime"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    elif action in ("enable", "disable"):
        for c in D["clients"]:
            if "backup-" + c["name"] == arg:
                c["enabled"] = 1 if action == "enable" else 0
    return {"ok": True}


# ---------------------------------------------------------------- new job wizard
NAME_RE = re.compile(r"^[A-Za-z0-9_.\- ]{1,100}$")
LEVELS = {"": "", "Full": "Full", "Incremental": "Incremental", "Differential": "Differential"}


def cfg_names():
    blocks = demo_config("all") if CFG["demo"] else config_blocks("all")
    out = {}
    for b in blocks:
        out.setdefault(b["type"], set()).add(b["name"])
    return out


def job_plan(b):
    """Validate a new-job request against the existing configuration and build the bconsole commands."""
    ex = cfg_names()
    f = {k: str(b.get(k) or "").strip() for k in ("name", "client", "fileset", "jobdefs", "schedule", "pool", "storage", "level")}
    for k, v in f.items():
        if v and not NAME_RE.match(v):
            raise ValueError(f"invalid value for {k}")
    if not f["name"] or not f["client"] or not f["fileset"]:
        raise ValueError("name, client and FileSet are required")
    if f["name"] in ex.get("Job", ()):
        raise ValueError(f"a job named '{f['name']}' already exists")
    for k, t in (("client", "Client"), ("fileset", "FileSet"), ("jobdefs", "JobDefs"), ("schedule", "Schedule"), ("pool", "Pool"), ("storage", "Storage")):
        if f[k] and f[k] not in ex.get(t, ()):
            raise ValueError(f"{t} '{f[k]}' does not exist in the configuration")
    if f["level"] not in LEVELS:
        raise ValueError("invalid level")
    prio = str(b.get("priority") or "").strip()
    if prio and not (prio.isdigit() and 1 <= int(prio) <= 1000):
        raise ValueError("priority must be a number between 1 and 1000")
    enabled = b.get("enabled", True) is not False
    kv = [("Name", f["name"]), ("Type", "Backup"), ("Client", f["client"]), ("FileSet", f["fileset"])]
    for k, d in (("jobdefs", "JobDefs"), ("schedule", "Schedule"), ("pool", "Pool"), ("storage", "Storage"), ("level", "Level")):
        if f[k]:
            kv.append((d, f[k]))
    if prio:
        kv.append(("Priority", prio))
    if not enabled:
        kv.append(("Enabled", "no"))
    args = " ".join(f'{k.lower()}="{v}"' if k not in ("Priority", "Enabled", "Type") else f"{k.lower()}={v}" for k, v in kv)
    text = "Job {\n" + "".join(f'  {k} = {v if k in ("Priority", "Enabled", "Type") else chr(34) + v + chr(34)}\n' for k, v in kv) + "}"
    return {"commands": ["configure add job " + args, "reload"], "text": text, "fields": kv, "name": f["name"]}


def job_create(b, handler):
    plan = job_plan(b)
    if b.get("dry"):
        return {"ok": True, "dry": True, "commands": plan["commands"], "text": plan["text"]}
    if CFG["demo"]:
        D.setdefault("newjobs", []).append(plan["fields"])
        out = 'Created resource config file "/etc/bareos/bareos-dir.d/job/%s.conf":\n(demo)' % plan["name"]
    else:
        if not CFG["allow_config"]:
            raise PermissionError("creating jobs is disabled: start the server with --allow-config")
        p = _srun(shlex.split(CFG["bconsole"]), input="\n".join(plan["commands"]) + "\nquit\n",
                  capture_output=True, text=True, timeout=120)
        out = (p.stdout + p.stderr)[-20000:]
        CFG_CACHE.clear()
    ok = "Created resource config file" in out
    audit(handler, f"newjob {plan['commands'][0]} -> {'ok' if ok else 'FAILED'}")
    return {"ok": ok, "commands": plan["commands"], "text": plan["text"], "output": out}


# ---------------------------------------------------------------- edit configuration files
import hashlib, shutil


def _scan_blocks(text):
    """Top-level resources of a config file -> [(type, name, start, end)] (offsets into text)."""
    out, i, n = [], 0, len(text)
    depth, start, rtype, instr = 0, None, None, False
    while i < n:
        c = text[i]
        if instr:
            if c == "\\":
                i += 1
            elif c == '"':
                instr = False
        elif c == "#" or (c == "/" and text[i:i + 2] == "//"):
            while i < n and text[i] != "\n":
                i += 1
            continue
        elif c == '"':
            instr = True
        elif c == "{":
            if depth == 0:
                ls = text.rfind("\n", 0, i) + 1
                m = re.match(r"\s*(\w+)\s*$", text[ls:i])
                rtype, start = (m.group(1), ls) if m else (None, None)
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0 and start is not None:
                end = i + 1
                body = text[start:end]
                nm = re.search(r'^\s*Name\s*=\s*"?([^"\n]*?)"?\s*(?:#.*)?$', body, re.M)
                out.append((rtype, nm.group(1) if nm else rtype, start, end))
                start = None
            if depth < 0:
                raise ValueError("unbalanced braces")
        i += 1
    if depth != 0 or instr:
        raise ValueError("unbalanced braces or quotes")
    return out


def cfg_locate(rtype, name):
    root = os.path.realpath(CFG["config_dir"])
    for dp, _, files in os.walk(root):
        for fn in sorted(files):
            if not fn.endswith(".conf"):
                continue
            path = os.path.realpath(os.path.join(dp, fn))
            if not path.startswith(root + os.sep):
                continue
            try:
                text = open(path, encoding="utf-8").read()
                for t, nm, a, b in _scan_blocks(text):
                    if t == rtype and nm == name:
                        return path, text, a, b
            except (OSError, ValueError, UnicodeDecodeError):
                continue
    raise ValueError(f"no file for {rtype} '{name}' found below {root}")


def edit_enabled():
    return CFG["demo"] or (CFG["allow_edit"] and bool(CFG["token"]))


def cfg_edit_get(rtype, name):
    if not edit_enabled():
        raise PermissionError("editing is disabled: start the server with --allow-edit and --token")
    if CFG["demo"]:
        b = next((x for x in demo_config("all") if x["type"] == rtype and x["name"] == name), None)
        if not b:
            raise ValueError("resource not found")
        text = b["text"]
        return {"path": f"/etc/bareos/bareos-dir.d/{rtype.lower()}/{name}.conf (demo)", "text": text,
                "etag": hashlib.sha256(text.encode()).hexdigest()}
    path, text, a, b = cfg_locate(rtype, name)
    blk = text[a:b]
    return {"path": path, "text": blk, "etag": hashlib.sha256(blk.encode()).hexdigest(),
            "shared": len(_scan_blocks(text)) > 1, "writable": os.access(path, os.W_OK)}


TYPE_DIR = {"Job": "job", "JobDefs": "jobdefs", "Client": "client", "FileSet": "fileset", "Schedule": "schedule", "Pool": "pool",
            "Storage": "storage", "Messages": "messages", "Catalog": "catalog", "Console": "console", "Profile": "profile",
            "User": "user", "Counter": "counter"}


def _test_out(t):
    """Output and success flag of the director config test; adds a hint when the failure is about the service user, not the configuration."""
    out, ok = (t.stdout + t.stderr).strip(), t.returncode == 0
    if not ok and re.search(r"Peer authentication failed|Unable to connect to PostgreSQL|Could not open Catalog", out):
        out += ("\n\nHINT: the configuration itself may be fine. The test runs as the service user and cannot log in to the catalog database "
                "(PostgreSQL peer authentication). See the README section 'The config test needs catalog access' (pg_ident map for the service user).")
    elif not ok and re.search(r"Permission denied|Read-only file system", out):
        out += ("\n\nHINT: the test could not write its log or spool files as the service user. Check the unit's ReadWritePaths and the permissions of "
                "/var/log/bareos (README, 'The config test needs catalog access').")
    return out, ok


def cfg_create(b, handler):
    """Create a new resource as <config_dir>/<type>/<name>.conf, check it with the director, then reload."""
    if not edit_enabled():
        raise PermissionError("creating resources is disabled: start the server with --allow-edit and --token")
    rtype, name = str(b.get("type", "")), str(b.get("name", "")).strip()
    text = str(b.get("text", "")).replace("\r\n", "\n").strip("\n")
    if rtype not in TYPE_DIR:
        raise ValueError("this resource type cannot be created here")
    if not NAME_RE.match(name) or name.startswith("."):
        raise ValueError("invalid name (letters, digits, _ . - and space)")
    if len(text) > 200000 or "********" in text:
        raise ValueError("invalid text")
    parsed = _scan_blocks(text)
    if len(parsed) != 1 or parsed[0][0] != rtype or parsed[0][2] != 0 or parsed[0][3] != len(text):
        raise ValueError(f"the text must contain exactly one {rtype} {{ ... }} resource")
    if parsed[0][1] != name:
        raise ValueError("the Name inside the resource does not match")
    if name in cfg_names().get(rtype, ()):
        raise ValueError(f"a {rtype} named '{name}' already exists")
    path = os.path.join(CFG["config_dir"], TYPE_DIR[rtype], name + ".conf")
    if b.get("dry"):
        return {"ok": True, "dry": True, "path": path}
    if CFG["demo"]:
        D.setdefault("cfgadded", []).append((rtype, name, text))
        if rtype == "Pool":                      # keep the demo coherent: the new pool shows up in the pool lists
            m = re.search(r"Volume Retention\s*=\s*(\d+)\s*years?", text, re.I)
            D["pools"].append({"poolid": max(p["poolid"] for p in D["pools"]) + 1, "name": name, "pooltype": "Backup", "numvols": 0,
                               "volretention": int(m.group(1)) * 365 * 86400 if m else 7776000, "maxvols": 0, "voluseduration": 0, "maxvoljobs": 0,
                               "maxvolbytes": 0, "recycle": 0, "autoprune": 0, "labelformat": "", "enabled": 1, "nextpool": ""})
        audit(handler, f"cfgnew {rtype} {name} (demo)")
        return {"ok": True, "path": path, "output": "demo: created"}
    root = os.path.realpath(CFG["config_dir"])
    if os.path.exists(path):
        raise ValueError(f"{path} already exists")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if not os.path.realpath(path).startswith(root + os.sep):
        raise ValueError("invalid path")
    with open(path, "x", encoding="utf-8") as fh:
        fh.write(text + "\n")
    out, ok, warn = "", True, ""
    try:
        t = _srun(shlex.split(CFG["dir_test"]), capture_output=True, text=True, timeout=60)
        out, ok = _test_out(t)
    except (FileNotFoundError, OSError):
        warn = "The configuration could not be syntax-checked (test command not found); the director checks it again on reload."
    if not ok:
        os.remove(path)
        audit(handler, f"cfgnew {rtype} {name} {path} REJECTED by config test; removed")
        return {"ok": False, "error": "The director rejected the new configuration; the file was removed again.", "output": out[-4000:]}
    r = _srun(shlex.split(CFG["bconsole"]), input="reload\nquit\n", capture_output=True, text=True, timeout=60)
    warn = ((warn + " ") if warn else "") + _reload_warn(r)
    CFG_CACHE.clear()
    audit(handler, f"cfgnew {rtype} {name} {path} created")
    return {"ok": True, "path": path, "warning": warn, "output": (out + "\n" + r.stdout[-3000:]).strip()}


REFKEYS = {"client": "Client", "fileset": "FileSet", "schedule": "Schedule", "pool": "Pool", "fullbackuppool": "Pool",
           "differentialbackuppool": "Pool", "incrementalbackuppool": "Pool", "nextpool": "Pool", "recyclepool": "Pool",
           "scratchpool": "Pool", "storage": "Storage", "jobdefs": "JobDefs", "messages": "Messages", "catalog": "Catalog",
           "profile": "Profile"}


def cfg_dependents(rtype, name):
    """Resources whose directives point at <rtype> <name>."""
    blocks = demo_config("all") if CFG["demo"] else config_blocks("all")
    out = []
    for b in blocks:
        if b["type"] == rtype and b["name"] == name:
            continue
        for m in re.finditer(r'^\s*([A-Za-z][\w ]*?)\s*=\s*"?([^"\n#]*?)"?\s*(?:#.*)?$', b["text"], re.M):
            key = re.sub(r"[\s_]+", "", m.group(1)).lower()
            if REFKEYS.get(key) == rtype and m.group(2).strip() == name:
                out.append({"type": b["type"], "name": b["name"], "directive": m.group(1).strip()})
    return out


def cfg_delete(b, handler):
    """Remove a resource (file renamed to *.deleted-<time>, or the block cut out of a shared file) after a dependency check."""
    if not edit_enabled():
        raise PermissionError("deleting is disabled: start the server with --allow-edit and --token")
    rtype, name = str(b.get("type", "")), str(b.get("name", ""))
    if rtype not in TYPE_DIR:
        raise ValueError("this resource type cannot be deleted here")
    exists = any(x["type"] == rtype and x["name"] == name for x in (demo_config("all") if CFG["demo"] else config_blocks("all")))
    if not exists:
        raise ValueError(f"{rtype} '{name}' not found")
    deps = cfg_dependents(rtype, name)
    if b.get("dry") or deps:
        return {"ok": not deps, "dry": bool(b.get("dry")), "dependents": deps,
                "error": f"{rtype} '{name}' is still used by {len(deps)} resource(s)" if deps and not b.get("dry") else ""}
    if CFG["demo"]:
        old = next((x["text"] for x in demo_config("all") if (x["type"], x["name"]) == (rtype, name)), "")
        D.setdefault("hist", []).append({"rel": f"{rtype.lower()}/{name}.conf.deleted-{time.strftime('%Y%m%d%H%M%S')}", "kind": "deleted", "type": rtype, "name": name,
                                         "text": old, "ts": time.strftime("%Y-%m-%d %H:%M:%S")})
        D.setdefault("cfgdeleted", set()).add((rtype, name))
        audit(handler, f"cfgdelete {rtype} {name} (demo)")
        return {"ok": True, "output": "demo: deleted"}
    path, text, a, e = cfg_locate(rtype, name)
    if not os.access(os.path.dirname(path), os.W_OK):
        raise PermissionError(f"{os.path.dirname(path)} is not writable for the user running this server")
    stamp = time.strftime("%Y%m%d%H%M%S")
    rest = (text[:a] + text[e:]).strip()
    rest_has_res = bool(_scan_blocks(rest)) if rest else False
    kept = f"{path}.deleted-{stamp}"
    shutil.copy2(path, kept)
    if rest_has_res:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write((text[:a].rstrip("\n") + "\n" + text[e:].lstrip("\n")).strip("\n") + "\n")
    else:
        os.remove(path)
    out, ok, warn = "", True, ""
    try:
        t = _srun(shlex.split(CFG["dir_test"]), capture_output=True, text=True, timeout=60)
        out, ok = _test_out(t)
    except (FileNotFoundError, OSError):
        warn = "The configuration could not be syntax-checked (test command not found); the director checks it again on reload."
    if not ok:
        shutil.copy2(kept, path)
        os.remove(kept)
        audit(handler, f"cfgdelete {rtype} {name} {path} REJECTED by config test; restored")
        return {"ok": False, "error": "The director rejected the configuration without this resource; it was restored.", "output": out[-4000:]}
    r = _srun(shlex.split(CFG["bconsole"]), input="reload\nquit\n", capture_output=True, text=True, timeout=60)
    warn = ((warn + " ") if warn else "") + _reload_warn(r)
    CFG_CACHE.clear()
    audit(handler, f"cfgdelete {rtype} {name} {path} removed (copy {kept})")
    return {"ok": True, "path": path, "kept": kept, "warning": warn, "output": (out + "\n" + r.stdout[-3000:]).strip()}


def cfg_edit_save(b, handler):
    if not edit_enabled():
        raise PermissionError("editing is disabled: start the server with --allow-edit and --token")
    rtype, name, new = str(b.get("type", "")), str(b.get("name", "")), str(b.get("text", "")).replace("\r\n", "\n").strip("\n")
    if not re.match(r"^\w{1,40}$", rtype) or not name or len(new) > 200000:
        raise ValueError("invalid request")
    parsed = _scan_blocks(new)
    if len(parsed) != 1 or parsed[0][0] != rtype or parsed[0][2] != 0 or parsed[0][3] != len(new):
        raise ValueError(f"the text must contain exactly one {rtype} {{ ... }} resource")
    if parsed[0][1] != name:
        raise ValueError("the Name of a resource cannot be changed here (create a new resource instead)")
    if "********" in new:
        raise ValueError("the text contains a masked password (********): enter the real value or remove that line")
    if CFG["demo"]:
        cur = cfg_edit_get(rtype, name)
        if b.get("etag") != cur["etag"]:
            raise ValueError("the resource was changed by someone else: reload it first")
        if b.get("dry"):
            return {"ok": True, "dry": True}
        D.setdefault("hist", []).append({"rel": f"{rtype.lower()}/{name}.conf.bak-{time.strftime('%Y%m%d%H%M%S')}", "kind": "bak", "type": rtype, "name": name,
                                         "text": cur["text"], "ts": time.strftime("%Y-%m-%d %H:%M:%S")})
        D.setdefault("cfgedit", {})[(rtype, name)] = new
        audit(handler, f"cfgedit {rtype} {name} (demo)")
        return {"ok": True, "output": "demo: saved"}
    path, text, a, e = cfg_locate(rtype, name)
    old = text[a:e]
    if hashlib.sha256(old.encode()).hexdigest() != b.get("etag"):
        raise ValueError("the file was changed since you opened it: reload it first")
    if b.get("dry"):
        return {"ok": True, "dry": True, "path": path}
    if not os.access(path, os.W_OK):
        raise PermissionError(f"{path} is not writable for the user running this server")
    stamp = time.strftime("%Y%m%d%H%M%S")
    shutil.copy2(path, f"{path}.bak-{stamp}")
    tmp = f"{path}.tmp-{os.getpid()}"
    try:
        st = os.stat(path)
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text[:a] + new + text[e:])
        shutil.copystat(path, tmp)
        try:
            os.chown(tmp, st.st_uid, st.st_gid)
        except (PermissionError, AttributeError):
            pass
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    out, ok, warn = "", True, ""
    try:
        t = _srun(shlex.split(CFG["dir_test"]), capture_output=True, text=True, timeout=60)
        out, ok = _test_out(t)
    except (FileNotFoundError, OSError):
        warn = "The configuration could not be syntax-checked (test command not found); the director checks it again on reload."
    if not ok:
        shutil.copy2(f"{path}.bak-{stamp}", path)
        audit(handler, f"cfgedit {rtype} {name} {path} REJECTED by config test; restored")
        return {"ok": False, "error": "The director rejected the new configuration; the old file was restored.", "output": out[-4000:]}
    r = _srun(shlex.split(CFG["bconsole"]), input="reload\nquit\n", capture_output=True, text=True, timeout=60)
    warn = ((warn + " ") if warn else "") + _reload_warn(r)
    CFG_CACHE.clear()
    audit(handler, f"cfgedit {rtype} {name} {path} saved (backup .bak-{stamp})")
    return {"ok": True, "path": path, "backup": f"{path}.bak-{stamp}", "warning": warn, "output": (out + "\n" + r.stdout[-3000:]).strip()}


# ---------------------------------------------------------------- restore
RESTORE_WHERE = re.compile(r"^[A-Za-z0-9_./: \-]{0,255}$")
REPLACE_MODES = ("never", "always", "ifnewer", "ifolder")
CHAIN_CACHE = {}


AUDIT_RING = collections.deque(maxlen=1000)
AUDIT_RE = re.compile(r"^AUDIT (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (\S+) (.*)$")


def audit(handler, msg):
    if not re.match(r"^\S+ \[(admin|operator|viewer)\]", msg) and not re.search(r"\[(admin|operator|viewer)\]", msg):
        w, _, rest = msg.partition(" ")
        msg = f"{w} [{role_of(handler)}] {rest}".rstrip()
    line = f"AUDIT {time.strftime('%Y-%m-%d %H:%M:%S')} {handler.client_address[0]} {msg}"
    print(line, file=sys.stderr, flush=True)
    AUDIT_RING.append(line)
    if CFG.get("audit_file"):
        try:
            with open(CFG["audit_file"], "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass


def audit_load():
    """Read the tail of the audit file at start-up so the log survives restarts."""
    f = CFG.get("audit_file")
    if f and os.path.isfile(f):
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                for ln in fh.readlines()[-1000:]:
                    AUDIT_RING.append(ln.rstrip("\n"))
        except OSError:
            pass


def audit_rows():
    out = []
    for ln in reversed(AUDIT_RING):
        m = AUDIT_RE.match(ln)
        if not m:
            continue
        t, ip, msg = m.groups()
        rm = re.search(r"\[(admin|operator|viewer)\]", msg)
        bad = bool(re.search(r"FAILED|DENIED|REJECTED", msg))
        out.append({"time": t, "ip": ip, "role": rm.group(1) if rm else "", "result": "failed" if bad else "ok",
                    "action": re.sub(r"\s*\[(admin|operator|viewer)\]", "", msg, count=1)})
    return out


def _first_list(res):
    if isinstance(res, dict):
        return next((v for v in res.values() if isinstance(v, list)), [])
    return res if isinstance(res, list) else []


def bvfs_chain(jid):
    """Job ids needed to restore from `jid` (the Full + Differential + Incrementals before it)."""
    jid = int(jid)
    c = CHAIN_CACHE.get(jid)
    if c and time.time() - c[0] < 120:
        return c[1]
    txt = json.dumps(bconsole([f".bvfs_get_jobids jobid={jid}"])[0])
    ids = []
    m = re.search(r'"jobids":\s*"([\d,]+)"', txt)
    if m:
        ids = [int(x) for x in m.group(1).split(",") if x]
    ids += [int(x) for x in re.findall(r'"(?:id|jobid)":\s*"?(\d+)', txt)]
    ids = list(dict.fromkeys(ids)) or [jid]
    if jid not in ids:
        ids.append(jid)
    CHAIN_CACHE[jid] = (time.time(), ids)
    return ids


def bvfs_browse(jid, pathid=0):
    chain = ",".join(map(str, bvfs_chain(jid)))
    sel = f"pathid={int(pathid)}" if pathid else 'path=""'
    r = bconsole([f".bvfs_update jobid={chain}", f".bvfs_lsdirs jobid={chain} {sel} limit=1000",
                  f".bvfs_lsfiles jobid={chain} {sel} limit=1000"])
    dirs, files, parent = [], [], None
    for d in _first_list(r[1]):
        if not isinstance(d, dict):
            continue
        nm = str(d.get("name", "")).rstrip("/")
        if nm == "..":
            parent = d.get("pathid")
            continue
        dirs.append({"name": nm or "/", "pathid": d.get("pathid"), "fileid": d.get("fileid", 0)})
    for f in _first_list(r[2]):
        if not isinstance(f, dict):
            continue
        st = f.get("stat") if isinstance(f.get("stat"), dict) else {}
        files.append({"name": str(f.get("name", "")), "fileid": f.get("fileid"),
                      "size": st.get("size", 0), "mtime": st.get("mtime", 0)})
    return {"jobids": chain, "dirs": dirs, "files": files, "parent": parent}


def restore_plan(b):
    """Validate a restore request and build the exact bconsole commands. Raises ValueError."""
    def name(k, req=False):
        v = str(b.get(k) or "")
        if req and not v:
            raise ValueError(f"missing {k}")
        if v and not SAFE.match(v):
            raise ValueError(f"invalid {k}")
        return v
    client, rj = name("client", True), name("restorejob")
    rc = name("restoreclient") or client
    jid = int(b.get("jobid"))
    where = str(b.get("where") or "").strip()
    if not RESTORE_WHERE.match(where):
        raise ValueError("invalid restore path (allowed: letters, digits, _ . / : - and space)")
    if where in ("", "/"):
        if not b.get("confirm_overwrite"):
            raise ValueError("restoring to the original location must be confirmed explicitly")
        where = "/"
    replace = str(b.get("replace") or "never")
    if replace not in REPLACE_MODES:
        raise ValueError("invalid replace mode")
    files = [int(x) for x in (b.get("files") or [])][:5000]
    dirs = [int(x) for x in (b.get("dirs") or [])][:5000]
    allm = bool(b.get("all"))
    if not allm and not files and not dirs:
        raise ValueError("nothing selected")
    chain = ",".join(map(str, [jid] if CFG["demo"] else bvfs_chain(jid)))
    base = f'restore client="{client}" restoreclient="{rc}"' + (f' restorejob="{rj}"' if rj else "") + \
           f' jobid={chain} where="{where}" replace={replace}'
    if allm:
        cmds = [base + " all done yes"]
    else:
        tbl = "b2" + str(zlib.crc32(f"{chain}|{files}|{dirs}".encode()) % 10**7)
        sel = (f" fileid={','.join(map(str, files))}" if files else "") + (f" dirid={','.join(map(str, dirs))}" if dirs else "")
        cmds = [f".bvfs_restore path={tbl} jobid={chain}{sel}", base + f" file=?{tbl} done yes", f".bvfs_cleanup path={tbl}"]
    return {"commands": cmds, "client": client, "restoreclient": rc, "jobid": jid, "where": where,
            "replace": replace, "all": allm, "nfiles": len(files), "ndirs": len(dirs), "chain": chain}


def restore_run(b, handler):
    plan = restore_plan(b)
    if b.get("dry"):
        return {"ok": True, "dry": True, "commands": plan["commands"], "chain": plan["chain"]}
    if CFG["demo"]:
        out = demo_restore(plan)
    else:
        if not CFG["allow_restore"]:
            raise PermissionError("restore is disabled: start the server with --allow-restore")
        p = _srun(shlex.split(CFG["bconsole"]), input="\n".join(plan["commands"]) + "\nquit\n",
                           capture_output=True, text=True, timeout=120)
        out = p.stdout[-20000:]
        m = re.search(r"Job queued\.\s*JobId=(\d+)", out)
        out = {"jobid": int(m.group(1)) if m else None, "output": out}
    audit(handler, f"restore client={plan['client']} to={plan['restoreclient']}:{plan['where']} replace={plan['replace']} "
                   f"jobid={plan['jobid']} chain={plan['chain']} all={plan['all']} files={plan['nfiles']} dirs={plan['ndirs']} -> job {out['jobid']}")
    return {"ok": out["jobid"] is not None, "jobid": out["jobid"], "commands": plan["commands"], "output": out["output"]}


def restorejobs():
    r = bconsole([".jobs type=R"])
    return [x if isinstance(x, dict) else {"name": x} for x in _first_list(r[0])]


def build_demo_fs():
    nodes = [(1, None, ""), (2, 1, "etc"), (3, 1, "home"), (4, 1, "var"), (5, 1, "opt"), (6, 2, "ssh"),
             (7, 3, "anna"), (8, 3, "ben"), (9, 7, "Documents"), (10, 4, "lib"), (11, 10, "mysql"),
             (12, 4, "log"), (13, 5, "app")]
    fl = {2: [("hosts", 412), ("fstab", 623), ("passwd", 2210), ("hostname", 14)],
          6: [("sshd_config", 3200), ("ssh_host_ed25519_key", 400)],
          7: [(".bashrc", 3771), (".profile", 807)], 8: [(".bashrc", 3771)],
          9: [("report-q3.docx", 482113), ("budget.xlsx", 91233), ("notes.txt", 2048)],
          11: [("ibdata1", 12 * 2**30), ("ib_logfile0", 48 * 2**20), ("mysql.ibd", 24 * 2**20)],
          12: [("syslog", 8123456), ("messages", 2234567), ("auth.log", 456789)],
          13: [("app.jar", 54362112), ("config.yml", 1887)]}
    fid = 1000
    D["fs"] = {"nodes": {n[0]: {"parent": n[1], "name": n[2]} for n in nodes}, "files": {}}
    for pid, lst in fl.items():
        D["fs"]["files"][pid] = []
        for nm, sz in lst:
            fid += 1
            D["fs"]["files"][pid].append({"name": nm, "fileid": fid, "size": sz, "mtime": int(time.time()) - fid * 3600})


def demo_bvfs(jid, pathid=0):
    fs = D["fs"]
    pid = int(pathid) if pathid and int(pathid) in fs["nodes"] else 1
    dirs = [{"name": n["name"], "pathid": i, "fileid": 0} for i, n in fs["nodes"].items() if n["parent"] == pid]
    return {"jobids": str(jid), "dirs": sorted(dirs, key=lambda d: d["name"]), "files": fs["files"].get(pid, []),
            "parent": fs["nodes"][pid]["parent"]}


def demo_restore(plan):
    j = max(D["jobs"], key=lambda x: x["jobid"])["jobid"] + 1
    D["jobs"].append({"jobid": j, "name": "RestoreFiles", "client": plan["restoreclient"], "type": "R", "level": "F",
                      "jobstatus": "R", "jobfiles": 0, "jobbytes": 0, "pool": "", "storage": "File-Disk01",
                      "starttime": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "endtime": "", "joberrors": 0, "pct": 1})
    return {"jobid": j, "output": "\n".join(f"{c}\n(demo) OK" for c in plan["commands"]) + f"\nJob queued. JobId={j}\n"}



# ---------------------------------------------------------------- config history / rollback
HIST_RE = re.compile(r"^(.+\.conf)\.(bak|deleted)-(\d{14})$")


def _hist_path(rel):
    root = os.path.realpath(CFG["config_dir"])
    if not re.match(r"^[\w./\- ]{1,300}$", rel) or ".." in rel.split("/") or not HIST_RE.match(rel):
        raise ValueError("invalid file")
    path = os.path.realpath(os.path.join(root, rel))
    if not path.startswith(root + os.sep) or not os.path.isfile(path):
        raise ValueError("file not found")
    return root, path


def cfg_history():
    if CFG["demo"]:
        return [{"name": h["rel"], "kind": "backup" if h["kind"] == "bak" else "deleted", "resource": h["rel"].rsplit(".conf", 1)[0] + ".conf",
                 "mtime": h["ts"], "size": len(h["text"]), "exists": True} for h in reversed(D.get("hist", []))]
    root = os.path.realpath(CFG["config_dir"])
    out = []
    for dp, _, files in os.walk(root):
        for fn in files:
            m = HIST_RE.match(fn)
            if not m:
                continue
            fp = os.path.join(dp, fn)
            rel = os.path.relpath(fp, root)
            try:
                st = os.stat(fp)
            except OSError:
                continue
            orig = os.path.join(dp, m.group(1))
            out.append({"name": rel, "kind": "backup" if m.group(2) == "bak" else "deleted", "resource": os.path.relpath(orig, root),
                        "mtime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)), "size": st.st_size, "exists": os.path.exists(orig)})
    out.sort(key=lambda r: r["mtime"], reverse=True)
    return out[:500]


def cfg_history_file(rel):
    """Old text and the file it would replace (for the diff)."""
    if CFG["demo"]:
        h = next((x for x in D.get("hist", []) if x["rel"] == rel), None)
        if not h:
            raise ValueError("file not found")
        cur = next((x["text"] for x in demo_config("all") if (x["type"], x["name"]) == (h["type"], h["name"])), "")
        return {"old": h["text"], "current": cur, "kind": h["kind"], "resource": HIST_RE.match(h["rel"]).group(1)}
    root, path = _hist_path(rel)
    m = HIST_RE.match(os.path.basename(path))
    orig = os.path.join(os.path.dirname(path), m.group(1))
    cur = open(orig, encoding="utf-8", errors="replace").read() if os.path.isfile(orig) else ""
    return {"old": open(path, encoding="utf-8", errors="replace").read(), "current": cur, "kind": m.group(2),
            "resource": os.path.relpath(orig, root)}


def cfg_restore(b, handler):
    """Put an old copy (.bak-/.deleted-) back: the current file is saved first, the config is tested, failures roll back."""
    if not edit_enabled():
        raise PermissionError("restoring is disabled: start the server with --allow-edit and --token")
    rel = str(b.get("file", ""))
    if CFG["demo"]:
        h = next((x for x in D.get("hist", []) if x["rel"] == rel), None)
        if not h:
            raise ValueError("file not found")
        if b.get("dry"):
            return {"ok": True, "dry": True}
        D.setdefault("cfgdeleted", set()).discard((h["type"], h["name"]))
        D.setdefault("cfgedit", {})[(h["type"], h["name"])] = h["text"]
        audit(handler, f"cfgrestore {rel} (demo)")
        return {"ok": True, "output": "demo: restored"}
    root, src = _hist_path(rel)
    m = HIST_RE.match(os.path.basename(src))
    orig = os.path.join(os.path.dirname(src), m.group(1))
    if b.get("dry"):
        return {"ok": True, "dry": True, "target": os.path.relpath(orig, root)}
    if not os.access(os.path.dirname(orig), os.W_OK) or (os.path.exists(orig) and not os.access(orig, os.W_OK)):
        raise PermissionError(f"{orig} is not writable for the user running this server")
    stamp = time.strftime("%Y%m%d%H%M%S")
    safety = f"{orig}.bak-{stamp}" if os.path.exists(orig) else None
    if safety:
        shutil.copy2(orig, safety)
    tmp = f"{orig}.tmp-{os.getpid()}"
    try:
        shutil.copyfile(src, tmp)
        if safety:
            shutil.copystat(orig, tmp)
        else:
            shutil.copystat(src, tmp)
        try:
            st = os.stat(safety or src)
            os.chown(tmp, st.st_uid, st.st_gid)
        except (PermissionError, AttributeError):
            pass
        os.replace(tmp, orig)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    out, ok, warn = "", True, ""
    try:
        t = _srun(shlex.split(CFG["dir_test"]), capture_output=True, text=True, timeout=60)
        out, ok = _test_out(t)
    except (FileNotFoundError, OSError):
        warn = "The configuration could not be syntax-checked (test command not found); the director checks it again on reload."
    if not ok:
        if safety:
            shutil.copy2(safety, orig)
        else:
            os.remove(orig)
        audit(handler, f"cfgrestore {rel} REJECTED by config test; rolled back")
        return {"ok": False, "error": "The director rejected the old configuration; nothing was changed.", "output": out[-4000:]}
    r = _srun(shlex.split(CFG["bconsole"]), input="reload\nquit\n", capture_output=True, text=True, timeout=60)
    warn = ((warn + " ") if warn else "") + _reload_warn(r)
    CFG_CACHE.clear()
    audit(handler, f"cfgrestore {rel} -> {os.path.relpath(orig, root)} (previous state kept as {os.path.basename(safety) if safety else 'none'})")
    return {"ok": True, "kept": safety or "", "warning": warn, "output": (out + "\n" + r.stdout[-3000:]).strip()}


# ---------------------------------------------------------------- run job with options
RUN_LEVELS = ("", "Full", "Incremental", "Differential", "VirtualFull")
WHEN_RE = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d(:\d\d)?$")


def run_plan(b):
    act = str(b.get("action", "run"))
    if act not in ("run", "estimate", "rerun"):
        raise ValueError("unknown action")
    q = lambda x: '"%s"' % x
    if act == "rerun":
        jid = str(b.get("jobid", ""))
        if not jid.isdigit():
            raise ValueError("invalid job id")
        return {"action": act, "commands": [f"rerun jobid={jid} yes"]}
    ex = cfg_names()
    f = {k: str(b.get(k) or "").strip() for k in ("job", "level", "client", "fileset", "pool", "storage", "when", "priority")}
    if f["job"] not in ex.get("Job", ()):
        raise ValueError(f"job '{f['job']}' is not in the configuration")
    if f["level"] not in RUN_LEVELS:
        raise ValueError("invalid level")
    for k, t in (("client", "Client"), ("fileset", "FileSet"), ("pool", "Pool"), ("storage", "Storage")):
        if f[k] and f[k] not in ex.get(t, ()):
            raise ValueError(f"{k} '{f[k]}' is not in the configuration")
    if f["when"] and not WHEN_RE.match(f["when"]):
        raise ValueError("start time must look like 2026-12-24 22:00")
    if f["priority"] and not (f["priority"].isdigit() and 1 <= int(f["priority"]) <= 99):
        raise ValueError("priority must be 1-99")
    c = f"{act} job={q(f['job'])}"
    for k in ("level", "client", "fileset", "pool", "storage"):
        if f[k]:
            c += f" {k}={f[k]}" if k == "level" else f" {k}={q(f[k])}"
    if act == "run":
        if f["when"]:
            c += f" when={q(f['when'])}"
        if f["priority"]:
            c += f" priority={f['priority']}"
        c += " yes"
    else:
        c += " listing" if b.get("listing") else ""
    return {"action": act, "commands": [c]}


def run_job(b, handler):
    plan = run_plan(b)
    if b.get("dry"):
        return {"ok": True, "dry": True, "commands": plan["commands"]}
    if CFG["demo"]:
        if plan["action"] == "estimate":
            out, ok = "2000 OK estimate files=%d bytes=%s\n(demo)" % (random.randint(1000, 90000), format(random.randint(2, 900) * 2**30, ",")), True
        else:
            j = max(D["jobs"], key=lambda x: x["jobid"])["jobid"] + 1
            if plan["action"] == "rerun":
                o = next((x for x in D["jobs"] if x["jobid"] == int(b["jobid"])), None)
                if not o:
                    raise ValueError("job not found")
                nm, cl, lv = o["name"], o["client"], o["level"]
            else:
                nm, cl = b["job"], b.get("client") or str(b["job"]).replace("backup-", "")
                lv = {"Full": "F", "Differential": "D", "Incremental": "I"}.get(b.get("level"), "I")
            D["jobs"].append({"jobid": j, "name": nm, "client": cl, "type": "B", "level": lv, "jobstatus": "R", "jobfiles": 0, "jobbytes": 0,
                              "pool": b.get("pool") or "Incremental", "starttime": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "endtime": "", "joberrors": 0, "pct": 1})
            out, ok = "Job queued. JobId=%d\n(demo)" % j, True
    else:
        p = _srun(shlex.split(CFG["bconsole"]), input="\n".join(plan["commands"]) + "\nquit\n",
                  capture_output=True, text=True, timeout=300 if plan["action"] == "estimate" else 120)
        out = (p.stdout + p.stderr)[-30000:]
        ok = ("Job queued" in out) if plan["action"] != "estimate" else ("estimate files=" in out.lower() or "bytes" in out.lower())
        _CACHE.clear()
    audit(handler, f"{plan['action']} [{role_of(handler)}] {plan['commands'][0]} -> {'ok' if ok else 'FAILED'}")
    m = re.search(r"JobId=(\d+)", out)
    return {"ok": ok, "commands": plan["commands"], "output": out, "jobid": int(m.group(1)) if m else None}


# ---------------------------------------------------------------- enable / disable job, client, schedule
TOGGLE_TYPES = {"job": "Job", "client": "Client", "schedule": "Schedule"}


def toggle_run(b, handler):
    t, name, on = str(b.get("type", "")), str(b.get("name", "")), bool(b.get("on"))
    if t not in TOGGLE_TYPES:
        raise ValueError("type must be job, client or schedule")
    if not NAME_RE.match(name) or '"' in name:
        raise ValueError("invalid name")
    if name not in cfg_names().get(TOGGLE_TYPES[t], ()):
        raise ValueError(f"{TOGGLE_TYPES[t]} '{name}' is not in the configuration")
    cmd = f'{"enable" if on else "disable"} {t}="{name}"'
    if b.get("dry"):
        return {"ok": True, "dry": True, "commands": [cmd]}
    if CFG["demo"]:
        if t == "client":
            for c in D["clients"]:
                if c["name"] == name:
                    c["enabled"] = 1 if on else 0
        elif t == "job":
            for c in D["clients"]:
                if "backup-" + c["name"] == name:
                    c["enabled"] = 1 if on else 0
        else:
            D.setdefault("sched_off", set())
            (D["sched_off"].discard if on else D["sched_off"].add)(name)
        out, ok = f"(demo) {cmd}", True
    else:
        p = _srun(shlex.split(CFG["bconsole"]), input=cmd + "\nquit\n", capture_output=True, text=True, timeout=60)
        out = (p.stdout + p.stderr)[-4000:]
        ok = not re.search(r"error|failed|not found|invalid|illegal", out, re.I)
        _CACHE.clear()
    audit(handler, f"toggle [{role_of(handler)}] {cmd} -> {'ok' if ok else 'FAILED'}")
    return {"ok": ok, "commands": [cmd], "output": out}


# ---------------------------------------------------------------- bulk volume actions
BULK_ACTIONS = ("prune", "truncate", "status", "pool", "recycle", "enabled")
BULK_MAX = 300


def vol_bulk(b, handler):
    if not edit_enabled():
        raise PermissionError("volume actions are disabled: start the server with --allow-edit and --token")
    act = str(b.get("action", ""))
    if act not in BULK_ACTIONS:
        raise ValueError("bulk actions: " + ", ".join(BULK_ACTIONS))
    pool, status, mt = str(b.get("pool", "")), str(b.get("status", "")), str(b.get("mediatype", ""))
    expired, val = bool(b.get("expired")), str(b.get("value", "")).strip()
    if not (pool or status or expired or mt):
        raise ValueError("choose at least one filter (pool, status, media type or 'retention expired')")
    rows = [v for v in volumes_all() if (not pool or v.get("pool") == pool) and (not status or v.get("volstatus") == status)
            and (not mt or v.get("mediatype") == mt) and (not expired or v.get("expired"))]
    if act == "truncate":
        rows = [v for v in rows if v.get("volstatus") == "Purged"]
    if not rows:
        return {"ok": True, "count": 0, "commands": [], "volumes": [], "output": "No volume matches."}
    if len(rows) > BULK_MAX:
        raise ValueError(f"{len(rows)} volumes match; narrow the filter (max. {BULK_MAX} at once)")
    plans = [vol_plan({"action": act, "volume": v["volumename"], "value": val, "pool": v.get("pool", "")}) for v in rows]
    cmds = [c for p in plans for c in p["commands"]]
    info = {"count": len(rows), "volumes": [v["volumename"] for v in rows][:60], "commands": cmds[:6], "total_commands": len(cmds)}
    if b.get("dry"):
        return dict(info, ok=True, dry=True)
    if str(b.get("confirm", "")) != str(len(rows)):
        raise ValueError(f"type the number of volumes ({len(rows)}) to confirm")
    if CFG["demo"]:
        for v in rows:
            vol_demo({"action": act, "volume": v["volumename"]}, {"value": val})
        out, ok = f"(demo) {act} done for {len(rows)} volumes", True
    else:
        p = _srun(shlex.split(CFG["bconsole"]), input="\n".join(cmds) + "\nquit\n", capture_output=True, text=True, timeout=600)
        out = (p.stdout + p.stderr)[-30000:]
        ok = not any(w in out.lower() for w in ("error", "failed", "not found", "invalid", "illegal"))
        _CACHE.clear()
    audit(handler, f"volbulk [{role_of(handler)}] {act} {len(rows)} volumes (pool={pool or '*'} status={status or '*'} expired={expired}) -> {'ok' if ok else 'FAILED'}")
    return dict(info, ok=ok, output=out)


# ---------------------------------------------------------------- notifications for failed jobs
BAD_STATUS = {"E": "error", "f": "fatal error", "e": "non-fatal error"}
NOTE = {"seen": set(), "primed": False, "last": ""}


def notify_text(jobs):
    lines = [f"BareosManager: {len(jobs)} job(s) failed on {os.uname().nodename}"]
    for j in jobs[:15]:
        lines.append(f"- #{j.get('jobid')} {j.get('name')} ({j.get('client')}) {BAD_STATUS.get(j.get('jobstatus'), j.get('jobstatus'))} at {j.get('endtime') or j.get('starttime')}")
    if len(jobs) > 15:
        lines.append(f"... and {len(jobs) - 15} more")
    return "\n".join(lines)


def notify_send(jobs):
    text = notify_text(jobs)
    if CFG.get("notify_webhook"):
        import urllib.request
        data = json.dumps({"text": text, "content": text, "jobs": [{k: j.get(k) for k in ("jobid", "name", "client", "jobstatus", "level", "starttime", "endtime")} for j in jobs]}).encode()
        urllib.request.urlopen(urllib.request.Request(CFG["notify_webhook"], data=data, headers={"Content-Type": "application/json"}), timeout=15).read()
    if CFG.get("notify_mail"):
        import smtplib
        from email.message import EmailMessage
        m = EmailMessage()
        m["Subject"] = f"[BareosManager] {len(jobs)} failed backup job(s)"
        m["From"], m["To"] = CFG.get("mail_from") or "bareosmanager@localhost", CFG["notify_mail"]
        m.set_content(text)
        with smtplib.SMTP(CFG.get("smtp_host") or "localhost", 25, timeout=20) as sm:
            sm.send_message(m)


def notify_check():
    jobs = demo("jobs") if CFG["demo"] else live("jobs")
    bad = [j for j in jobs if str(j.get("jobstatus")) in BAD_STATUS and str(j.get("jobid", "")).isdigit()]
    if not NOTE["primed"]:                       # first run: remember what is already there, notify only about new failures
        NOTE["seen"] = {str(j["jobid"]) for j in bad}
        NOTE["primed"] = True
        return []
    new = [j for j in bad if str(j["jobid"]) not in NOTE["seen"]]
    if new:
        NOTE["seen"].update(str(j["jobid"]) for j in new)
        try:
            notify_send(new)
            NOTE["last"] = time.strftime("%Y-%m-%d %H:%M:%S") + f" sent ({len(new)} job(s))"
        except Exception as e:
            NOTE["last"] = time.strftime("%Y-%m-%d %H:%M:%S") + f" FAILED: {e}"
            print("NOTIFY error:", e, file=sys.stderr, flush=True)
    return new


def notify_loop():
    while True:
        try:
            notify_check()
        except Exception as e:
            print("NOTIFY check error:", e, file=sys.stderr, flush=True)
        time.sleep(CFG.get("notify_interval") or 60)


# ---------------------------------------------------------------- archive (long-term retention in years)
ARCH_RE = re.compile(r"archive", re.I)
YEAR = 365 * 86400


def is_archive_pool(p):
    """Archive pools: Pool Type = Archive, or a name containing 'archive' (the wizard creates Archive-<name>-<years>y)."""
    return str(p.get("pooltype", "")).lower() == "archive" or bool(ARCH_RE.search(str(p.get("name", ""))))


def archive_pools():
    pools = demo("pools") if CFG["demo"] else live("pools")
    out = []
    for p in pools:
        if is_archive_pool(p):
            q = dict(p)
            ret = _n(p.get("volretention"))
            q["years"] = round(ret / YEAR, 1) if ret else 0
            out.append(q)
    return out


def _archive_jobs_live(pool):
    try:
        r = bconsole([f'list jobs pool="{pool}"'], timeout=90)
        rows = [x for x in _flat_rows(r[0] if r else []) if isinstance(x, dict) and x.get("jobid")]
        if rows:
            return rows
    except Exception:
        pass
    vols = [v for v in volumes_all() if v.get("pool") == pool][:100]   # fallback: ask per volume
    out = {}
    if vols:
        for r in bconsole([f'list jobs volume="{v["volumename"]}"' for v in vols], timeout=180):
            for j in _flat_rows(r):
                if isinstance(j, dict) and j.get("jobid"):
                    out[str(j["jobid"])] = j
    return list(out.values())


def _ts(t):
    try:
        return datetime.strptime(str(t)[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def archive_jobs():
    def build():
        now = datetime.now()
        pools = archive_pools()
        out = []
        for p in pools:
            jobs = [j for j in D["jobs"] if j.get("pool") == p["name"]] if CFG["demo"] else _archive_jobs_live(p["name"])
            ret = _n(p.get("volretention"))
            for j in jobs:
                if str(j.get("type", "B")) not in ("B", "C", "c", "M", "g"):
                    continue
                base = _ts(j.get("realendtime")) or _ts(j.get("endtime")) or _ts(j.get("starttime"))
                row = {k: j.get(k) for k in ("jobid", "name", "client", "level", "jobstatus", "starttime", "endtime", "jobbytes", "jobfiles", "joberrors")}
                row["jobbytes"], row["jobfiles"] = _n(row["jobbytes"]), _n(row["jobfiles"])
                row["pool"], row["years"] = p["name"], p["years"]
                row["kind"] = "copy" if str(j.get("type")) == "c" else ""
                if base and ret:
                    ku = base + timedelta(seconds=ret)
                    row["keepuntil"] = ku.strftime("%Y-%m-%d")
                    row["daysleft"] = (ku - now).days
                else:
                    row["keepuntil"], row["daysleft"] = "", None
                out.append(row)
        out.sort(key=lambda r: str(r.get("starttime")), reverse=True)
        return out
    return cached("archive_jobs", 60, build)



# ---------------------------------------------------------------- tape library wizard
DEV_RE = re.compile(r"^/dev/[A-Za-z0-9_./:+=-]{1,200}$")
MT_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
CHANGER_CMD = "/usr/lib/bareos/scripts/mtx-changer %c %o %S %a %d"


def _rd(p):
    try:
        return open(p, encoding="utf-8", errors="replace").read().strip()
    except OSError:
        return ""


def _run_t(cmd, timeout=60):
    try:
        p = _srun(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except FileNotFoundError:
        return 127, "command not found: " + cmd[0]
    except subprocess.TimeoutExpired:
        return 124, "timeout after %ss" % timeout


def mtx_parse(text):
    """Parse 'mtx status' output into drives and slots."""
    r = {"drives": [], "slots": [], "summary": ""}
    for ln in text.splitlines():
        ln = ln.rstrip()
        m = re.match(r"\s*Storage Changer\s+\S+:\s*(.*)", ln)
        if m:
            r["summary"] = m.group(1)
            continue
        m = re.match(r"\s*Data Transfer Element (\d+):(Full|Empty)(?: \(Storage Element (\d+) Loaded\))?(?::VolumeTag\s*=\s*(\S+))?", ln)
        if m:
            r["drives"].append({"index": int(m.group(1)), "full": m.group(2) == "Full", "from": int(m.group(3)) if m.group(3) else None, "tag": m.group(4) or ""})
            continue
        m = re.match(r"\s*Storage Element (\d+)( IMPORT/EXPORT)?:(Full|Empty)(?: :VolumeTag\s*=\s*(\S+))?", ln)
        if m:
            r["slots"].append({"slot": int(m.group(1)), "ie": bool(m.group(2)), "full": m.group(3) == "Full", "tag": m.group(4) or ""})
    return r


PCI_RE = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.\d$")


def _wwn(x):
    x = re.sub(r"^0x", "", (x or "").strip().lower())
    return ":".join(x[i:i + 2] for i in range(0, len(x), 2)) if re.fullmatch(r"[0-9a-f]{16}", x) else x


def _fc_info():
    """Fibre Channel HBA ports and the remote ports (targets) each of them sees."""
    base, rp_base = "/sys/class/fc_host", "/sys/class/fc_remote_ports"
    try:
        names = sorted(os.listdir(base), key=lambda x: int(re.sub(r"\D", "", x) or 0))
    except OSError:
        return []
    try:
        rps = sorted(os.listdir(rp_base))
    except OSError:
        rps = []
    out = []
    for h in names:
        d = os.path.join(base, h)
        num = int(re.sub(r"\D", "", h) or 0)
        pci = ""
        for part in os.path.realpath(d).split(os.sep):
            if PCI_RE.match(part):
                pci = part
        item = {"host": h, "num": num, "pci": pci, "card": pci[:-2] if pci else "", "wwpn": _wwn(_rd(d + "/port_name")), "wwnn": _wwn(_rd(d + "/node_name")),
                "state": _rd(d + "/port_state"), "speed": _rd(d + "/speed"), "type": _rd(d + "/port_type"), "rports": []}
        for r in rps:
            m = re.match(r"^rport-(\d+):(\d+)-(\d+)$", r)
            if m and int(m.group(1)) == num:
                rd = os.path.join(rp_base, r)
                item["rports"].append({"wwpn": _wwn(_rd(rd + "/port_name")), "wwnn": _wwn(_rd(rd + "/node_name")), "id": _rd(rd + "/port_id"), "roles": _rd(rd + "/roles"),
                                       "state": _rd(rd + "/port_state"), "target": _rd(rd + "/scsi_target_id"), "channel": int(m.group(2))})
        out.append(item)
    return out


def _serial(sg, base):
    ser = ""
    if shutil.which("udevadm"):
        rc, out = _run_t(["udevadm", "info", "-q", "property", "-n", "/dev/" + sg], 10)
        m = re.search(r"^ID_SERIAL_SHORT=(.+)$", out, re.M) or re.search(r"^ID_SCSI_SERIAL=(.+)$", out, re.M)
        if m:
            ser = m.group(1).strip()
    if not ser:
        try:
            raw = open(base + "/vpd_pg80", "rb").read()
            ser = raw[4:4 + raw[3]].decode("ascii", "replace").strip() if len(raw) > 4 else ""
        except OSError:
            pass
    return ser


def _gkey(g):
    return g["serial"] or g["paths"][0]["sg"]


def _group(kind, items):
    """One entry per physical device: the same drive or changer seen through several FC ports has several paths."""
    groups, idx = [], {}
    for info in items:
        key = info["serial"] or info["sg"]
        g = idx.get(key)
        if not g:
            g = idx[key] = {"kind": kind, "serial": info["serial"], "vendor": info["vendor"], "model": info["model"], "rev": info["rev"], "paths": []}
            groups.append(g)
        g["paths"].append(info)
    return groups


def tape_scan():
    """Look for medium changers (library partitions) and tape drives on this host, including the FC paths they are reached on."""
    if CFG["demo"]:
        return tape_demo_scan()
    fc = _fc_info()
    res = {"host": socket.getfqdn(), "fc": fc, "changers": [], "drives": [], "tools": {}, "notes": [], "sd_dir": CFG.get("sd_config_dir"),
           "sd_dir_writable": bool(CFG.get("sd_config_dir")) and os.access(CFG["sd_config_dir"], os.W_OK | os.X_OK),
           "sd_restart": bool(CFG.get("sd_restart")), "changer_cmd_exists": os.path.exists(CHANGER_CMD.split()[0]), "sd_password": bool(_sd_password()), "existing": tape_existing()}
    for t in ("mtx", "mt", "lsscsi", "udevadm"):
        res["tools"][t] = bool(shutil.which(t))
    if not os.path.isdir("/sys/class/scsi_generic"):
        res["notes"].append("/sys/class/scsi_generic not found: no SCSI devices visible to this service (PrivateDevices=true in the unit hides them).")
    byid, bypath = {}, {}
    for d, tgt in (("/dev/tape/by-id", byid), ("/dev/tape/by-path", bypath)):
        try:
            for n in sorted(os.listdir(d)):
                tgt.setdefault(os.path.realpath(os.path.join(d, n)), []).append(os.path.join(d, n))
        except OSError:
            pass
    tapes, chs = {}, {}
    try:
        for n in sorted(os.listdir("/sys/class/scsi_tape")):
            if re.match(r"^nst\d+$", n):
                tapes[os.path.realpath("/sys/class/scsi_tape/%s/device" % n)] = n
    except OSError:
        pass
    try:
        for n in sorted(os.listdir("/sys/class/scsi_changer")):
            chs[os.path.realpath("/sys/class/scsi_changer/%s/device" % n)] = n
    except OSError:
        pass
    try:
        sgs = sorted(os.listdir("/sys/class/scsi_generic"), key=lambda x: int(re.sub(r"\D", "", x) or 0))
    except OSError:
        sgs = []
    cpaths, dpaths = [], []
    for sg in sgs:
        base = "/sys/class/scsi_generic/%s/device" % sg
        typ = _rd(base + "/type")
        if typ not in ("1", "8"):
            continue
        real = os.path.realpath(base)
        info = {"sg": "/dev/" + sg, "vendor": _rd(base + "/vendor"), "model": _rd(base + "/model"), "rev": _rd(base + "/rev"), "scsi": os.path.basename(real), "serial": _serial(sg, base)}
        m = re.match(r"^(\d+):(\d+):(\d+):(\d+)$", info["scsi"])
        if m:
            h, c, t, l = (int(x) for x in m.groups())
            info["lun"] = l
            for f in fc:
                if f["num"] == h:
                    info["fc_host"], info["fc_wwpn"] = f["host"], f["wwpn"]
                    for rp in f["rports"]:
                        if rp["target"] == str(t) and rp["channel"] == c:
                            info["target_wwpn"] = rp["wwpn"]
        if typ == "8":
            info["ch"] = chs.get(real, "")
            devs = [os.path.realpath(info["sg"])] + ([os.path.realpath("/dev/" + info["ch"])] if info["ch"] else [])
            info["byid"] = [x for d in devs for x in byid.get(d, [])]
            info["bypath"] = [x for d in devs for x in bypath.get(d, [])]
            cpaths.append(info)
        else:
            nst = tapes.get(real)
            info["nst"] = "/dev/" + nst if nst else ""
            rn = os.path.realpath(info["nst"]) if nst else ""
            info["byid"] = [x for x in byid.get(rn, []) if x.endswith("-nst")]
            info["bypath"] = [x for x in bypath.get(rn, []) if x.endswith("-nst")]
            dpaths.append(info)
    res["changers"], res["drives"] = _group("changer", cpaths), _group("drive", dpaths)
    for c in res["changers"]:
        c["mtx"] = None
        for p in c["paths"]:
            if not shutil.which("mtx"):
                c["mtx_error"] = "mtx is not installed (dnf install mtx)"
                break
            rc, out = _run_t(["mtx", "-f", p["sg"], "status"], 90)
            if rc == 0:
                c["mtx"], c["mtx_dev"] = mtx_parse(out), p["sg"]
                c.pop("mtx_error", None)
                break
            c["mtx_error"] = out.strip()[-400:]
    tape_hints(res)
    if not res["changers"] and not res["drives"]:
        res["notes"].append("No tape drive or medium changer found on this host. Run BareosManager on the storage daemon host, and check that the service user may read /dev/sg* (group tape).")
    if any(len(g["paths"]) > 1 for g in res["changers"] + res["drives"]):
        res["notes"].append("Some devices are visible through more than one path (several FC ports): each is listed once with all its paths. Bareos must use exactly one path per drive.")
    return res


def tape_hints(res):
    """Guess which drives belong to which library partition: they are reached through the same FC target."""
    tg = lambda g: {p.get("target_wwpn") for p in g["paths"] if p.get("target_wwpn")}
    for c in res["changers"]:
        if len(res["changers"]) == 1:
            c["drive_keys"] = [_gkey(d) for d in res["drives"]]
        else:
            c["drive_keys"] = [_gkey(d) for d in res["drives"] if tg(c) & tg(d)]
        c["count_ok"] = (len(c["drive_keys"]) == len(c["mtx"]["drives"])) if c.get("mtx") else None
    for d in res["drives"]:
        d["partitions"] = [_gkey(c) for c in res["changers"] if _gkey(d) in c["drive_keys"]]


def _sd_dir():
    return CFG.get("sd_config_dir") or "/etc/bareos/bareos-sd.d"


def tape_existing():
    out = {"Autochanger": [], "Device": []}
    for k, d in (("Autochanger", "autochanger"), ("Device", "device")):
        try:
            for n in os.listdir(os.path.join(_sd_dir(), d)):
                if n.endswith(".conf"):
                    out[k].append(n[:-5])
        except OSError:
            pass
    return out


def _sd_password():
    """Password of the director resource in the local SD config (never sent to the browser)."""
    try:
        base = os.path.join(_sd_dir(), "director")
        for n in sorted(os.listdir(base)):
            t = _rd(os.path.join(base, n))
            if re.search(r"^\s*Name\s*=", t, re.M) and "Monitor" not in t:
                m = re.search(r'^\s*Password\s*=\s*"?([^"\n]+)"?', t, re.M)
                if m:
                    return m.group(1).strip()
    except OSError:
        pass
    return ""


def tape_demo_scan():
    """Demo: one FC card with two ports, two zones (targets) per port, a library split into two partitions."""
    hosts = [("host2", "0000:04:00.0", "21:00:00:24:ff:4a:10:c4"), ("host3", "0000:04:00.1", "21:00:00:24:ff:4a:10:c5")]
    tgts = [("50:05:07:63:12:40:f4:c0", 0), ("50:05:07:63:12:40:f4:d0", 1)]
    fc = [{"host": h, "num": int(h[4:]), "pci": pci, "card": pci[:-2], "wwpn": w, "wwnn": "20:00:00:24:ff:4a:10:c0", "state": "Online", "speed": "16 Gbit", "type": "NPort (fabric via point-to-point)",
           "rports": [{"wwpn": t, "wwnn": t[:-5] + "00:00", "id": "0x0%d0100" % (int(h[4:]) + i), "roles": "FCP Target", "state": "Online", "target": str(i), "channel": 0} for t, i in tgts]}
          for h, pci, w in hosts]
    def slots(first, n, ie):
        return [{"slot": i, "ie": i > n - ie, "full": (i - first) % 3 != 2 and i <= n - ie, "tag": ("%s%05dL8" % ("A" if first == 1 else "B", i)) if (i - first) % 3 != 2 and i <= n - ie else ""} for i in range(1, n + 1)]
    sgn = [0]
    def path(kind, hi, t, lun, serial, model, vendor="IBM"):
        h, pci, w = hosts[hi]
        sgn[0] += 1
        n = sgn[0]
        p = {"sg": "/dev/sg%d" % n, "vendor": vendor, "model": model, "rev": "KY4H", "scsi": "%d:0:%d:%d" % (int(h[4:]), t, lun), "serial": serial, "lun": lun, "fc_host": h, "fc_wwpn": w,
             "target_wwpn": tgts[t][0], "byid": ["/dev/tape/by-id/scsi-%s%s" % (serial, "-changer" if kind == "c" else "-nst")],
             "bypath": ["/dev/tape/by-path/pci-%s-fc-0x%s-lun-%d-%s" % (pci, tgts[t][0].replace(":", ""), lun, "changer" if kind == "c" else "nst")]}
        if kind == "c":
            p["ch"] = "sch%d" % n
        else:
            p["nst"] = "/dev/nst%d" % n
        return p
    changers, drives = [], []
    for t, (tw, _) in enumerate(tgts):
        ser = "00L4U78Q%d_LL%d" % (7589 + t, t)
        mtxd = {"summary": "2 Drives, 26 Slots ( 2 Import/Export )", "drives": [{"index": 0, "full": t == 0, "from": 3 if t == 0 else None, "tag": "A00003L8" if t == 0 else ""}, {"index": 1, "full": False, "from": None, "tag": ""}],
                "slots": slots(1 if t == 0 else 101, 26, 2)}
        changers.append({"kind": "changer", "serial": ser, "vendor": "IBM", "model": "3573-TL", "rev": "C.40", "paths": [path("c", hi, t, 0, ser, "3573-TL") for hi in (0, 1)], "mtx": mtxd, "mtx_dev": "/dev/sg1"})
        for k in range(2):
            ds = "10WT01%d%d%d" % (t, k, 0)
            g = {"kind": "drive", "serial": ds, "vendor": "IBM", "model": "ULT3580-HH8", "rev": "KY4H", "paths": [path("d", hi, t, 1 + k, ds, "ULT3580-HH8") for hi in (0, 1)]}
            for p in g["paths"]:
                p["demo_loaded"] = bool(mtxd["drives"][k]["full"])
            drives.append(g)
    res = {"host": "bareos-sd.example.com", "demo": True, "fc": fc, "tools": {"mtx": True, "mt": True, "lsscsi": True, "udevadm": True}, "sd_dir": "/etc/bareos/bareos-sd.d",
           "sd_dir_writable": True, "sd_restart": False, "changer_cmd_exists": True, "sd_password": True, "existing": {"Autochanger": [], "Device": ["FileStorage"]},
           "changers": changers, "drives": drives,
           "notes": ["Some devices are visible through more than one path (several FC ports): each is listed once with all its paths. Bareos must use exactly one path per drive."]}
    tape_hints(res)
    return res


def _q(s):
    return '"%s"' % s


def tape_texts(b):
    """Validate the wizard input and build the SD and director resources."""
    name = str(b.get("name", "")).strip()
    if not NAME_RE.match(name) or name.startswith("."):
        raise ValueError("invalid library name (letters, digits, _ . - and space)")
    changer = str(b.get("changer", "")).strip()
    if not DEV_RE.match(changer):
        raise ValueError("the changer device must be a path below /dev")
    media = str(b.get("media", "")).strip()
    if not MT_RE.match(media):
        raise ValueError("invalid media type (letters, digits, _ . -)")
    cmd = str(b.get("cmd") or CHANGER_CMD).strip()
    if not re.match(r"^/[A-Za-z0-9_./-]+( %[A-Za-z])*$", cmd):
        raise ValueError("invalid changer command (path followed by %c %o %S %a %d)")
    drives = b.get("drives") or []
    if not isinstance(drives, list) or not 1 <= len(drives) <= 64:
        raise ValueError("add at least one drive")
    devs_ = [str(d.get("device", "")).strip() for d in drives]
    if len(set(devs_)) < len(devs_):
        raise ValueError("the same device is used for more than one drive (a drive seen through two FC ports must be used only once)")
    seen, dnames, dtexts = set(), [], []
    for d in drives:
        idx = d.get("index")
        if not isinstance(idx, int) or isinstance(idx, bool) or not 0 <= idx <= 63 or idx in seen:
            raise ValueError("drive indexes must be unique numbers from 0")
        seen.add(idx)
        dev = str(d.get("device", "")).strip()
        if not DEV_RE.match(dev):
            raise ValueError("drive %d: the device must be a path below /dev" % idx)
        dn = "%s-drive%d" % (name, idx)
        dnames.append(dn)
        lines = ["Device {", "  Name = " + _q(dn), "  Drive Index = %d" % idx, "  Media Type = " + _q(media), "  Archive Device = " + dev,
                 "  AutoChanger = yes", "  Automatic Mount = yes", "  Always Open = %s" % ("yes" if b.get("always_open", True) else "no"),
                 "  Removable Media = yes", "  Random Access = no", "  Maximum Concurrent Jobs = 1", "  Label Media = no"]
        mfs = str(b.get("maxfile", "")).strip()
        if mfs:
            if not re.match(r"^\d+\s?[KMGT]?B?$", mfs, re.I):
                raise ValueError("invalid maximum file size (e.g. 50G)")
            lines.append("  Maximum File Size = " + mfs)
        lines.append("  Description = " + _q("Tape drive %d of %s" % (idx, name)))
        lines.append("}")
        dtexts.append((dn, "\n".join(lines)))
    ac = "\n".join(["Autochanger {", "  Name = " + _q(name)] + ["  Device = " + _q(n) for n in dnames] +
                   ["  Changer Device = " + changer, "  Changer Command = " + _q(cmd), "}"])
    stor = str(b.get("storage", name)).strip()
    if not NAME_RE.match(stor):
        raise ValueError("invalid storage name")
    addr = str(b.get("address", "")).strip()
    if not re.match(r"^[A-Za-z0-9_.:-]{1,253}$", addr):
        raise ValueError("invalid storage daemon address")
    dirt = "\n".join(["Storage {", "  Name = " + _q(stor), "  Address = " + _q(addr), "  Password = @SDPASSWORD@", "  Device = " + _q(name),
                      "  Media Type = " + _q(media), "  Autochanger = yes", "  Maximum Concurrent Jobs = %d" % len(drives), "  Collect Statistics = yes", "}"])
    return {"name": name, "autochanger": ac, "devices": dtexts, "storage_name": stor, "storage": dirt, "drives": dnames}


def tape_plan(b):
    t = tape_texts(b)
    ex = tape_existing()
    clash = [n for n in [t["name"]] if n in ex["Autochanger"]] + [n for n, _ in t["devices"] if n in ex["Device"]]
    sd = _sd_dir()
    files = [os.path.join(sd, "autochanger", t["name"] + ".conf")] + [os.path.join(sd, "device", n + ".conf") for n, _ in t["devices"]]
    return {"ok": True, "texts": {"autochanger": t["autochanger"], "devices": t["devices"], "storage": t["storage"].replace("@SDPASSWORD@", '"<password of the Director resource in the SD config>"')},
            "files": files, "clash": clash, "dir_clash": t["storage_name"] in cfg_names().get("Storage", ()) if not CFG["demo"] else False,
            "sd_writable": CFG["demo"] or (os.access(sd, os.W_OK | os.X_OK)), "sd_password": CFG["demo"] or bool(_sd_password())}


def tape_apply(b, handler):
    """Write the SD config files (optional), test them, then create the director Storage resource."""
    if not edit_enabled():
        raise PermissionError("adding a tape library needs --allow-edit and an admin token")
    t = tape_texts(b)
    pl = tape_plan(b)
    if pl["clash"]:
        raise ValueError("already defined in the SD configuration: " + ", ".join(pl["clash"]))
    do_sd, do_dir = bool(b.get("write_sd")), bool(b.get("create_storage"))
    if do_dir and pl["dir_clash"]:
        raise ValueError("a Storage named '%s' already exists in the director" % t["storage_name"])
    if not (do_sd or do_dir):
        raise ValueError("nothing selected")
    steps, written = [], []
    sd = _sd_dir()
    if CFG["demo"]:
        if do_sd:
            D.setdefault("tapecfg", []).append({"name": t["name"], "files": pl["files"]})
            steps.append({"step": "SD files", "ok": True, "text": "demo: would write " + ", ".join(pl["files"])})
        if do_dir:
            r = cfg_create({"type": "Storage", "name": t["storage_name"], "text": t["storage"].replace("@SDPASSWORD@", '"demo"')}, handler)
            D["storages"].append({"name": t["storage_name"], "type": b.get("media", "LTO"), "device": t["name"]})
            steps.append({"step": "Director Storage", "ok": True, "text": r.get("output", "")})
        audit(handler, "tapelib %s (demo)" % t["name"])
        return {"ok": True, "steps": steps}
    if do_sd:
        if not os.access(sd, os.W_OK | os.X_OK):
            raise ValueError("the SD configuration directory %s is not writable for this service (see README: tape libraries); copy the files by hand instead" % sd)
        try:
            items = [(os.path.join(sd, "autochanger", t["name"] + ".conf"), t["autochanger"])] + [(os.path.join(sd, "device", n + ".conf"), x) for n, x in t["devices"]]
            for p, txt in items:
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p, "x", encoding="utf-8") as fh:
                    fh.write(txt + "\n")
                written.append(p)
            rc, out = _run_t(shlex.split(CFG.get("sd_test") or "bareos-sd -t"), 60)
            if rc not in (0, 127):
                raise RuntimeError("the storage daemon rejected the new configuration:\n" + out[-2000:])
            steps.append({"step": "SD files", "ok": True, "text": "written: " + ", ".join(written) + ("\n" + out.strip()[-500:] if out.strip() else "") + ("\n(test command not found: not checked)" if rc == 127 else "")})
        except Exception as e:
            for p in written:
                try:
                    os.remove(p)
                except OSError:
                    pass
            audit(handler, "tapelib %s SD files REJECTED: %s" % (t["name"], str(e)[:150]))
            return {"ok": False, "error": str(e), "steps": steps}
    if do_dir:
        pw = _sd_password() if b.get("pw_from_sd", True) else str(b.get("password", ""))
        if not pw or not re.match(r"^[A-Za-z0-9_.+=/@!#%^&*()~-]{4,128}$", pw):
            for p in written:
                try:
                    os.remove(p)
                except OSError:
                    pass
            raise ValueError("no usable SD password: it could not be read from the SD config; enter it in the wizard")
        r = cfg_create({"type": "Storage", "name": t["storage_name"], "text": t["storage"].replace("@SDPASSWORD@", _q(pw))}, handler)
        steps.append({"step": "Director Storage", "ok": r.get("ok", False), "text": (r.get("error") or r.get("output") or "")[-1500:]})
        if not r.get("ok"):
            for p in written:
                try:
                    os.remove(p)
                except OSError:
                    pass
            return {"ok": False, "error": r.get("error", "failed"), "steps": steps + ([{"step": "rollback", "ok": True, "text": "the SD files were removed again"}] if written else [])}
    audit(handler, "tapelib %s created (sd=%s dir=%s)" % (t["name"], do_sd, do_dir))
    return {"ok": True, "steps": steps, "restart_possible": bool(CFG.get("sd_restart")), "storage": t["storage_name"]}


def tape_cmd(b, handler):
    """Follow-up commands after the library exists: status, update slots, label barcodes, restart SD."""
    act, stor = str(b.get("action", "")), str(b.get("storage", "")).strip()
    if act == "devstatus":                 # is a tape loaded in this drive? (used to verify the drive index mapping)
        dev = str(b.get("device", "")).strip()
        if not DEV_RE.match(dev):
            raise ValueError("invalid device")
        if CFG["demo"]:
            for g in tape_demo_scan()["drives"]:
                for p in g["paths"]:
                    if dev in [p.get("nst")] + p["byid"] + p["bypath"]:
                        return {"ok": True, "loaded": bool(p.get("demo_loaded")), "output": "demo"}
            return {"ok": False, "error": "unknown demo device"}
        if not re.match(r"^/dev/n?st\d+[lma]?$", os.path.realpath(dev)):
            raise ValueError("not a tape device")
        if not shutil.which("mt"):
            return {"ok": False, "error": "mt is not installed (dnf install mt-st)"}
        rc, out = _run_t(["mt", "-f", dev, "status"], 30)
        return {"ok": rc == 0, "loaded": bool(re.search(r"\bONLINE\b", out)), "output": out.strip()[-600:], **({} if rc == 0 else {"error": out.strip()[-200:]})}
    if act == "restartsd":
        if CFG["demo"]:
            return {"ok": True, "output": "demo: storage daemon restarted"}
        if not CFG.get("sd_restart"):
            raise ValueError("no restart command configured (--sd-restart)")
        audit(handler, "tapelib restart storage daemon")
        rc, out = _run_t(shlex.split(CFG["sd_restart"]), 120)
        return {"ok": rc == 0, "output": out.strip()[-1500:] or ("exit code %d" % rc)}
    if not NAME_RE.match(stor):
        raise ValueError("invalid storage name")
    cmds = {"status": 'status storage="%s"', "slots": 'update slots storage="%s"', "inventory": 'update slots storage="%s" scan'}
    if act in cmds:
        c = cmds[act] % stor
    elif act == "label":
        pool = str(b.get("pool", "")).strip()
        if not NAME_RE.match(pool):
            raise ValueError("choose a pool")
        c = 'label storage="%s" pool="%s" barcodes yes' % (stor, pool)
    else:
        raise ValueError("unknown action")
    audit(handler, "tapelib %s %s" % (act, stor))
    if CFG["demo"]:
        return {"ok": True, "output": "demo: " + c + "\nDevice \"%s-drive0\" has 14 slots, 14 volumes found." % stor}
    p = _srun(shlex.split(CFG["bconsole"]), input=c + "\nquit\n", capture_output=True, text=True, timeout=600)
    out = (p.stdout or "").strip()
    return {"ok": not re.search(r"error|failed|not found|invalid", out, re.I), "output": out[-4000:]}


# ---------------------------------------------------------------- roles
RANK = {"none": 0, "viewer": 1, "operator": 2, "admin": 3}
ROUTE_ROLE = {"run": "operator", "cancel": "operator", "enable": "operator", "disable": "operator", "restore": "operator",
              "newjob": "admin", "dirreload": "admin", "cfgsave": "admin", "cfgnew": "admin", "cfgdelete": "admin", "volaction": "admin", "runjob": "operator", "toggle": "operator", "volbulk": "admin", "cfgrestore": "admin", "tapelib": "admin", "tapecmd": "admin"}


def role_of(handler):
    """admin / operator / viewer for the supplied X-Token; 'none' when reading needs a token and none matched."""
    tk = handler.headers.get("X-Token", "")
    for role, key in (("admin", "token"), ("operator", "operator_token"), ("viewer", "viewer_token")):
        if CFG.get(key) and tk and hmac.compare_digest(tk, CFG[key]):
            return role
    if not (CFG.get("token") or CFG.get("operator_token") or CFG.get("viewer_token")):
        return "admin"                       # no tokens configured: open (as before)
    return "none" if CFG.get("viewer_token") else "viewer"


# ---------------------------------------------------------------- volume actions
VOLSTATUS = ("Append", "Full", "Used", "Recycle", "Purged", "Error", "Archive", "Read-Only", "Disabled", "Cleaning")
VOL_ACTIONS = ("status", "pool", "retention", "maxbytes", "recycle", "enabled", "prune", "purge", "truncate", "delete", "label")
RET_RE = re.compile(r"^\d{1,6} ?(sec|secs|min|mins|hour|hours|day|days|week|weeks|month|months|year|years)$")
BYTES_RE = re.compile(r"^\d{1,9}( ?[kKmMgGtT][bB]?)?$")
DESTRUCTIVE = ("purge", "truncate", "delete")


def vol_plan(b):
    act, vol = str(b.get("action", "")), str(b.get("volume", "")).strip()
    val = str(b.get("value", "")).strip()
    if act not in VOL_ACTIONS:
        raise ValueError("unknown volume action")
    if not NAME_RE.match(vol) or '"' in vol:
        raise ValueError("invalid volume name")
    ex = cfg_names()
    q = lambda x: '"%s"' % x
    cmds = []
    if act == "status":
        if val not in VOLSTATUS:
            raise ValueError("invalid status")
        cmds = [f"update volume={q(vol)} volstatus={val}"]
    elif act == "pool":
        if val not in ex.get("Pool", ()):
            raise ValueError(f"pool '{val}' is not in the configuration")
        cmds = [f"update volume={q(vol)} pool={q(val)}"]
    elif act == "retention":
        if not RET_RE.match(val):
            raise ValueError("retention like '90 days' or '12 months'")
        cmds = [f"update volume={q(vol)} volretention={q(val)}"]
    elif act == "maxbytes":
        if not BYTES_RE.match(val):
            raise ValueError("max bytes like 50G, 500M or 0 (unlimited)")
        cmds = [f"update volume={q(vol)} maxvolbytes={val.replace(' ', '')}"]
    elif act in ("recycle", "enabled"):
        if val not in ("yes", "no"):
            raise ValueError("value must be yes or no")
        key = "recycle" if act == "recycle" else "enabled"
        cmds = [f"update volume={q(vol)} {key}={val}"]
    elif act == "prune":
        cmds = [f"prune volume={q(vol)} yes"]
    elif act == "purge":
        cmds = [f"purge volume={q(vol)} yes"]
    elif act == "truncate":
        if val not in ex.get("Storage", ()):
            raise ValueError(f"storage '{val}' is not in the configuration")
        cmds = [f"truncate volstatus=Purged volume={q(vol)} storage={q(val)} yes"]
    elif act == "delete":
        pool = str(b.get("pool", "")).strip()
        cmds = [f"delete volume={q(vol)}" + (f" pool={q(pool)}" if pool and NAME_RE.match(pool) and '"' not in pool else "") + " yes"]
    elif act == "label":
        pool, stor = str(b.get("pool", "")).strip(), val
        if pool not in ex.get("Pool", ()):
            raise ValueError(f"pool '{pool}' is not in the configuration")
        if stor not in ex.get("Storage", ()):
            raise ValueError(f"storage '{stor}' is not in the configuration")
        cmds = [f"label volume={q(vol)} pool={q(pool)} storage={q(stor)} yes"]
    return {"action": act, "volume": vol, "commands": cmds}


def vol_demo(plan, b):
    act, vol, val = plan["action"], plan["volume"], str(b.get("value", "")).strip()
    vs = D["volumes"]
    v = next((x for x in vs if x["volumename"] == vol), None)
    if act == "label":
        if v:
            raise ValueError("volume already exists")
        vs.append({"mediaid": max([x["mediaid"] for x in vs] + [0]) + 1, "volumename": vol, "pool": str(b.get("pool")),
                   "volstatus": "Append", "volbytes": 0, "volfiles": 0, "mediatype": "File", "volretention": 7776000,
                   "maxvolbytes": 0, "voljobs": 0, "volmounts": 0, "volerrors": 0, "recycle": 1, "slot": 0, "inchanger": 0,
                   "enabled": 1, "storage": val, "lastwritten": "", "firstwritten": "", "labeldate": time.strftime("%Y-%m-%d %H:%M:%S")})
        return "Label command: volume %s created (demo)" % vol
    if not v:
        raise ValueError("volume not found")
    if act == "status": v["volstatus"] = val
    elif act == "pool": v["pool"] = val
    elif act == "retention":
        n, _, u = val.partition(" ") if " " in val else (re.match(r"\d+", val).group(), "", re.sub(r"^\d+", "", val))
        v["volretention"] = int(n) * {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800, "y": 31536000}.get(u[:1], 86400) * (30 if u.startswith("month") else 1)
    elif act == "maxbytes":
        m = re.match(r"(\d+) ?([kKmMgGtT]?)", val)
        v["maxvolbytes"] = int(m.group(1)) * {"": 1, "k": 1024, "m": 2**20, "g": 2**30, "t": 2**40}[m.group(2).lower()]
    elif act == "recycle": v["recycle"] = 1 if val == "yes" else 0
    elif act == "enabled": v["enabled"] = 1 if val == "yes" else 0
    elif act == "prune":
        if v["volstatus"] in ("Full", "Used"): v["volstatus"] = "Purged"
    elif act == "purge": v.update(volstatus="Purged", voljobs=0, volfiles=0, volbytes=1)
    elif act == "truncate": v.update(volstatus="Purged", volbytes=0)
    elif act == "delete": vs.remove(v)
    return "(demo) %s done for %s" % (act, vol)


def vol_action(b, handler):
    if not edit_enabled():
        raise PermissionError("volume actions are disabled: start the server with --allow-edit and --token")
    plan = vol_plan(b)
    if b.get("dry"):
        return {"ok": True, "dry": True, "commands": plan["commands"]}
    if plan["action"] in DESTRUCTIVE and str(b.get("confirm", "")) != plan["volume"]:
        raise ValueError("type the volume name to confirm this action")
    if CFG["demo"]:
        out = vol_demo(plan, b)
        ok = True
    else:
        # plain mode (no .api json): the commands print human-readable text and need no prompt thanks to 'yes'
        p = _srun(shlex.split(CFG["bconsole"]), input="\n".join(plan["commands"]) + "\nquit\n",
                  capture_output=True, text=True, timeout=120)
        out = (p.stdout + p.stderr)[-20000:]
        low = out.lower()
        ok = not any(w in low for w in ("error", "failed", "not found", "invalid", "no volume", "is not", "illegal"))
        _CACHE.clear()
    audit(handler, f"volaction [{role_of(handler)}] {plan['commands'][0]} -> {'ok' if ok else 'FAILED'}")
    return {"ok": ok, "commands": plan["commands"], "output": out}


# ---------------------------------------------------------------- HTTP
class H(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path.startswith("/api/"):
            kind = path[5:]
            role = role_of(self)
            if kind != "info" and role == "none":
                return self._send(401, {"error": "access token required"})
            if kind == "bvfs":
                from urllib.parse import parse_qs
                q = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
                try:
                    jid = int(q.get("jobid", [""])[0])
                    pid = int(q.get("pathid", ["0"])[0] or 0)
                    return self._send(200, demo_bvfs(jid, pid) if CFG["demo"] else bvfs_browse(jid, pid))
                except Exception as e:
                    return self._send(500, {"error": str(e)})
            if kind == "volumepage":
                from urllib.parse import parse_qs
                q = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
                try:
                    return self._send(200, volumes_page(q))
                except Exception as e:
                    return self._send(500, {"error": str(e)})
            if kind == "volumesummary":
                try:
                    return self._send(200, volume_summary())
                except Exception as e:
                    return self._send(500, {"error": str(e)})
            if kind == "jobrange":
                from urllib.parse import parse_qs
                q = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
                try:
                    return self._send(200, job_range(q.get("days", ["7"])[0]))
                except Exception as e:
                    return self._send(500, {"error": str(e)})
            if kind.startswith("jobhist/"):
                try:
                    from urllib.parse import unquote
                    return self._send(200, job_history(unquote(kind[8:])))
                except Exception as e:
                    return self._send(500, {"error": str(e)})
            if kind.startswith("volume/"):
                try:
                    return self._send(200, volume_detail(kind[7:]))
                except Exception as e:
                    return self._send(500, {"error": str(e)})
            if kind in ("audit", "cfghistory", "cfghistfile") and RANK[role] < RANK["admin"]:
                return self._send(403, {"error": "admin token required"})
            if kind == "cfgstate":
                return self._send(200, cfg_state())
            if kind == "audit":
                return self._send(200, audit_rows())
            if kind == "cfghistory":
                try:
                    return self._send(200, cfg_history())
                except Exception as e:
                    return self._send(500, {"error": str(e)})
            if kind == "cfghistfile":
                from urllib.parse import parse_qs
                q = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
                try:
                    return self._send(200, cfg_history_file(q.get("file", [""])[0]))
                except Exception as e:
                    return self._send(400, {"error": str(e)})
            if kind == "archive":
                try:
                    return self._send(200, archive_jobs())
                except Exception as e:
                    return self._send(500, {"error": str(e)})
            if kind == "archivepools":
                try:
                    return self._send(200, archive_pools())
                except Exception as e:
                    return self._send(500, {"error": str(e)})
            if kind == "cfgfile":
                from urllib.parse import parse_qs
                if RANK[role] < RANK["admin"]:
                    return self._send(401 if role == "viewer" and CFG["token"] and not self.headers.get("X-Token") else 403, {"error": "admin token required"})
                q = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
                try:
                    return self._send(200, cfg_edit_get(q.get("type", [""])[0], q.get("name", [""])[0]))
                except PermissionError as e:
                    return self._send(403, {"error": str(e)})
                except Exception as e:
                    return self._send(400, {"error": str(e)})
            if kind == "restorejobs":
                try:
                    return self._send(200, [{"name": "RestoreFiles"}] if CFG["demo"] else restorejobs())
                except Exception as e:
                    return self._send(500, {"error": str(e)})
            if kind.startswith("config/"):
                k = kind[7:]
                if k not in CFG_TYPES:
                    return self._send(400, {"error": "unknown resource type"})
                try:
                    return self._send(200, demo_config(k) if CFG["demo"] else config_blocks(k))
                except Exception as e:
                    return self._send(500, {"error": str(e)})
            if kind.startswith("jobstatus/"):
                try:
                    jid = int(kind[10:])
                    return self._send(200, {"text": demo_jobstatus(jid) if CFG["demo"] else jobstatus_text(jid)})
                except Exception as e:
                    return self._send(500, {"error": str(e)})
            if kind.startswith("joblog/"):
                try:
                    jid = int(kind[7:])
                    return self._send(200, demo_joblog(jid) if CFG["demo"] else joblog(jid))
                except Exception as e:
                    return self._send(500, {"error": str(e)})
            if kind.startswith(("raw/", "rawtext/")) and not CFG["demo"] and RANK[role] < RANK["admin"]:
                return self._send(403, {"error": "admin token required"})
            if kind.startswith("rawtext/") and not CFG["demo"]:   # debug: plain-text bconsole output
                from urllib.parse import unquote
                c = unquote(kind[8:])
                if c not in ("status director", "status scheduler days=14") and not re.match(r"^status (jobid=\d+|storage=\"?[A-Za-z0-9_.\- ]+\"?)$", c):
                    return self._send(400, {"error": "command not allowed"})
                p = _srun(shlex.split(CFG["bconsole"]), input=c + "\nquit\n",
                                   capture_output=True, text=True, timeout=60)
                return self._send(200, p.stdout.encode(), "text/plain; charset=utf-8")
            if kind.startswith("raw/") and not CFG["demo"]:   # debug: /api/raw/list%20clients
                from urllib.parse import unquote
                c = unquote(kind[4:])
                if not re.match(r"^(list|llist|\.[a-z_]+|status|show) ?[A-Za-z0-9_=. ,]*$", c):
                    return self._send(400, {"error": "command not allowed"})
                try:
                    return self._send(200, bconsole([c]))
                except Exception as e:
                    return self._send(500, {"error": str(e)})
            if kind == "tapescan":
                if RANK[role] < RANK["admin"]:
                    return self._send(403, {"error": "admin token required"})
                try:
                    return self._send(200, tape_scan())
                except Exception as e:
                    return self._send(500, {"error": str(e)})
            if kind == "info":
                return self._send(200, {"demo": CFG["demo"], "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                                        "version": VERSION, **dir_version(), "name": APP_NAME, "restore": CFG["demo"] or CFG["allow_restore"], "config": CFG["demo"] or CFG["allow_config"], "edit": edit_enabled(), "token": bool(CFG["token"]), "role": role,
                                        "login": bool(CFG["token"] or CFG["operator_token"] or CFG["viewer_token"]),
                                        "notify": bool(CFG.get("notify_webhook") or CFG.get("notify_mail"))})
            try:
                data = demo(kind) if CFG["demo"] else live(kind)
                return self._send(200, data)
            except Exception as e:
                return self._send(500, {"error": str(e)})
        f = "index.html" if path == "/" else path.lstrip("/")
        fp = os.path.normpath(os.path.join(STATIC, f))
        if not fp.startswith(STATIC) or not os.path.isfile(fp):
            return self._send(404, {"error": "not found"})
        ct = {"html": "text/html", "js": "text/javascript", "css": "text/css"}.get(fp.rsplit(".", 1)[-1], "application/octet-stream")
        self._send(200, open(fp, "rb").read(), ct + "; charset=utf-8")

    def do_POST(self):
        m = re.match(r"^/api/(run|cancel|enable|disable|restore|newjob|cfgsave|cfgnew|cfgdelete|volaction|runjob|cfgrestore|toggle|volbulk|tapelib|tapecmd|dirreload)$", self.path)
        if not m:
            return self._send(404, {"error": "not found"})
        role = role_of(self)
        need = ROUTE_ROLE[m.group(1)]
        if RANK[role] < RANK[need]:
            if not self.headers.get("X-Token"):
                return self._send(401, {"error": "access token required"})
            audit(self, f"DENIED {m.group(1)} [{role}] needs {need}")
            return self._send(403, {"error": f"the {role} role may not do this ({need} required)"})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or "{}")
            if m.group(1) == "dirreload":
                return self._send(200, dir_reload(self))
            if m.group(1) == "tapelib":
                return self._send(200, tape_plan(body) if body.get("dry") else tape_apply(body, self))
            if m.group(1) == "tapecmd":
                return self._send(200, tape_cmd(body, self))
            if m.group(1) == "toggle":
                return self._send(200, toggle_run(body, self))
            if m.group(1) == "volbulk":
                return self._send(200, vol_bulk(body, self))
            if m.group(1) == "runjob":
                return self._send(200, run_job(body, self))
            if m.group(1) == "cfgrestore":
                return self._send(200, cfg_restore(body, self))
            if m.group(1) == "volaction":
                return self._send(200, vol_action(body, self))
            if m.group(1) == "restore":
                return self._send(200, restore_run(body, self))
            if m.group(1) == "cfgdelete":
                return self._send(200, cfg_delete(body, self))
            if m.group(1) == "cfgnew":
                return self._send(200, cfg_create(body, self))
            if m.group(1) == "cfgsave":
                return self._send(200, cfg_edit_save(body, self))
            if m.group(1) == "newjob":
                return self._send(200, job_create(body, self))
            arg = str(body.get("arg", ""))
            if not SAFE.match(arg):
                return self._send(400, {"error": "invalid argument"})
            audit(self, f"{m.group(1)} [{role}] {arg}")
            fn = demo_action if CFG["demo"] else live_action
            self._send(200, fn(m.group(1), arg))
        except PermissionError as e:
            self._send(403, {"error": str(e)})
        except (ValueError, TypeError) as e:
            self._send(400, {"error": str(e)})
        except Exception as e:
            self._send(500, {"error": str(e)})

    def log_message(self, *a):
        pass


def cred(name):
    """Secret from a systemd credential (LoadCredential= / LoadCredentialEncrypted=), or None."""
    d = os.environ.get("CREDENTIALS_DIRECTORY")
    if d:
        try:
            return open(os.path.join(d, name), encoding="utf-8").read().strip() or None
        except OSError:
            pass
    return None


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--bconsole", default="bconsole")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--allow-restore", action="store_true", help="enable the restore wizard to start restore jobs (writes files on clients!)")
    ap.add_argument("--allow-config", action="store_true", help="enable the new-job wizard (runs 'configure add job' on the director, which writes a file into its configuration directory)")
    ap.add_argument("--version", action="version", version=f"{APP_NAME} {VERSION}")
    ap.add_argument("--allow-edit", action="store_true", help="allow editing existing resources in the config files (needs --token; the server user must be able to write them)")
    ap.add_argument("--config-dir", default="/etc/bareos/bareos-dir.d", help="director configuration directory used by the editor")
    ap.add_argument("--dir-test", default="bareos-dir -t", help="command that syntax-checks the director configuration")
    ap.add_argument("--token", default=os.environ.get("BAREOS_GUI_TOKEN") or cred("admin-token"), help="require this token (X-Token header) for all actions; or set BAREOS_GUI_TOKEN")
    ap.add_argument("--operator-token", default=os.environ.get("BAREOS_GUI_OPERATOR_TOKEN") or cred("operator-token"), help="token for the operator role (run/cancel/enable/disable/restore); or BAREOS_GUI_OPERATOR_TOKEN")
    ap.add_argument("--viewer-token", default=os.environ.get("BAREOS_GUI_VIEWER_TOKEN") or cred("viewer-token"), help="token for the read-only role; when set, reading also needs a token; or BAREOS_GUI_VIEWER_TOKEN")
    ap.add_argument("--notify-webhook", default=os.environ.get("BAREOS_GUI_NOTIFY_WEBHOOK"), help="POST a JSON message ({\"text\": ...}, Slack/Mattermost compatible) to this URL when a job fails")
    ap.add_argument("--notify-mail", default=os.environ.get("BAREOS_GUI_NOTIFY_MAIL"), help="e-mail address that gets a message when a job fails (SMTP on --smtp-host, port 25)")
    ap.add_argument("--smtp-host", default="localhost")
    ap.add_argument("--mail-from", default="bareosmanager@localhost")
    ap.add_argument("--notify-interval", type=int, default=60, help="seconds between checks for failed jobs (default 60)")
    ap.add_argument("--sd-config-dir", default="/etc/bareos/bareos-sd.d", help="storage daemon configuration directory (tape library wizard)")
    ap.add_argument("--sd-test", default="bareos-sd -t", help="command that syntax-checks the storage daemon configuration")
    ap.add_argument("--sd-restart", default=None, help="command that restarts the storage daemon, e.g. 'sudo systemctl restart bareos-sd' (optional)")
    ap.add_argument("--audit-file", default=os.environ.get("BAREOS_GUI_AUDIT_FILE"), help="also append the audit log to this file (kept across restarts; shown in the Audit log view)")
    a = ap.parse_args()
    CFG.update(demo=a.demo, bconsole=a.bconsole, allow_restore=a.allow_restore, allow_config=a.allow_config, allow_edit=a.allow_edit, config_dir=a.config_dir, dir_test=a.dir_test, sd_config_dir=a.sd_config_dir, sd_test=a.sd_test, sd_restart=a.sd_restart, token=a.token, operator_token=a.operator_token, viewer_token=a.viewer_token, audit_file=a.audit_file, notify_webhook=a.notify_webhook, notify_mail=a.notify_mail, smtp_host=a.smtp_host, mail_from=a.mail_from, notify_interval=a.notify_interval)
    audit_load()
    if a.demo:
        build_demo()
        build_demo_fs()
    print(f"{APP_NAME} {VERSION} on http://{a.host}:{a.port}  ({'demo' if a.demo else 'live'})")
    if a.notify_webhook or a.notify_mail:
        threading.Thread(target=notify_loop, daemon=True).start()
    ThreadingHTTPServer((a.host, a.port), H).serve_forever()
