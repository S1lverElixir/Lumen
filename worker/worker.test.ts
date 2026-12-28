/**
 * Unit tests for pure Workers relay functions. No network needed: fetch and DNS
 * resolver are stubbed. Run: node --test worker/worker.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  buildForwardHeaders,
  buildResponseHeaders,
  handleReadPage,
  handleRequest,
  isPrivateAddress,
  PROXY_AUTH_HEADER,
  resolveReadTarget,
  resolveViaDoh,
  resolveTarget,
  warnOnTruncation,
} from "./worker.ts";

const SECRET = "x".repeat(40);

test("target resolution keeps the allowlist and path rules", () => {
  const ok = resolveTarget("/fetch/api.telegram.org/bot123/getMe", "");
  assert.equal(ok.ok, true);
  assert.equal(resolveTarget("/fetch/evil.example/x", "").ok, false);
  assert.equal(resolveTarget("/fetch/api.telegram.org/notbot", "").ok, false);
  assert.equal(resolveTarget("/fetch/api.cloudflare.com/client/v4/accounts/1/r2", "").ok, false);
  assert.equal(resolveTarget("/fetch/api.cloudflare.com/client/v4/accounts/1/ai/run/@cf/x/y", "").ok, true);
  assert.equal(resolveTarget("/fetch/api.cloudflare.com/client/v4/accounts/1/ai/models/search", "?limit=1").ok, true);
  assert.equal(resolveTarget("/fetch/api.cloudflare.com/client/v4/accounts/1/ai/models", "").ok, false);
});

test("private addresses cover the usual ranges", () => {
  // Special-purpose inside 2000::/3 from IANA registry.
  for (const ip of ["127.0.0.1", "10.1.2.3", "169.254.169.254", "192.168.1.1", "172.16.0.1", "172.31.255.255", "100.64.0.1", "100.127.255.255", "198.18.0.1", "198.19.255.255", "192.0.0.8", "198.51.100.4", "203.0.113.9", "::1", "fc00::1", "fe80::1", "100::1", "100::ffff:ffff:ffff:ffff", "2002::1", "64:ff9b::1", "2001:db8::1", "2001:2::1", "2001:10::1", "2001:20::1", "2001:1::1", "3000::1", "2620:4f80::1", "5f00::1", "2001:1::2", "2001:3::1", "2001:4:112::1", "2001:30::1", "2001:1::3", "2001:1::4", "::ffff:0:7f00:1"]) {
    assert.equal(isPrivateAddress(ip), true, ip);
  }
  assert.equal(isPrivateAddress("93.184.216.34"), false);
  assert.equal(isPrivateAddress("2606:2800:220:1::1"), false);
});

test("both NAT64 prefixes are private", () => {
  for (const ip of ["64:ff9b::a9fe:a9fe", "64:ff9b:1::a9fe:a9fe"]) {
    assert.equal(isPrivateAddress(ip), true, ip);
  }
});

test("read target rejects literals, ports and private DNS answers", async () => {
  assert.equal((await resolveReadTarget("http://example.com/")).ok, false);
  assert.equal((await resolveReadTarget("https://127.0.0.1/")).ok, false);
  assert.equal((await resolveReadTarget("https://example.com:8443/")).ok, false);
  const privateDns = async () => ["10.0.0.5"];
  assert.equal((await resolveReadTarget("https://example.com/", privateDns)).ok, false);
  const publicDns = async () => ["93.184.216.34"];
  assert.equal((await resolveReadTarget("https://example.com/", publicDns)).ok, true);
});

test("missing or wrong secret is rejected before any upstream call", async () => {
  let called = 0;
  const fakeFetch = (async () => {
    called += 1;
    return new Response("ok");
  }) as typeof fetch;
  const noSecret = await handleRequest(new Request("https://proxy/fetch/api.telegram.org/bot1/x"), fakeFetch, undefined);
  assert.equal(noSecret.status, 503);
  const wrongSecret = "y".repeat(40);
  assert.notEqual(wrongSecret, SECRET);
  const wrong = await handleRequest(
    new Request("https://proxy/fetch/api.telegram.org/bot1/x", {
      headers: { [PROXY_AUTH_HEADER]: wrongSecret },
    }),
    fakeFetch, SECRET,
  );
  assert.equal(wrong.status, 401);
  assert.equal(called, 0);
});

test("forward headers drop hop-by-hop and the secret", () => {
  const headers = buildForwardHeaders(new Headers({
    host: "proxy", connection: "keep-alive", [PROXY_AUTH_HEADER]: "secret", "content-length": "5", "x-keep": "1",
  }));
  assert.equal(headers.has("host"), false);
  assert.equal(headers.has(PROXY_AUTH_HEADER), false);
  assert.equal(headers.get("x-keep"), "1");
});

test("truncation closes the stream in close mode without an error", async () => {
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(new TextEncoder().encode("abcdef"));
      controller.enqueue(new TextEncoder().encode("ghij"));
      controller.close();
    },
  });
  const capped = warnOnTruncation(stream, 6, "example.com", "close");
  const text = await new Response(capped).text();
  assert.equal(text, "abcdef");
});

// Parity with Deno relay: the contract is the same.

test("buildResponseHeaders drops content-encoding and length, keeps the rest", () => {
  const headers = buildResponseHeaders(new Headers({
    "content-encoding": "gzip", "content-length": "5", "x-keep": "1",
  }));
  assert.equal(headers.has("content-encoding"), false);
  assert.equal(headers.has("content-length"), false);
  assert.equal(headers.get("x-keep"), "1");
});

test("secret is checked before routing: 401 wins over 403 and 404", async () => {
  let called = 0;
  const fakeFetch = (async () => {
    called += 1;
    return new Response("ok");
  }) as typeof fetch;
  const forbidden = await handleRequest(new Request("https://proxy/fetch/evil.example/x"), fakeFetch, SECRET);
  assert.equal(forbidden.status, 401);
  const missingRoute = await handleRequest(new Request("https://proxy/nope"), fakeFetch, SECRET);
  assert.equal(missingRoute.status, 401);
  assert.equal(called, 0);
});

test("upstream 3xx is refused as 502 instead of followed", async () => {
  const fakeFetch = (async () => new Response("", { status: 302, headers: { location: "https://evil.example/" } })) as typeof fetch;
  const resp = await handleRequest(
    new Request("https://proxy/fetch/api.telegram.org/bot1/getMe", { headers: { [PROXY_AUTH_HEADER]: SECRET } }),
    fakeFetch, SECRET,
  );
  assert.equal(resp.status, 502);
});

test("HEAD returns an empty body and keeps the upstream status", async () => {
  const fakeFetch = (async () => new Response("payload", { status: 200 })) as typeof fetch;
  const resp = await handleRequest(
    new Request("https://proxy/fetch/api.telegram.org/bot1/getMe", { method: "HEAD", headers: { [PROXY_AUTH_HEADER]: SECRET } }),
    fakeFetch, SECRET,
  );
  assert.equal(resp.status, 200);
  assert.equal(await resp.text(), "");
});

test("declared oversized body is 413 before any fetch", async () => {
  let called = 0;
  const fakeFetch = (async () => {
    called += 1;
    return new Response("ok");
  }) as typeof fetch;
  const resp = await handleRequest(
    new Request("https://proxy/fetch/api.telegram.org/bot1/sendMessage", {
      method: "POST", headers: { [PROXY_AUTH_HEADER]: SECRET, "content-length": "100" }, body: "x",
    }),
    fakeFetch, SECRET, 10,
  );
  assert.equal(resp.status, 413);
  assert.equal(called, 0);
});

test("declared request body exactly at the cap is allowed", async () => {
  let called = 0;
  const fakeFetch = (async () => {
    called += 1;
    return new Response("ok");
  }) as typeof fetch;
  const resp = await handleRequest(
    new Request("https://proxy/fetch/api.telegram.org/bot1/sendMessage", {
      method: "POST",
      headers: { [PROXY_AUTH_HEADER]: SECRET, "content-length": "10" },
      body: "1234567890",
    }),
    fakeFetch, SECRET, 10,
  );
  assert.equal(resp.status, 200);
  assert.equal(called, 1);
});

test("chunked oversized request body is 413", async () => {
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(new TextEncoder().encode("1234567890"));
      controller.close();
    },
  });
  const fakeFetch = (async (_url: string, init: RequestInit) => {
    const reader = (init.body as ReadableStream<Uint8Array>).getReader();
    while (true) {
      const { done } = await reader.read();
      if (done) break;
    }
    return new Response("ok");
  }) as typeof fetch;
  const req = new Request("https://proxy/fetch/api.telegram.org/bot1/sendMessage", {
    method: "POST", headers: { [PROXY_AUTH_HEADER]: SECRET }, body: stream, duplex: "half",
  } as RequestInit);
  const resp = await handleRequest(req, fakeFetch, SECRET, 4);
  assert.equal(resp.status, 413);
});

test("chunked oversized body stays 413 when the runtime re-wraps the stream error", async () => {
  const fakeFetch = (async () => {
    throw new TypeError("fetch failed", { cause: new Error("Body exceeds 4 byte cap") });
  }) as typeof fetch;
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(new TextEncoder().encode("1234567890"));
      controller.close();
    },
  });
  const req = new Request("https://proxy/fetch/api.telegram.org/bot1/sendMessage", {
    method: "POST", headers: { [PROXY_AUTH_HEADER]: SECRET }, body: stream, duplex: "half",
  } as RequestInit);
  const resp = await handleRequest(req, fakeFetch, SECRET, 4);
  assert.equal(resp.status, 413);
});

test("upstream timeout is idle-based, not a whole-transfer cap", async () => {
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
  const makeReq = () => new Request("https://proxy/fetch/api.telegram.org/bot1/getMe", {
    headers: { [PROXY_AUTH_HEADER]: SECRET },
  });
  const flowing = await handleRequest(makeReq(), slowFetch(4, false), SECRET, 1024, undefined, 30);
  assert.equal(await flowing.text(), "c1c2c3c4");
  const stalled = await handleRequest(makeReq(), slowFetch(1, true), SECRET, 1024, undefined, 30);
  await assert.rejects(stalled.text());
});

test("upstream timeout is 504", async () => {
  const fakeFetch = (async () => {
    throw new DOMException("timed out", "TimeoutError");
  }) as unknown as typeof fetch;
  const resp = await handleRequest(
    new Request("https://proxy/fetch/api.telegram.org/bot1/getMe", { headers: { [PROXY_AUTH_HEADER]: SECRET } }),
    fakeFetch, SECRET,
  );
  assert.equal(resp.status, 504);
});

test("response body over the cap is cut with an error", async () => {
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      // The cap truncates at chunk boundaries, like Deno relay: the first chunk is exactly 4.
      controller.enqueue(new TextEncoder().encode("abcd"));
      controller.enqueue(new TextEncoder().encode("efgh"));
      controller.close();
    },
  });
  const fakeFetch = (async () => new Response(stream, { status: 200 })) as typeof fetch;
  const resp = await handleRequest(
    new Request("https://proxy/fetch/api.telegram.org/bot1/getMe", { headers: { [PROXY_AUTH_HEADER]: SECRET } }),
    fakeFetch, SECRET, 4,
  );
  // /fetch on both relays fails with an error (mode "error"),
  // close truncation remained only in /read.
  assert.equal(resp.status, 200);
  await assert.rejects(() => resp.text(), /exceeds 4 byte cap/);
});

test("read route: method, content type, status and redirect are enforced", async () => {
  const publicDns = async () => ["93.184.216.34"];
  const makeReq = (method = "GET") => new Request("https://proxy/read?url=https://example.com/", {
    method, headers: { [PROXY_AUTH_HEADER]: SECRET },
  });
  let readRedirect: string | undefined;
  const html = (async (_url: string | URL | Request, init?: RequestInit) => {
    readRedirect = init?.redirect;
    return new Response("<html>ok</html>", { status: 200, headers: { "content-type": "text/html" } });
  }) as typeof fetch;
  assert.equal((await handleRequest(makeReq("POST"), html, SECRET, undefined, publicDns)).status, 405);

  const pdf = (async () => new Response("%PDF", { status: 200, headers: { "content-type": "application/pdf" } })) as typeof fetch;
  assert.equal((await handleRequest(makeReq(), pdf, SECRET, undefined, publicDns)).status, 415);

  const boom = (async () => new Response("err", { status: 500, headers: { "content-type": "text/html" } })) as typeof fetch;
  assert.equal((await handleRequest(makeReq(), boom, SECRET, undefined, publicDns)).status, 502);

  const redirect = (async () => new Response("", { status: 302, headers: { "content-type": "text/html", location: "https://evil.example/" } })) as typeof fetch;
  assert.equal((await handleRequest(makeReq(), redirect, SECRET, undefined, publicDns)).status, 502);

  const ok = await handleRequest(makeReq(), html, SECRET, undefined, publicDns);
  assert.equal(ok.status, 200);
  assert.equal(readRedirect, "manual", "/read must use manual redirects in Workers");
  assert.equal(await ok.text(), "<html>ok</html>");
});

test("full and mapped IPv6 forms are private", () => {
  for (const ip of [
    "0000:0000:0000:0000:0000:0000:0000:0001",
    "0000:0000:0000:0000:0000:ffff:7f00:0001",
    "feff::1",
    "fed0::1",
    "2001::1",
    "2606:4700:4700::1111",
  ]) {
    const expected = ip !== "2606:4700:4700::1111";
    assert.equal(isPrivateAddress(ip), expected, ip);
  }
});

// The /read route follows the same contract.

test("read: the cap cancels upstream instead of reading to EOF", async () => {
  // Previously the entire remainder after the cap was drained — the stream pulled traffic
  // and time until the upstream closed itself.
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
  assert.ok(body.byteLength <= 5 * 1024, "body must not exceed the cap by more than one chunk");
  assert.ok(cancelled, "upstream must be cancelled at the cap");
  assert.ok(pulled < 512, "the tail must not be drained: pulls=" + pulled);
});

test("read: type, status, and redirect refusals cancel the unread body", async () => {
  // The failure response body previously remained unopened on the connection.
  // Workers have redirect:"manual", so the 3xx branch here is its own too.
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
  const u = new URL("https://proxy.test/read?url=" + encodeURIComponent("https://example.com/"));
  const req = new Request(u);
  const pubDns = async () => ["93.184.216.34"];
  const png = mkSpy(200, "image/png");
  assert.equal((await handleReadPage(req, u, png.res as typeof fetch, pubDns)).status, 415);
  assert.ok(png.isCancelled(), "415 must cancel the upstream body");
  const err500 = mkSpy(500, "text/html");
  assert.equal((await handleReadPage(req, u, err500.res as typeof fetch, pubDns)).status, 502);
  assert.ok(err500.isCancelled(), "a non-standard status must cancel the upstream body");
  const redir = mkSpy(302, "text/html");
  assert.equal((await handleReadPage(req, u, redir.res as typeof fetch, pubDns)).status, 502);
  assert.ok(redir.isCancelled(), "a redirect must cancel the upstream body");
});

test("read: the deadline also ticks during DNS", async () => {
  // AbortSignal.timeout was created after resolution — slow DNS was not
  // limited by anything. Now the deadline starts at the beginning of the request.
  const u = new URL("https://proxy.test/read?url=" + encodeURIComponent("https://example.com/"));
  let fetched = false;
  const slowDns = () => new Promise<string[]>((res) => setTimeout(() => res(["93.184.216.34"]), 60));
  const fetchImpl = (async () => {
    fetched = true;
    return new Response("<p>x</p>", { headers: { "content-type": "text/html" } });
  }) as typeof fetch;
  const res = await handleReadPage(new Request(u), u, fetchImpl, slowDns, 20);
  assert.equal(res.status, 504);
  assert.ok(!fetched, "fetch must not start after the deadline expires");
});

test("read: a hanging DNS lookup is cut by the deadline, not awaited", async () => {
  // Without a DNS-and-deadline race, a hanging resolution
  // outlived readTimeoutMs; here the resolver never returns.
  const u = new URL("https://proxy.test/read?url=" + encodeURIComponent("https://example.com/"));
  let fetched = false;
  const hangDns = () => new Promise<string[]>(() => {});
  const fetchImpl = (async () => {
    fetched = true;
    return new Response("<p>x</p>", { headers: { "content-type": "text/html" } });
  }) as typeof fetch;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const guard = new Promise<"hang">((res) => { timer = setTimeout(() => res("hang"), 500); });
  const raced = await Promise.race([handleReadPage(new Request(u), u, fetchImpl, hangDns, 20), guard]);
  clearTimeout(timer);
  assert.notEqual(raced, "hang", "a hanging resolution must not outlive the deadline");
  assert.equal((raced as Response).status, 504);
  assert.ok(!fetched);
});

test("/fetch: a redirect cancels the unread upstream body", async () => {
  // The 3xx branch in handleRequest returned 502
  // without closing the body, unlike the three failures in handleReadPage.
  let cancelled = false;
  const stream = new ReadableStream({
    pull(c) { c.enqueue(new Uint8Array(16)); },
    cancel() { cancelled = true; },
  });
  const fakeFetch = (async () => new Response(stream, {
    status: 302, headers: { location: "https://evil.example/" },
  })) as typeof fetch;
  const resp = await handleRequest(
    new Request("https://proxy/fetch/api.telegram.org/bot1/getMe", { headers: { [PROXY_AUTH_HEADER]: SECRET } }),
    fakeFetch, SECRET,
  );
  assert.equal(resp.status, 502);
  assert.ok(cancelled, "a 3xx refusal must cancel the upstream body");
});

test("DoH: a resolver failure cancels the unread body", async () => {
  // When !resp.ok, the body was not read at all.
  let cancelled = false;
  const stream = new ReadableStream({
    cancel() { cancelled = true; },
  });
  const originalFetch = globalThis.fetch;
  globalThis.fetch = (async () => new Response(stream, { status: 500 })) as typeof fetch;
  try {
    await assert.rejects(resolveViaDoh("example.com", "A"));
  } finally {
    globalThis.fetch = originalFetch;
  }
  assert.ok(cancelled, "a DoH failure must cancel the upstream body");
});

test("/fetch: a bodyless 304 also returns 502", async () => {
  // If-none-match passes through forward headers, the origin responds 304 with a null body,
  // so optional chaining in body cancellation is mandatory.
  const fakeFetch = (async () => new Response(null, { status: 304 })) as typeof fetch;
  const resp = await handleRequest(
    new Request("https://proxy/fetch/api.telegram.org/bot1/getMe", { headers: { [PROXY_AUTH_HEADER]: SECRET } }),
    fakeFetch, SECRET,
  );
  assert.equal(resp.status, 502);
});

test("private addresses cover IPv4-embedded IPv6 tails", () => {
  assert.equal(isPrivateAddress("::ffff:127.0.0.1"), true);
  assert.equal(isPrivateAddress("::ffff:8.8.8.8"), false);
  assert.equal(isPrivateAddress("2002:0808:0808::1"), true);
});

test("DoH returns only answers of the requested address family", async () => {
  const originalFetch = globalThis.fetch;
  globalThis.fetch = (async () => new Response(JSON.stringify({
    Answer: [
      { type: 1, data: "93.184.216.34" },
      { type: 28, data: "2606:2800:220:1::1" },
    ],
  }), { status: 200, headers: { "content-type": "application/dns-json" } })) as typeof fetch;
  try {
    assert.deepEqual(await resolveViaDoh("example.com", "A"), ["93.184.216.34"]);
    assert.deepEqual(await resolveViaDoh("example.com", "AAAA"), ["2606:2800:220:1::1"]);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("read target handles bad URL, local names, unresolved and failing resolvers", async () => {
  const bad = await resolveReadTarget("https://[broken");
  assert.equal(bad.ok, false);
  if (!bad.ok) assert.equal(bad.status, 400);
  const local = await resolveReadTarget("https://localhost/");
  assert.equal(local.ok, false);
  if (!local.ok) assert.equal(local.message, "Host is not a public name");
  const noDns = await resolveReadTarget("https://example.com/", async () => { throw new Error("nx"); });
  assert.equal(noDns.ok, false);
  if (!noDns.ok) assert.equal(noDns.status, 502);
  const ipv6Only = async (_name: string, type: "A" | "AAAA") =>
    type === "A" ? Promise.resolve([]) : ["2606:2800:220:1::1"];
  assert.equal((await resolveReadTarget("https://example.com/", ipv6Only)).ok, true);
  const partialError = async (_name: string, type: "A" | "AAAA") =>
    type === "A" ? Promise.reject(new Error("resolver timeout")) : ["2606:2800:220:1::1"];
  const partial = await resolveReadTarget("https://example.com/", partialError);
  assert.equal(partial.ok, false);
  if (!partial.ok) assert.equal(partial.status, 502);
  const originalFetchStatus = globalThis.fetch;
  globalThis.fetch = (async (_url: string | URL | Request) => new Response(
    JSON.stringify({ Status: 2 }), { status: 200, headers: { "content-type": "application/dns-json" } },
  )) as typeof fetch;
  try {
    const servfail = await resolveReadTarget("https://example.com/");
    assert.equal(servfail.ok, false);
    if (!servfail.ok) assert.equal(servfail.status, 502);
  } finally {
    globalThis.fetch = originalFetchStatus;
  }
});

test("read page maps fetch timeout and network failure to 504 and 502", async () => {
  const url = new URL("https://proxy/read?url=" + encodeURIComponent("https://example.com/"));
  const dns = async () => ["93.184.216.34"];
  const timeoutFetch = (() => { throw new DOMException("timed out", "TimeoutError"); }) as typeof fetch;
  assert.equal((await handleReadPage(new Request(url), url, timeoutFetch, dns, 500)).status, 504);
  const failingFetch = (() => { throw new Error("boom"); }) as typeof fetch;
  assert.equal((await handleReadPage(new Request(url), url, failingFetch, dns, 500)).status, 502);
});

test("/fetch maps upstream timeout and network failure to 504 and 502", async () => {
  const req = () => new Request("https://proxy/fetch/api.telegram.org/bot1/getMe", {
    headers: { [PROXY_AUTH_HEADER]: SECRET },
  });
  const timeoutFetch = (() => { throw new DOMException("timed out", "TimeoutError"); }) as typeof fetch;
  assert.equal((await handleRequest(req(), timeoutFetch, SECRET)).status, 504);
  const failingFetch = (() => { throw new Error("boom"); }) as typeof fetch;
  assert.equal((await handleRequest(req(), failingFetch, SECRET)).status, 502);
});

test("malformed resolver answers are rejected fail-closed", async () => {
  for (const ip of ["1:2:3:4:5:6:7:8:9", "1::2::3", "12345::1", "::ffff:999.1.2.3"]) {
    assert.equal(isPrivateAddress(ip), true, ip);
  }
  const badDns = async (_name: string, type: "A" | "AAAA") =>
    type === "A" ? [] : ["::ffff:999.1.2.3"];
  const rejected = await resolveReadTarget("https://example.com/", badDns);
  assert.equal(rejected.ok, false);
  if (!rejected.ok) assert.equal(rejected.status, 403);
});

test("fetch: client abort cancels the upstream fetch signal", async () => {
  const ac = new AbortController();
  const req = new Request("https://proxy/fetch/api.telegram.org/bot123/getMe", {
    headers: { [PROXY_AUTH_HEADER]: SECRET },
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
    SECRET,
  );
  await new Promise((resolve) => setTimeout(resolve, 20));
  ac.abort();
  const status = await Promise.race([
    pending.then((response) => response.status),
    new Promise<number>((resolve) => setTimeout(() => resolve(-1), 300)),
  ]);
  assert.equal(status, 502);
  assert.equal(upstreamAborted, true);
});
