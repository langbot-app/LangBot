import { createHmac } from 'node:crypto';
import { type APIRequestContext, expect } from '@playwright/test';
import { api, apiUrl, pipelineId } from './stack';
export const bots = '/api/v1/platform/bots';
const inboundSecret = 'daily-test-only';
export async function createBot(
  request: APIRequestContext,
  name: string,
  pipeline = pipelineId,
  callback = 'http://127.0.0.1:9/unused',
) {
  const result = await api(request, 'POST', bots, {
    name,
    adapter: 'http_bot',
    enable: true,
    adapter_config: {
      inbound_secret: inboundSecret,
      signature_required: true,
      callback_timeout: 3,
      callback_url: callback,
    },
    event_bindings: [
      {
        id: 'reply',
        event_pattern: 'message.received',
        target_type: 'pipeline',
        target_uuid: pipeline,
      },
    ],
  });
  return result.uuid as string;
}

export async function send(
  request: APIRequestContext,
  bot: string,
  session: string,
  text: string,
  key?: string,
) {
  const body = JSON.stringify({
    session_id: session,
    session_type: 'person',
    sender: { name: `Contact ${session}` },
    message: [{ type: 'Plain', text }],
  });
  const timestamp = Math.floor(Date.now() / 1000).toString();
  const signature = createHmac('sha256', inboundSecret)
    .update(`${timestamp}.${body}`)
    .digest('hex');
  return request.post(`${apiUrl}/bots/${bot}/sync`, {
    data: body,
    headers: {
      'Content-Type': 'application/json',
      'X-LB-Timestamp': timestamp,
      'X-LB-Signature': `sha256=${signature}`,
      ...(key ? { 'X-LB-Idempotency-Key': key } : {}),
    },
  });
}

export async function reply(
  request: APIRequestContext,
  bot: string,
  session: string,
  text: string,
) {
  const response = await send(request, bot, session, text);
  expect(response.status()).toBe(200);
  const body = await response.json();
  expect(body.code).toBe(0);
  expect(body.data.session_id).toBe(session);
  expect(body.data.reply_to).toBeTruthy();
  expect(body.data.message).toEqual([
    { type: 'Plain', text: expect.any(String) },
  ]);
  return body.data.message[0].text as string;
}
