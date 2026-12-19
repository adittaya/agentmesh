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

test('system_fix_guide is exposed with a full ordered repair guide', async () => {
  const listResponse = await handleMcp(rpc({ jsonrpc: '2.0', id: 2, method: 'tools/list', params: {} }), {}, url);
  const list = await listResponse.json();
  const names = list.result.tools.map((tool) => tool.name);
  assert.ok(names.includes('system_fix_guide'));
  assert.ok(names.includes('agentmesh_system_fix_guide'));

  const response = await handleMcp(rpc({
    jsonrpc: '2.0',
    id: 3,
    method: 'tools/call',
    params: {
      name: 'system_fix_guide',
      arguments: { problem: 'create_runtime quota', include_live_checks: true },
    },
  }), {}, url);
  const body = await response.json();
  const text = body.result.content[0].text;
  assert.match(text, /# AgentMesh system fix guide/);
  assert.match(text, /## 1\. Confirm the endpoint and transport/);
  assert.match(text, /## 7\. Decision rule: system vs account/);
  assert.match(text, /PRIORITY: runtime creation is Google-side quota-limited/);
  assert.equal(body.result.structuredContent.tool, 'system_fix_guide');
  assert.equal(body.result.structuredContent.checks.storage.configured, false);
});

test('system_fix_guide supports brief targeted output', async () => {
  const response = await handleMcp(rpc({
    jsonrpc: '2.0',
    id: 4,
    method: 'tools/call',
    params: {
      name: 'agentmesh_system_fix_guide',
      arguments: { problem: 'unknown tool', brief: true },
    },
  }), {}, url);
  const body = await response.json();
  const text = body.result.content[0].text;
  assert.match(text, /PRIORITY: an unknown tool means/);
  assert.match(text, /## Fastest verification/);
  assert.doesNotMatch(text, /## 7\. Decision rule/);
});
