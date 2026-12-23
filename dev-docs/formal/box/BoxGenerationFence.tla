---- MODULE BoxGenerationFence ----
EXTENDS Naturals, Sequences

CONSTANTS Mode \* "buggy" | "fixed" | "unsafe_mutant"

VARIABLES
  rtGen,          \* Runtime session generation (0 = none, >=1 = active)
  rtPlacement,    \* Runtime placement generation for this workspace (1 or 2)
  rtTimeoutGen,   \* Trusted timeout-retirement record: 0 = none/cleared, >0 = generation retired by timeout
  bGen,           \* Array [1..2 -> Nat]: binding expected generation for Run 1 and Run 2
  bReset,         \* Array [1..2 -> BOOLEAN]: timed_out_reset flag per run
  bClosed,        \* Array [1..2 -> BOOLEAN]: run_files_closing / closed per run
  bState,         \* Array [1..2 -> {"running", "stale_rejected", "done", "failed"}]
  nextGen,        \* Next generation counter
  hostPlacement   \* Current workspace placement generation on Core (1 or 2)

vars == <<rtGen, rtPlacement, rtTimeoutGen, bGen, bReset, bClosed, bState, nextGen, hostPlacement>>

Runs == {1, 2}

Init ==
  /\ rtGen = 1
  /\ rtPlacement = 1
  /\ rtTimeoutGen = 0
  /\ bGen = [r \in Runs |-> 1]
  /\ bReset = [r \in Runs |-> FALSE]
  /\ bClosed = [r \in Runs |-> FALSE]
  /\ bState = [r \in Runs |-> "running"]
  /\ nextGen = 2
  /\ hostPlacement = 1

Exec(r) ==
  /\ bState[r] = "running"
  /\ ~bClosed[r]
  /\ ~bReset[r]
  /\ \/ /\ rtGen # 0
        /\ rtPlacement = hostPlacement
        /\ bGen[r] = rtGen
        /\ \/ UNCHANGED vars
           \/ \* Command timeout: Runtime retires rtGen and records trusted timeout retirement
              /\ rtTimeoutGen' = rtGen
              /\ rtGen' = 0
              /\ bReset' = [bReset EXCEPT ![r] = TRUE]
              /\ UNCHANGED <<rtPlacement, bGen, bClosed, bState, nextGen, hostPlacement>>
     \/ \* Rejected because session retired, generation mismatch, or placement stale
        /\ (rtGen = 0 \/ bGen[r] # rtGen \/ rtPlacement # hostPlacement)
        /\ IF Mode = "buggy" THEN
             /\ bState' = [bState EXCEPT ![r] = "failed"]
             /\ UNCHANGED <<rtGen, rtPlacement, rtTimeoutGen, bGen, bReset, bClosed, nextGen, hostPlacement>>
           ELSE IF (rtTimeoutGen = bGen[r] /\ rtPlacement = hostPlacement) THEN
             \* Trusted timeout-retirement record matches this run's generation and placement!
             /\ bState' = [bState EXCEPT ![r] = "stale_rejected"]
             /\ UNCHANGED <<rtGen, rtPlacement, rtTimeoutGen, bGen, bReset, bClosed, nextGen, hostPlacement>>
           ELSE
             \* External delete or stale placement: MUST stay failed/fenced!
             /\ bState' = [bState EXCEPT ![r] = "done"]
             /\ bClosed' = [bClosed EXCEPT ![r] = TRUE]
             /\ UNCHANGED <<rtGen, rtPlacement, rtTimeoutGen, bGen, bReset, nextGen, hostPlacement>>

\* External deletion clears any timeout retirement record and kills the session
ExternalDelete ==
  /\ rtGen # 0
  /\ rtGen' = 0
  /\ rtTimeoutGen' = 0
  /\ UNCHANGED <<rtPlacement, bGen, bReset, bClosed, bState, nextGen, hostPlacement>>

Recover(r) ==
  /\ \/ (bState[r] = "running" /\ bReset[r] = TRUE)
     \/ (Mode # "buggy" /\ bState[r] = "stale_rejected")
     \/ (Mode = "unsafe_mutant" /\ bClosed[r] /\ bState[r] = "done")
  /\ IF Mode = "unsafe_mutant" THEN
       \* Unsafe mutant: recovers even if closed or external delete!
       /\ LET newG == IF rtGen = 0 \/ rtPlacement # hostPlacement THEN nextGen ELSE rtGen IN
          /\ rtGen' = newG
          /\ nextGen' = IF newG = nextGen THEN nextGen + 1 ELSE nextGen
          /\ rtPlacement' = hostPlacement
          /\ bGen' = [bGen EXCEPT ![r] = newG]
          /\ bReset' = [bReset EXCEPT ![r] = FALSE]
          /\ bState' = [bState EXCEPT ![r] = "running"]
          /\ UNCHANGED <<rtTimeoutGen, bClosed, hostPlacement>>
     ELSE
       /\ ~bClosed[r]
       /\ LET newG == IF rtGen = 0 \/ rtPlacement # hostPlacement THEN nextGen ELSE rtGen IN
          /\ rtGen' = newG
          /\ nextGen' = IF newG = nextGen THEN nextGen + 1 ELSE nextGen
          /\ rtPlacement' = hostPlacement
          \* Preserve rtTimeoutGen only if another run still held the old timeout gen? No, wait:
          \* if rtGen was 0 (recreating after timeout), new session becomes rtGen; rtTimeoutGen stays equal to old timeout gen for sibling until external delete or another timeout!
          /\ bGen' = [bGen EXCEPT ![r] = newG]
          /\ bReset' = [bReset EXCEPT ![r] = FALSE]
          /\ bState' = [bState EXCEPT ![r] = "running"]
          /\ UNCHANGED <<rtTimeoutGen, bClosed, hostPlacement>>

AdvancePlacement ==
  /\ hostPlacement = 1
  /\ hostPlacement' = 2
  /\ UNCHANGED <<rtGen, rtPlacement, rtTimeoutGen, bGen, bReset, bClosed, bState, nextGen>>

FinishRun(r) ==
  /\ bState[r] \in {"running", "stale_rejected"}
  /\ ~bClosed[r]
  /\ bClosed' = [bClosed EXCEPT ![r] = TRUE]
  /\ bState' = [bState EXCEPT ![r] = "done"]
  /\ UNCHANGED <<rtGen, rtPlacement, rtTimeoutGen, bGen, bReset, nextGen, hostPlacement>>

Next ==
  \/ (\E r \in Runs : Exec(r) \/ Recover(r) \/ FinishRun(r))
  \/ ExternalDelete
  \/ AdvancePlacement

Spec == Init /\ [][Next]_vars /\ WF_vars(\E r \in Runs : Recover(r) \/ FinishRun(r))

StateBound == nextGen <= 4

NoPermanentFailure == \A r \in Runs : bState[r] # "failed"
NoExecOnClosedRun == \A r \in Runs : bClosed[r] => bState[r] = "done"
NoStuckStale == \A r \in Runs : [](bState[r] = "stale_rejected" => <>(bState[r] \in {"running", "done"}))
====
