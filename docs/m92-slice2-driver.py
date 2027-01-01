#!/usr/bin/env python3
"""M92 slice 2 driver (#570): real CLI corrupt-inventory evidence.

Every case is a real separate ``bin/guardian_inventory.py`` process
over JSON files on disk; stdout is parsed with a strict JSON parser
(NaN/Infinity tokens rejected). Corrupt inventories must be refused
exit 2 with the observations target byte-identical; valid controls
round-trip. Exit 0 iff all cases pass.
"""
import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(ROOT, "bin", "guardian_inventory.py")
SCHEMA = "guardian-inventory/1"
PH = {"kind": "lane", "id": "a", "placeholder": True,
      "source": "guardian-inventory"}
RESULTS = []


def strict_loads(text):
    def constant(name):
        raise ValueError(name)
    return json.loads(text, parse_constant=constant)


def check(name, ok, detail=""):
    RESULTS.append((name, ok))
    print("%s %s %s" % ("PASS" if ok else "FAIL", name, detail))


def run(*args):
    proc = subprocess.run([sys.executable, BIN] + list(args),
                          capture_output=True, text=True)
    return proc.returncode, proc.stdout


def write(directory, name, obj):
    path = os.path.join(directory, name)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(obj if isinstance(obj, str) else json.dumps(obj))
    return path


def main():
    with tempfile.TemporaryDirectory() as d:
        def obs(entries=None):
            return write(d, "obs.json",
                         {"observations": entries or [dict(PH)]})

        def inv(**kw):
            data = {"schema": SCHEMA, "complete": True, "subjects": []}
            data.update(kw)
            return write(d, "inv.json", data)

        def prune_refused(name, inv_path):
            target = obs()
            before = open(target, "rb").read()
            rc, out = run("prune", "--inventory", inv_path,
                          "--into", target)
            check(name, rc == 2
                  and open(target, "rb").read() == before
                  and strict_loads(out)["status"] == "error",
                  "rc=%d" % rc)

        prune_refused("complete string 'false'", inv(complete="false"))
        prune_refused("complete int 1", inv(complete=1))
        prune_refused("subjects dict", inv(subjects={"lane:a": 1}))
        prune_refused("subjects string", inv(subjects="lane:a"))
        prune_refused("kind/id mismatch", inv(subjects=[
            {"subject": "lane:a", "kind": "provider", "id": "zzz"}]))
        prune_refused("health healthy", inv(subjects=[
            {"subject": "lane:a", "kind": "lane", "id": "a",
             "health": "healthy"}]))
        prune_refused("duplicate subject", inv(subjects=[
            {"subject": "lane:a"}, {"subject": "lane:a"}]))
        prune_refused("complete but source error", inv(sources=[
            {"label": "lanes", "type": "lanes", "status": "error",
             "entries": 0, "skipped": 0}]))
        prune_refused("complete but truncated",
                      inv(subjects_truncated=True))
        prune_refused("duplicate JSON keys", write(
            d, "inv.json",
            '{"schema": "%s", "complete": false, "complete": true,'
            ' "subjects": []}' % SCHEMA))
        prune_refused("NaN generated_at", write(
            d, "inv.json",
            '{"schema": "%s", "complete": true, "generated_at": NaN,'
            ' "subjects": []}' % SCHEMA))

        # diff must not trust removals from a corrupt curr.
        prev = write(d, "p.json", {"schema": SCHEMA, "complete": True,
                                   "subjects": [{"subject": "lane:a"}]})
        curr = write(d, "c.json", {"schema": SCHEMA,
                                   "complete": "false", "subjects": []})
        rc, _ = run("diff", "--prev", prev, "--curr", curr)
        check("diff corrupt curr refused", rc == 2, "rc=%d" % rc)

        # Placeholder carrying evidence is never pruned.
        entry = dict(PH, timestamp=1700000000, status="ok")
        target = obs([entry])
        rc, out = run("prune", "--inventory", inv(), "--into", target)
        kept = json.load(open(target))["observations"]
        check("evidence placeholder kept", rc == 0 and kept == [entry]
              and "lane:a" in strict_loads(out)["orphaned_real_subjects"])

        # --now nan rejected, no invalid JSON out.
        rc, out = run("discover", "--subject", "lane:a", "--now", "nan")
        check("--now nan exit 2 strict out",
              rc == 2 and strict_loads(out)["status"] == "error")

        # Controls: discover -> merge -> prune round-trip, idempotent.
        lanes = write(d, "lanes.json", {"lanes": [{"name": "a"}]})
        inv_path = os.path.join(d, "inv.json")
        rc, _ = run("discover", "--lanes", lanes, "--out", inv_path)
        target = obs([])
        rc2, _ = run("merge", "--inventory", inv_path, "--into", target)
        merged = json.load(open(target))["observations"]
        before = open(target, "rb").read()
        rc3, _ = run("merge", "--inventory", inv_path, "--into", target)
        check("discover/merge control + idempotent",
              rc == rc2 == rc3 == 0 and merged == [PH]
              and open(target, "rb").read() == before)

        # Incomplete inventory: merge ok, prune refused, nothing lost.
        rc, _ = run("prune", "--inventory", inv(complete=False),
                    "--into", target)
        check("incomplete prune refused",
              rc == 2
              and json.load(open(target))["observations"] == [PH])

        # Valid complete empty inventory prunes the exact placeholder.
        rc, out = run("prune", "--inventory", inv(), "--into", target)
        check("valid complete prune",
              rc == 0
              and json.load(open(target))["observations"] == []
              and strict_loads(out)["placeholders_pruned"] == 1)

    passed = sum(1 for _, ok in RESULTS if ok)
    print("%d/%d PASS" % (passed, len(RESULTS)))
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
