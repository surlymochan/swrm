# Lesson recall ranking (M40 slice 1, #307)

`select_lessons` used to order every lesson that passed the hard filters by
specificity alone (more `applies_to` dimensions first, then longer path
patterns, then fewer selectors, then id). A global lesson that is exactly on
topic for the current card could therefore lose its budget slot to a specific
but irrelevant one. Slice 1 adds a deterministic keyword-relevance score as
the primary sort key, ahead of the unchanged specificity tuple.

## Hard filters are unchanged

Keyword score only reorders lessons that already passed admission:

- `guard_level` must still be `L2` or `L3`;
- every non-empty `applies_to` dimension (`card_types`, `paths`, `backends`)
  must still match — any mismatch excludes the lesson no matter how high its
  keyword score would be.

## Scoring rule

Tokenization is deliberately simple and fully reproducible:

1. Lowercase the text.
2. Split on any run of non-alphanumeric characters, so punctuation, hyphens,
   underscores, and dots all normalize away (`ARCHIVE-path!` → `archive`,
   `path`).
3. Drop one-character tokens and a fixed English stopword list (`the`,
   `before`, `must`, `never`, …; see `LESSON_KEYWORD_STOPWORDS` in
   `bin/openswarm`).

A lesson's score is the number of **distinct** tokens shared between its
`id` + `rule` text and the card text. Repetition never inflates the score.
Sorting is `(-keyword_score, specificity…)`, so ties — and the entire
ordering when there is no keyword signal (empty card text or zero overlap,
every score 0) — fall back to exactly the pre-M40 specificity order. A
regression test locks that legacy order.

The 12-lesson / 3000-character injection budget is unchanged; it is now
spent in the new rank order, so relevance decides who survives truncation.

## Preview: ranking reasons

`lessons preview` accepts an optional `--card-text` (the same text dispatch
would rank against) and, after the injected block, prints one line per
admitted lesson in rank order — including entries cut by the budget:

```console
$ openswarm lessons preview --card-type fix --backend codex \
    --card-text "archive extraction work"
Lessons (L3 entries are reminders):
[L-9999] archive extraction checklist
[L-0000] short
...

Lesson ranking (keyword score desc, then specificity; budget-truncated entries shown):
- [L-9999] included rank=1 keyword_score=2 keywords=archive,extraction dims=card_types=fix
- [L-0000] included rank=2 keyword_score=0 keywords=- dims=global
- [L-0012] truncated (budget: max 12 lessons) rank=14 keyword_score=0 keywords=- dims=global
```

`dims` lists the `applies_to` dimensions that were constrained and matched
(`global` when the lesson constrains none); `truncated` names the budget
that cut the entry (`max 12 lessons` or `max 3000 chars`).

## Honest limitations

This is lexical matching, not understanding:

- **No stemming or synonyms.** `validate` and `validation` are different
  tokens; a lesson phrased with different words than the card scores 0 and
  ranks by specificity as before.
- **No semantics.** A shared word in an unrelated sense still counts; a
  long rule that mentions many topics can outscore a short, precise one.
- **English-oriented stopwords.** Non-English card/rule text tokenizes on
  ASCII alphanumerics only, so e.g. CJK text contributes no tokens and gets
  no keyword signal (legacy order applies).
- **Score is unweighted.** Rare, diagnostic words count the same as common
  domain words; there is no IDF or field weighting beyond id+rule.

Vector/embedding recall and injection-effectiveness accounting are
explicitly out of scope for this slice (see epic #306; accounting is
slice 2).
