// proxy_test.ts — unit tests for proxy.ts. Deliberately WITHOUT external dependencies
// (no jsr:/npm: imports) — only the simple manual assert functions below.
// This way `deno test` works even without internet access and does not pull in a lock file.
//
// Run:
//   deno test proxy_test.ts

import {
  ALLOWED_HOSTS,
  MAX_REQUEST_BODY_BYTES,
  PROXY_AUTH_HEADER,
  buildForwardHeaders,
  buildResponseHeaders,
  handleRequest,
  handleReadPage,
  READ_PAGE_MAX_BYTES,
  isPrivateAddress,
  resolveReadTarget,
  resolveViaDoh,
  limitStreamBytes,
  warnOnTruncation,
  resolveTarget,
} from "./proxy.ts";

const TEST_SECRET = "isolated-test-secret-0123456789abcdef";
const AUTH_HEADERS = { [PROXY_AUTH_HEADER]: TEST_SECRET };

function assert(condition: boolean, message: string): void {
  if (!condition) throw new Error(message);
}

function assertEquals<T>(actual: T, expected: T, message?: string): void {
  const ok = JSON.stringify(actual) === JSON.stringify(expected);
  if (!ok) {
    throw new Error(
      message ?? `Expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`,
    );
  }
}

// resolveTarget

Deno.test("resolveTarget builds a valid URL for an allowed host", () => {
  const result = resolveTarget("/fetch/api.telegram.org/bot123/getMe", "");
  assert(result.ok, "expected ok=true");
  if (result.ok) {
    assertEquals(result.url, "https://api.telegram.org/bot123/getMe");
  }
});

Deno.test("resolveTarget preserves the query string as-is", () => {
  const result = resolveTarget("/fetch/www.tikwm.com/api/", "?url=https://x&hd=1");
  assert(result.ok, "expected ok=true");
  if (result.ok) {
    assertEquals(result.url, "https://www.tikwm.com/api/?url=https://x&hd=1");
  }
});

Deno.test("resolveTarget keeps a trailing slash in the path (regression)", () => {
  // REGRESSION: the first version used .filter(Boolean) when parsing the path,
  // which swallowed the empty trailing segment after the last "/" — a path like
  // "/fetch/host/api/" turned into "https://host/api" (without a slash). That is
  // exactly the URL format TikWM actually needs (see bot.py: ".../api/?url=...").
  const withSlash = resolveTarget("/fetch/www.tikwm.com/api/", "");
  assert(withSlash.ok, "expected ok=true");
  if (withSlash.ok) assertEquals(withSlash.url, "https://www.tikwm.com/api/");

  const withoutSlash = resolveTarget("/fetch/www.tikwm.com/api", "");
  assert(withoutSlash.ok, "expected ok=true");
  if (withoutSlash.ok) assertEquals(withoutSlash.url, "https://www.tikwm.com/api");
});

Deno.test("resolveTarget builds a nested path correctly (Telegram file API)", () => {
  // Regression test for the actual call format from bot.py (_download_telegram_file_bytes):
  // {TELEGRAM_API_BASE_URL}/file/bot{TOKEN}/{file_path}
  const result = resolveTarget("/fetch/api.telegram.org/file/bot123/photos/file_1.jpg", "");
  assert(result.ok, "expected ok=true");
  if (result.ok) {
    assertEquals(result.url, "https://api.telegram.org/file/bot123/photos/file_1.jpg");
  }
});

Deno.test("resolveTarget rejects a disallowed host with 403 and builds no URL", () => {
  const result = resolveTarget("/fetch/evil.example.com/steal", "");
  assert(!result.ok, "expected ok=false");
  if (!result.ok) {
    assertEquals(result.status, 403);
  }
});

Deno.test("resolveTarget allows Workers AI and nothing else", () => {
  // Regression test for the Cloudflare relay: the generation path must pass,
  // the rest of the account API must not, because Authorization is forwarded.
  const run = resolveTarget(
    "/fetch/api.cloudflare.com/client/v4/accounts/abc123/ai/run/@cf/black-forest-labs/flux-1-schnell",
    "",
  );
  assert(run.ok, "expected ok=true for the generation path");
  if (run.ok) {
    assertEquals(
      run.url,
      "https://api.cloudflare.com/client/v4/accounts/abc123/ai/run/@cf/black-forest-labs/flux-1-schnell",
    );
  }
  assertEquals(resolveTarget("/fetch/api.cloudflare.com/client/v4/zones", "").ok, false);
  assertEquals(resolveTarget("/fetch/api.cloudflare.com/client/v4/accounts/abc123/workers/scripts", "").ok, false);
  // The models catalog is needed by /diag (pass #5); bare /ai/models and the rest are not.
  assertEquals(resolveTarget("/fetch/api.cloudflare.com/client/v4/accounts/abc123/ai/models/search", "?limit=1").ok, true);
  assertEquals(resolveTarget("/fetch/api.cloudflare.com/client/v4/accounts/abc123/ai/models", "").ok, false);
  assertEquals(resolveTarget("/fetch/api.cloudflare.com/client/v4/accounts/abc123/ai", "").ok, false);
  assertEquals(resolveTarget("/fetch/api.cloudflare.com/", "").ok, false);
});

