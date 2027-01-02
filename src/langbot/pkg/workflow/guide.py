"""How to write a workflow, for whoever builds one without the editor.

Every step type has an entry: what it does, its config, what it outputs, and an
example that is valid as it stands.
"""

RULES = """A workflow is {nodes, edges, settings?}.
Node: {id, type, name, config}. Ids are unique, lowercase like reply_1. Names are short, in the user's language.
Edge: {from, to, branch?}. One next step per slot; branches may meet again later; no cycles.
Start steps say when it runs; a canvas may hold several, each with its own flow. Only starts have no incoming edge.
Branching steps (condition, classify, ask) need branch on each outgoing edge: an id from their rows, or "else".
A loop step has branch "each" (runs per item; when that path ends the next item starts) and "else" (after the last item).
Variables: "{{ step_id.output }}" inside any text. Only steps before this one on the path. Use "trigger" instead of the
start id in steps that several starts share. Reach into values with dots: {{ http_1.json.items.0.name }}. A value that is one lone reference keeps its type.
Jinja is limited to filters default, length, join-free loops and if; no function calls, no * ** %.
Settings: [{key, type: text|number|boolean|choice|list|secret, value}], read as {{ settings.key }}. Put what people
change often here. Never put a credential in a step: add a secret setting with an empty value, reference it, and tell the
user to fill it in under workflow settings.
Schedules run in the timezone of the workflow (IANA name given when saving, default UTC): set it for
the user, e.g. Asia/Shanghai, and say which one you chose.
Any step except start, condition, handoff, dispatch_agent and agent_receipt may have on_error: "continue" (then {{ id.error }} says why)."""

START_OUTPUTS = (
    'text sender_id sender_name is_group group_id chat_type chat_id message_id platform bot_uuid images voice'
)

EVENTS = {
    'message.edited': 'message_id chat_type chat_id editor.id editor.nickname group.id group.name',
    'message.deleted': 'message_id chat_type chat_id operator.id operator.nickname group.id group.name',
    'message.reaction': 'message_id chat_type chat_id reaction is_add user.id user.nickname group.id group.name',
    'group.member_joined': 'group.id group.name member.id member.nickname inviter.id inviter.nickname join_type',
    'group.member_left': 'group.id group.name member.id member.nickname is_kicked operator.id operator.nickname',
    'group.member_banned': 'group.id group.name member.id member.nickname operator.id operator.nickname duration',
    'group.info_updated': 'group.id group.name changed_fields operator.id operator.nickname',
    'friend.request_received': 'request_id user.id user.nickname message',
    'friend.added': 'user.id user.nickname',
    'friend.removed': 'user.id user.nickname',
    'bot.invited_to_group': 'group.id group.name inviter.id inviter.nickname request_id',
    'bot.removed_from_group': 'group.id group.name operator.id operator.nickname',
    'bot.muted': 'group.id group.name operator.id operator.nickname duration',
    'bot.unmuted': 'group.id group.name operator.id operator.nickname',
    'feedback.received': 'feedback_type feedback_content user_id message_id',
    'platform.specific': 'action data',
}

