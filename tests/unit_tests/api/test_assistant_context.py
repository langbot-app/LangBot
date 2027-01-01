import json

from langbot.pkg.api.http.service.assistant_context import model_context


def test_old_attachment_parts_do_not_replay_when_following_up():
    stored = [
        {
            'role': 'user',
            'content': [
                {'type': 'text', 'text': 'Summarize these files'},
                {'type': 'text', 'text': '\n\nExtracted text from attachment "notes.txt":\nold document'},
                {'type': 'image_base64', 'image_url': {'url': '/api/v1/files/media/previous.png'}},
            ],
        },
        {'role': 'user', 'content': 'Follow up'},
    ]
    previous, _ = model_context(stored)
    assert 'Summarize these files' in previous.content
    assert 'old document' not in previous.content
    assert 'previous.png' not in previous.content
    assert len(stored[0]['content']) == 3


def test_compaction_keeps_only_the_current_file_reference():
    item = {'name': 'current.txt', 'mime_type': 'text/plain', 'body': 'private contents'}
    messages = [
        {'role': 'user', 'content': 'Earlier', 'input_attachments': {'old': item}},
        {'role': 'user', 'content': 'x' * 2000, 'input_attachments': {'new': item}},
        {'role': 'assistant', 'content': 'y' * 64000},
    ]
    users = [msg.content for msg in model_context(messages) if msg.role == 'user']
    assert users[0] == 'Earlier'
    assert json.loads(users[-1].split('\nAttachments: ')[1]) == [
        {'name': 'current.txt', 'mime_type': 'text/plain', 'ref': 'new'}
    ]
    assert messages[1]['content'] == 'x' * 2000


def test_model_context_keeps_tool_pairs_and_original_history():
    messages = [{'role': 'user', 'content': 'Build a QQ bot with RAG'}]
    for index in range(12):
        if index == 3:
            messages.append({'role': 'user', 'content': 'Also add welcome messages'})
        messages.extend(
            [
                {
                    'role': 'assistant',
                    'content': '',
                    'tool_calls': [
                        {
                            'id': f'call-{index}',
                            'type': 'function',
                            'function': {'name': 'workspace_call', 'arguments': json.dumps({'id': index})},
                        }
                    ],
                },
                {'role': 'tool', 'tool_call_id': f'call-{index}', 'content': json.dumps({'result': 'x' * 7000})},
            ]
        )
    original = json.dumps(messages)
    context = [message.model_dump(mode='json') for message in model_context(messages)]
    assert json.dumps(messages) == original
    assert any(
        message['role'] == 'system' and 'Earlier conversation notes' in message['content'] for message in context
    )
    assert any(message['role'] == 'user' and 'Build a QQ bot' in message['content'] for message in context)
    assert any(message['role'] == 'user' and 'welcome messages' in message['content'] for message in context)
    calls = {call['id'] for message in context for call in message.get('tool_calls') or []}
    assert all(message['tool_call_id'] in calls for message in context if message['role'] == 'tool')
    assert len(json.dumps(context)) < 80000
