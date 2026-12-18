# Box Subsystem TLA+ Formal Models

Four small-model TLC specifications verifying LangBot Box concurrency, lifecycle, capacity, and billing invariants:

| Model | Protocol Covered | Safety Invariants | Liveness Properties |
|---|---|---|---|
| `BoxGenerationFence.tla` | Shared `reuse_key` sibling timeout retirement & conditional recovery (`P1-4`) | `NoPermanentFailure`, `NoExecOnClosedRun` (ExternalDelete remains fenced) | `NoStuckStale` |
| `BoxManagedHold.tla` | `ManagedBoxTurn` shielded acquisition vs concurrent `finish()` (`P1-3`, `P1-D`) | `NoLeakedHoldAfterFinish` | `EventuallyClosedNoLeak` |
| `BoxSessionCapacity.tla` | Failed-start probe/reclaim & incarnation-scoped leases (`P1-5a`) | `SlotInBounds`, `NoPrematureReuse`, `NoLeaseBleed` | `CapacityEventuallyReclaimed` |
| `BoxE2BRecovery.tla` | Normal delete `kill_confirmed` & `PAUSE_UNKNOWN` billing reconciliation (`P1-B`, `P1-C`) | `NoSilentBillingGap`, `NoFalseDeletedVM` | `EventuallyReclaimed` |

Each model ships three configurations:
- `*_buggy.cfg`: pre-fix protocol (expected counterexample)
- `*_unsafe_mutant.cfg`: anti-false-green mutant dropping a safety guard (expected counterexample)
- `*_fixed.cfg`: fixed protocol (must complete with 0 errors)

Run all 12 checks:

```bash
./dev-docs/formal/box/run_tlc.sh
```