Deno.test("resolveTarget rejects a malformed path with 404", () => {
  assertEquals(resolveTarget("/", "").ok, false);
  assertEquals(resolveTarget("/fetch", "").ok, false);
  assertEquals(resolveTarget("/fetch/", "").ok, false);
  assertEquals(resolveTarget("/wrong-prefix/api.telegram.org/getMe", "").ok, false);
});

Deno.test("resolveTarget requires the bot path shape for api.telegram.org", () => {
  // Without a token in the path, it is not a relay: arbitrary paths are blocked when the secret is present.
  assertEquals(resolveTarget("/fetch/api.telegram.org/getMe", "").ok, false);
  assertEquals(resolveTarget("/fetch/api.telegram.org/evil", "").ok, false);
  assertEquals(resolveTarget("/fetch/api.telegram.org/bot", "").ok, false);
  // Legitimate bot forms pass.
  assertEquals(resolveTarget("/fetch/api.telegram.org/bot123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11/getMe", "").ok, true);
  assertEquals(resolveTarget("/fetch/api.telegram.org/file/bot123/photos/f.jpg", "").ok, true);
  // Third-party hosts do not need the form.
  assertEquals(resolveTarget("/fetch/www.tikwm.com/api/", "").ok, true);
});

Deno.test("ALLOWED_HOSTS contains exactly the hosts the bot needs", () => {
  assertEquals(ALLOWED_HOSTS.has("api.telegram.org"), true);
  assertEquals(ALLOWED_HOSTS.has("www.tikwm.com"), true);
  assertEquals(ALLOWED_HOSTS.has("tikwm.com"), true);
  assertEquals(ALLOWED_HOSTS.has("api.cloudflare.com"), true);
  assertEquals(ALLOWED_HOSTS.size, 4);
});

// buildForwardHeaders / buildResponseHeaders

Deno.test("buildForwardHeaders strips request hop-by-hop headers and keeps the rest", () => {
  const original = new Headers({
    "Host": "proxy.example.com",
    "Connection": "keep-alive",
    "User-Agent": "test-ua",
  });
  const forwarded = buildForwardHeaders(original);
  assertEquals(forwarded.has("host"), false);
  assertEquals(forwarded.has("connection"), false);
  assertEquals(forwarded.get("user-agent"), "test-ua");
});

Deno.test("buildResponseHeaders strips Content-Encoding/Content-Length (see the decompression docstring)", () => {
  // REGRESSION: fetch() in Deno automatically decompresses gzip/br before the body
  // becomes available — forwarding the original Content-Encoding would be a bug
  // (the client would try to decompress already decompressed data).
  const original = new Headers({
    "Content-Encoding": "gzip",
    "Content-Length": "1234",
    "Content-Type": "application/json",
  });
  const cleaned = buildResponseHeaders(original);
  assertEquals(cleaned.has("content-encoding"), false);
  assertEquals(cleaned.has("content-length"), false);
  assertEquals(cleaned.get("content-type"), "application/json");
});

// handleRequest (with fetch stubbed)

Deno.test("handleRequest forwards a bodyless GET and returns the upstream status and body", async () => {
  const fakeFetch: typeof fetch = (url, init) => {
    assertEquals(String(url), "https://www.tikwm.com/api/?url=x");
    assertEquals(init?.method, "GET");
    assertEquals(init?.body, undefined);
    return Promise.resolve(new Response(JSON.stringify({ code: 0 }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    }));
  };
  const req = new Request("https://proxy.example/fetch/www.tikwm.com/api/?url=x", { method: "GET", headers: AUTH_HEADERS });
  const resp = await handleRequest(req, fakeFetch, TEST_SECRET);
  assertEquals(resp.status, 200);
  const body = await resp.json();
  assertEquals(body, { code: 0 });
});

Deno.test("handleRequest returns 403 for a disallowed host without calling fetch", async () => {
  let fetchCalled = false;
  const fakeFetch: typeof fetch = () => {
    fetchCalled = true;
    return Promise.resolve(new Response("should not happen"));
  };
  const req = new Request("https://proxy.example/fetch/evil.example.com/x", { method: "GET", headers: AUTH_HEADERS });
  const resp = await handleRequest(req, fakeFetch, TEST_SECRET);
  assertEquals(resp.status, 403);
  assertEquals(fetchCalled, false, "fetch must not be called for a disallowed host");
});

Deno.test("handleRequest returns 404 for a path without the /fetch/ prefix", async () => {
  const req = new Request("https://proxy.example/something-else", { method: "GET", headers: AUTH_HEADERS });
  const unusedFetch: typeof fetch = () => Promise.resolve(new Response("unused"));
  const resp = await handleRequest(req, unusedFetch, TEST_SECRET);
  assertEquals(resp.status, 404);
});

Deno.test("handleRequest forwards method and body for POST (Telegram sendMessage)", async () => {
  let capturedMethod: string | undefined;
  let capturedBodyIsStream = false;
  const fakeFetch: typeof fetch = (_url, init) => {
    capturedMethod = init?.method;
    capturedBodyIsStream = init?.body instanceof ReadableStream;
    return Promise.resolve(new Response('{"ok":true}', { status: 200 }));
  };
  const req = new Request("https://proxy.example/fetch/api.telegram.org/bot123/sendMessage", {
    method: "POST",
    body: JSON.stringify({ chat_id: 1, text: "hi" }),
    headers: { "Content-Type": "application/json", ...AUTH_HEADERS },
  });
  const resp = await handleRequest(req, fakeFetch, TEST_SECRET);
  assertEquals(resp.status, 200);
  assertEquals(capturedMethod, "POST");
  assert(capturedBodyIsStream, "POST body must reach upstream as a stream (not fully buffered)");
});

