import assert from "node:assert/strict";
import test from "node:test";

import { encryptSession } from "../src/auth.js";
import { projectUrlPrefix } from "../src/templates.js";
import { renderMcp } from "../src/views/mcp.js";
import dashboardWorker from "../src/index.js";

const BASE_URL = "https://agentmesh-aoq.pages.dev";
const SECRET_KEY = "mcp-project-urls-secret";
const ENV = {
  SUPABASE_URL: "https://supabase.test",
  SUPABASE_SERVICE_ROLE_KEY: "service-role-test",
  SECRET_KEY,
};

const EXPECTED_PATHS = [
  "/MCP",
  "/Collab/MCP",
  "/GitHub/MCP",
  "/Drive/MCP",
  "/Package/MCP",
  "/UniversalAPI/MCP",
  "/Sandbox/MCP",
];

function withMockFetch() {
  const original = globalThis.fetch;
  globalThis.fetch = async () => new Response("[]", { headers: { "content-type": "application/json" } });
  return () => { globalThis.fetch = original; };
}

async function sessionCookie(projectId) {
  const token = await encryptSession(SECRET_KEY, {
    user_id: "user-1",
    csrf: "csrf",
    project_id: projectId,
    flashes: [],
  });
  return `agentmesh_session=${encodeURIComponent(token)}`;
}

test("projectUrlPrefix is empty for default and prefixed for other projects", () => {
  assert.equal(projectUrlPrefix("default"), "");
  assert.equal(projectUrlPrefix(""), "");
  assert.equal(projectUrlPrefix("ritam-gaming"), "/ritam-gaming");
});

test("renderMcp derives endpoint URLs from the active project even on an unprefixed path", async () => {
  const restore = withMockFetch();
  try {
    const html = await renderMcp({
      supabaseUrl: ENV.SUPABASE_URL,
      serviceRoleKey: ENV.SUPABASE_SERVICE_ROLE_KEY,
      projectId: "ritam-gaming",
      csrfToken: "csrf",
      baseUrl: BASE_URL,
      projectPrefix: "",
    });
    const urls = [...html.matchAll(/data-copy="([^"]+)"/g)].map((m) => m[1]);
    assert.deepEqual(urls, EXPECTED_PATHS.map((p) => `${BASE_URL}/ritam-gaming${p}`));
    assert.match(html, /connecting AI agents to <code>ritam-gaming<\/code>/);
  } finally {
    restore();
  }
});

test("MCP page URLs change with the session project after switching projects", async () => {
  const restore = withMockFetch();
  try {
    const cookie = await sessionCookie("ritam-gaming");
    const response = await dashboardWorker.fetch(
      new Request(`${BASE_URL}/mcp`, { headers: { cookie } }),
      ENV,
      {}
    );
    assert.equal(response.status, 200);
    const html = await response.text();
    const urls = [...html.matchAll(/data-copy="([^"]+)"/g)].map((m) => m[1]);
    assert.deepEqual(urls, EXPECTED_PATHS.map((p) => `${BASE_URL}/ritam-gaming${p}`));
    assert.doesNotMatch(html, /data-copy="https:\/\/agentmesh-aoq\.pages\.dev\/(?:MCP|Collab\/MCP|Drive\/MCP)"/);
    assert.match(html, /href="\/ritam-gaming\/mcp"/);
  } finally {
    restore();
  }
});

test("project-prefixed MCP page keeps the URL project and default stays unprefixed", async () => {
  const restore = withMockFetch();
  try {
    const prefixedCookie = await sessionCookie("default");
    const prefixed = await dashboardWorker.fetch(
      new Request(`${BASE_URL}/ritam-gaming/mcp`, { headers: { cookie: prefixedCookie } }),
      ENV,
      {}
    );
    assert.equal(prefixed.status, 200);
    const prefixedUrls = [...(await prefixed.text()).matchAll(/data-copy="([^"]+)"/g)].map((m) => m[1]);
    assert.deepEqual(prefixedUrls, EXPECTED_PATHS.map((p) => `${BASE_URL}/ritam-gaming${p}`));

    const defaultCookie = await sessionCookie("default");
    const plain = await dashboardWorker.fetch(
      new Request(`${BASE_URL}/mcp`, { headers: { cookie: defaultCookie } }),
      ENV,
      {}
    );
    assert.equal(plain.status, 200);
    const plainUrls = [...(await plain.text()).matchAll(/data-copy="([^"]+)"/g)].map((m) => m[1]);
    assert.deepEqual(plainUrls, EXPECTED_PATHS.map((p) => `${BASE_URL}${p}`));
  } finally {
    restore();
  }
});
