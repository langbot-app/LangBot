"""Bound edge results after execution. Only the issuing Run can page the original JSON."""

from __future__ import annotations

import asyncio
import hashlib
import json

from ...storage.artifacts import ArtifactError, MAX_ARTIFACT_BYTES
from . import output_files
from .errors import RunValidationError

INLINE_BYTES = 16 * 1024
PAGE_CHARS = 16 * 1024


def _encode(response):
    raw = json.dumps(response, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')
    if len(raw) <= INLINE_BYTES:
        return None
    return raw, hashlib.sha256(raw).hexdigest()


def _summary(response, raw):
    receipt = {'truncated': True, 'size': len(raw), 'preview': raw[:1024].decode('utf-8', errors='ignore')}
    # Preserve routing facts without copying unbounded error details or caller arguments.
    for source in (response, response.get('result')):
        if not isinstance(source, dict):
            continue
        for key in ('ok', 'error', 'next_cursor', 'next_offset', 'has_more'):
            if key not in source or key in receipt:
                continue
            value = source[key]
            if key == 'error':
                if isinstance(value, dict):
                    value = {k: str(value[k])[:256] for k in ('code', 'message') if k in value}
                elif isinstance(value, str):
                    value = value[:256]
            if len(json.dumps(value)) <= 4096:
                receipt[key] = value
    return receipt


async def fit(ap, session, operation, data, response):
    """Preserve small responses exactly. A storage failure must not retry the original action."""
    try:
        encoded = await asyncio.to_thread(_encode, response)
    except (ValueError, TypeError, RecursionError):
        return {'truncated': True, 'reason': 'invalid_result_encoding'}
    if encoded is None:
        return response
    raw, digest = encoded
    receipt = _summary(response, raw)
    if operation == 'workspace.call' and data.get('operation_id') in ('artifact.read', 'artifact.read_content'):
        return {**receipt, 'reason': 'use_smaller_range'}
    if len(raw) > MAX_ARTIFACT_BYTES:
        return {**receipt, 'reason': 'artifact_size_limit'}
    if not session['authorization']['available_apis'].get('run_outputs'):
        return {**receipt, 'reason': 'authorization_required'}
    query = session['execution_query']
    try:
        async with output_files.locked_outputs(query, run_id=session['run_id'], create=True) as outputs:
            item = output_files.OutputFile(
                'tool-result.json', raw, 'application/json', 'ToolResult', digest, upload_id=digest
            )
            (ref,) = await outputs.register_batch(ap, query, [item], private_result=True)
            await ap.artifact_service.authorize_run_outputs(
                output_files.run_artifact_context(query), [outputs.results[ref]['artifact_id']]
            )
            outputs.require_current(query)
    except RunValidationError:
        return {**receipt, 'reason': 'run_output_limit_or_closed'}
    except Exception:
        return {**receipt, 'reason': 'artifact_unavailable_or_denied'}
    return {**receipt, 'reason': 'saved', 'result_ref': ref, 'read_with': 'result.read', 'offset': 0}


async def read(ap, session, data):
    """Return character ranges of the exact JSON envelope. Never accept a delivery or Artifact ID."""
    if not session['authorization']['available_apis'].get('run_outputs'):
        raise PermissionError('No runtime result access')
    ref = data.get('result_ref')
    offset, limit = data.get('offset', 0), data.get('limit', 8192)
    if (
        data.keys() - {'result_ref', 'offset', 'limit'}
        or not isinstance(ref, str)
        or not ref
        or type(offset) is not int
        or not 0 <= offset < MAX_ARTIFACT_BYTES
        or type(limit) is not int
        or not 1 <= limit <= PAGE_CHARS
    ):
        raise ValueError('Invalid result range')
    query = session['execution_query']
    async with output_files.locked_outputs(query, run_id=session['run_id']) as outputs:
        item = outputs.results.get(ref)
        if item is None:
            raise FileNotFoundError('Unknown result')
        remaining = output_files.MAX_RUN_OUTPUT_BYTES - outputs.read_content_bytes
        if remaining <= 0:
            raise RunValidationError('Run file content budget is exhausted')
        context = output_files.run_artifact_context(query)
        # Keep only one active page source. Even on cache hits, revalidate ownership
        # and the live lease, including cancellation, before returning any bytes.
        try:
            cached = outputs.result_cache
            if cached is not None and cached[0] == ref:
                await ap.artifact_service.authorize_run_outputs(context, [item['artifact_id']])
                text = cached[1]
            else:
                result = await ap.artifact_service.read_run_output(context, item['artifact_id'])
                text = await asyncio.to_thread(result['content'].decode, 'utf-8')
        except (ArtifactError, FileNotFoundError, PermissionError):
            raise
        except Exception:
            raise ArtifactError('result_unavailable', 'Result unavailable', 503) from None
        outputs.require_current(query)
        if offset >= len(text):
            raise ValueError('Result offset is out of range')
        end = min(offset + limit, len(text))
        page = {'text': text[offset:end], 'next_offset': end if end < len(text) else None}
        cost = len(json.dumps(page, ensure_ascii=False).encode())
        if cost > remaining:
            raise RunValidationError('Run file content budget is exhausted')
        outputs.read_content_bytes += cost
        outputs.result_cache = (ref, text) if end < len(text) else None
        return page