Deno.test("handleRequest returns 502 when the upstream fetch throws", async () => {
  const fakeFetch: typeof fetch = () => {
    throw new Error(`network unreachable ${TEST_SECRET}`);
  };
  const req = new Request("https://proxy.example/fetch/api.telegram.org/bot123/getMe", { method: "GET", headers: AUTH_HEADERS });
  const resp = await handleRequest(req, fakeFetch, TEST_SECRET);
  assertEquals(resp.status, 502);
  assertEquals(await resp.text(), "Upstream fetch failed");
});

for (const suppliedSecret of [undefined, "", "incorrect-test-secret"]) {
  Deno.test(`handleRequest rejects missing or wrong secret: ${String(suppliedSecret)}`, async () => {
    let fetchCalled = false;
    const fakeFetch: typeof fetch = () => {
      fetchCalled = true;
      return Promise.resolve(new Response("unexpected"));
    };
    const headers = new Headers();
    if (suppliedSecret !== undefined) headers.set(PROXY_AUTH_HEADER, suppliedSecret);
    const req = new Request("https://proxy.example/fetch/api.telegram.org/bot123/getMe", { headers });
    const resp = await handleRequest(req, fakeFetch, TEST_SECRET);
    assertEquals(resp.status, 401);
    assertEquals(await resp.text(), "Unauthorized");
    assertEquals(fetchCalled, false);
  });
}

for (const configuredSecret of [undefined, "", "   ", "invalid secret", "short"]) {
  Deno.test(`handleRequest fails closed for invalid configuration: ${String(configuredSecret)}`, async () => {
    let fetchCalled = false;
    const fakeFetch: typeof fetch = () => {
      fetchCalled = true;
      return Promise.resolve(new Response("unexpected"));
    };
    const req = new Request("https://proxy.example/fetch/www.tikwm.com/api/", { headers: AUTH_HEADERS });
    const resp = await handleRequest(req, fakeFetch, configuredSecret);
    assertEquals(resp.status, 503);
    assertEquals(await resp.text(), "Proxy authentication unavailable");
    assertEquals(fetchCalled, false);
  });
}

Deno.test("correct secret is stripped without changing Telegram authentication", async () => {
  let fetchCalled = false;
  const fakeFetch: typeof fetch = (url, init) => {
    fetchCalled = true;
    assertEquals(String(url), "https://api.telegram.org/bot123/getMe");
    const headers = new Headers(init?.headers);
    assertEquals(headers.has(PROXY_AUTH_HEADER), false);
    assertEquals(headers.get("authorization"), "Bearer upstream-test-token");
    assertEquals(init?.redirect, "error");
    return Promise.resolve(new Response('{"ok":true}', { status: 200 }));
  };
  const req = new Request("https://proxy.example/fetch/api.telegram.org/bot123/getMe", {
    headers: {
      "x-lumen-proxy-secret": TEST_SECRET,
      "Authorization": "Bearer upstream-test-token",
    },
  });
  const resp = await handleRequest(req, fakeFetch, TEST_SECRET);
  assertEquals(resp.status, 200);
  assertEquals(fetchCalled, true);
  assertEquals(await resp.json(), { ok: true });
  assertEquals(req.headers.get(PROXY_AUTH_HEADER), TEST_SECRET);
});

Deno.test("buildForwardHeaders removes mixed-case proxy secret without mutating input", () => {
  const original = new Headers({ "X-LuMeN-PrOxY-SeCrEt": TEST_SECRET });
  assertEquals(buildForwardHeaders(original).has(PROXY_AUTH_HEADER), false);
  assertEquals(original.get(PROXY_AUTH_HEADER), TEST_SECRET);
});

Deno.test("handleRequest rejects oversized declared body before fetching", async () => {
  let fetchCalled = false;
  const fakeFetch: typeof fetch = () => {
    fetchCalled = true;
    return Promise.resolve(new Response("unexpected"));
  };
  const req = new Request("https://proxy.example/fetch/api.telegram.org/bot123/sendDocument", {
    method: "POST",
    headers: {
      ...AUTH_HEADERS,
      "content-length": String(MAX_REQUEST_BODY_BYTES + 1),
    },
  });
  const resp = await handleRequest(req, fakeFetch, TEST_SECRET);
  assertEquals(resp.status, 413);
  assertEquals(fetchCalled, false);
});

