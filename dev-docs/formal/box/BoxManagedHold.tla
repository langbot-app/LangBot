---- MODULE BoxManagedHold ----
EXTENDS Naturals

CONSTANTS Mode \* "buggy" | "fixed" | "unsafe_mutant"

VARIABLES
  turnState,     \* "idle", "creating", "running", "cancelling", "closed"
  turnTracked,   \* BOOLEAN: does turn know the receipt?
  turnUncertain, \* BOOLEAN: does turn record an uncertain create/retain?
  rtHoldActive,  \* BOOLEAN: does Runtime hold an E2B keep-alive for this turn?
  cancelReq,     \* BOOLEAN: cancellation requested
  rpcInFlight,   \* "none", "pre_register", "post_register", "replied"
  finishCalled   \* BOOLEAN

vars == <<turnState, turnTracked, turnUncertain, rtHoldActive, cancelReq, rpcInFlight, finishCalled>>

Init ==
  /\ turnState = "idle"
  /\ turnTracked = FALSE
  /\ turnUncertain = FALSE
  /\ rtHoldActive = FALSE
  /\ cancelReq = FALSE
  /\ rpcInFlight = "none"
  /\ finishCalled = FALSE

StartAcquire ==
  /\ turnState = "idle"
  /\ ~finishCalled
  /\ turnState' = "creating"
  /\ rpcInFlight' = "pre_register"
  /\ turnUncertain' = IF Mode = "fixed" THEN TRUE ELSE FALSE
  /\ UNCHANGED <<turnTracked, rtHoldActive, cancelReq, finishCalled>>

RuntimeRegistersHold ==
  /\ turnState = "creating"
  /\ rpcInFlight = "pre_register"
  /\ rtHoldActive' = TRUE
  /\ rpcInFlight' = "post_register"
  /\ UNCHANGED <<turnState, turnTracked, turnUncertain, cancelReq, finishCalled>>

RequestCancel ==
  /\ turnState \in {"creating", "running"}
  /\ ~cancelReq
  /\ cancelReq' = TRUE
  /\ UNCHANGED <<turnState, turnTracked, turnUncertain, rtHoldActive, rpcInFlight, finishCalled>>

AcquireCompletesOrAborts ==
  /\ turnState = "creating"
  /\ \/ /\ cancelReq
        /\ IF Mode = "buggy" THEN
             /\ turnState' = "cancelling"
             /\ rpcInFlight' = "replied"
             /\ UNCHANGED <<turnTracked, turnUncertain, rtHoldActive, cancelReq, finishCalled>>
           ELSE IF Mode = "unsafe_mutant" THEN
             /\ rpcInFlight = "post_register"
             /\ turnTracked' = TRUE
             /\ turnState' = IF finishCalled THEN "closed" ELSE "cancelling"
             /\ rpcInFlight' = "replied"
             /\ UNCHANGED <<turnUncertain, rtHoldActive, cancelReq, finishCalled>>
           ELSE
             /\ rpcInFlight = "post_register"
             /\ rpcInFlight' = "replied"
             /\ IF finishCalled THEN
                  /\ rtHoldActive' = FALSE
                  /\ turnTracked' = FALSE
                  /\ turnUncertain' = FALSE
                  /\ turnState' = "closed"
                ELSE
                  /\ rtHoldActive' = rtHoldActive
                  /\ turnTracked' = TRUE
                  /\ turnUncertain' = FALSE
                  /\ turnState' = "cancelling"
             /\ UNCHANGED <<cancelReq, finishCalled>>
     \/ /\ ~cancelReq
        /\ rpcInFlight = "post_register"
        /\ rpcInFlight' = "replied"
        /\ IF Mode = "fixed" /\ finishCalled THEN
             /\ rtHoldActive' = FALSE
             /\ turnTracked' = FALSE
             /\ turnUncertain' = FALSE
             /\ turnState' = "closed"
           ELSE
             /\ rtHoldActive' = rtHoldActive
             /\ turnTracked' = TRUE
             /\ turnUncertain' = FALSE
             /\ turnState' = "running"
        /\ UNCHANGED <<cancelReq, finishCalled>>

FinishTurn ==
  /\ ~finishCalled
  /\ \/ turnState \in {"running", "cancelling"}
     \/ (turnState = "creating" /\ cancelReq)
  /\ finishCalled' = TRUE
  /\ turnState' = IF turnState = "creating" THEN "creating" ELSE "closed"
  /\ IF turnTracked THEN
       /\ rtHoldActive' = FALSE
       /\ turnTracked' = FALSE
       /\ turnUncertain' = FALSE
     ELSE
       UNCHANGED <<rtHoldActive, turnTracked, turnUncertain>>
  /\ UNCHANGED <<cancelReq, rpcInFlight>>

Next ==
  \/ StartAcquire
  \/ RuntimeRegistersHold
  \/ RequestCancel
  \/ AcquireCompletesOrAborts
  \/ FinishTurn

Spec == Init /\ [][Next]_vars /\ WF_vars(RuntimeRegistersHold \/ AcquireCompletesOrAborts \/ FinishTurn)

NoLeakedHoldAfterFinish == (turnState = "closed") => ~rtHoldActive
EventuallyClosedNoLeak == [](turnState # "idle" => <>(turnState = "closed" /\ ~rtHoldActive))
====