# type: (what it does, config, outputs, example config)
STEPS: dict[str, tuple[str, str, str, dict]] = {
    'start': (
        'When the flow runs.',
        'type: message | event | command | schedule | webhook. '
        'event: events (one event name per start; topic "events"). '
        'command: name without "/", aliases?, args? [{name, required}], description?, admin_only?. '
        'schedule: cron (5 fields) or every (minutes), bot_uuid, targets [{type: group|person, id}]. '
        'webhook: bot_uuid (the address is made when saving).',
        START_OUTPUTS + '; event.<field> for events; args.<name> for commands; payload.<field> for webhooks',
        {'type': 'message'},
    ),
    'reply': (
        'Answer where the event came from. Works for messages and events.',
        'text; quote?: true quotes the original message',
        'sent',
        {'text': 'Hello {{ trigger.sender_name }}'},
    ),
    'send': (
        'Send to another chat.',
        'target_type: group | person, target_id, text, bot_uuid? (default: the bot that received the event)',
        'sent',
        {'target_type': 'group', 'target_id': '123456', 'text': 'New: {{ trigger.text }}'},
    ),
    'ask': (
        'Ask with buttons or a form and wait for the answer. Branches by option id; "else" without an answer.',
        'text, mode: choice | form. choice: options [{id, label}]. '
        'form: fields [{key, type: text|number|boolean|choice, description, options?, required?}] and '
        'options [{id: submitted, label}]. timeout: minutes (1-1440, default 10), responders: actor | any',
        'answer answered, and the keys of a form',
        {'text': 'What do you need?', 'options': [{'id': 'buy', 'label': 'Buy'}, {'id': 'return', 'label': 'Return'}]},
    ),
    'condition': (
        'Branch by rules, first matching case wins, otherwise "else".',
        'cases [{id, label, match: all | any, rules [{left, op, right}]}]. op: equals not_equals contains not_contains '
        'starts_with ends_with regex gt gte lt lte is_true is_false is_empty not_empty count_gte count_lte',
        'matched',
        {
            'cases': [
                {
                    'id': 'price',
                    'label': 'Asks about price',
                    'match': 'any',
                    'rules': [{'left': '{{ trigger.text }}', 'op': 'contains', 'right': 'price'}],
                }
            ]
        },
    ),
    'classify': (
        'A model picks a category; branches by category id, otherwise "else".',
        'categories [{id, label, description}], input? (default: the message), instruction?, model_uuid?',
        'category',
        {
            'input': '{{ trigger.text }}',
            'categories': [{'id': 'sales', 'label': 'Sales', 'description': 'Wants to buy'}],
        },
    ),
    'extract': (
        'A model fills in fields from text.',
        'fields [{key, type: text|number|boolean|choice|list, description, options?, min?, max?, required?}], input?, '
        'instruction?, model_uuid?',
        'the field keys, ok',
        {'input': '{{ trigger.text }}', 'fields': [{'key': 'order', 'type': 'text', 'description': 'Order number'}]},
    ),
    'agent': (
        'An AI that thinks and uses tools and knowledge. The usual way to let AI answer.',
        'instructions (its system prompt), input, deliver: reply (sends the answer, streaming) | collect (only for later '
        'steps), use_history?, model_uuid?, tools? [names from topic "tools"], knowledge_bases? [uuid], '
        'fields? (answer as separate fields, like extract)',
        'text, and the field keys with ok. With fields the answer is only those fields: add one for what to tell the user and '
        'reply with it, not with text',
        {'instructions': 'You are a helpful assistant.', 'input': '{{ trigger.text }}', 'deliver': 'reply'},
    ),
    'llm': (
        'One prompt, one answer, no tools.',
        "prompt, use_history?, use_images?, remove_think? (true: without the model's thinking; usual for replies), reasoning? "
        '(how much it thinks, if the model offers it: disabled, enabled, minimal, low, medium, high, xhigh, max), '
        'temperature?, max_tokens?, model_uuid?',
        'text',
        {'prompt': 'Summarize: {{ trigger.text }}', 'use_history': False, 'remove_think': True},
    ),
    'call': (
        'Run an existing Agent, Chat, workflow or plugin processor and go on.',
        'target_type: agent | chat | workflow | event_processor, target_uuid, text?, deliver: reply | collect',
        'text',
        {'target_type': 'agent', 'target_uuid': 'uuid of an existing Agent', 'deliver': 'reply'},
    ),
    'dispatch_agent': (
        'Queue a saved Agent for a permitted message and continue.',
        'Fixed target_uuid, bot_uuid, allowed_chats (group:ID or person:ID), allowed_senders (IDs), '
        'input_files? (exact names), ttl_seconds? (1-3600). One entry per line. Only text? accepts templates.',
        'request_id run_id status',
        {'target_uuid': 'agent-id', 'bot_uuid': 'bot-id', 'allowed_chats': 'group:team', 'allowed_senders': 'user-id'},
    ),
    'agent_receipt': (
        'Look up, wait for or cancel a dispatch from this execution.',
        'Fixed dispatch_id (upstream step ID on every path), action? wait | check | cancel, '
        'reply_files? (one exact published name per line, wait only, original chat).',
        'request_id run_id status output_artifact_ids delivery message_id',
        {'dispatch_id': 'dispatch_1', 'action': 'wait'},
    ),
    'knowledge': (
        'Search a knowledge base.',
        'kb_uuid, query, top_k?',
        'text chunks',
        {'kb_uuid': 'uuid of an existing knowledge base', 'query': '{{ trigger.text }}', 'top_k': 5},
    ),
    'tool': (
        'One tool of a plugin or MCP server.',
        'tool, source, source_id (from topic "tools"), params',
        'text result',
        {'tool': 'search', 'source': 'plugin', 'source_id': 'author/name', 'params': {'query': '{{ trigger.text }}'}},
    ),
    'operation': (
        'One operation of LangBot itself: storage, bots, chats, knowledge bases, monitoring.',
        'operation (from topic "operations"), params',
        'text result',
        {
            'operation': 'execution.set_binary_storage',
            'params': {'owner_type': 'workspace', 'key': 'last', 'value': '{{ trigger.text }}'},
        },
    ),
    'platform': (
        'Something on the chat platform. Event actions (event_*) act on the event itself and need no ids.',
        'action (from topic "platform_actions"), params, bot_uuid?',
        'result (result.id, result.nickname for users; result.id, result.name for groups)',
        {'action': 'event_get_actor', 'params': {}},
    ),
    'remember': (
        'Keep values: sign-ins, counts, rankings, state of a conversation.',
        'scope: run | user | session | bot_user | group | workflow, '
        'items [{key, op: set | increment | append | remove | delete, value}], expires?: "day" or hours',
        'read later and in later runs as {{ memory.<scope>.<key> }}',
        {'scope': 'user', 'items': [{'key': 'count', 'op': 'increment', 'value': '1'}], 'expires': 'day'},
    ),
    'set': (
        'Named values of this run; branches that set the same name share it.',
        'items [{key, type: text | number | boolean, value}]',
        'read as {{ memory.run.<key> }}',
        {'items': [{'key': 'greeting', 'type': 'text', 'value': 'Hi'}]},
    ),
    'transform': (
        'Turn one value into another.',
        'mode: map (rows [{from, to}], fallback) | default (fallback) | find (kind: phone email url number date custom, '
        'pattern?, all?) | replace (find, with) | split / join (separator) | item (position) | count | number | round '
        '(digits) | calc (op: add subtract multiply divide, by) | date (format) | upper | lower | trim | parse_json; '
        'input (not for date)',
        'value',
        {'mode': 'find', 'kind': 'phone', 'input': '{{ trigger.text }}'},
    ),
    'random': (
        'Pick at random.',
        'mode: pick | seeded_pick (same all day per seed) | number; items, weights?, seed?, min, max',
        'value',
        {'mode': 'pick', 'items': ['Good luck', 'Take it easy']},
    ),
    'history': (
        'Recent messages of this chat.',
        'scope: conversation | group, limit (1-1000), since_hours?',
        'text messages count',
        {'scope': 'conversation', 'limit': 50},
    ),
    'http': (
        'Call an HTTP API.',
        'method, url, headers? [{key, value}], body?, timeout? (seconds, at most 30)',
        'status body json',
        {'method': 'GET', 'url': 'https://example.com/api?q={{ trigger.text }}'},
    ),
    'code': (
        'Python in the sandbox: the body of main(inputs), returning a dict.',
        'code, inputs {name: value}, outputs [keys of the dict]',
        'the keys in outputs',
        {
            'code': 'return {"total": len(inputs["text"])}',
            'inputs': {'text': '{{ trigger.text }}'},
            'outputs': ['total'],
        },
    ),
    'convert': (
        'Render text or HTML as an image.',
        'mode: text_image or html, input, template?, width?, data?',
        'image, images, width, height, text (original if PIL fails), code and reason (size fallback)',
        {'mode': 'text_image', 'input': '{{ trigger.text }}'},
    ),
    'tts': (
        'Read text aloud.',
        'model_uuid, text, voice?',
        'voice',
        {'model_uuid': 'uuid of a TTS model', 'text': 'Hi'},
    ),
    'asr': (
        'Turn a voice message into text.',
        'model_uuid, voice',
        'text',
        {'model_uuid': 'uuid of an ASR model', 'voice': '{{ trigger.voice }}'},
    ),
    'loop': (
        'Repeat the steps after branch each for every item, then go on at branch else.',
        'items: a list, lines of text, a JSON list or a number of times; limit? (default 100, at most 500)',
        'item index count items results (outputs of the last step of each pass, after the loop)',
        {'items': '{{ trigger.text }}', 'limit': 50},
    ),
    'delay': (
        'Wait before the next step. Test runs do not wait. A restart of LangBot drops a waiting run.',
        'amount, unit: seconds | minutes | hours (at most 24 hours in total)',
        'waited',
        {'amount': 10, 'unit': 'minutes'},
    ),
    'table': (
        'Read and write a data table of the workspace (workflow.table.* operations manage tables).',
        'table (uuid), action: insert | find | update | delete | count, values {column: value} for insert and update, '
        'filters [{column, op: equals | not_equals | contains | not_contains | gt | gte | lt | lte | is_empty | '
        'not_empty, value}], row_id?, order_by?, descending?, limit? (1-200). update and delete need row_id or filters',
        'rows row count id',
        {
            'table': 'uuid of a data table',
            'action': 'find',
            'filters': [{'column': 'user_id', 'op': 'equals', 'value': '{{ trigger.sender_id }}'}],
            'limit': 1,
        },
    ),
    'handoff': (
        'Hand the message over and end. Prefer call.',
        'target_type: agent | chat | workflow, target_uuid, text?',
        '',
        {'target_type': 'chat', 'target_uuid': 'uuid of an existing Chat'},
    ),
}


def overview() -> dict:
    return {
        'rules': RULES,
        'steps': {kind: entry[0] for kind, entry in STEPS.items() if kind != 'handoff'},
        'topics': 'Ask for step types, or events, tools, operations, platform_actions (with query to narrow).',
    }


def step_guide(kind: str) -> dict:
    purpose, config, outputs, example = STEPS[kind]
    return {'purpose': purpose, 'config': config, 'outputs': outputs, 'example': example}
