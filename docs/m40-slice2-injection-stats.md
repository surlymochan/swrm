# Lesson injection accounting (M40 slice 2, #306)

Every run's ledger entry has recorded `lessons_injected` since the learning
loop landed, but nothing read it back: there was no way to see which lessons
actually get injected, or how the runs that received them turned out. Slice 2
adds that read-back as `lessons stats`, completing the recall loop slice 1
started (keyword ranking decides *who* is injected; this reports *what
happened* when they were).

## Why a `lessons` subcommand, not a `report` extension

`lessons preview` shows what a dispatch *would* inject, `lessons propose` /
`escalate` draft new lessons from run evidence. Injection accounting is the
same family — it reads the same `lessons_injected` field those commands
revolve around — so it lives beside them as `lessons stats`, following the
existing read-only report conventions (`--fleet` for the merged fleet ledger,
`--json` for machine-readable output, like `report --advice-accuracy`).

## Usage

```console
$ openswarm lessons stats [--fleet] [--ledger PATH] [--json]
```

- default ledger: `$OPENSWARM_HOME/ledger.jsonl`;
- `--fleet`: the merged fleet ledger (`ledger-fleet.jsonl`);
- `--ledger PATH`: an explicit ledger file (overrides `--fleet`), e.g. a
  copied ledger from another host;
- `--json`: the full aggregate as JSON, including first/last injection
  timestamps per lesson.

```console
$ openswarm lessons stats
lesson injection stats (ledger: /home/you/.claude/openswarm/ledger.jsonl)
injections = ledger entries whose lessons_injected contains the id; status/exec_pass are the recorded run outcomes; correlation only, not a causal effect
lesson           injected  statuses (exec_pass true/false/unknown)
------------------------------------------------------------------------
L-0001                  3  done=1 failed=1 partial=1 (exec_pass 1/1/1)
L-0002                  2  done=1 partial=1 (exec_pass 1/0/1)
runs with lessons: 3 (done=1 failed=1 partial=1); runs without: 1 (done=1)
ledger entries: 4 (with lessons_injected field: 4, missing/non-list field: 0, malformed lesson ids skipped: 0)
```

## Counting rules

Deterministic and reproducible from the ledger alone:

- **One injection** = one ledger entry whose `lessons_injected` list contains
  the lesson id. Duplicate ids inside a single entry count once.
- **Outcome distribution** is the entry's recorded `status` verbatim
  (`done` / `partial` / `failed` / …; missing or non-string status counts as
  `unknown`), plus the `exec_pass` true/false/unknown split.
- **Old entries** written before the field existed (missing or non-list
  `lessons_injected`) are counted in the footer as missing-field and join
  neither baseline group — they are never guessed at.
- **Malformed ids** (non-string or empty values inside the list) are tallied
  in the footer and skipped, never silently dropped.
- **Empty means empty.** A ledger with no injections prints
  `no lesson injections recorded in ledger` with the entry counts — no rows
  are invented. A missing ledger file reports the same with 0 entries.
- Rows sort by injections descending, then lesson id.

## Honest limitations

- **Correlation, not causation.** Lessons are selected by card type, backend,
  and paths, so runs with and without lessons are not comparable cohorts, and
  a lesson injected into hard cards will look worse than one injected into
  easy cards. The with/without baseline is context, not an effect estimate.
- **Co-injection.** Up to 12 lessons ride along in one run; every one of them
  is credited with that run's outcome. The report cannot attribute an outcome
  to a single lesson.
- **Ledger coverage only.** Runs whose entries never reached this ledger
  (other hosts before a fleet merge, pre-field history) are invisible; the
  footer counts say exactly how much of the ledger was readable.
- **No quality judgement.** A frequently injected lesson with poor outcomes
  may be useless, or may be guarding exactly the cards that fail. Retirement
  and escalation stay with `lessons escalate` and human review.

Strictly read-only: `lessons stats` never writes the ledger, never changes
dispatch/retry/verify semantics, and adds no lesson-file fields. Vector or
embedding recall remains out of scope (epic #306).
