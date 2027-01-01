#!/usr/bin/env python3
"""M93 slice 2 driver: real corrupt host-sample merge evidence.

Every case is a real separate CLI process
(bin/guardian_host_sample.py merge --from ... --into ...) over
observations JSON files written to disk. Stdout is parsed with a
strict JSON parser (NaN/Infinity rejected); refused merges must
leave the target byte-identical and exit 2 with no traceback.
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLI = [sys.executable, str(ROOT / "bin" / "guardian_host_sample.py")]
VALID_SRC = json.dumps({"observations": [
    {"kind": "resource", "id": "h1", "ts": 2000, "mem_pct": 50}]})
VALID_TGT = json.dumps({"observations": [
    {"kind": "lane", "id": "a", "ts": 1000, "status": "idle"}]})


def strict(text):
    def reject(token):
        raise ValueError(token)
    return json.loads(text, parse_constant=reject)


def run_merge(src_text, tgt_text):
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "src.json")
        tgt = os.path.join(tmp, "tgt.json")
        if src_text is not None:
            Path(src).write_text(src_text, encoding="utf-8")
        if tgt_text is not None:
            Path(tgt).write_text(tgt_text, encoding="utf-8")
        proc = subprocess.run(CLI + ["merge", "--from", src,
                                     "--into", tgt],
                              capture_output=True, text=True, timeout=30)
        after = Path(tgt).read_text(encoding="utf-8") \
            if os.path.exists(tgt) else None
        return proc, after


def refused(src, tgt):
    proc, after = run_merge(src, tgt)
    ok = proc.returncode == 2 and after == tgt \
        and "Traceback" not in proc.stderr
    try:
        ok = ok and "error" in strict(proc.stdout)
    except ValueError:
        ok = False
    return ok, "exit %d, target untouched" % proc.returncode


def accepted(src, tgt, check):
    proc, after = run_merge(src, tgt)
    if proc.returncode != 0:
        return False, "exit %d: %s" % (proc.returncode, proc.stdout)
    try:
        payload = strict(after)
        strict(proc.stdout)
    except ValueError as error:
        return False, "non-strict JSON: %s" % error
    return check(payload), "exit 0, %d observations" % len(
        payload["observations"])


CASES = [
    ("duplicate keys in target", lambda: refused(
        VALID_SRC,
        '{"observations":[{"kind":"lane","id":"a","ts":1000}],'
        '"observations":[]}')),
    ("duplicate keys in source", lambda: refused(
        '{"observations":[],"observations":'
        '[{"kind":"resource","id":"h1","ts":2000}]}', VALID_TGT)),
    ("NaN ts in target", lambda: refused(
        VALID_SRC,
        '{"observations":[{"kind":"lane","id":"a","ts":NaN}]}')),
    ("NaN metric in source", lambda: refused(
        '{"observations":[{"kind":"resource","id":"h1","ts":2000,'
        '"mem_pct":NaN}]}', VALID_TGT)),
    ("Infinity ts in source", lambda: refused(
        '{"observations":[{"kind":"resource","id":"h1",'
        '"ts":Infinity}]}', VALID_TGT)),
    ("missing merge source", lambda: refused(None, VALID_TGT)),
    ("bool ts in target", lambda: refused(
        VALID_SRC, json.dumps({"observations": [
            {"kind": "lane", "id": "a", "ts": True}]}))),
    ("unparsable ts in target", lambda: refused(
        VALID_SRC, json.dumps({"observations": [
            {"kind": "lane", "id": "a", "ts": "soon"}]}))),
    ("list kind / dict id in source", lambda: refused(
        json.dumps({"observations": [
            {"kind": ["lane"], "id": {"x": 1}, "ts": 2000}]}),
        VALID_TGT)),
    ("numeric id in source", lambda: refused(
        json.dumps({"observations": [
            {"kind": "lane", "id": 42, "ts": 2000}]}), VALID_TGT)),
    ("junk non-dict entries in source", lambda: refused(
        json.dumps({"observations": [None, 42, "junk"]}), VALID_TGT)),
    ("string metric in source", lambda: refused(
        json.dumps({"observations": [
            {"kind": "resource", "id": "h1", "ts": 2000,
             "mem_pct": "99"}]}), VALID_TGT)),
    ("negative metric in source", lambda: refused(
        json.dumps({"observations": [
            {"kind": "resource", "id": "h1", "ts": 2000,
             "mem_pct": -1}]}), VALID_TGT)),
    ("observations not a list in target", lambda: refused(
        VALID_SRC, '{"observations":"lane:a"}')),
    ("malformed JSON target", lambda: refused(
        VALID_SRC, '{"observations":[')),
    ("valid merge control", lambda: accepted(
        VALID_SRC, VALID_TGT,
        lambda p: {(o["kind"], o["id"]) for o in p["observations"]}
        == {("lane", "a"), ("resource", "h1")})),
    ("missing target bootstraps", lambda: accepted(
        VALID_SRC, None, lambda p: len(p["observations"]) == 1)),
    ("extra top-level target keys preserved", lambda: accepted(
        VALID_SRC,
        json.dumps(dict(json.loads(VALID_TGT),
                        generated_at=123, complete=True)),
        lambda p: p.get("generated_at") == 123
        and p.get("complete") is True
        and len(p["observations"]) == 2)),
    ("string-ts fresh not displaced by stale", lambda: accepted(
        json.dumps({"observations": [
            {"kind": "lane", "id": "a", "ts": 1000,
             "status": "idle"}]}),
        json.dumps({"observations": [
            {"kind": "lane", "id": "a", "ts": "9999999999",
             "status": "running"}]}),
        lambda p: len(p["observations"]) == 1
        and p["observations"][0]["status"] == "running")),
    ("ISO-ts fresh not displaced by stale", lambda: accepted(
        json.dumps({"observations": [
            {"kind": "lane", "id": "a", "ts": 1000,
             "status": "idle"}]}),
        json.dumps({"observations": [
            {"kind": "lane", "id": "a",
             "ts": "2999-01-01T00:00:00Z", "status": "running"}]}),
        lambda p: p["observations"][0]["status"] == "running")),
    ("keyless + unknown-kind entries preserved", lambda: accepted(
        VALID_SRC,
        json.dumps({"observations": [
            {"note": "operator annotation"},
            {"kind": "future-kind", "id": "x", "ts": 1000}]}),
        lambda p: len(p["observations"]) == 3)),
]


def main():
    passed = 0
    for index, (name, case) in enumerate(CASES, 1):
        ok, observed = case()
        passed += ok
        print("%2d. %-42s %s  %s" % (index, name,
                                     "PASS" if ok else "FAIL",
                                     observed))
    print("%d/%d PASS" % (passed, len(CASES)))
    return 0 if passed == len(CASES) else 1


if __name__ == "__main__":
    sys.exit(main())
