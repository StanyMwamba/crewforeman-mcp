# Run Status Vocabulary (v3.15.0)

`status.py` defines one flat vocabulary for terminal run status. A status is
always a lowercase string; there is no enum and no `None`.

| Status | Meaning |
| --- | --- |
| `ok` | Builder succeeded and review accepted at/above `target` with no blocking defects. |
| `ok_rescued` | Builder phase failed but the run was marked rescued and the review gate passed. |
| `ok_unreviewed` | Builder output exists, but the independent review itself errored (`review_status == "error"`); a disabled/unknown review yields `ok`, and a stopped review yields `ok_below_gate`. |
| `ok_below_gate` | Review ran but rejected, scored below `target`, or found blocking defects. |
| `error` | Builder failed and no rescued output passed review. |
| `no_balance` | The provider account has no credit; top up and retry. |
| `cancelled` | Cancelled by the operator or request. |
| `deadline_exceeded` | Stopped because the wall-clock deadline was reached. |
| `budget_exceeded` | Stopped because the cost budget was exhausted. |
| `gate_failed` | The deterministic gate (F1) failed after its revision cap; the paid reviewer was never called. `review_status` is `skipped` and `quality_score` is `None`. |
| `stopped` | The loop guard stopped the attempt after repeated work and a re-plan did not recover; the review was skipped. `review_status` is `skipped`. |
| `crosscheck_below_threshold` | The opt-in crew cross-check gate stayed below `crosscheck_threshold` after `crosscheck_max_rounds`; the audit was skipped, `quality_score` is `None`, and `CROSSCHECK.json` lists the unmet conditions. The work is retained in its worktree with a patch at `state/patches/<run>.patch`; apply it anyway (at the operator's risk) with `crewforeman_resume`. |
| `needs_input` | Non-terminal pause: one validated question is waiting for a client answer. The work item is held, not finished. Resume with the option shown by `deepseek_job_status`. |

`SUCCESS_STATUSES` contains `ok`, `ok_rescued`, `ok_unreviewed`,
`ok_below_gate` (the run produced usable output, even if not fully gated).
`FAILURE_STATUSES` contains `error`, `no_balance`, `cancelled`,
`deadline_exceeded`, `budget_exceeded`, `gate_failed`, `stopped`,
`crosscheck_below_threshold`. `needs_input` is in
`STATUSES` but in neither set: it is a non-terminal hold. `final_status` never
returns it.

A reviewer question is a `needs_input` pause. Declining it ends
`ok_unreviewed` with `review_declined_by_user=true`, `review_status="declined"`
and `quality_score=null`; no score or `REVIEW.md` is invented.

## Mapping and precedence

`final_status(builder_status, review_status, score, blocking_defects,
target=8.5, rescued=False, cancelled=False, stop_reason=None)` returns
`(status, detail, review_passed)`. Precedence, highest first:

1. `cancelled=True` or a cancellation stop reason -> `cancelled`
2. deadline stop reason -> `deadline_exceeded`
3. budget stop reason -> `budget_exceeded`
4. builder status `no_balance` -> `no_balance`
5. builder status other than `ok`/`ok_rescued` -> `error`
6. `gate_status="gate_failed"` (gate exhausted its revision cap) -> `gate_failed`
7. review status `declined` -> `ok_unreviewed` (detail "review declined by user")
8. review status `error` -> `ok_unreviewed`
9. a decisive review that did not pass -> `ok_below_gate`
10. rescued output -> `ok_rescued`
11. otherwise -> `ok`

A gate *crash* is not `gate_failed`: it stays `error` with
`stop_reason="gate_error"` because the gate could not produce a verdict.

`review_passed` is `True` only for an accepted review at/above the gate with
zero blocking defects, `False` for a stopped/failed review, and `None` when no
independent review ran or when the run stopped before the review gate
(deadline, budget, cancellation or builder failure). Review status strings are
compared literally
(`accepted`, `stopped`, `error`, `disabled`); an unknown string is treated like
a disabled review, so a successful builder still yields `ok`. A missing score
never counts as passing the gate.

## Backward compatibility

The v3.8.0 report payload keeps the fields existing consumers rely on:

* `status` remains a plain string and is always one of `STATUSES`.
* `quality_score` is still emitted exactly as before (number or `None`).
* `review_status` is still emitted as the raw reviewer string.
* `detail` (human-readable explanation) and `review_passed` (boolean) are
  additive fields. Consumers must not parse `detail`; it is informational.

Dashboards should compare against the documented strings or
`SUCCESS_STATUSES`, and should treat an unrecognised future status as
non-successful while still rendering the string. This guarantees that adding a
status in a later release does not break older readers.

## Pipeline install detail

A pipelined job keeps its own worktree, patch and reviewer. The result header
adds `| install: conflict (…)` when the combined `git apply --check` refuses
the queue: the canonical tree is left untouched and the job is reported as
`error` with `stop_reason="install_conflict"`. `install: manual` means the
patch is retained for an operator. A normal (non-pipelined) job keeps
`install_status="n/a"`. `deepseek_job_status` mirrors `write_set`,
`pipeline_slot`, `base_commit` and `install_status`, so a conflict can be
diagnosed without reading patch files.

## `ok_unreviewed` when the caller declines the review

`ok_unreviewed` is also returned when the caller explicitly passes
`independent_review=false`, the builder succeeds, and no hard stop,
deterministic-gate failure, or crosscheck failure applies. The run record
carries `independent_review_declined=true`, `review_passed=false`, and the
detail "independent review disabled by caller; deliverables not
independently verified". A derived-disabled review (no explicit value)
keeps the plain `ok` behaviour.

Dependent jobs treat a `needs_input` pause according to their
`depends_on_policy`: `finished` accepts the pause as terminal
(`terminal="needs_input"`), while `success` keeps waiting until the newest
run in the resume chain succeeds.
