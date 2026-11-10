/* Cloudflare Worker: Sandbox Commander public front door.
 *
 * Proxies every HTTP request to the application backend, preserving methods,
 * headers, cookies, redirects, and streaming request/response bodies. Text
 * responses and Location headers are rewritten so generated MCP and file URLs
 * use the Cloudflare host instead of the backend host.
 */

const REWRITABLE_TYPE =
  /^(?:text\/(?:html|plain|markdown|css)|application\/(?:json|javascript|xhtml\+xml|xml))/i;

function publicOrigin(url) {
  return `${url.protocol}//${url.host}`;
}

function aliasesFor(env, backend) {
  const values = [backend.origin];
  for (const value of String(env.LEGACY_ORIGINS || "").split(",")) {
    const trimmed = value.trim().replace(/\/+$/, "");
    if (trimmed) values.push(trimmed);
  }
  return [...new Set(values)];
}

function rewriteText(text, aliases, frontendOrigin) {
  let result = text;
  for (const alias of aliases) {
    if (alias !== frontendOrigin) result = result.split(alias).join(frontendOrigin);
  }
  return result;
}

function rewriteLocation(value, aliases, frontendOrigin) {
  try {
    const location = new URL(value);
    if (aliases.includes(location.origin)) {
      return `${frontendOrigin}${location.pathname}${location.search}${location.hash}`;
    }
  } catch {
    // Relative Location headers already resolve against the public origin.
  }
  return value;
}

async function proxyResponse(response, requestUrl, aliases) {
  const headers = new Headers(response.headers);
  const frontendOrigin = publicOrigin(requestUrl);

  // Do not leak the hosting provider's identity through response headers.
  for (const name of [...headers.keys()]) {
    if (/^(?:rndr-|x-render-)/i.test(name)) headers.delete(name);
  }

  const location = headers.get("location");
  if (location) {
    headers.set("location", rewriteLocation(location, aliases, frontendOrigin));
  }

  const contentType = headers.get("content-type") || "";
  const canRewrite =
    response.body !== null &&
    response.status !== 204 &&
    response.status !== 304 &&
    REWRITABLE_TYPE.test(contentType);

  if (!canRewrite) {
    return new Response(response.body, {
      status: response.status,
      statusText: response.statusText,
      headers,
    });
  }

  const text = await response.text();
  const rewritten = rewriteText(text, aliases, frontendOrigin);

  headers.delete("content-length");
  headers.delete("content-encoding");
  headers.delete("etag");
  headers.delete("last-modified");

  return new Response(rewritten, {
    status: response.status,
    statusText: response.statusText,
    headers,
  });
}

export default {
  async fetch(request, env) {
    if (!env.BACKEND_ORIGIN) {
      return new Response("Backend origin is not configured.", { status: 500 });
    }

    const requestUrl = new URL(request.url);
    const backend = new URL(env.BACKEND_ORIGIN);
    const target = new URL(requestUrl.pathname + requestUrl.search, backend);
    const aliases = aliasesFor(env, backend);

    const headers = new Headers(request.headers);
    headers.delete("host");
    headers.set("x-forwarded-host", requestUrl.host);
    headers.set("x-forwarded-proto", requestUrl.protocol.replace(":", ""));
    const clientIp = request.headers.get("cf-connecting-ip");
    if (clientIp) headers.set("x-forwarded-for", clientIp);
    // Keep response text readable so URLs can be rewritten before delivery.
    headers.set("accept-encoding", "identity");

    const init = {
      method: request.method,
      headers,
      redirect: "manual",
    };
    if (request.method !== "GET" && request.method !== "HEAD") {
      init.body = request.body;
      init.duplex = "half";
    }

    const upstream = await fetch(target, init);
    return proxyResponse(upstream, requestUrl, aliases);
  },
};
