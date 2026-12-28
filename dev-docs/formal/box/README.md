# Box Subsystem TLA+ Formal Models

Five small-model TLC specifications check LangBot Box concurrency, lifecycle, capacity, and billing invariants.

| Model | Protocol Covered | Safety Invariants | Liveness Properties |
|---|---|---|---|
| `BoxGenerationFence.tla` | Shared `reuse_key` sibling timeout retirement & conditional recovery (`P1-4`) | `NoPermanentFailure`, `NoExecOnClosedRun` (ExternalDelete remains fenced) | `NoStuckStale` |
| `BoxManagedHold.tla` | `ManagedBoxTurn` shielded acquisition vs concurrent `finish()` (`P1-3`, `P1-D`) | `NoLeakedHoldAfterFinish` | `EventuallyClosedNoLeak` |
| `BoxSessionCapacity.tla` | Failed-start probe/reclaim & incarnation-scoped leases (`P1-5a`) | `SlotInBounds`, `NoPrematureReuse`, `NoLeaseBleed` | `CapacityEventuallyReclaimed` |
| `BoxE2BRecovery.tla` | Normal delete `kill_confirmed` & `PAUSE_UNKNOWN` billing reconciliation (`P1-B`, `P1-C`) | `NoSilentBillingGap`, `NoFalseDeletedVM` | `EventuallyReclaimed` |
| `BoxSessionReceipt.tla` | Bind after acquire and conditional delete across ID reuse | `ReceiptBound`, `MatchingBindApplied`, `OnlyReceivedGenerationExecuted`, `ReplacementIntact`, `RetirementIntact`, `MatchingDeleteApplied` | `PendingSettles` |

## Receipt and deletion races

`BoxSessionReceipt` starts after one successful acquisition. It fixes the Workspace,
placement, logical ID, backend and configuration, and explores up to three session
generations. A sibling can time out or replace a session between the lookup and
bind, or between queuing cleanup and delivering it. A lookup can legitimately
become stale. The bound generation still has to match the acquisition receipt,
and execution checks the live generation again.

The buggy protocol accepts a replacement by logical ID. The mutant checks the
generation before sending a delete and then deletes unconditionally. It can
remove the replacement or clear the evidence a sibling needs for timeout
recovery. The fixed transition compares and deletes atomically. Weak fairness
assumes pending bind and cleanup operations eventually get a turn.

This model covers receipt-bearing calls. Selecting an existing Box without an
acquisition receipt, provider failures and unbounded schedules are outside its
scope. Compare the model with the [Core binding tests](../../../tests/unit_tests/box/test_runner_box.py)
and [Runtime lifecycle tests](../../../sdk/tests/box/test_session_lifecycle.py).

## Running the models

Each model ships three configurations:
- `*_buggy.cfg`: pre-fix protocol (expected counterexample)
- `*_unsafe_mutant.cfg`: anti-false-green mutant dropping a safety guard (expected counterexample)
- `*_fixed.cfg`: fixed protocol (must complete with 0 errors)

Run all 15 checks with Java and the TLC 1.8.0 JAR. Set `JAVA_BIN` and `TLA_JAR`
to override the defaults in the script. Negative checks require a reported
invariant violation and TLC exit code 12. Configuration and parser errors
fail the run.

```bash
./dev-docs/formal/box/run_tlc.sh
```