Deno.test("handleRequest allows body at the cap and unknown-length streams", async () => {
  const seen: number[] = [];
  const fakeFetch: typeof fetch = () => {
    seen.push(1);
    return Promise.resolve(new Response('{"ok":true}', { status: 200 }));
  };
  const atCap = new Request("https://proxy.example/fetch/api.telegram.org/bot123/sendDocument", {
    method: "POST",
    headers: { ...AUTH_HEADERS, "content-length": String(MAX_REQUEST_BODY_BYTES) },
  });
  assertEquals((await handleRequest(atCap, fakeFetch, TEST_SECRET)).status, 200);

  const streamed = new Request("https://proxy.example/fetch/api.telegram.org/bot123/sendVideo", {
    method: "POST",
    headers: { ...AUTH_HEADERS },
    body: new Uint8Array([1, 2, 3]),
  });
  assertEquals((await handleRequest(streamed, fakeFetch, TEST_SECRET)).status, 200);
  assertEquals(seen.length, 2);
});

Deno.test("limitStreamBytes passes a body within the cap without buffering", async () => {
  const capped = limitStreamBytes(new ReadableStream({
    start(controller) {
      controller.enqueue(new Uint8Array([1, 2]));
      controller.enqueue(new Uint8Array([3]));
      controller.close();
    },
  }), 3);
  assert(capped !== null, "expected a stream");
  assertEquals(Array.from(new Uint8Array(await new Response(capped).arrayBuffer())), [1, 2, 3]);
});

Deno.test("limitStreamBytes errors the stream when the cap is exceeded", async () => {
  const capped = limitStreamBytes(new ReadableStream({
    start(controller) {
      controller.enqueue(new Uint8Array([1, 2]));
      controller.enqueue(new Uint8Array([3, 4]));
      controller.close();
    },
  }), 3);
  assert(capped !== null, "expected a stream");
  let failed = false;
  try {
    await new Response(capped).arrayBuffer();
  } catch {
    failed = true;
  }
  assert(failed, "an over-cap stream must error, not be delivered in full");
});

Deno.test("handleRequest rejects a chunked request body over the cap", async () => {
  const fakeFetch: typeof fetch = async (_url, init) => {
    await new Response(init?.body as BodyInit | null | undefined).arrayBuffer();
    return new Response('{"ok":true}', { status: 200 });
  };
  const req = new Request("https://proxy.example/fetch/api.telegram.org/bot123/sendVideo", {
    method: "POST",
    headers: { ...AUTH_HEADERS },
    body: new Uint8Array([1, 2, 3, 4, 5]),
  });
  const resp = await handleRequest(req, fakeFetch, TEST_SECRET, 3);
  assertEquals(resp.status, 413);
  assertEquals(await resp.text(), "Request body too large");
});

Deno.test("handleRequest returns 413 when Deno re-wraps a body overflow error", async () => {
  // Deno fetch wraps a TransformStream error into TypeError("fetch failed") with a plain cause.
  const fakeFetch: typeof fetch = async () => {
    throw new TypeError("fetch failed", { cause: new Error("Body exceeds 3 byte cap") });
  };
  const req = new Request("https://proxy.example/fetch/api.telegram.org/bot123/sendVideo", {
    method: "POST",
    headers: { ...AUTH_HEADERS },
    body: new Uint8Array([1, 2, 3, 4, 5]),
  });
  const resp = await handleRequest(req, fakeFetch, TEST_SECRET, 3);
  assertEquals(resp.status, 413);
});

Deno.test("handleRequest returns 502 for 304 without Location", async () => {
  const fakeFetch: typeof fetch = () => Promise.resolve(new Response(null, { status: 304 }));
  const req = new Request("https://proxy.example/fetch/api.telegram.org/bot123/getMe", { headers: AUTH_HEADERS });
  const resp = await handleRequest(req, fakeFetch, TEST_SECRET);
  assertEquals(resp.status, 502);
});

Deno.test("handleRequest measures idle timeout, not total stream duration", async () => {
  const encoder = new TextEncoder();
  const slowFetch = (chunks: number, stall: boolean): typeof fetch => async (_url, init) => {
    const signal = init?.signal as AbortSignal;
    let index = 0;
    let rejectPending: ((err: unknown) => void) | null = null;
    signal.addEventListener("abort", () => {
      rejectPending?.(signal.reason ?? new DOMException("aborted", "AbortError"));
    }, { once: true });
    const stream = new ReadableStream<Uint8Array>({
      async pull(controller) {
        if (stall && index === 1) {
          await new Promise<void>((_resolve, reject) => {
            rejectPending = reject;
          });
          return;
        }
        if (index >= chunks) {
          controller.close();
          return;
        }
        await new Promise((resolve) => setTimeout(resolve, 8));
        index += 1;
        controller.enqueue(encoder.encode(`c${index}`));
      },
    });
    return new Response(stream, { status: 200 });
  };
  const req = () => new Request("https://proxy.example/fetch/api.telegram.org/bot123/getMe", { headers: AUTH_HEADERS });
  const flowing = await handleRequest(req(), slowFetch(4, false), TEST_SECRET, MAX_REQUEST_BODY_BYTES, undefined, 30);
  assertEquals(await flowing.text(), "c1c2c3c4");
  const stalled = await handleRequest(req(), slowFetch(1, true), TEST_SECRET, MAX_REQUEST_BODY_BYTES, undefined, 30);
  let failed = false;
  try {
    await stalled.text();
  } catch {
    failed = true;
  }
  assert(failed, "idle response must error on timeout");
});

