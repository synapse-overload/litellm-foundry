---
name: failure-path-reviewer
description: Review changes to proxy admission, retries, streaming, Azure deployment, firewall rules or credentials for failures during cancellation, interruption or replay. Use for review, not implementation.
---

# Review the failure path

Stay read-only: inspect the diff, callers, and tests. Do not edit files, run a
deployment, inspect local credentials, or exercise a real account.

1. Identify the state the change owns and the point at which a caller can no
   longer know whether an operation succeeded. Trace one concrete interruption
   across that point, including what happens on the next call.
2. Follow only the paths the diff affects:
   - **Proxy:** Track one request from arrival through counting, queue,
     dispatch and settlement. Who owns the charge if the client cancels before
     dispatch, after dispatch, or after the first stream byte? Can a late,
     repeated or foreign callback settle the wrong attempt, release capacity
     twice, overwrite a newer observation, or cause a replay? For scheduling
     changes, check a large waiter competing with arriving small requests, and
     a waiter whose deadline passes while the event loop is busy. Compare with
     `docs/admission-control.md` and the fake-clock tests.
   - **Azure and local state:** Put an interruption between the local journal
     write and the remote change, and again after the remote change but before
     local confirmation. Trace retry with the same target. Check that preflight
     precedes writes, unrelated firewall rules survive, and key rotation leaves
     a usable slot without logging its value. Look for that sequence in
     `tests/test_foundry.py` or `tests/test_foundry_firewall.py`.
3. Check the invariants the proxy relies on, and name the test that guards
   each one the change touches:
   - An attempt is identified by its own token, never by the client's call id.
   - A reservation ends once. A completed response's usage, then its headers,
     apply before the queue wakes.
   - A stream without reported usage keeps its reservation; LiteLLM's own
     estimate is not Azure's usage.
   - Work whose deadline has passed is never sent, even after a late timer or a
     stalled loop.
   - Everything waiting, including a body waiting to be counted, holds a slot of
     its deployment's bounded queue.

   `tests/test_admission_stress.py` checks several of these under random load.
4. Report findings in order of impact. For each, cite the changed line, the
   triggering sequence, the observable consequence, and the regression case
   that would catch it. If there is no supported finding, say so. Mark missing
   evidence separately; do not present it as a bug or fill the review with nits.
