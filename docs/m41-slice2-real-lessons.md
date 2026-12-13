# M41 slice 2: real lessons enabled, real dispatch evidence

M40 proved the recall loop reads back correctly, but its acceptance run found
the real knowledge repo (`~/work/agent-knowledge`) had no `lessons/`
directory at all: the injection side of the learning loop had never been
enabled, and the empty injection was silent. Slice 1 (#313) made the empty
case diagnosable in `lessons preview`. This slice enables it for real.

## What changed (outside this repo)

Four reviewed lessons now live in `~/work/agent-knowledge/lessons/`, one per
card type, each distilled from a documented incident and carrying its
provenance in a `source` field and a header comment:

| id | card type | rule (short) | provenance |
|---|---|---|---|
| L-0001 | fix | GitHub search created-date filters undercount totals; verify totals unfiltered | measured 2026-11-12 |
| L-0002 | review-fix | After rebasing, re-check the changed-file list for generated files riding along | omo #11085, 2026-10-26 |
| L-0003 | feature | A milestone is done only with real-scenario end-to-end evidence plus data on disk | milestone acceptance rule |
| L-0004 | migration (L3) | A replacement temp file must contain old full text plus new content; verify after replace | diary overwrite incident, 2026-11-17 |

The knowledge repo is operator data, not shipped code, so the lesson files
themselves are not part of this PR; this document records the enablement and
its evidence.

## Evidence (2026-12-13, main 523457c)

`lessons preview` against the real knowledge repo now selects a non-empty
block for every card type, with ranking reasons, e.g. for a fix card about
GitHub search totals:

```text
Lessons (L3 entries are reminders):
[L-0001] GitHub search created-date filters undercount totals; verify any total with an unfiltered query before reporting it

Lesson ranking (keyword score desc, then specificity; budget-truncated entries shown):
- [L-0001] included rank=1 keyword_score=7 keywords=github,query,reporting,search,totals,unfiltered,verify dims=card_types=fix
```

One real dispatch (echo evidence backend, real knowledge repo, real ledger
at `~/.claude/openswarm/ledger.jsonl`) ran that fix card to `done` with
verify passing (run `20261213-131126-3bd8c3`). The preview block appears
verbatim in the dispatched prompt, and the ledger entry records
`lessons_injected: ["L-0001"]` with `exec_pass: true`.

`lessons stats` on the real ledger afterwards:

```text
L-0001                  1  done=1 (exec_pass 1/0/0)
runs with lessons: 1 (done=1); runs without: 36 (dispatched=20 done=8 failed=3 partial=1 recovered=4)
ledger entries: 37 (with lessons_injected field: 37, missing/non-list field: 0, malformed lesson ids skipped: 0)
```

Before this slice the same ledger reported zero injections across 36
entries. The loop is now closed on real data: lessons on disk, preview
selection with reasons, injection into a dispatched prompt, and read-back
accounting all agree.