Deno.test("handleRequest does not relay a response body over the cap", async () => {
  const fakeFetch: typeof fetch = () =>
    Promise.resolve(new Response(new Uint8Array([1, 2, 3, 4]), { status: 200 }));
  const req = new Request("https://proxy.example/fetch/api.telegram.org/file/bot123/x", {
    headers: { ...AUTH_HEADERS },
  });
  const resp = await handleRequest(req, fakeFetch, TEST_SECRET, 3);
  let failed = false;
  try {
    await resp.arrayBuffer();
  } catch {
    failed = true;
  }
  assert(failed, "over-cap response must error, not leak in full");
});

Deno.test("handleRequest checks the secret before routing (401 before 403/404)", async () => {
  const unusedFetch: typeof fetch = () => Promise.resolve(new Response("unused"));
  const noSecret404 = new Request("https://proxy.example/something-else");
  assertEquals((await handleRequest(noSecret404, unusedFetch, TEST_SECRET)).status, 401);
  const noSecret403 = new Request("https://proxy.example/fetch/evil.example.com/x");
  assertEquals((await handleRequest(noSecret403, unusedFetch, TEST_SECRET)).status, 401);
});

Deno.test("resolveTarget rejects hostile host variants", () => {
  assertEquals(resolveTarget("/fetch/API.TELEGRAM.ORG/x", "").ok, false);
  assertEquals(resolveTarget("/fetch/api.telegram.org./x", "").ok, false);
  assertEquals(resolveTarget("/fetch/api.telegram.org:443/x", "").ok, false);
  assertEquals(resolveTarget("/fetch/api.telegram.org%2Fevil/x", "").ok, false);
  assertEquals(resolveTarget("/fetch/../x", "").ok, false);
});

Deno.test("handleRequest requires upstream not to follow redirects", async () => {
  let capturedRedirect: string | undefined;
  const fakeFetch: typeof fetch = (_url, init) => {
    capturedRedirect = init?.redirect;
    return Promise.resolve(new Response('{"ok":true}', { status: 200 }));
  };
  const req = new Request("https://proxy.example/fetch/api.telegram.org/bot123/getMe", { headers: AUTH_HEADERS });
  await handleRequest(req, fakeFetch, TEST_SECRET);
  assertEquals(capturedRedirect, "error");
});

Deno.test("handleRequest tolerates a malformed content-length (NaN/negative)", async () => {
  let fetchCalled = 0;
  const fakeFetch: typeof fetch = () => {
    fetchCalled++;
    return Promise.resolve(new Response('{"ok":true}', { status: 200 }));
  };
  for (const declared of ["abc", "-5"]) {
    const req = new Request("https://proxy.example/fetch/api.telegram.org/bot123/getMe", {
      headers: { ...AUTH_HEADERS, "content-length": declared },
    });
    assertEquals((await handleRequest(req, fakeFetch, TEST_SECRET)).status, 200);
  }
  assertEquals(fetchCalled, 2);
});

Deno.test("limitStreamBytes passes null through unchanged", () => {
  assertEquals(limitStreamBytes(null, 3), null);
});

Deno.test("buildForwardHeaders strips the extended hop-by-hop list and content-length", () => {
  const original = new Headers({
    "Transfer-Encoding": "chunked",
    "TE": "trailers",
    "Upgrade": "websocket",
    "Content-Length": "10",
    "X-Custom": "keep",
  });
  const forwarded = buildForwardHeaders(original);
  for (const name of ["transfer-encoding", "te", "upgrade", "content-length"]) {
    assertEquals(forwarded.has(name), false);
  }
  assertEquals(forwarded.get("x-custom"), "keep");
});

const PUBLIC_DNS = () => Promise.resolve(["93.184.216.34"]);

Deno.test("read: private addresses are recognized in both families", () => {
  for (const ip of ["10.0.0.5", "127.0.0.1", "169.254.169.254", "172.16.9.9", "192.168.1.1", "100.64.0.1", "224.0.0.1"]) {
    assert(isPrivateAddress(ip), "must be private: " + ip);
  }
  for (const ip of ["::1", "fd00::1", "fe80::1", "::ffff:10.0.0.1", "100::1", "100::ffff:ffff:ffff:ffff"]) {
    assert(isPrivateAddress(ip), "must be private: " + ip);
  }
  for (const ip of ["93.184.216.34", "2606:2800:220:1::1"]) {
    assert(!isPrivateAddress(ip), "must be public: " + ip);
  }
});

Deno.test("read: target must be public https without credentials or a non-standard port", async () => {
  const bad = [
    "http://example.com/x",
    "https://127.0.0.1/x",
    "https://[::1]/x",
    "https://localhost/x",
    "https://printer.local/x",
    "https://user:pass@example.com/",
    "https://example.com:8443/x",
    "ftp://example.com/x",
  ];
  for (const raw of bad) {
    const r = await resolveReadTarget(raw, PUBLIC_DNS);
    assert(!r.ok, "must be rejected: " + raw);
  }
  const priv = await resolveReadTarget("https://example.com/x", () => Promise.resolve(["10.1.2.3"]));
  assert(!priv.ok, "a name resolving to a private address is rejected");
  const none = await resolveReadTarget("https://example.com/x", () => Promise.reject(new Error("nx")));
  assert(!none.ok, "an unresolvable name is rejected");
  const good = await resolveReadTarget("https://example.com/article?x=1", PUBLIC_DNS);
  assert(good.ok, "public https is accepted");
});

