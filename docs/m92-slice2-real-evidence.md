# M92 slice 2 — real corrupt-inventory fail-loud evidence

Guardian stage 51 (epic #568, slice 2 #570). Run against merged
main `7955458` (slice 1 PR #571) via `docs/m92-slice2-driver.py`.
Every case is a real separate CLI process
(`bin/guardian_inventory.py prune|diff|merge|discover ...`) over
inventory/observations JSON files written to disk; stdout is parsed
with a strict JSON parser (NaN/Infinity tokens rejected) in the
driver. Corrupt-inventory cases also assert the observations target
is byte-identical after the refused run. Result: **17/17 PASS**.

| # | Case | Observed |
|---|------|----------|
| 1 | `"complete": "false"` prune | exit 2, target untouched (was: placeholder deleted) |
| 2 | `"complete": 1` prune | exit 2, untouched (was: deleted) |
| 3 | `"subjects": {"lane:a": 1}` prune | exit 2, untouched (was: zero subjects, deleted) |
| 4 | `"subjects": "lane:a"` prune | exit 2, untouched (was: deleted) |
| 5 | subject kind/id mismatch | exit 2, untouched (was: silently merged) |
| 6 | subject `health: "healthy"` | exit 2, untouched (was: ignored) |
| 7 | duplicate subject entries | exit 2, untouched (was: last-wins) |
| 8 | complete + source report `status: "error"` | exit 2, untouched (was: deleted) |
| 9 | complete + `subjects_truncated: true` | exit 2, untouched (was: deleted) |
| 10 | duplicate JSON keys (`complete` false→true) | exit 2, untouched (was: last-wins, deleted) |
| 11 | `NaN` `generated_at` | exit 2, untouched (was: accepted, deleted) |
| 12 | diff with corrupt curr (`complete: "false"`) | exit 2 (was: `removals_trusted: true`) |
| 13 | placeholder + `timestamp`/`status` evidence | exit 0, kept verbatim, reported orphaned (was: pruned) |
| 14 | `discover --now nan` | exit 2, strict-JSON error out (was: `generated_at: NaN`) |
| 15 | discover → merge control, re-merge | exit 0, exact placeholder, byte-identical idempotent |
| 16 | incomplete inventory prune | exit 2 refused, placeholder kept (preserved) |
| 17 | valid complete empty inventory prune | exit 0, exact placeholder pruned (preserved) |

Probe background: on pre-fix main `2833f7e`, a 24-case CLI probe
showed the fail-open deletions and invalid-JSON output above; the
same probe is clean after slice 1. Regression suite:
`tests/test_guardian_inventory_corruption.py` (21 cases).
