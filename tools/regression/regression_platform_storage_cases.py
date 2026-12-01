"""Black-box platform and legacy file-storage contracts."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import time
from uuid import uuid4

from tools.regression.evidence import checked
from tools.regression.regression_api_checks import check, expected_access, owned_resource, request, user_headers
from tools.regression.regression_live_cases import (
    OneBotSandboxPeer,
    _onebot_ws_uri,
    _run_onebot_turn,
)
from tools.regression.regression_local_cases import api, auth_headers, require
from tools.regression.resource_cleanup import journal


def multipart_upload(suite, path, filename, content, *, headers, mime_type):
    from tools.regression.regression_resource_cases import raw_request

    boundary = 'qa' + uuid4().hex
    body = (
        (
            f'--{boundary}\r\n'
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f'Content-Type: {mime_type}\r\n\r\n'
        ).encode('utf-8')
        + content
        + f'\r\n--{boundary}--\r\n'.encode('utf-8')
    )
    request_headers = dict(headers)
    request_headers['Content-Type'] = 'multipart/form-data; boundary=' + boundary
    status, response_headers, payload = raw_request(suite, 'POST', path, headers=request_headers, data=body)
    try:
        parsed = json.loads(payload.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        parsed = None
    return status, response_headers, parsed


def _expected_monitoring_sessions(peer):
    return {
        f'person_{peer.user_id}',
        f'groupmember_{len(str(peer.group_id))}_{peer.group_id}_{peer.user_id}',
    }


def file_upload_roundtrip(suite, case, row):
    """Exercise the public legacy image route and the Artifact byte owner."""
    from tools.regression.regression_resource_cases import raw_request

    headers = auth_headers(suite)
    marker = 'qa-file-' + uuid4().hex
    filename = marker + '.png'
    # A complete 1x1 PNG keeps this a real image upload without a fixture import.
    content = bytes.fromhex(
        '89504e470d0a1a0a0000000d49484452000000010000000108000000003a7e9b'
        '550000000a49444154789c63f80f0001010100b138f6140000000049454e44ae426082'
    )
    digest = hashlib.sha256(content).hexdigest()
    owned = {'kind': 'legacy-image', 'name': filename, 'state': 'creating'}
    row.setdefault('owned_resources', []).append(owned)
    journal(suite, row)

    try:
        invalid_path = '/api/v1/files/image/qa-missing-' + uuid4().hex + '.png'
        started = datetime.now(timezone.utc)
        status, _, _ = raw_request(suite, 'GET', invalid_path, headers=headers)
        check(row, 'file_invalid_404', status == 404, f'Missing file returned HTTP {status}')
        expected_access(suite, row, 'GET', invalid_path, 404, started, 'Verify the missing file is absent.')

        upload_status, _, upload_response = multipart_upload(
            suite,
            '/api/v1/files/images',
            filename,
            content,
            headers=headers,
            mime_type='image/png',
        )
        require(
            upload_status == 200 and isinstance(upload_response, dict) and upload_response.get('code') == 0,
            f'File upload failed (HTTP {upload_status})',
        )
        receipt = upload_response['data']
        require(isinstance(receipt.get('file_key'), str) and receipt['file_key'], 'Upload omitted file_key')
        owned['file_key'] = receipt['file_key']
        owned['artifact_id'] = receipt.get('artifact_id')
        owned['state'] = 'created'
        journal(suite, row)
        check(row, 'file_upload', bool(owned['artifact_id']), 'Persistent upload omitted artifact_id')

        file_path = '/api/v1/files/image/' + receipt['file_key']
        status, response_headers, downloaded = raw_request(suite, 'GET', file_path, headers=headers)
        check(
            row,
            'file_content_roundtrip',
            status == 200 and downloaded == content and response_headers.get('content-type', '').startswith('image/'),
            'Legacy image download changed the uploaded bytes',
        )

        artifact_path = f'/api/v1/artifacts/{receipt["artifact_id"]}'
        metadata = request(suite, row, 'GET', artifact_path, headers=headers)
        check(
            row,
            'file_metadata',
            metadata.get('id') == owned['artifact_id']
            and metadata.get('mime_type') == 'image/png'
            and metadata.get('name') == filename
            and metadata.get('size') == len(content)
            and metadata.get('digest') == digest,
            'Legacy upload Artifact metadata does not match the file bytes',
        )
        status, _, artifact_bytes = raw_request(suite, 'GET', artifact_path + '/content', headers=headers)
        check(
            row,
            'file_artifact_content',
            status == 200 and artifact_bytes == content,
            'Artifact content differs from file download',
        )

        invalid = multipart_upload(
            suite,
            '/api/v1/files/images',
            marker + '.exe',
            content,
            headers=headers,
            mime_type='application/octet-stream',
        )
        check(
            row,
            'image_invalid_extension_rejected',
            invalid[0] == 200 and isinstance(invalid[2], dict) and invalid[2].get('code') == 400,
            'Image upload accepted a filename outside the allowed image extensions',
        )
        traversal = multipart_upload(
            suite,
            '/api/v1/files/images',
            'qa/' + filename,
            content,
            headers=headers,
            mime_type='image/png',
        )
        check(
            row,
            'image_path_separator_rejected',
            traversal[0] == 200 and isinstance(traversal[2], dict) and traversal[2].get('code') == 400,
            'Image upload accepted a filename with a path separator',
        )

        # Account-token callers take the same legacy route through a different storage owner.
        account_headers = user_headers(suite)
        account_name = marker + '-account.png'
        account_status, _, account_upload = multipart_upload(
            suite,
            '/api/v1/files/images',
            account_name,
            content,
            headers=account_headers,
            mime_type='image/png',
        )
        require(
            account_status == 200 and isinstance(account_upload, dict) and account_upload.get('code') == 0,
            f'Account image upload failed (HTTP {account_status})',
        )
        account_receipt = account_upload['data']
        account_owned = {
            'kind': 'legacy-image',
            'name': account_name,
            'state': 'created',
            'file_key': account_receipt.get('file_key'),
            'artifact_id': account_receipt.get('artifact_id'),
        }
        row.setdefault('owned_resources', []).append(account_owned)
        journal(suite, row)
        check(
            row,
            'image_account_artifact',
            bool(account_receipt.get('artifact_id')),
            'Account upload omitted artifact_id',
        )
        account_metadata = request(
            suite,
            row,
            'GET',
            f'/api/v1/artifacts/{account_receipt.get("artifact_id")}',
            headers=account_headers,
        )
        check(
            row,
            'image_account_metadata',
            account_metadata.get('name') == account_name and account_metadata.get('digest') == digest,
            'Account upload metadata does not match the uploaded bytes',
        )
        account_owned['state'] = 'pinned_by_legacy_alias'

        delete_started = datetime.now(timezone.utc)
        delete_response = request(suite, row, 'DELETE', artifact_path, expected=409, headers=headers)
        check(
            row,
            'legacy_alias_delete_guarded',
            delete_response.get('code') == 'artifact_in_use',
            f'Unexpected deletion response: {delete_response}',
        )
        expected_access(
            suite,
            row,
            'DELETE',
            artifact_path,
            409,
            delete_started,
            'Verify a live legacy alias prevents Artifact deletion.',
        )
        owned['state'] = 'pinned_by_legacy_alias'
        return {'result': case['expect'], 'file_key': receipt['file_key'], 'digest': digest}
    finally:
        # The shared Artifact follows the lifetime of the disposable Core data root.
        journal(suite, row)


def _verify_webhook_boundary(suite, row):
    from tools.regression.regression_resource_cases import raw_request

    bot_uuid = str(uuid4())
    path = '/bots/' + bot_uuid
    started = datetime.now(timezone.utc)
    status, _, payload = raw_request(suite, 'POST', path, headers={'Content-Type': 'application/json'}, data=b'{}')
    require(
        status == 404 and json.loads(payload) == {'error': 'Bot not found'},
        f'Unknown bot webhook returned HTTP {status}',
    )
    expected_access(suite, row, 'POST', '/bots/#', 404, started, 'Verify unknown public bot ingress is rejected.')


def platform_bidirectional_flow(suite, case, row):
    """Drive private and group OneBot events through the real pipeline."""
    from websockets.sync.client import connect

    token = 'qa-onebot-' + uuid4().hex
    peer = OneBotSandboxPeer(12000002)
    suite.secrets.append(token)
    body = {
        'name': 'qa-platform-' + uuid4().hex,
        'description': 'Blackbox bidirectional platform fixture',
        'adapter': 'onebot-v11',
        'enable': True,
        'adapter_config': {'connection_mode': 'reverse_ws', 'access-token': token, 'self_id': str(peer.self_id)},
        'event_bindings': [
            {
                'id': 'platform-flow',
                'event_pattern': 'message.received',
                'target_type': 'pipeline',
                'target_uuid': suite.variables['chat_pipeline'],
                'enabled': True,
                'filters': [],
            }
        ],
        'message_policy': {
            'trigger': {'group-respond-rules': {'enabled': False}},
            'output': {'misc': {'at-sender': False, 'quote-origin': False}},
        },
        'plugin_processors': [],
    }
    with owned_resource(
        suite,
        row,
        '/api/v1/platform/bots',
        body,
        item_key='bot',
        list_key='bots',
        record_absence=True,
    ) as (_, bot_uuid):
        checked(row, 'platform_webhook_boundary', lambda: _verify_webhook_boundary(suite, row))
        ws_uri = _onebot_ws_uri(suite.variables['core_base_url'], bot_uuid)

        with connect(
            ws_uri,
            proxy=None,
            open_timeout=suite.timeout(10),
            close_timeout=suite.timeout(5),
            additional_headers={
                'Authorization': 'Bearer ' + token,
                'X-Self-ID': str(peer.self_id),
                'X-Client-Role': 'Universal',
            },
        ) as socket_peer:
            private = checked(
                row,
                'platform_private_reply',
                lambda: _run_onebot_turn(socket_peer, peer, 'private', 'LANGBOT_CHAT_OK', timeout=suite.timeout(90)),
            )
            group = checked(
                row,
                'platform_group_reply',
                lambda: _run_onebot_turn(socket_peer, peer, 'group', 'LANGBOT_CHAT_OK', timeout=suite.timeout(90)),
            )
            for kind, receipt in (('private', private), ('group', group)):
                check(
                    row,
                    f'platform_{kind}_target',
                    receipt['action'] in {'send_msg', f'send_{kind}_msg'}
                    and (
                        receipt['message_type'] == kind
                        if receipt['action'] == 'send_msg'
                        else receipt['action'] == f'send_{kind}_msg'
                    )
                    and (
                        receipt['user_id'] == peer.user_id
                        if kind == 'private'
                        else receipt['group_id'] == peer.group_id
                    )
                    and receipt['delivered_text'] == 'LANGBOT_CHAT_OK',
                    f'Unexpected {kind} reply: {receipt}',
                )

            # Keep the transport available until Core has finished sending both replies.
            def persisted_replies():
                deadline = time.monotonic() + suite.timeout(30)
                expected = _expected_monitoring_sessions(peer)
                sessions = set()
                while (remaining := deadline - time.monotonic()) > 0:
                    status, response = api(
                        suite, 'GET', f'/api/v1/monitoring/messages?botId={bot_uuid}', timeout=remaining
                    )
                    require(status == 200 and response.get('code') == 0, f'Cannot read bot messages (HTTP {status})')
                    messages = response['data']['messages']
                    sessions = {
                        item['session_id']
                        for item in messages
                        if item['bot_id'] == bot_uuid
                        and item['pipeline_id'] == suite.variables['chat_pipeline']
                        and item['role'] == 'assistant'
                        and item['status'] == 'success'
                    }
                    if expected <= sessions:
                        return
                    time.sleep(max(0, min(0.1, deadline - time.monotonic())))
                raise TimeoutError(f'Missing persisted OneBot replies: {sorted(expected - sessions)}')

            checked(row, 'platform_conversation_persistence', persisted_replies)
        return {'result': case['expect'], 'bot_uuid': bot_uuid, 'private': private, 'group': group}


CASES = {
    'file_upload_roundtrip': file_upload_roundtrip,
    'platform_bidirectional_flow': platform_bidirectional_flow,
}
