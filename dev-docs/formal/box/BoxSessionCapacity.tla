---- MODULE BoxSessionCapacity ----
EXTENDS Naturals

CONSTANTS Mode \* "buggy" | "fixed" | "unsafe_mutant"

VARIABLES
  slotUsed,        \* 0..MaxCap: slots currently held
  sessState,       \* "none", "starting", "active", "closing", "failed_unknown"
  backendState,    \* "absent", "running_live", "stopped"
  incarnation,     \* 0..3
  activeIncLease,  \* BOOLEAN: does the current active incarnation look leased?
  oldIncLease,     \* BOOLEAN: does a retired incarnation still have an in-flight I/O?
  failedReclaimOk  \* BOOLEAN: backend confirmed stopped/absent for failed_unknown

vars == <<slotUsed, sessState, backendState, incarnation, activeIncLease, oldIncLease, failedReclaimOk>>

MaxCap == 1

Init ==
  /\ slotUsed = 0
  /\ sessState = "none"
  /\ backendState = "absent"
  /\ incarnation = 0
  /\ activeIncLease = FALSE
  /\ oldIncLease = FALSE
  /\ failedReclaimOk = FALSE

BeginStart ==
  /\ sessState = "none"
  /\ slotUsed < MaxCap
  /\ slotUsed' = slotUsed + 1
  /\ sessState' = "starting"
  /\ incarnation' = incarnation + 1
  /\ activeIncLease' = IF Mode = "buggy" THEN activeIncLease ELSE FALSE
  /\ UNCHANGED <<backendState, oldIncLease, failedReclaimOk>>

StartSucceeds ==
  /\ sessState = "starting"
  /\ sessState' = "active"
  /\ backendState' = "running_live"
  /\ UNCHANGED <<slotUsed, incarnation, activeIncLease, oldIncLease, failedReclaimOk>>

StartFailsUncertain ==
  /\ sessState = "starting"
  /\ IF Mode = "unsafe_mutant" THEN
       /\ backendState' = "running_live"
       /\ sessState' = "none"
       /\ slotUsed' = 0
       /\ UNCHANGED <<incarnation, activeIncLease, oldIncLease, failedReclaimOk>>
     ELSE
       /\ backendState' \in {"running_live", "absent"}
       /\ sessState' = "failed_unknown"
       /\ failedReclaimOk' = FALSE
       /\ UNCHANGED <<slotUsed, incarnation, activeIncLease, oldIncLease>>

ProbeFailedStart ==
  /\ sessState = "failed_unknown"
  /\ Mode # "buggy"
  /\ \/ /\ backendState = "running_live"
        /\ backendState' = "stopped"
        /\ failedReclaimOk' = TRUE
        /\ UNCHANGED <<slotUsed, sessState, incarnation, activeIncLease, oldIncLease>>
     \/ /\ backendState \in {"absent", "stopped"}
        /\ failedReclaimOk' = TRUE
        /\ UNCHANGED <<slotUsed, sessState, backendState, incarnation, activeIncLease, oldIncLease>>

ReclaimFailedStart ==
  /\ sessState = "failed_unknown"
  /\ Mode # "buggy"
  /\ failedReclaimOk
  /\ sessState' = "none"
  /\ slotUsed' = 0
  /\ failedReclaimOk' = FALSE
  /\ backendState' = "absent"
  /\ UNCHANGED <<incarnation, activeIncLease, oldIncLease>>

AcquireLease ==
  /\ sessState = "active"
  /\ ~activeIncLease
  /\ activeIncLease' = TRUE
  /\ UNCHANGED <<slotUsed, sessState, backendState, incarnation, oldIncLease, failedReclaimOk>>

ReleaseActiveLease ==
  /\ activeIncLease
  /\ activeIncLease' = FALSE
  /\ UNCHANGED <<slotUsed, sessState, backendState, incarnation, oldIncLease, failedReclaimOk>>

ReleaseOldLease ==
  /\ oldIncLease
  /\ oldIncLease' = FALSE
  /\ UNCHANGED <<slotUsed, sessState, backendState, incarnation, activeIncLease, failedReclaimOk>>

DropSession ==
  /\ sessState = "active"
  /\ sessState' = "closing"
  /\ IF Mode = "buggy" THEN
       \* Buggy: lease keyed by session_id stays attached across drop!
       UNCHANGED <<slotUsed, backendState, incarnation, activeIncLease, oldIncLease, failedReclaimOk>>
     ELSE
       \* Fixed: session-scoped lease moves with the retired incarnation, never to future incarnations
       /\ oldIncLease' = (oldIncLease \/ activeIncLease)
       /\ activeIncLease' = FALSE
       /\ UNCHANGED <<slotUsed, backendState, incarnation, failedReclaimOk>>

FinishDrop ==
  /\ sessState = "closing"
  /\ backendState' = "absent"
  /\ sessState' = "none"
  /\ slotUsed' = 0
  /\ UNCHANGED <<incarnation, activeIncLease, oldIncLease, failedReclaimOk>>

Next ==
  \/ BeginStart
  \/ StartSucceeds
  \/ StartFailsUncertain
  \/ ProbeFailedStart
  \/ ReclaimFailedStart
  \/ AcquireLease
  \/ ReleaseActiveLease
  \/ ReleaseOldLease
  \/ DropSession
  \/ FinishDrop

Spec == Init /\ [][Next]_vars /\ WF_vars(ProbeFailedStart \/ ReclaimFailedStart \/ FinishDrop \/ ReleaseActiveLease \/ ReleaseOldLease)

StateBound == incarnation <= 3

SlotInBounds == slotUsed \in 0..MaxCap
NoPrematureReuse == (sessState = "none") => (backendState \in {"absent", "stopped"})
\* In a fresh starting state before any AcquireLease on the new incarnation, activeIncLease MUST be FALSE!
NoLeaseBleed == (sessState = "starting") => ~activeIncLease
CapacityEventuallyReclaimed == []((sessState = "failed_unknown") => <>(slotUsed = 0))
====