Deno.test("read: route serves text only; cap and redirect guards hold", async () => {
  const req = (url: string, method = "GET") =>
    new Request("https://proxy.test/read?url=" + encodeURIComponent(url), { method, headers: AUTH_HEADERS });

  let readRedirect: string | undefined;
  const html = (_url: string | URL | Request, init?: RequestInit) => {
    readRedirect = init?.redirect;
    return Promise.resolve(new Response("<html>hi</html>", { headers: { "content-type": "text/html; charset=utf-8" } }));
  };
  const ok = await handleRequest(req("https://example.com/"), html as typeof fetch, TEST_SECRET, MAX_REQUEST_BODY_BYTES, PUBLIC_DNS);
  assertEquals(ok.status, 200);
  assertEquals(readRedirect, "error", "/read must never follow redirects");
  assert((ok.headers.get("content-type") ?? "").startsWith("text/html"), "content-type with charset");

  const png = () => Promise.resolve(new Response("x", { headers: { "content-type": "image/png" } }));
  const refused = await handleRequest(req("https://example.com/"), png as typeof fetch, TEST_SECRET, MAX_REQUEST_BODY_BYTES, PUBLIC_DNS);
  assertEquals(refused.status, 415);

  const redirect = () => Promise.reject(new DOMException("redirect", "TypeError"));
  const failed = await handleRequest(req("https://example.com/"), redirect as typeof fetch, TEST_SECRET, MAX_REQUEST_BODY_BYTES, PUBLIC_DNS);
  assertEquals(failed.status, 502);

  const post = await handleRequest(req("https://example.com/", "POST"), html as typeof fetch, TEST_SECRET, MAX_REQUEST_BODY_BYTES, PUBLIC_DNS);
  assertEquals(post.status, 405);

  const noSecret = await handleRequest(
    new Request("https://proxy.test/read?url=" + encodeURIComponent("https://example.com/")),
    html as typeof fetch, TEST_SECRET, MAX_REQUEST_BODY_BYTES, PUBLIC_DNS,
  );
  assertEquals(noSecret.status, 401);
});

Deno.test("warnOnTruncation errors a response over the cap", async () => {
  const src = new ReadableStream({
    start(c) {
      c.enqueue(new Uint8Array(4));
      c.close();
    },
  });
  const capped = warnOnTruncation(src, 3, "example.com");
  assert(capped !== null, "the result must remain a stream");
  const reader = capped!.getReader();
  let failed = false;
  try {
    await reader.read();
  } catch {
    failed = true;
  }
  assert(failed, "the stream must error after the cap");
});

Deno.test("handleRequest returns an empty body for HEAD and 504 on upstream timeout", async () => {
  const headReq = new Request("https://proxy.test/fetch/api.telegram.org/bot1/getMe", {
    method: "HEAD",
    headers: AUTH_HEADERS,
  });
  const withBody = () => Promise.resolve(new Response("data", { headers: { "content-type": "text/plain" } }));
  const headRes = await handleRequest(headReq, withBody as typeof fetch, TEST_SECRET);
  assertEquals(await headRes.text(), "");

  const timeout = () => Promise.reject(new DOMException("t", "TimeoutError"));
  const res = await handleRequest(
    new Request("https://proxy.test/fetch/api.telegram.org/bot1/getMe", { headers: AUTH_HEADERS }),
    timeout as typeof fetch,
    TEST_SECRET,
  );
  assertEquals(res.status, 504);
});

Deno.test("read: both NAT64 prefixes are private", () => {
  for (const ip of ["64:ff9b::a9fe:a9fe", "64:ff9b:1::a9fe:a9fe"]) {
    assert(isPrivateAddress(ip), "must be private: " + ip);
  }
});

Deno.test("read: hex forms and reserved ranges are private", () => {
  // Special-purpose entries from the IANA registry inside 2000::/3 previously passed as public.
  for (const ip of ["::ffff:7f00:1", "::127.0.0.1", "64:ff9b::10.0.0.1", "ff02::1", "192.0.0.8", "198.51.100.4", "203.0.113.9",
    "2001:db8::1", "2001:2::1", "2001:10::1", "2001:20::1", "2001:1::1", "3000::1", "2620:4f80::1",
    "5f00::1", "2001:1::2", "2001:3::1", "2001:4:112::1", "2001:30::1", "2001:1::3", "2001:1::4", "::ffff:0:7f00:1"]) {
    assert(isPrivateAddress(ip), "must be private: " + ip);
  }
  // Public control — the classifier must not block everything indiscriminately.
  assert(!isPrivateAddress("2606:4700:4700::1111"), "a public address must remain public");
});

