---- MODULE BoxE2BRecovery ----
EXTENDS Naturals

CONSTANTS Mode \* "buggy" | "fixed" | "unsafe_mutant"

VARIABLES
  vmState,       \* "absent", "running", "paused", "stopped"
  billingOpen,   \* BOOLEAN: does runtime think billing window is active?
  pauseOutcome,  \* "none", "paused_ok", "unknown"
  journalState,  \* "empty", "pending_delete", "deleted"
  killRet        \* BOOLEAN

vars == <<vmState, billingOpen, pauseOutcome, journalState, killRet>>

Init ==
  /\ vmState = "absent"
  /\ billingOpen = FALSE
  /\ pauseOutcome = "none"
  /\ journalState = "empty"
  /\ killRet = TRUE

CreateVM ==
  /\ vmState = "absent"
  /\ vmState' = "running"
  /\ billingOpen' = TRUE
  /\ pauseOutcome' = "none"
  /\ journalState' = "empty"
  /\ UNCHANGED killRet

AttemptPause ==
  /\ vmState = "running"
  /\ pauseOutcome = "none"
  /\ IF Mode = "buggy" THEN
       \* Buggy P1-C: closes billing window BEFORE knowing pause succeeded!
       /\ billingOpen' = FALSE
       /\ vmState' \in {"paused", "running"}
       /\ pauseOutcome' = "unknown"
       /\ UNCHANGED <<journalState, killRet>>
     ELSE
       \* Fixed: stays billing/unknown until confirmed paused; if pause fails/unknown, keeps billing or reconciles
       /\ \/ /\ vmState' = "paused"
             /\ billingOpen' = FALSE
             /\ pauseOutcome' = "paused_ok"
          \/ /\ vmState' = "running"
             /\ billingOpen' = TRUE
             /\ pauseOutcome' = "unknown"
       /\ UNCHANGED <<journalState, killRet>>

NormalDelete ==
  /\ vmState \in {"running", "paused"}
  /\ IF Mode = "buggy" THEN
       \* Buggy P1-B: ignores kill()=FALSE! Pretends stopped while VM still running!
       /\ vmState' \in {"running", "stopped"}
       /\ billingOpen' = FALSE
       /\ journalState' = "deleted"
       /\ UNCHANGED <<pauseOutcome, killRet>>
     ELSE IF Mode = "unsafe_mutant" THEN
       \* Mutant: drops journal before confirming kill
       /\ vmState' = "running"
       /\ billingOpen' = FALSE
       /\ journalState' = "empty"
       /\ UNCHANGED <<pauseOutcome, killRet>>
     ELSE
       \* Fixed: only marks stopped/deleted if kill()=TRUE or recovery journal confirms absent; else queues pending_delete!
       /\ \/ /\ vmState' = "stopped"
             /\ billingOpen' = FALSE
             /\ journalState' = "deleted"
          \/ /\ vmState' = "running"
             /\ journalState' = "pending_delete"
             /\ UNCHANGED billingOpen
       /\ UNCHANGED <<pauseOutcome, killRet>>

DrainRecovery ==
  /\ journalState = "pending_delete"
  /\ vmState' = "stopped"
  /\ billingOpen' = FALSE
  /\ journalState' = "deleted"
  /\ UNCHANGED <<pauseOutcome, killRet>>

Next ==
  \/ CreateVM
  \/ AttemptPause
  \/ NormalDelete
  \/ DrainRecovery

Spec == Init /\ [][Next]_vars /\ WF_vars(DrainRecovery)

NoSilentBillingGap == (vmState = "running" /\ pauseOutcome = "unknown") => billingOpen
NoFalseDeletedVM == (journalState = "deleted") => (vmState = "stopped")
EventuallyReclaimed == []((journalState = "pending_delete") => <>(vmState = "stopped" /\ journalState = "deleted"))
====
