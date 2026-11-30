#!/usr/bin/env python3
"""End-to-end tests for the Daily ledger API. Starts the server on a temp data folder.
Run:  python3 sync-tool/tests/test_ledger_api.py   (needs requirements.txt installed)"""
import json, os, subprocess, sys, time, urllib.request, urllib.error, tempfile, shutil
from pathlib import Path
SRV = Path(__file__).resolve().parent.parent; PY = sys.executable
data = Path(tempfile.mkdtemp(prefix="cp-ledger-"))
port = 19000 + os.getpid() % 1000
env = dict(os.environ, PYTHONUNBUFFERED="1", CARDPAY_DATA_DIR=str(data), CARDPAY_PORT=str(port), CARDPAY_SETUP_CODE="s", CARDPAY_SECRET_KEY="k")
proc = subprocess.Popen([PY, str(SRV / "sync_server.py")], cwd=SRV, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
B = f"http://127.0.0.1:{port}"
for _ in range(50):
    try: urllib.request.urlopen(B + "/api/ping", timeout=1); break
    except Exception: time.sleep(0.2)
fails = []
def check(n, c):
    print(("PASS " if c else "FAIL ") + n); c or fails.append(n)
class C:
    def __init__(s): s.cookie = None
    def call(s, m, p, body=None):
        h = {"X-CardPay": "1", "Content-Type": "application/json"}
        if s.cookie: h["Cookie"] = s.cookie
        req = urllib.request.Request(B + p, data=json.dumps(body).encode() if body is not None else (b"{}" if m == "POST" else None), method=m, headers=h)
        try: r = urllib.request.urlopen(req, timeout=10); st, raw, hd = r.status, r.read(), r.headers
        except urllib.error.HTTPError as e: st, raw, hd = e.code, e.read(), e.headers
        sc = hd.get("Set-Cookie")
        if sc: s.cookie = sc.split(";")[0]
        try: return st, json.loads(raw)
        except Exception: return st, {}
own, mem, view, anon = C(), C(), C(), C()
own.call("POST", "/api/setup", {"code": "s", "username": "own", "displayName": "Owner", "password": "password123"})
inv = own.call("POST", "/api/invites", {"role": "member"})[1]["url"].split("#invite=")[1]
mem.call("POST", "/api/invite/accept", {"token": inv, "username": "mem", "displayName": "Mem", "password": "password123"})
inv = own.call("POST", "/api/invites", {"role": "viewer"})[1]["url"].split("#invite=")[1]
view.call("POST", "/api/invite/accept", {"token": inv, "username": "viewer1", "displayName": "View", "password": "password123"})

st, b = anon.call("GET", "/api/ledger/changes"); check("anon changes 401", st == 401)
st, b = view.call("GET", "/api/categories"); check("10 default categories, TH+EN", st == 200 and len(b["categories"]) == 10 and b["categories"][0]["nameTh"] == "อาหาร")
st, b = view.call("GET", "/api/household"); check("household names visible to viewer", st == 200 and [m["displayName"] for m in b["members"]] == ["Owner", "Mem", "View"])
e1 = {"id": "entry-0001-aaaa", "amount": 120.5, "day": "2026-11-30", "time": "12:30", "merchant": "Noodle shop", "categoryId": "food", "method": "cash", "spenderId": 2, "shared": True, "note": "lunch"}
st, b = mem.call("POST", "/api/ledger/upsert", {"entries": [e1]}); check("member adds entry", st == 200 and b["saved"] == ["entry-0001-aaaa"])
st, b = mem.call("POST", "/api/ledger/upsert", {"entries": [e1]}); check("same offline add sent twice = idempotent", b["saved"] == ["entry-0001-aaaa"])
st, b = own.call("GET", "/api/ledger/changes?since=0"); check("exactly one row stored", len(b["entries"]) == 1 and b["entries"][0]["createdBy"] == 2 and b["entries"][0]["amount"] == 120.5)
since = b["now"]
st, b = view.call("POST", "/api/ledger/upsert", {"entries": [dict(e1, id="entry-view-0001")]}); check("viewer cannot add 403", st == 403)
e2 = dict(e1, id="entry-0002-bbbb", amount=60, spenderId=1, merchant="Owner taxi", categoryId="transport")
own.call("POST", "/api/ledger/upsert", {"entries": [e2]})
st, b = mem.call("POST", "/api/ledger/upsert", {"entries": [dict(e2, amount=1)]}); check("member cannot edit owner's entry", b["saved"] == [] and "own entries" in b["errors"][0]["error"])
st, b = own.call("POST", "/api/ledger/upsert", {"entries": [dict(e1, amount=150)]}); check("owner can edit member's entry", b["saved"] == ["entry-0001-aaaa"])
st, b = own.call("GET", f"/api/ledger/changes?since={since}"); ids = {e["id"]: e for e in b["entries"]}
check("incremental sync returns only changed rows", set(ids) == {"entry-0001-aaaa", "entry-0002-bbbb"} and ids["entry-0001-aaaa"]["amount"] == 150 and ids["entry-0001-aaaa"]["createdBy"] == 2)
since = b["now"]
st, b = mem.call("POST", "/api/ledger/delete", {"ids": ["entry-0002-bbbb"]}); check("member cannot delete owner's entry", b["deleted"] == [] and b["errors"])
st, b = mem.call("POST", "/api/ledger/delete", {"ids": ["entry-0001-aaaa", "never-synced-123"]}); check("member deletes own; unknown id treated as done", b["deleted"] == ["entry-0001-aaaa", "never-synced-123"])
st, b = view.call("GET", f"/api/ledger/changes?since={since}"); check("deletion syncs as tombstone", len(b["entries"]) == 1 and b["entries"][0]["deleted"] is True)
bad = [dict(e1, id="x1"), dict(e1, id="entry-bad-0001", amount=-5), dict(e1, id="entry-bad-0002", day="30/11/2026"), dict(e1, id="entry-bad-0003", method="crypto"), dict(e1, id="entry-bad-0004", spenderId=99), dict(e1, id="entry-bad-0005", time="25:00")]
st, b = own.call("POST", "/api/ledger/upsert", {"entries": bad}); check("6 invalid entries rejected with reasons", b["saved"] == [] and len(b["errors"]) == 6)
st, b = own.call("POST", "/api/ledger/upsert", {"entries": [dict(e1, id="entry-cat-0001", categoryId="nope")]}); st2, b2 = own.call("GET", "/api/ledger/changes?since=0")
check("unknown category falls back to other", [e for e in b2["entries"] if e["id"] == "entry-cat-0001"][0]["categoryId"] == "other")
st, b = mem.call("POST", "/api/categories", {"id": "pets", "nameTh": "สัตว์เลี้ยง", "nameEn": "Pets", "icon": "🐶", "sort": 95}); check("member cannot edit categories", st == 403)
st, b = own.call("POST", "/api/categories", {"id": "pets", "nameTh": "สัตว์เลี้ยง", "nameEn": "Pets", "icon": "🐶", "sort": 95}); check("owner adds category", st == 200 and any(c["id"] == "pets" for c in b["categories"]))
st, b = own.call("POST", "/api/categories", {"id": "kids", "nameTh": "ลูก", "nameEn": "Kids", "icon": "🧸", "sort": 60, "hidden": True}); check("owner hides category", [c for c in b["categories"] if c["id"] == "kids"][0]["hidden"] is True)
st, b = own.call("POST", "/api/ledger/upsert", {"entries": [dict(e1, id="entry-cp-0001", amount=5000, isCardPayment=True, method="transfer")]}); check("card-payment flag stored", b["saved"] == ["entry-cp-0001"])
proc.terminate(); out = proc.communicate(timeout=5)[0]
check("schema v2 migration ran", "schema migrated to v2" in out)
shutil.rmtree(data)
print("\nFAILURES:", len(fails), fails)
sys.exit(1 if fails else 0)