Deno.test("read: charset is preserved; an oversized page is truncated, not errored", async () => {
  const req = new Request("https://proxy.test/read?url=" + encodeURIComponent("https://example.com/"), { headers: AUTH_HEADERS });
  const cp1251 = () => Promise.resolve(new Response("<html>hello</html>", {
    headers: { "content-type": "text/html; charset=windows-1251" },
  }));
  const res = await handleRequest(req, cp1251 as typeof fetch, TEST_SECRET, MAX_REQUEST_BODY_BYTES, PUBLIC_DNS);
  assertEquals(res.headers.get("content-type"), "text/html; charset=windows-1251");

  const huge = () => {
    const chunk = new Uint8Array(1024 * 1024);
    return Promise.resolve(new Response(new ReadableStream({
      start(c) {
        c.enqueue(chunk);
        c.enqueue(chunk);
        c.enqueue(chunk);
        c.close();
      },
    }), { headers: { "content-type": "text/html" } }));
  };
  const capped = await handleRequest(req, huge as typeof fetch, TEST_SECRET, MAX_REQUEST_BODY_BYTES, PUBLIC_DNS);
  assertEquals(capped.status, 200);
  const body = await capped.arrayBuffer();
  assert(body.byteLength <= READ_PAGE_MAX_BYTES, "body must not exceed the page-read cap");
});

Deno.test("read: the cap cancels upstream instead of reading to EOF", async () => {
  // Previously the entire remainder after the cap was drained —
  // the stream kept pulling traffic and time until the upstream closed on its own.
  let cancelled = false;
  let pulled = 0;
  const src = new ReadableStream<Uint8Array>({
    pull(c) {
      pulled += 1;
      if (pulled > 512) { c.close(); return; }
      c.enqueue(new Uint8Array(1024));
    },
    cancel() { cancelled = true; },
  });
  const capped = warnOnTruncation(src, 4 * 1024, "example.com", "close");
  const body = await new Response(capped).arrayBuffer();
  assert(body.byteLength <= 5 * 1024, "body must not exceed the cap by more than one chunk");
  assert(cancelled, "upstream must be cancelled at the cap");
  assert(pulled < 512, "the tail must not be drained: pulls=" + pulled);
});

Deno.test("read: type and status refusals cancel the unread body", async () => {
  // The body of the rejection response previously remained unopened on the connection.
  const mkSpy = (status: number, contentType: string) => {
    let cancelled = false;
    const stream = new ReadableStream<Uint8Array>({
      pull(c) { c.enqueue(new Uint8Array(16)); },
      cancel() { cancelled = true; },
    });
    return {
      res: () => Promise.resolve(new Response(stream, { status, headers: { "content-type": contentType } })),
      isCancelled: () => cancelled,
    };
  };
  const u = "https://proxy.test/read?url=" + encodeURIComponent("https://example.com/");
  const pubDns = () => Promise.resolve(["93.184.216.34"]);
  const png = mkSpy(200, "image/png");
  const refused = await handleReadPage(new Request(u), new URL(u), png.res as typeof fetch, pubDns);
  assertEquals(refused.status, 415);
  assert(png.isCancelled(), "415 must cancel the upstream body");
  const err500 = mkSpy(500, "text/html");
  const failed = await handleReadPage(new Request(u), new URL(u), err500.res as typeof fetch, pubDns);
  assertEquals(failed.status, 502);
  assert(err500.isCancelled(), "a non-standard status must cancel the upstream body");
});

Deno.test("read: the deadline also ticks during DNS", async () => {
  // AbortSignal.timeout was created after resolution — slow DNS was not
  // bounded by anything. Now the deadline starts at the beginning of the request.
  const u = "https://proxy.test/read?url=" + encodeURIComponent("https://example.com/");
  let fetched = false;
  const slowDns = () => new Promise<string[]>((res) => setTimeout(() => res(["93.184.216.34"]), 60));
  const fetchImpl = (() => {
    fetched = true;
    return Promise.resolve(new Response("<p>x</p>", { headers: { "content-type": "text/html" } }));
  }) as typeof fetch;
  const res = await handleReadPage(new Request(u), new URL(u), fetchImpl, slowDns, 20);
  assertEquals(res.status, 504);
  assert(!fetched, "fetch must not start after the deadline expires");
});

Deno.test("read: a hanging DNS lookup is cut by the deadline, not awaited", async () => {
  // A check after resolveReadTarget does not protect against
  // a resolution that never returns — a race between DNS and the deadline is required.
  const u = "https://proxy.test/read?url=" + encodeURIComponent("https://example.com/");
  let fetched = false;
  const hangDns = () => new Promise<string[]>(() => {});
  const fetchImpl = (() => {
    fetched = true;
    return Promise.resolve(new Response("<p>x</p>", { headers: { "content-type": "text/html" } }));
  }) as typeof fetch;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const guard = new Promise<"hang">((res) => { timer = setTimeout(() => res("hang"), 500); });
  const raced = await Promise.race([handleReadPage(new Request(u), new URL(u), fetchImpl, hangDns, 20), guard]);
  clearTimeout(timer);
  assert(raced !== "hang", "a hanging resolution must not outlive the deadline");
  assertEquals((raced as Response).status, 504);
  assert(!fetched, "fetch does not start while DNS hangs");
});

Deno.test("read: special IPv6 ranges and invalid IPv4 octets stay non-public", () => {
  for (const ip of ["198.18.0.1", "2001::1", "2002::1"]) {
    assert(isPrivateAddress(ip), "expected private: " + ip);
  }
  assert(isPrivateAddress("1.2.3.999"), "out-of-range IPv4 octet must be non-public");
});

