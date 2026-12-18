#!/usr/bin/env python3
"""Smoke test: starts the server in demo mode with all three tokens and checks roles."""
import json, subprocess, sys, time, urllib.request, urllib.error, os
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = 8197
T = {"admin": "a-tok", "operator": "o-tok", "viewer": "v-tok"}

def call(path, tok=None):
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}")
    if tok: req.add_header("X-Token", tok)
    try:
        with urllib.request.urlopen(req, timeout=10) as r: return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e: return e.code, None

p = subprocess.Popen([sys.executable, os.path.join(ROOT, "server.py"), "--demo", "--port", str(PORT),
    "--token", T["admin"], "--operator-token", T["operator"], "--viewer-token", T["viewer"]],
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
fails = []
def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    if not ok: fails.append(name)
try:
    for _ in range(50):
        try: call("/api/info"); break
        except Exception: time.sleep(0.2)
    check("anonymous read is rejected", call("/api/jobs")[0] == 401)
    for role, tok in T.items():
        s, info = call("/api/info", tok)
        check(f"{role}: /api/info role", s == 200 and info.get("role") == role)
        check(f"{role}: /api/jobs", call("/api/jobs", tok)[0] == 200)
    check("viewer: /api/archive", call("/api/archive", T["viewer"])[0] == 200)
    check("viewer cannot scan tapes", call("/api/tapescan", T["viewer"])[0] == 403)
    s, sc = call("/api/tapescan", T["admin"])
    check("admin tape scan (demo)", s == 200 and sc["changers"] and sc["drives"] and sc["fc"] and len(sc["changers"][0]["paths"]) == 2)
    check("viewer cannot read audit log", call("/api/audit", T["viewer"])[0] == 403)
    check("admin reads audit log", call("/api/audit", T["admin"])[0] == 200)
finally:
    p.terminate()
sys.exit(1 if fails else 0)
