"""Process fixture for the local desktop RPC contract. Uses only pytest's temp directory."""

import json
import os
import sys
from pathlib import Path

home = Path(os.environ["CODEX_HOME"])
db = home / "fixture.json"
rows = json.loads(db.read_text())
mode = os.environ.get("TEST_MODE")
submission = None
polled = False


def send(**data):
    print(json.dumps({"jsonrpc": "2.0", **data}), flush=True)


def turn(cid, status="completed"):
    return {
        "status": status,
        "items": [
            {"type": "userMessage", "clientId": cid},
            {"type": "agentMessage", "phase": "commentary", "text": "unrelated"},
            {"type": "agentMessage", "phase": "final_answer", "text": "queued reply" if cid else "another turn"},
        ],
    }


for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    args = request.get("params", {})
    with (home / "rpc.log").open("a") as log:
        print(json.dumps([method, args]), file=log)
    if "id" not in request:
        continue
    sid = args.get("threadId")
    result = {}
    if method == "thread/list":
        assert args["currentAccountOnly"] and not args["archived"]
        data = [v for k, v in rows.items() if k in args.get("includedThreadIds", rows)]
        result = {
            "data": data[4:] if args["cursor"] else data[:4],
            "nextCursor": "more" if len(data) > 4 and not args["cursor"] else None,
        }
    elif method == "thread/turns/list":
        turns = [turn(None, "inProgress" if mode == "busy" else "completed")]
        if submission:
            turns.append(turn(submission["clientUserMessageId"], "completed" if polled else "interrupted"))
            polled = True
        result = {"data": turns}
    elif method == "thread/queue/list":
        result = {"data": [{"id": "pending"}] if mode == "queued" else []}
    elif method == "thread/queue/add":
        submission = {"id": "ours", "clientUserMessageId": args["clientUserMessageId"]}
        result = {"queuedSubmission": submission}
    elif method == "model/list":
        result = {
            "data": [
                {
                    "model": name,
                    "hidden": name == "hidden",
                    "supportedReasoningEfforts": [{"reasoningEffort": "high"}, {"reasoningEffort": "medium"}],
                    "serviceTiers": [] if name == "slow" else [{"id": "priority"}],
                }
                for name in ("alpha", "beta", "slow", "hidden")
            ]
        }
    elif method == "thread/resume":
        assert args == {"threadId": sid, "excludeTurns": True}
        if mode in ("held", "failure"):
            message = f"thread {sid} already has an active writer" if mode == "held" else "sensitive upstream failure"
            send(id=request["id"], error={"code": -1, "message": message})
            continue
        result = {**rows[sid], "thread": {"id": "mismatch" if mode == "wrong-id" else sid}}
        if mode == "wrong-cwd":
            result["cwd"] = "/other"
    elif method == "thread/settings/update":
        if mode != "ignored":
            for k, v in args.items():
                if k != "threadId":
                    rows[sid]["reasoningEffort" if k == "effort" else k] = v
            db.write_text(json.dumps(rows))
    elif method == "thread/start":
        result = {"thread": {"id": next(iter(rows))}}
    elif method == "turn/start":
        send(id=request["id"], result={})
        send(method="turn/started", params={"threadId": sid})
        send(
            method="item/completed",
            params={
                "threadId": sid,
                "item": {"type": "agentMessage", "text": "direct reply", "id": "1", "phase": "final_answer"},
            },
        )
        send(method="turn/completed", params={"threadId": sid, "turn": {"status": "completed"}})
        continue
    send(id=request["id"], result=result)