Deno.test("read: warnOnTruncation propagates upstream errors and cancels upstream", async () => {
  assertEquals(warnOnTruncation(null, 10, "example.com"), null);
  const broken = new ReadableStream<Uint8Array>({
    start(controller) { controller.error(new Error("upstream broke")); },
  });
  const wrappedBroken = warnOnTruncation(broken, 10, "example.com")!;
  let caught = false;
  try {
    await new Response(wrappedBroken).arrayBuffer();
  } catch (err) {
    caught = err instanceof Error && err.message.includes("upstream broke");
  }
  assert(caught, "upstream stream error must reach the client");

  let cancelledReason: unknown = null;
  const source = new ReadableStream<Uint8Array>({
    cancel(reason) { cancelledReason = reason; },
  });
  const wrapped = warnOnTruncation(source, 10, "example.com")!;
  await wrapped.cancel("client gone");
  assertEquals(cancelledReason, "client gone");
});

Deno.test("read: resolveReadTarget rejects bad URL and unresolved names", async () => {
  const bad = await resolveReadTarget("https://[broken");
  assert(!bad.ok, "bad URL must be rejected");
  if (!bad.ok) assertEquals(bad.status, 400);
  const none = async () => [];
  const unresolved = await resolveReadTarget("https://example.com/", none);
  assert(!unresolved.ok, "unresolved host must be rejected");
  if (!unresolved.ok) {
    assertEquals(unresolved.status, 502);
    assertEquals(unresolved.message, "Host did not resolve");
  }
  const ipv6Only = async (_name: string, type: "A" | "AAAA") =>
    type === "A"
      ? Promise.resolve([])
      : Promise.resolve(["2606:2800:220:1::1"]);
  const ok = await resolveReadTarget("https://example.com/", ipv6Only);
  assert(ok.ok, "an AAAA-only public host must resolve");
  const partialError = async (_name: string, type: "A" | "AAAA") =>
    type === "A" ? Promise.reject(new Error("resolver timeout")) : Promise.resolve(["2606:2800:220:1::1"]);
  const rejected = await resolveReadTarget("https://example.com/", partialError);
  assert(!rejected.ok, "a resolver error in one family must fail closed");
  if (!rejected.ok) assertEquals(rejected.status, 502);
});

Deno.test("read: upstream timeout and failure during fetch map to 504 and 502", async () => {
  const u = "https://proxy.test/read?url=" + encodeURIComponent("https://example.com/");
  const publicDns = async () => ["93.184.216.34"];
  const timeoutFetch = (() => { throw new DOMException("timed out", "TimeoutError"); }) as typeof fetch;
  const timed = await handleReadPage(new Request(u), new URL(u), timeoutFetch, publicDns, 500);
  assertEquals(timed.status, 504);
  const failingFetch = (() => { throw new Error("boom"); }) as typeof fetch;
  const failed = await handleReadPage(new Request(u), new URL(u), failingFetch, publicDns, 500);
  assertEquals(failed.status, 502);
});

Deno.test("read: malformed resolver answers are rejected fail-closed", async () => {
  const malformed = ["1:2:3:4:5:6:7:8:9", "1::2::3", "1:2:3:4:5:6:7::8:9", "12345::1"];
  for (const ip of malformed) {
    assert(isPrivateAddress(ip), "malformed address must be non-public: " + ip);
  }
  const badDns = async (_name: string, type: "A" | "AAAA") => type === "AAAA" ? malformed : [];
  const rejected = await resolveReadTarget("https://example.com/", badDns);
  assert(!rejected.ok, "malformed DNS answer must be rejected");
  if (!rejected.ok) assertEquals(rejected.status, 403);
});

Deno.test("read: DoH SERVFAIL status is a resolver failure, not NODATA", async () => {
  const originalFetch = globalThis.fetch;
  globalThis.fetch = (async () => new Response(
    JSON.stringify({ Status: 2 }), { status: 200, headers: { "content-type": "application/dns-json" } },
  )) as typeof fetch;
  let threw = false;
  try {
    await resolveViaDoh("example.com", "A");
  } catch {
    threw = true;
  } finally {
    globalThis.fetch = originalFetch;
  }
  assert(threw, "SERVFAIL must throw instead of returning an empty answer");
});

Deno.test("fetch: client abort cancels the upstream fetch signal", async () => {
  const ac = new AbortController();
  const req = new Request("https://proxy.example/fetch/api.telegram.org/bot123/getMe", {
    method: "GET",
    headers: AUTH_HEADERS,
    signal: ac.signal,
  });
  let upstreamAborted = false;
  const pending = handleRequest(
    req,
    ((_url: string | URL | Request, init?: RequestInit) => {
      return new Promise<Response>((_resolve, reject) => {
        const signal = init?.signal;
        const onAbort = () => {
          upstreamAborted = true;
          reject(new DOMException("aborted", "AbortError"));
        };
        if (signal?.aborted) onAbort();
        else signal?.addEventListener("abort", onAbort, { once: true });
      });
    }) as typeof fetch,
    TEST_SECRET,
  );
  await new Promise((resolve) => setTimeout(resolve, 20));
  ac.abort();
  const status = await Promise.race([
    pending.then((response) => response.status),
    new Promise<number>((resolve) => setTimeout(() => resolve(-1), 300)),
  ]);
  assert(status === 502, "client abort must end the upstream fetch, got " + status);
  assert(upstreamAborted, "upstream fetch signal must be aborted");
});
