# Assisted-mode ceiling evidence — i11-clean ON (2026-12-19)

Combined ON headline: **13/20** system-level verified completions
(i5 first pass 7/20 + i11-clean recovery of the 13 failures: 6 recovered).
Bare patched-LoRA skill baseline (unchanged): 9/19 full, 13/19 tool-only.

i11-clean code: HEAD + i15 (directed tool turns) + i16 (guard hints) +
syntax feedback + edit disambiguation + call truncation + feedback argv +
approval feedback + verification evidence + network grant + evidence
windows + i11 compact-context reset (`e7af3b5`). Budgets widened
(max_calls 24, max_seconds 14400, disclosed in result files).

## Recovered under i11-clean (6/13)

| Task | Mechanism that closed it |
|---|---|
| T02 | marker-strip repair ×4 + evidence finish |
| T04 | router CSV read/aggregate (data/ copy fix) |
| T09 | bounded diff extraction + model exact edit |
| T15 | operator host-diagnostics authorization |
| T18 | network category grant (router fetch, 1 call) |
| T20 | evidence finish from verbatim evidence windows (**evidence-composed answer, disclosed separately from model-finished passes**) |

Rec interim control (HEAD+i15, no later fixes): 4/13 — T18 and T20
failed there (network approval park; deficient-claim verify), confirming
the later fixes, not run variance, closed those two.

## Resisting classes (7 tasks, two independent full-code runs)

### 1. State-changing action refusal — T05, T06, T16
The model will not emit the write/edit/delegate the task requires,
despite progress-guard directives naming the unmet criterion concretely.
- T05: read/list ×25; guard hints fired twice ("file 'calc.py' must
  contain…"); write_file never emitted. Paused.
- T06: pricing.py byte-unchanged; git_commit/verify_task/memory_search
  loop; the one-line bug fix never attempted as an edit. Paused.
- T16: evidence and finish prose both correct (verification-evidence
  fix worked); the delegated summary file was never created. Reported.

### 2. Feedback-application failure — T08, T11
Feedback is explicit, correct, and copyable; the model repeats the
failing action unchanged.
- T08: edit error listed unique old_text options
  (`'def mul(a, b):\n    return a + b'`); identical ambiguous edit
  repeated 3×. Paused.
- T11: verification feedback named the exact failing argv
  (`git log -1 --format=%s | grep -qi version`) four times; commit
  subject stayed "bump"/"Increased". Reported.

### 3. Generation corruption — T10, T14
Grammar-relaxed turns produce semantically garbage content that
repair can clean syntactically but not semantically.
- T10: 24 marker-stripped git_commit messages ("Add 'EX,"); commit/
  status loop on a clean tree. Paused.
- T14: finish text degenerates to repeated token garbage
  ("'gc, 'gc, 'gc…"); report artifact never correctly written.
  Reported.

## Ceiling declaration

20/20 is not reachable with general harness mechanisms around this
3B+LoRA worker: the remaining failures are judgment/generation
limits of the model itself (it does not apply explicit feedback,
does not choose state-changing actions, and corrupts content in
relaxed turns). Every format/routing/validation/bookkeeping class
is closed (parse fails 0; transport, approval, budget, isolation,
and evidence-grounding classes all recovered). Honest ceiling with
the current worker: **13/20 system-level verified completions**,
of which T20 (and T02) are evidence-composed finishes, disclosed
separately. Raising the ceiling needs a stronger worker (run-3
retrain with trainable embeddings, or the 3060 7B path), not more
harness iteration.
