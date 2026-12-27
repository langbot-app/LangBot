---- MODULE BoxSessionReceipt ----
EXTENDS Naturals

CONSTANT Mode  \* "buggy" | "fixed" | "unsafe_mutant"

\* One placement, owner, backend, configuration and reusable logical ID.
\* Acquire already returned generation 1. Model a delayed bind lookup and a
\* separate cleanup RPC. A sibling may retire or replace the ID between steps.
Receipt == 1
Absent == 0

VARIABLES
  live, latest, retirement,  \* physical occupant, high-water mark, timeout proof
  bind, listed, bound,      \* Core lookup and commit are separate steps
  cleanup, checked, deleted, \* preflight snapshot and actual deletion
  touched, lostProof

vars == <<live, latest, retirement, bind, listed, bound,
          cleanup, checked, deleted, touched, lostProof>>

Init ==
  /\ live = Receipt
  /\ latest = Receipt
  /\ retirement = Absent
  /\ bind = "idle"
  /\ listed = Absent
  /\ bound = Absent
  /\ cleanup = "open"
  /\ checked = Absent
  /\ deleted = Absent
  /\ touched = Absent
  /\ lostProof = FALSE

\* A timeout leaves evidence. An unrelated replacement invalidates it.
Timeout ==
  /\ live # Absent
  /\ retirement' = live
  /\ live' = Absent
  /\ UNCHANGED <<latest, bind, listed, bound, cleanup, checked, deleted, touched, lostProof>>

Replace ==
  /\ latest < 3
  /\ latest' = latest + 1
  /\ live' = latest + 1
  /\ retirement' = Absent
  /\ UNCHANGED <<bind, listed, bound, cleanup, checked, deleted, touched, lostProof>>

Lookup ==
  /\ bind = "idle" /\ cleanup = "open"
  /\ listed' = live
  /\ bind' = "pending"
  /\ UNCHANGED <<live, latest, retirement, bound, cleanup, checked, deleted, touched, lostProof>>

CommitBind ==
  /\ bind = "pending"
  /\ IF cleanup = "open" /\ listed # Absent /\ (Mode = "buggy" \/ listed = Receipt)
        THEN /\ bound' = listed
             /\ bind' = "committed"
        ELSE /\ bound' = Absent
             /\ bind' = "rejected"
  /\ UNCHANGED <<live, latest, retirement, listed, cleanup, checked, deleted, touched, lostProof>>

\* The lookup may have seen the original generation just before replacement.
\* That stale handle is harmless only if execution still checks the live generation.
Execute ==
  /\ bind = "committed" /\ cleanup = "open"
  /\ live = bound /\ live # Absent /\ touched = Absent
  /\ touched' = live
  /\ UNCHANGED <<live, latest, retirement, bind, listed, bound, cleanup, checked, deleted, lostProof>>

BeginCleanup ==
  /\ cleanup = "open"
  /\ checked' = live
  /\ cleanup' = "queued"
  /\ UNCHANGED <<live, latest, retirement, bind, listed, bound, deleted, touched, lostProof>>

\* Only the actual transition holds the Runtime's operation and registry locks.
\* Checking earlier on Core and sending an unconditional DELETE is insufficient.
DeliverDelete ==
  /\ cleanup = "queued"
  /\ cleanup' = "done"
  /\ IF (IF Mode = "unsafe_mutant" THEN checked ELSE live) = Receipt
        THEN /\ deleted' = live
             /\ live' = Absent
             /\ lostProof' = (retirement # Absent)
             /\ retirement' = Absent
        ELSE /\ UNCHANGED <<live, retirement, deleted, lostProof>>
  /\ UNCHANGED <<latest, bind, listed, bound, checked, touched>>

Next == Timeout \/ Replace \/ Lookup \/ CommitBind \/ Execute \/ BeginCleanup \/ DeliverDelete

Spec == Init /\ [][Next]_vars /\ WF_vars(CommitBind) /\ WF_vars(DeliverDelete)

ReceiptBound == bound \in {Absent, Receipt}
MatchingBindApplied == (cleanup = "open" /\ listed = Receipt) => bind # "rejected"
OnlyReceivedGenerationExecuted == touched \in {Absent, Receipt}
ReplacementIntact == deleted \in {Absent, Receipt}
RetirementIntact == ~lostProof
MatchingDeleteApplied == cleanup = "done" => live # Receipt
PendingSettles == /\ (bind = "pending") ~> (bind \in {"committed", "rejected"})
                  /\ (cleanup = "queued") ~> (cleanup = "done")
====
