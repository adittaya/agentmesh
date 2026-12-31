import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync, readdirSync } from "node:fs";

import { renderConnections } from "../src/views/connections.js";

const BASE_URL = "https://agentmesh-aoq.pages.dev";
const SUPABASE_URL = "https://supabase.test";

function jsonResponse(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function withMockFetch(handler) {
  const original = globalThis.fetch;
  globalThis.fetch = async (input, init = {}) => {
    const url = typeof input === "string" ? input : input.url;
    const method = (init.method || "GET").toUpperCase();
    return handler(url, method, init);
  };
  return () => {
    globalThis.fetch = original;
  };
}

test("connections page carries the connections-page class for scoped mobile CSS", async () => {
  const restore = withMockFetch(async (url) => {
    if (url.includes("/rest/v1/provider_connections")) return jsonResponse([]);
    throw new Error(`Unexpected fetch: ${url}`);
  });
  try {
    const html = await renderConnections({
      supabaseUrl: SUPABASE_URL,
      serviceRoleKey: "service-role-test",
      projectId: "default",
      csrfToken: "csrf",
      baseUrl: BASE_URL,
      projectPrefix: "",
      secretKey: "test-secret-key",
      sharedOAuthConfigured: true,
      sharedOAuthClientId: "shared-client-id",
    });
    assert.match(html, /class="connections-page"/);
    // The scoped rules must wrap every card of the page, not just the first.
    const openTags = (html.match(/<div class="connections-page">/g) || []).length;
    assert.equal(openTags, 1);
  } finally {
    restore();
  }
});

test("dashboard layouts declare a zoom-friendly viewport and PWA meta", () => {
  const templates = readFileSync(new URL("../src/templates.js", import.meta.url), "utf8");
  const viewports = templates.match(/<meta name="viewport"[^>]*>/g) || [];
  assert.ok(viewports.length >= 2, "expected a viewport meta per layout");
  for (const viewport of viewports) {
    assert.match(viewport, /width=device-width/);
    assert.match(viewport, /initial-scale=1/);
    assert.match(viewport, /viewport-fit=cover/);
    assert.doesNotMatch(viewport, /user-scalable\s*=\s*no/);
    assert.doesNotMatch(viewport, /maximum-scale/);
  }
  assert.match(templates, /mobile-web-app-capable/);
});

test("every stacked-table cell in dashboard views has a data-label", () => {
  const viewsDir = new URL("../src/views/", import.meta.url);
  const viewFiles = readdirSync(viewsDir).filter((name) => name.endsWith(".js"));
  let checked = 0;
  for (const name of viewFiles) {
    const src = readFileSync(new URL(name, viewsDir), "utf8");
    const tdTags = src.match(/<td\b[^>]*>/g) || [];
    for (const tag of tdTags) {
      if (/colspan/.test(tag)) continue; // empty-state rows span the table
      checked += 1;
      assert.match(
        tag,
        /data-label=/,
        `${name}: <td> without data-label renders an unlabeled row on phones: ${tag.slice(0, 90)}`,
      );
    }
  }
  assert.ok(checked > 20, `expected to scan table cells, saw ${checked}`);
});
