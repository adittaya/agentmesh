import assert from 'node:assert/strict';
import test from 'node:test';

import { rewriteText } from '../_worker.js';

const backend = 'https://agentmesh-y4mf.onrender.com';
const frontend = 'https://agentmesh-aoq.pages.dev';
const aliases = [backend];

test('client-facing AI API URLs keep the direct backend origin', () => {
  const html = `
    <code>${backend}/v1</code>
    <button data-copy="${backend}/p/default/ai-studio/v1"></button>
    <code>${backend}/p/default/ai-studio/v1/chat/completions</code>
    <code>${backend}/v1/bridge/gemini/anything</code>
  `;
  const result = rewriteText(html, aliases, frontend);
  assert.equal(result, html);
});

test('other backend origin links still rewrite to the frontend origin', () => {
  const html = `<a href="${backend}/ai/gateway">Gateway</a><code>${backend}/AI/abc/MCP</code>`;
  assert.equal(
    rewriteText(html, aliases, frontend),
    '<a href="https://agentmesh-aoq.pages.dev/ai/gateway">Gateway</a><code>https://agentmesh-aoq.pages.dev/AI/abc/MCP</code>',
  );
});

test('frontend origin is never rewritten', () => {
  const html = `<code>${frontend}/p/default/ai-studio/v1</code>`;
  assert.equal(rewriteText(html, aliases, frontend), html);
});
