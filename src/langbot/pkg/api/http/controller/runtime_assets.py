"""HTTP projection for an already authenticated lbctl run."""

from __future__ import annotations

import json

import quart
from ....agent.runner.runtime_gateway import gateway_for
from ....agent.runner.runtime_files import RuntimeDeliveryError
from langbot_plugin.box.errors import BoxValidationError
from werkzeug.exceptions import RequestEntityTooLarge

from ...application.execution import ExecutionAPI
from ...application.contracts import ApplicationAPIException
from ....storage.artifacts import ArtifactError, MAX_ARTIFACT_BYTES
from ....agent.runner.input_spool import SpoolError
from ....agent.runner.interaction_store import InteractionStoreError


async def dispatch(ap, run_id: str, operation: str, session: dict):
    if session['run_id'] != run_id:
        raise PermissionError('Run identity changed')
    upload = operation == 'output.upload'
    limit = MAX_ARTIFACT_BYTES if upload else 256 * 1024
    if (quart.request.content_length or 0) > limit:
        raise RequestEntityTooLarge()
    body = bytearray()
    async for block in quart.request.body:
        if len(body) + len(block) > limit:
            raise RequestEntityTooLarge()
        body.extend(block)
    try:
        if upload:
            if quart.request.mimetype != 'application/octet-stream':
                raise ValueError('Expected binary upload')
            payload = {**quart.request.args.to_dict(), 'content': bytes(body)}
        else:
            payload = json.loads(body or b'{}')
        if not isinstance(payload, dict):
            raise ValueError('Expected an object')
        await gateway_for(ap).authorize_callback(run_id, session)
        result = await ExecutionAPI(ap).invoke_runtime(operation, session, payload)
        if operation == 'input.read':
            data, size = result
            return quart.Response(
                data,
                content_type='application/octet-stream',
                headers={
                    'X-File-Size': str(size),
                    'Cache-Control': 'no-store',
                },
            )
        response = quart.jsonify(result)
        response.headers['Cache-Control'] = 'no-store'
        return response
    except RuntimeDeliveryError:
        return {'error': 'file_delivery_unconfirmed'}, 502
    except ArtifactError as exc:
        return {'error': exc.error_code}, exc.status_code
    except ApplicationAPIException as exc:
        return {'error': exc.error.code}, exc.error.status_code
    except FileNotFoundError:
        return {'error': 'not_found'}, 404
    except (TypeError, ValueError, KeyError, RecursionError, BoxValidationError, SpoolError, InteractionStoreError):
        return {'error': 'invalid_runtime_request'}, 400
