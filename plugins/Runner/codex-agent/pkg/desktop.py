"""Opt-in private controls for a dedicated local app-server installation."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
import uuid
from pathlib import Path

MENU = "external.codex_menu"
PREVIOUS = "external.codex_previous"
PAGE_SIZE = 8
MENU_TTL = 1800
SOURCES = ["cli", "vscode", "appServer", "exec"]
COMMANDS = {"sessions", "resume", "current", "new", "back", "model", "models", "effort", "fast"}
HELD = "Another client owns this thread. Change settings there or release it first."
UNCERTAIN = "Desktop delivery unconfirmed. Check the original thread before sending again."
BUSY = "Thread busy or queued. Wait for it to finish and try again."
REJECTED = "The thread was busy. This message was not applied. Send it again to retry."


class DesktopError(Exception):
    """Safe to display. Never include raw RPC diagnostics or message previews."""


def authorize(ctx, owners, config, shared):
    if (
        shared
        or config["location"] != "local"
        or not config["reuse_session"]
        or config["langbot_assets_enabled"]
        or config["mcp_servers"]
        or config["model"]
        or config["reasoning_effort"]
        or config["approval_policy"] is not None
        or config["sandbox_mode"] is not None
    ):
        raise DesktopError(
            "Desktop mode requires dedicated local execution, session reuse, inherited model, effort, "
            "approval and sandbox settings, and no LangBot assets or extra MCP servers."
        )
    chat = ctx.conversation
    if not (
        chat
        and chat.bot_id
        and chat.sender_id
        # Query-backed Chats provide the Host's stable session_id even when
        # launcher fields are omitted and the conversation UUID rotates.
        and (
            (ctx.event.source == "host_adapter" and chat.session_id == f"person_{chat.sender_id}")
            or (ctx.event.source == "platform" and chat.conversation_id == f"person_{chat.sender_id}")
        )
        and chat.launcher_type in (None, "person")
        and chat.launcher_id in (None, chat.sender_id)
        and chat.sender_id == owners.get(chat.bot_id)
        and ctx.actor
        and ctx.actor.actor_type == "user"
        and ctx.actor.actor_id == chat.sender_id
        and ctx.event.event_type == "message.received"
    ):
        raise DesktopError("Desktop mode is restricted to the configured private chat.")


def parse(text):
    parts = text.split(maxsplit=1)
    if not parts or not parts[0].startswith("/"):
        return None
    name = parts[0][1:].lower()
    if name == "codex":
        parts = parts[1].split(maxsplit=1) if len(parts) > 1 else [""]
        name = parts[0].lower()
        if name not in COMMANDS:
            raise DesktopError("Unknown desktop command.")
    if name in COMMANDS:
        return name, parts[1].strip() if len(parts) > 1 else ""
    return None


def title(row):
    # A preview can contain the entire initial user prompt.
    name = row.get("name") or ""
    if not name or name.strip() == (row.get("preview") or "").strip():
        return "Untitled"
    name = re.sub(r"(?i)https?://\S+|(?:sk-|ghp_|github_pat_)\S+|[\w.-]+@[\w.-]+|[a-z0-9_-]{32,}", "…", name)
    return " ".join(name.split())[:60]


def valid_id(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value))


async def threads(client, **filters):
    cursor = None
    while True:
        page = await client.request(
            "thread/list",
            {
                "currentAccountOnly": True,
                "archived": False,
                "sourceKinds": SOURCES,
                "sortKey": "updated_at",
                "limit": 100,
                "cursor": cursor,
                **filters,
            },
        )
        for row in page["data"]:
            if (
                valid_id(row.get("id"))
                and row.get("source") in SOURCES
                and not row.get("parentThreadId")
                and not row.get("attachedToThreadId")
                and not row.get("ephemeral")
                and row.get("cwd")
                and Path(row["cwd"]).is_absolute()
            ):
                yield row
        cursor = page.get("nextCursor")
        if not cursor:
            return


async def lookup(client, sid):
    if valid_id(sid):
        async with contextlib.aclosing(threads(client, includedThreadIds=[sid])) as rows:
            async for row in rows:
                if row["id"] == sid:
                    return row
    raise DesktopError("Thread unavailable. Use /sessions to select an accessible thread.")


async def ready(client, row, *, handoff=False):
    if not Path(row["cwd"]).is_dir():
        raise DesktopError("The original working directory is unavailable.")
    params = {"threadId": row["id"], "limit": 1}
    turns = await client.request("thread/turns/list", {**params, "sortDirection": "desc", "itemsView": "notLoaded"})
    allowed = {"completed"} if handoff else {"completed", "failed", "interrupted"}
    if not turns["data"] or turns["data"][0]["status"] not in allowed:
        raise DesktopError(BUSY)
    if (await client.request("thread/queue/list", params))["data"]:
        raise DesktopError(BUSY)


async def menu(client, arg, current):
    match = re.fullmatch(r"(.*?)(?:\s*--page\s+([1-9]\d{0,3}))?", arg)
    if not match or "--page" in match[1]:
        raise DesktopError("Usage: /sessions [words] [--page N]")
    words = match[1].casefold().split()
    page = int(match[2] or 1)
    start = (page - 1) * PAGE_SIZE
    ids, lines = [], []
    count = 0
    async for row in threads(client):
        label = title(row)
        if not all(word in (label + " " + row["cwd"]).casefold() for word in words):
            continue
        if start <= count < start + PAGE_SIZE:
            ids.append(row["id"])
            star = " *" if row["id"] == current else ""
            lines.append(f"{len(ids)}. {label} · {Path(row['cwd']).name}{star}")
        count += 1
    reply = [f"Threads · {count} · page {page}", *lines]
    if ids:
        reply.append("/resume 1 · valid for 30 minutes")
    if count > start + PAGE_SIZE:
        reply.append(f"/sessions {match[1].strip()} --page {page + 1}")
    return "\n".join(reply), {MENU: {"ids": ids, "time": time.time()}}


def select(arg, saved):
    if valid_id(arg):
        return arg
    if not re.fullmatch("[1-8]", arg):
        raise DesktopError("Usage: /resume <number or thread ID>")
    if not saved or not 0 <= time.time() - saved["time"] < MENU_TTL or int(arg) > len(saved["ids"]):
        raise DesktopError("No valid selection. Refresh /sessions first.")
    return saved["ids"][int(arg) - 1]


async def catalog(client):
    models = {}
    cursor = None
    while True:
        result = await client.request("model/list", {"cursor": cursor, "includeHidden": False})
        for item in result["data"]:
            model = item.get("model") or item.get("id")
            if not item.get("hidden") and model:
                models[model] = (
                    [x["reasoningEffort"] for x in item.get("supportedReasoningEfforts", [])],
                    {x["id"] for x in item.get("serviceTiers", [])},
                )
        cursor = result.get("nextCursor")
        if not cursor:
            break
    if not models:
        raise DesktopError("No models available.")
    return models


def display(model, effort, tier):
    speed = {"priority": "on", "fast": "on", "default": "off"}.get(tier, tier or "unknown")
    return f"Model: {model or 'unknown'}\nEffort: {effort or 'unknown'}\nFast: {speed}"


def recorded_tier(home, row):
    # thread/list currently omits serviceTier. Never guess from the global configuration.
    path = Path(row.get("path") or "")
    if not path.name.endswith(f"-{row['id']}.jsonl") or not path.resolve().is_relative_to(
        (home / "sessions").resolve()
    ):
        return None
    tier = None
    with contextlib.suppress(OSError), path.open("rb") as stream:
        for line in stream:
            if b"thread_settings_applied" not in line[:300]:
                continue
            with contextlib.suppress(ValueError, AttributeError, KeyError):
                event = json.loads(line)
                data = event.get("payload", {})
                if (
                    event.get("type") == "event_msg"
                    and data.get("type") == "thread_settings_applied"
                    and data.get("thread_id") in (None, row["id"])
                ):
                    tier = data["thread_settings"].get("service_tier")
    return tier


async def resume(client, row):
    result = await client.request("thread/resume", {"threadId": row["id"], "excludeTurns": True})
    if result["thread"]["id"] != row["id"] or result.get("cwd") != row["cwd"]:
        raise DesktopError("Unexpected thread or working directory. Stopped.")
    return result


async def describe(client, home, current):
    """Report capabilities for exactly the selected model, without resuming the thread."""
    if not current:
        return {}
    row = await lookup(client, current)
    models = await catalog(client)
    model = row.get("model")

    def setting(value, allowed):
        return {"current": value, "allowed": list(allowed), "scope": "session", "writable": True}

    settings = {"model": setting(model, models)}
    efforts, tiers = models.get(model, ([], set()))
    if efforts:
        settings["effort"] = setting(row.get("reasoningEffort"), efforts)
    if "priority" in tiers:
        tier = row.get("serviceTier") or await asyncio.to_thread(recorded_tier, home, row)
        speed = {"priority": "on", "fast": "on", "default": "off"}.get(tier)
        settings["fast"] = setting(speed, ["on", "off"])
    return settings


async def change(client, row, name, arg):
    models = await catalog(client)
    if name == "model" and arg not in models:
        raise DesktopError("Unknown model. Check /models.")
    if name == "fast" and arg not in ("on", "off"):
        raise DesktopError("Usage: /fast on|off")
    await ready(client, row)
    info = await resume(client, row)
    values = {k: info.get(k) for k in ("model", "reasoningEffort", "serviceTier")}
    key = {"model": "model", "effort": "reasoningEffort", "fast": "serviceTier"}[name]
    values[key] = {"on": "priority", "off": "default"}[arg] if name == "fast" else arg
    if values["model"] not in models:
        raise DesktopError("Choose an available model with /model first.")
    efforts, tiers = models[values["model"]]
    if name == "fast" and "priority" not in tiers:
        raise DesktopError("Unsupported speed for the selected model.")
    if values["reasoningEffort"] and values["reasoningEffort"] not in efforts:
        raise DesktopError("Supported effort levels: " + ", ".join(efforts))
    if values["serviceTier"] not in (None, "default", *tiers):
        raise DesktopError("Unsupported speed. Try /fast off.")
    if values[key] != info.get(key):
        field = "effort" if name == "effort" else key
        await client.request("thread/settings/update", {"threadId": row["id"], field: values[key]})
        confirmed = await resume(client, row)
        if any(confirmed.get(k) != v for k, v in values.items()):
            raise DesktopError("Settings not confirmed. Check /model before continuing.")
    return display(values["model"], values["reasoningEffort"], values["serviceTier"])


async def control(client, home, state, key, command):
    name, arg = command
    current = state.get(key)
    if name in ("new", "models", "current", "back") and arg:
        raise DesktopError(f"Usage: /{name}")
    if name == "sessions":
        return await menu(client, arg, current)
    if name == "new":
        return "The next message starts a new thread.", {PREVIOUS: current or state.get(PREVIOUS, ""), key: ""}
    if name in ("resume", "back"):
        target = state.get(PREVIOUS) if name == "back" else select(arg, state.get(MENU))
        if not target:
            raise DesktopError("No previous thread.")
        row = await lookup(client, target)
        await ready(client, row)
        changes = {} if current == target else {PREVIOUS: current or state.get(PREVIOUS, ""), key: target}
        return f"Selected {title(row)}\n{row['cwd']}\n{target}", changes
    if name == "models":
        selected = None
        if current:
            with contextlib.suppress(DesktopError):
                selected = (await lookup(client, current)).get("model")
        lines = [
            ("* " if model == selected else "") + model + (" · Fast" if "priority" in tiers else "")
            for model, (_, tiers) in (await catalog(client)).items()
        ]
        return "\n".join(lines), {}
    if not current:
        raise DesktopError("Send a message or select a thread with /resume first.")
    row = await lookup(client, current)
    if name == "current":
        return f"{title(row)}\n{row['cwd']}\n{current}", {}
    if not arg:
        if name == "effort":
            efforts, _ = (await catalog(client)).get(row.get("model"), ([], set()))
            if not efforts:
                raise DesktopError("Unsupported effort for the selected model.")
            return display(
                row.get("model"), row.get("reasoningEffort"), row.get("serviceTier")
            ) + "\nAllowed: " + ", ".join(efforts), {}
        if name == "fast":
            _, tiers = (await catalog(client)).get(row.get("model"), ([], set()))
            if "priority" not in tiers:
                raise DesktopError("Unsupported speed for the selected model.")
        tier = row.get("serviceTier") or await asyncio.to_thread(recorded_tier, home, row)
        return display(row.get("model"), row.get("reasoningEffort"), tier), {}
    return await change(client, row, name, arg), {}


async def withdraw(client, sid, cid, qid):
    """Only remove our own pending submission, never interrupt a running turn."""
    async with asyncio.timeout(3):
        page = await client.request("thread/queue/list", {"threadId": sid})
        for entry in page["data"]:
            if entry.get("clientUserMessageId") == cid and (not qid or entry["id"] == qid):
                result = await client.request(
                    "thread/queue/delete", {"threadId": sid, "queuedSubmissionId": entry["id"]}
                )
                return result.get("deleted") is True
    return False


async def enqueue(client, row, prompt, pickup_timeout=35):
    await ready(client, row, handoff=True)
    sid = row["id"]
    cid = str(uuid.uuid4())
    qid = None
    pending = True
    try:
        response = await client.request(
            "thread/queue/add",
            {
                "threadId": sid,
                "clientUserMessageId": cid,
                "input": [{"type": "text", "text": prompt, "text_elements": []}],
            },
        )
        entry = response["queuedSubmission"]
        if entry.get("clientUserMessageId") != cid or not entry.get("id"):
            raise DesktopError(UNCERTAIN)
        qid = entry["id"]
        deadline = time.monotonic() + pickup_timeout
        while True:
            turns = await client.request(
                "thread/turns/list",
                {
                    "threadId": sid,
                    "limit": 4,
                    "sortDirection": "desc",
                    "itemsView": "summary",
                },
            )
            for turn in turns["data"]:
                users = [i for i in turn["items"] if i["type"] == "userMessage"]
                if not any(u.get("clientId") == cid for u in users):
                    continue
                pending = False
                # An independent reader can report "interrupted" while the writer is
                # still appending a live turn. Only a completed final answer is authoritative.
                if len(users) != 1 or turn["status"] == "failed":
                    raise DesktopError(UNCERTAIN)
                if turn["status"] == "completed":
                    answers = [
                        i["text"]
                        for i in turn["items"]
                        if i["type"] == "agentMessage" and i.get("phase") == "final_answer" and i.get("text")
                    ]
                    if len(answers) != 1:
                        raise DesktopError(UNCERTAIN)
                    return answers[0]
            if pending and time.monotonic() >= deadline:
                pending = False
                if await withdraw(client, sid, cid, qid):
                    raise DesktopError("Desktop did not pick up the message. Submission withdrawn.")
                raise DesktopError(UNCERTAIN)
            await asyncio.sleep(1)
    except DesktopError:
        raise
    except Exception as exc:
        raise DesktopError(UNCERTAIN) from exc
    finally:
        if pending:
            with contextlib.suppress(Exception):
                await withdraw(client, sid, cid, qid)
