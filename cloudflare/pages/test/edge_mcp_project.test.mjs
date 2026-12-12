import assert from 'node:assert/strict';
import test from 'node:test';

import { mcpProjectForPath } from '../_worker.js';

test('unprefixed MCP endpoints resolve to the default project', () => {
  assert.equal(mcpProjectForPath('/Collab/MCP'), 'default');
  assert.equal(mcpProjectForPath('/mcp'), 'default');
});

test('project-prefixed MCP endpoints keep their project', () => {
  assert.equal(mcpProjectForPath('/mobile-app/Collab/MCP'), 'mobile-app');
  assert.equal(mcpProjectForPath('/mobile-app/MCP'), 'mobile-app');
  assert.equal(mcpProjectForPath('/default/Collab/MCP'), 'default');
});

test('integration endpoints are never mistaken for project prefixes', () => {
  for (const root of ['GitHub', 'Drive', 'Package', 'Sandbox', 'UniversalAPI']) {
    assert.equal(mcpProjectForPath(`/${root}/MCP`), '', root);
  }
  // /Collab/MCP is the canonical default-project endpoint.
  assert.equal(mcpProjectForPath('/Collab/MCP'), 'default');
});

test('other paths are not MCP endpoints', () => {
  assert.equal(mcpProjectForPath('/console'), '');
  assert.equal(mcpProjectForPath('/api/v1/agent/files'), '');
  assert.equal(mcpProjectForPath('/mobile-app/dashboard'), '');
});
