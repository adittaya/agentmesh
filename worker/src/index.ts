import { Hono } from 'hono';

type Env = {
  DB: D1Database;
  S3_ENDPOINT_URL?: string;
  S3_ACCESS_KEY_ID?: string;
  S3_SECRET_ACCESS_KEY?: string;
  S3_BUCKET?: string;
  S3_REGION?: string;
  S3_PUBLIC_URL?: string;
  PUBLIC_BASE_URL?: string;
};

const app = new Hono<{ Bindings: Env }>();

app.get('/healthz', (c) => c.json({ ok: true, service: 'agentmesh-worker' }));

// Placeholder: MCP SDK handler will be mounted here (Phase 2).
app.all('/Collab/MCP', async (c) => {
  return c.json({
    jsonrpc: '2.0',
    error: { code: -32000, message: 'Worker MCP handler scaffolded; route not enabled yet.' },
    id: null,
  }, 501);
});

// Presign endpoint placeholder (Phase 2). Bytes must never proxy through worker.
app.post('/api/v1/artifacts/uploads/init', async (c) => {
  return c.json({ error: 'Not implemented in worker yet. Use Python backend /api/v1/agent/uploads/init.' }, 501);
});

export default app;
