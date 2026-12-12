import assert from 'node:assert/strict';
import test from 'node:test';

import { handleMcp } from '../_worker.js';

function rpc(body) {
  return new Request('https://example.test/Collab/MCP', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
  });
}

const url = new URL('https://example.test/Collab/MCP');

test('notifications are acknowledged with no JSON-RPC error', async () => {
  for (const method of ['notifications/initialized', 'notifications/cancelled']) {
    const response = await handleMcp(rpc({ jsonrpc: '2.0', method }), {}, url);
    assert.equal(response.status, 204, method);
  }
});

test('ping returns an empty result', async () => {
  const response = await handleMcp(rpc({ jsonrpc: '2.0', id: 4, method: 'ping' }), {}, url);
  assert.deepEqual(await response.json(), { jsonrpc: '2.0', result: {}, id: 4 });
});

test('initialize reports tools capability', async () => {
  const response = await handleMcp(rpc({ jsonrpc: '2.0', id: 1, method: 'initialize', params: {} }), {}, url);
  const body = await response.json();
  assert.deepEqual(body.result.capabilities, { tools: {} });
});
