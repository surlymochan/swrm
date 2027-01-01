# M93 slice 2 — real corrupt host-sample merge evidence

Guardian stage 52 (epic #573, slice 2 #576). Run against merged
main `1616fe9` (slice 1 PR #575) via `docs/m93-slice2-driver.py`.
Every case is a real separate CLI process
(`bin/guardian_host_sample.py merge --from ... --into ...`) over
observations JSON files written to disk; stdout is parsed with a
strict JSON parser (NaN/Infinity tokens rejected) in the driver.
Refused cases also assert the target file is byte-identical after
the run and no traceback is printed. Result: **21/21 PASS**.

| # | Case | Observed |
|---|------|----------|
| 1 | duplicate keys in target | exit 2, target untouched (was: first list dropped, exit 0) |
| 2 | duplicate keys in source | exit 2, untouched (was: last-wins, exit 0) |
| 3 | `NaN` ts in target | exit 2, untouched (was: rewritten as invalid JSON) |
| 4 | `NaN` metric in source | exit 2, untouched (was: invalid JSON written) |
| 5 | `Infinity` ts in source | exit 2, untouched (was: accepted) |
| 6 | missing merge source | exit 2, untouched (was: silently merged nothing) |
| 7 | bool ts in target | exit 2, untouched (was: compared as 0, displaced) |
| 8 | unparsable ts in target | exit 2, untouched (was: compared as 0) |
| 9 | list kind / dict id in source | exit 2, untouched (was: garbage key) |
| 10 | numeric id in source | exit 2, untouched (was: accepted) |
| 11 | junk non-dict entries in source | exit 2, untouched (was: merged verbatim) |
| 12 | string metric in source | exit 2, untouched (was: merged verbatim) |
| 13 | negative metric in source | exit 2, untouched (was: merged verbatim) |
| 14 | `observations` not a list in target | exit 2, untouched (was: traceback exit 1) |
| 15 | malformed JSON target | exit 2, untouched (was: traceback exit 1) |
| 16 | valid merge control | exit 0, both subjects kept (preserved) |
| 17 | missing target | exit 0, bootstrapped (preserved) |
| 18 | extra top-level target keys | exit 0, keys preserved (was: dropped) |
| 19 | string-ts fresh vs stale incoming | exit 0, fresh kept (was: displaced) |
| 20 | ISO-ts fresh vs stale incoming | exit 0, fresh kept (was: displaced) |
| 21 | keyless + unknown-kind entries | exit 0, preserved verbatim (preserved) |

Probe background: on pre-fix main `242c033`, a real-CLI probe
showed the fail-open merges and invalid-JSON rewrites above; the
same cases are clean after slice 1. Regression suite:
`tests/test_guardian_host_sample_corruption.py` (24 cases).
