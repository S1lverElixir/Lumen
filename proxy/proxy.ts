/**
 * proxy.ts — single egress point for requests the bot server (HF Spaces) cannot
 * make directly, because datacenter IPs from HF Spaces are blocked by some
 * services at the network level (see the Lumen project README):
 *   - Telegram Bot API (fully blocked at the TLS handshake — without this proxy
 *     the bot cannot talk to Telegram at all).
 *   - TikWM (consistently returns HTTP 403 with an empty body for requests from
 *     HF Spaces IPs — see the debugging history, /logs with the [tikwm][diag] tag).
 *
 * REPLACES the former tg-proxy (which could proxy only the Telegram Bot API in
 * the /bot<token>/<method> format) — renamed and generalized. Deno Deploy
 * limits (free plan: 1M requests/month, 20 GB outbound traffic/month, 15h
 * CPU/month) are shared across the WHOLE ACCOUNT, not per project — so keeping
 * two separate Deno apps (one for Telegram, one for TikWM) gives no separate
 * quota at all, only another entity to maintain. One universal proxy is
 * simpler: one domain, one secret, one deploy.
 *
 * Format:
 * GET/POST/... https://<domain>/fetch/<host>/<path...>?<query>
 *   -> https://<host>/<path...>?<query>
 * Method, request headers and body are passed through as is; status, response
 * headers and body too (without buffering everything in memory — the body is
 * streamed directly, which matters for large file uploads in Telegram, see
 * sendVideo/sendPhoto/sendMediaGroup in the bot).
 *
 * Why the host allowlist is needed:
 * Without restricting allowed hosts this would be an open anonymous relay to
 * ANY internet address — anyone who learned the domain could use it to proxy
 * wherever they want, spending the account's shared traffic quota (the same
 * 20 GB/month) and potentially drawing attention to the account as an abuse/scan
 * source. ALLOWED_HOSTS below is the only set of hosts the bot actually needs;
 * extend the list only for a new confirmed need (see the same "do not add in
 * advance" principle elsewhere in the project).
 *
 * Configuring the bot to use this proxy:
 * In HF Spaces secrets/variables:
 *   TELEGRAM_API_BASE_URL = https://<domain>/fetch/api.telegram.org
 *   TIKWM_API_BASE_URL    = https://<domain>/fetch/www.tikwm.com
 *   CLOUDFLARE_AI_BASE_URL= https://<domain>/fetch/api.cloudflare.com/client/v4/accounts
 * bot.py then builds the needed paths itself (/bot<token>/<method>,
 * /file/bot<token>/<path>, /api/?url=...) on top of that base — no other
 * changes in Python code are needed to switch the proxy address.
 */

export const PROXY_AUTH_HEADER = "X-Lumen-Proxy-Secret";

export const ALLOWED_HOSTS = new Set([
  "api.telegram.org",
  "www.tikwm.com",
  "tikwm.com",
  // Workers AI: api.cloudflare.com silently drops connections from HF Spaces IPs (prod
  // 09.11.2026: TimeoutError on every /draw attempt), same class as TikWM above.
  "api.cloudflare.com",
]);

// Cap on declared request body (audit 26.09.2026). Telegram itself caps uploads
// at 50 MB, and the proxy shares account traffic, so the bound has headroom
// for genuinely large files, but is not "unlimited".
export const MAX_REQUEST_BODY_BYTES = 100 * 1024 * 1024;

// A short secret is brute-forced quickly: lower length bound on both sides
// (here and in lumen_telegram_transport.py).
export const MIN_PROXY_SECRET_LENGTH = 32;

export class BodyTooLargeError extends Error {}

// Response cap with a visible trace: without it, truncation looked like a successful 200 with
// a short body (JSON failed parsing, file silently corrupted; audit 16.11.2026).
// Only the host and limit go to the log, no path or query (Telegram token lives in the path).
export function warnOnTruncation(
  stream: ReadableStream<Uint8Array> | null,
  maxBytes: number,
  host: string,
  // "error" — file integrity matters more (Telegram uploads): truncation must be visible.
  // "close" — truncated page text is more useful than an error: read the start and close.
  mode: "error" | "close" = "error",
): ReadableStream<Uint8Array> | null {
  if (!stream) return stream;
  let total = 0;
  const reader = stream.getReader();
  // Explicit reader instead of pipeThrough: at the limit, the upstream is CANCELLED, not
  // drained to EOF — otherwise an oversized page kept consuming
  // traffic and Deno quota after truncation (R6-02, audit 26.11.2026).
  return new ReadableStream<Uint8Array>({
    async pull(controller) {
      try {
        const { done, value } = await reader.read();
        if (done) {
          controller.close();
          return;
        }
        total += value.byteLength;
        if (total > maxBytes) {
          console.warn(`[proxy] ${host} response truncated at ${maxBytes} bytes`);
          if (mode === "error") {
            await reader.cancel();
            controller.error(new BodyTooLargeError(`Response exceeds ${maxBytes} byte cap`));
          } else {
            await reader.cancel();
            controller.close();
          }
          return;
        }
        controller.enqueue(value);
      } catch (err) {
        await reader.cancel().catch(() => {});
        controller.error(err);
      }
    },
    cancel(reason) {
      // Client left before the cap — close the upstream too.
      return reader.cancel(reason);
    },
  });
}

export function limitStreamBytes(
  stream: ReadableStream<Uint8Array> | null,
  maxBytes: number,
  onOverflow?: () => void,
): ReadableStream<Uint8Array> | null {
  // Streaming cap without buffering: count bytes on the fly and break the stream on
  // overflow. Needed for both request bodies without Content-Length and response bodies:
  // otherwise the declared cap was bypassed by a chunked stream of any size.
  if (!stream) return stream;
  let total = 0;
  return stream.pipeThrough(new TransformStream<Uint8Array, Uint8Array>({
    transform(chunk, controller) {
      total += chunk.byteLength;
      if (total > maxBytes) {
        onOverflow?.();
        controller.error(new BodyTooLargeError(`Body exceeds ${maxBytes} byte cap`));
      } else {
        controller.enqueue(chunk);
      }
    },
  }));
}

// An upstream without a timeout would hold the request forever, consuming Deno quota: a hanging upstream is 504.
// The timeout is an inactivity budget (headers, upload progress, each response read), not a cap on
// the whole transfer: bot media uploads are allowed up to 180 s while bytes are flowing.
export const UPSTREAM_FETCH_TIMEOUT_MS = 60_000;

export class UpstreamTransferGuard {
  readonly controller = new AbortController();
  private timer: ReturnType<typeof setTimeout> | null = null;
  private readonly timeoutMs: number;

  constructor(timeoutMs: number) {
    this.timeoutMs = timeoutMs;
    this.touch();
  }

  touch(): void {
    if (this.timer !== null) clearTimeout(this.timer);
    this.timer = setTimeout(() => {
      this.controller.abort(new DOMException("Upstream fetch timed out", "TimeoutError"));
    }, this.timeoutMs);
  }

  clear(): void {
    if (this.timer !== null) {
      clearTimeout(this.timer);
      this.timer = null;
    }
  }

  get timedOut(): boolean {
    const reason = this.controller.signal.reason;
    return this.controller.signal.aborted && reason instanceof DOMException && reason.name === "TimeoutError";
  }
}

function touchUpload(
  stream: ReadableStream<Uint8Array>,
  onActivity: () => void,
): ReadableStream<Uint8Array> {
  const reader = stream.getReader();
  return new ReadableStream<Uint8Array>({
    async pull(controller) {
      try {
        const { done, value } = await reader.read();
        onActivity();
        if (done) controller.close();
        else controller.enqueue(value);
      } catch (err) {
        onActivity();
        controller.error(err);
      }
    },
    cancel(reason) {
      onActivity();
      return reader.cancel(reason);
    },
  });
}

function guardResponseBody(
  stream: ReadableStream<Uint8Array>,
  guard: UpstreamTransferGuard,
): ReadableStream<Uint8Array> {
  const reader = stream.getReader();
  return new ReadableStream<Uint8Array>({
    async pull(controller) {
      guard.touch();
      try {
        const { done, value } = await reader.read();
        guard.clear();
        if (done) controller.close();
        else controller.enqueue(value);
      } catch (err) {
        guard.clear();
        controller.error(err);
      }
    },
    cancel(reason) {
      guard.clear();
      return reader.cancel(reason);
    },
  });
}

// Headers that must not be blindly forwarded as-is — Host/Connection
// in the request refer to the connection with THIS (Deno) server, not the real
// upstream; the upstream will set the correct ones itself. Content-Encoding/Content-Length in
// the RESPONSE — fetch() in Deno already decompresses gzip/br by the time the body
// becomes available to us, so the original Content-Encoding no longer describes
// the actual body — a client trying to decompress already decompressed data would get
// corrupted data. Content-Length for the same reason may not match the actual
// size — the runtime will set the correct Transfer-Encoding for the stream itself.
const HOP_BY_HOP_REQUEST_HEADERS = [
  "host",
  "connection",
  "keep-alive",
  "proxy-authenticate",
  "proxy-authorization",
  "proxy-connection",
  "te",
  "trailer",
  "transfer-encoding",
  "upgrade",
];
const HOP_BY_HOP_RESPONSE_HEADERS = [
  "content-encoding",
  "content-length",
  "connection",
  "transfer-encoding",
  "keep-alive",
  "trailer",
  "upgrade",
];

// Split into pure testable functions instead of one large handler:
// unit tests check routing and headers without network, the network part —
// handleRequest via a fetch stub.

export type TargetResolution =
  | { ok: true; url: string }
  | { ok: false; status: 404 | 403; message: string };

export function resolveTarget(pathname: string, search: string): TargetResolution {
  // pathname always starts with "/", so after split("/") the first element is
  // always an empty string, and real segments start at index 1.
  // Empty segments are intentionally not filtered: filter(Boolean) ate the trailing "/"
  // on paths like "/fetch/host/api/", and the TikWM request went out without the slash (expensive
  // debugging in the project history).
  const parts = pathname.split("/");
  if (parts.length < 3 || parts[1] !== "fetch" || parts[2] === "") {
    return { ok: false, status: 404, message: "Not found — ожидаемый формат пути: /fetch/<host>/<путь>" };
  }
  const host = parts[2];
  if (!ALLOWED_HOSTS.has(host)) {
    return { ok: false, status: 403, message: "Host not allowed" };
  }
  const path = "/" + parts.slice(3).join("/");
  if (host === "api.telegram.org" && !isTelegramBotPath(path)) {
    return { ok: false, status: 404, message: "Not found — путь Telegram обязан иметь форму /bot<token>/<метод> или /file/bot<token>/<путь>" };
  }
  if (host === "api.cloudflare.com" && !isCloudflareAiPath(path)) {
    return { ok: false, status: 404, message: "Not found — разрешён только путь /client/v4/accounts/<account>/ai/..." };
  }
  return { ok: true, url: `https://${host}${path}${search}` };
}

// Telegram Bot API is never called without a token in the path: without this form, a whole
// class of foreign usage disappears (relaying arbitrary paths with the secret).
function isTelegramBotPath(path: string): boolean {
  return /^\/bot[^/]+\/.+/.test(path) || /^\/file\/bot[^/]+\/.+/.test(path);
}

// Authorization is forwarded upstream as-is, so the Cloudflare relay is closed
// before the ai branch: otherwise anyone who obtained the proxy secret would get the whole
// account API (DNS, Workers, R2), not just image generation.
function isCloudflareAiPath(path: string): boolean {
  // Generation and model catalog (catalog calls /diag); the rest of the subtree — no
  // (review 17.11.2026, pass #5: /diag without the catalog failed).
  return /^\/client\/v4\/accounts\/[^/]+\/ai\/(run|models)\//.test(path);
}

export function buildForwardHeaders(reqHeaders: Headers): Headers {
  const headers = new Headers(reqHeaders);
  for (const name of HOP_BY_HOP_REQUEST_HEADERS) headers.delete(name);
  // Body replaced with a capped stream, the original length lies (runtime will set it itself).
  headers.delete("content-length");
  headers.delete(PROXY_AUTH_HEADER);
  return headers;
}

export function buildResponseHeaders(upstreamHeaders: Headers): Headers {
  const headers = new Headers(upstreamHeaders);
  for (const name of HOP_BY_HOP_RESPONSE_HEADERS) headers.delete(name);
  return headers;
}

export function combineAbortSignals(first: AbortSignal, second: AbortSignal): AbortSignal {
  const anySignal = (AbortSignal as unknown as { any?: (signals: AbortSignal[]) => AbortSignal }).any;
  if (typeof anySignal === "function") return anySignal.call(AbortSignal, [first, second]);
  const controller = new AbortController();
  const forward = (event: Event) => {
    if (!controller.signal.aborted) controller.abort((event.target as AbortSignal).reason);
  };
  if (first.aborted) controller.abort(first.reason);
  else if (second.aborted) controller.abort(second.reason);
  else {
    first.addEventListener("abort", forward, { once: true });
    second.addEventListener("abort", forward, { once: true });
  }
  return controller.signal;
}


// Page reading (/read).
// A separate route, not an entry in ALLOWED_HOSTS: the allowlist does not scale to
// "any public site", and an open relay would expose the account to abuse (audit 16.11.2026).
// Rules mirror the Claude reference: https only, public names only, no
// credentials or non-standard ports, no redirects, text only.
export const READ_PAGE_MAX_BYTES = 2 * 1024 * 1024;
export const READ_PAGE_TIMEOUT_MS = 15_000;
const READ_ALLOWED_TYPES = new Set(["text/html", "text/plain", "application/xhtml+xml"]);

function isPrivateV4(a: number, b: number): boolean {
  if (a === 0 || a === 10 || a === 127) return true;
  if (a === 169 && b === 254) return true;
  if (a === 172 && b >= 16 && b <= 31) return true;
  if (a === 192 && b === 168) return true;
  if (a === 100 && b >= 64 && b <= 127) return true;
  if (a === 198 && (b === 18 || b === 19)) return true;
  if (a === 192 && b === 0) return true;
  if (a === 198 && b === 51) return true;
  if (a === 203 && b === 0) return true;
  return a >= 224;
}

function ipv6ToBigInt(ip: string): bigint | null {
  let s = ip.split("%")[0].toLowerCase();
  // Embedded IPv4 tail: ::ffff:1.2.3.4 and 2002::1.2.3.4.
  const v4tail = s.match(/^(.*:)(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/);
  if (v4tail) {
    const a = Number(v4tail[2]), b = Number(v4tail[3]), c = Number(v4tail[4]), d = Number(v4tail[5]);
    if ([a, b, c, d].some((n) => n > 255)) return null;
    s = v4tail[1] + ((a << 8) | b).toString(16) + ":" + ((c << 8) | d).toString(16);
  }
  const halves = s.split("::");
  if (halves.length > 2) return null;
  const head = halves[0] ? halves[0].split(":") : [];
  const tail = halves.length === 2 && halves[1] ? halves[1].split(":") : [];
  if (halves.length === 1 && head.length !== 8) return null;
  if (halves.length === 2 && head.length + tail.length > 8) return null;
  const fill = 8 - head.length - tail.length;
  const all = [...head, ...Array(halves.length === 2 ? fill : 0).fill("0"), ...tail];
  if (all.length !== 8) return null;
  let n = 0n;
  for (const h of all) {
    if (!/^[0-9a-f]{1,4}$/.test(h)) return null;
    n = (n << 16n) | BigInt(parseInt(h, 16));
  }
  return n;
}

export function isPrivateAddress(ip: string): boolean {
  const v4 = ip.match(/^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/);
  if (v4) {
    const parts = [v4[1], v4[2], v4[3], v4[4]].map(Number);
    if (parts.some((n) => n > 255)) return true;
    return isPrivateV4(parts[0], parts[1]);
  }
  // Numeric ranges, not string prefixes: full form with leading
  // zeros, IPv4-mapped in full form, Teredo and site-local passed as
  // public (review 17.11.2026).
  const n = ipv6ToBigInt(ip);
  // Fail closed: an unparsable resolver answer must never be treated as public.
  if (n === null) return true;
  if (n === 0n || n === 1n) return true; // :: and ::1
  const top96 = n >> 32n;
  const lowV4 = Number(n & 0xffffffffn);
  if (top96 === 0xffffn || top96 === 0n) {
    // IPv4-mapped ::ffff:a.b.c.d and compatible ::a.b.c.d
    return isPrivateV4(lowV4 >>> 24, (lowV4 >>> 16) & 255);
  }
  if (top96 === 0xffff0000n) return true; // IPv4-translatable ::ffff:0:0:0/96
  if (top96 === 0x64ff9b0000000000000000n) return true; // 64:ff9b::/96 NAT64
  if ((n >> 80n) === 0x64ff9b0001n) return true; // 64:ff9b:1::/48 local-use NAT64 (RFC 8215)
  if ((n >> 96n) === 0x20010000n) return true; // Teredo 2001::/32
  if ((n >> 112n) === 0x2002n) return true; // 6to4 2002::/16
  if ((n >> 121n) === 0x7en) return true; // fc00::/7 unique local
  const site = n >> 118n;
  if (site === 0x3fan || site === 0x3fbn) return true; // fe80::/10 and fec0::/10
  if ((n >> 120n) === 0xffn) return true; // ff00::/8 multicast
  if ((n >> 64n) === 0x0100000000000000n) return true; // 100::/64 discard: top 64 bits (01.12.2026, round 33)
  // R6-05: special-purpose inside 2000::/3 (IANA IPv6 Address Registry) — previously
  // they passed as public and bypassed the /read SSRF check.
  if ((n >> 105n) === 0x100080n) return true; // 2001::/23 IETF special-purpose
  if ((n >> 96n) === 0x20010db8n) return true; // 2001:db8::/32 documentation
  if ((n >> 80n) === 0x200100020000n) return true; // 2001:2::/48 benchmarking
  if ((n >> 100n) === 0x2001001n) return true; // 2001:10::/28 ORCHID (RFC 7285)
  if ((n >> 100n) === 0x2001002n) return true; // 2001:20::/28 ORCHIDv2 (RFC 9375, review 26.11.2026)
  if (n === 0x20010001000000000000000000000001n) return true; // 2001:1::1/128 RTBH
  if (n === 0x20010001000000000000000000000002n) return true; // 2001:1::2/128 TURN anycast
  if ((n >> 96n) === 0x20010003n) return true; // 2001:3::/32 AMT
  if ((n >> 80n) === 0x200100040112n) return true; // 2001:4:112::/48 AS112
  if ((n >> 100n) === 0x2001003n) return true; // 2001:30::/28 Drone Remote ID
  if ((n >> 112n) === 0x5f00n) return true; // 5f00::/16 SRv6 SIDs
  if ((n >> 124n) === 0b0011n) return true; // 3000::-3fff:: (IANA GSE, reserved)
  if ((n >> 96n) === 0x26204f80n) return true; // 2620:4f80::/32 DCTP (review 26.11.2026)
  return false;
}

export type ReadTarget =
  | { ok: true; url: string }
  | { ok: false; status: 400 | 403 | 502; message: string };

export async function resolveViaDoh(host: string, type: "A" | "AAAA"): Promise<string[]> {
  const resp = await fetch(
    `https://cloudflare-dns.com/dns-query?name=${encodeURIComponent(host)}&type=${type}`,
    { headers: { accept: "application/dns-json" }, signal: AbortSignal.timeout(3_000) },
  );
  if (!resp.ok) {
    await resp.body?.cancel();
    throw new Error(`DoH HTTP ${resp.status}`);
  }
  const data = await resp.json() as { Status?: number; Answer?: Array<{ type: number; data: string }> };
  const status = typeof data.Status === "number" ? data.Status : 0;
  if (status !== 0 && status !== 3) {
    throw new Error(`DoH status ${status}`);
  }
  const wanted = type === "A" ? 1 : 28;
  return (data.Answer ?? []).filter((a) => a.type === wanted).map((a) => a.data);
}

export async function resolveReadTarget(
  raw: string,
  resolveDnsImpl: (name: string, type: "A" | "AAAA") => Promise<string[]> = resolveViaDoh,
): Promise<ReadTarget> {
  let parsed: URL;
  try {
    parsed = new URL(raw);
  } catch {
    return { ok: false, status: 400, message: "Bad URL" };
  }
  if (parsed.protocol !== "https:") return { ok: false, status: 403, message: "Only https is allowed" };
  if (parsed.username || parsed.password) return { ok: false, status: 403, message: "Credentials are not allowed" };
  if (parsed.port && parsed.port !== "443") return { ok: false, status: 403, message: "Only the default https port is allowed" };
  const host = parsed.hostname.toLowerCase();
  if (!host || host === "localhost" || !host.includes(".") || host.endsWith(".local") || host.endsWith(".internal")) {
    return { ok: false, status: 403, message: "Host is not a public name" };
  }
  if (/^\d+\.\d+\.\d+\.\d+$/.test(host) || host.includes(":")) {
    return { ok: false, status: 403, message: "IP literals are not allowed" };
  }
  // Resolve both families and check EVERY address: a name can point to a
  // private address without a literal (protection against rebinding after resolution).
  const addrs: string[] = [];
  let resolutionFailed = false;
  for (const type of ["A", "AAAA"] as const) {
    try {
      addrs.push(...await resolveDnsImpl(host, type));
    } catch {
      // An empty answer is NODATA; a resolver/transport failure must fail closed:
      // otherwise the failed family skips the private-address check.
      resolutionFailed = true;
    }
  }
  if (resolutionFailed) return { ok: false, status: 502, message: "Host resolution failed" };
  if (addrs.length === 0) return { ok: false, status: 502, message: "Host did not resolve" };
  if (addrs.some(isPrivateAddress)) return { ok: false, status: 403, message: "Host resolves to a private address" };
  return { ok: true, url: parsed.toString() };
}

export async function handleReadPage(
  req: Request,
  url: URL,
  fetchImpl: typeof fetch,
  resolveDnsImpl?: (name: string, type: "A" | "AAAA") => Promise<string[]>,
  readTimeoutMs: number = READ_PAGE_TIMEOUT_MS,
): Promise<Response> {
  if (req.method !== "GET") return new Response("Method not allowed", { status: 405 });
  // R6-04 (audit 26.11.2026): the deadline is counted from request start — previously
  // AbortSignal.timeout was created after DNS, and slow resolution was not bounded.
  const deadline = AbortSignal.timeout(readTimeoutMs);
  // R6-01: resolution here and resolution inside fetchImpl are two different answers; an honest
  // pin (fetch to the verified IP with Host/SNI by name) Deno fetch cannot do, and
  // a manual HTTP client over connectTls is disproportionate to the task — the rebinding window
  // remains narrow (between check and connect) and is documented in the report.
  if (deadline.aborted) return new Response("Read timed out", { status: 504 });
  const target = await Promise.race<ReadTarget | "timeout">([
    resolveReadTarget(url.searchParams.get("url") ?? "", resolveDnsImpl),
    // Review 26.11.2026 (R6-04): a check after resolution does not save from
    // a hung Deno.resolveDns — a DNS/deadline race is mandatory.
    new Promise<"timeout">((res) => deadline.addEventListener("abort", () => res("timeout"), { once: true })),
  ]);
  if (target === "timeout") return new Response("Read timed out", { status: 504 });
  if (!target.ok) return new Response(target.message, { status: target.status });
  let upstream: Response;
  try {
    upstream = await fetchImpl(target.url, {
      method: "GET",
      // No cookies or authorization: the page is read as an anonymous visitor.
      headers: { "user-agent": "Lumen/1.0", "accept": "text/html,text/plain;q=0.9,*/*;q=0.1" },
      // A redirect could lead outside the checked address.
      redirect: "error",
      signal: combineAbortSignals(deadline, req.signal),
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === "TimeoutError") {
      return new Response("Read timed out", { status: 504 });
    }
    return new Response("Read failed", { status: 502 });
  }
  const rawType = upstream.headers.get("content-type") ?? "";
  const type = rawType.split(";")[0].trim().toLowerCase();
  if (!READ_ALLOWED_TYPES.has(type)) {
    // R6-03: a rejection must close the upstream — otherwise the unread body hung
    // on the connection and held Deno quota.
    await upstream.body?.cancel();
    return new Response("Unsupported content type", { status: 415 });
  }
  if (upstream.status !== 200) {
    await upstream.body?.cancel();
    return new Response("Upstream status " + upstream.status, { status: 502 });
  }
  // charset is forwarded: windows-1251 pages otherwise were decoded by guesswork.
  return new Response(
    warnOnTruncation(upstream.body, READ_PAGE_MAX_BYTES, new URL(target.url).host, "close"),
    {
      status: 200,
      headers: { "content-type": rawType || type },
    },
  );
}

// fetchImpl — the substitution point for tests: unit tests do not need the real network.
export async function handleRequest(
  req: Request,
  fetchImpl: typeof fetch = fetch,
  proxySecret: string | undefined = undefined,
  maxBodyBytes: number = MAX_REQUEST_BODY_BYTES,
  resolveReadDnsImpl?: (name: string, type: "A" | "AAAA") => Promise<string[]>,
  upstreamTimeoutMs: number = UPSTREAM_FETCH_TIMEOUT_MS,
): Promise<Response> {
  if (
    !proxySecret || proxySecret.length < MIN_PROXY_SECRET_LENGTH ||
    !/^[\x21-\x7e]+$/.test(proxySecret)
  ) {
    return new Response("Proxy authentication unavailable", { status: 503 });
  }
  const suppliedSecret = req.headers.get(PROXY_AUTH_HEADER) ?? "";
  const encoder = new TextEncoder();
  const [expected, supplied] = await Promise.all([
    crypto.subtle.digest("SHA-256", encoder.encode(proxySecret)),
    crypto.subtle.digest("SHA-256", encoder.encode(suppliedSecret)),
  ]);
  const expectedBytes = new Uint8Array(expected);
  const suppliedBytes = new Uint8Array(supplied);
  let difference = 0;
  for (let i = 0; i < expectedBytes.length; i++) {
    difference |= expectedBytes[i] ^ suppliedBytes[i];
  }
  if (!suppliedSecret || difference !== 0) {
    return new Response("Unauthorized", { status: 401 });
  }

  const url = new URL(req.url);
  if (url.pathname === "/read") {
    return await handleReadPage(req, url, fetchImpl, resolveReadDnsImpl);
  }
  const target = resolveTarget(url.pathname, url.search);
  if (!target.ok) {
    return new Response(target.message, { status: target.status });
  }

  // Request body cap by declared content-length: without it, anyone with the
  // secret poured a stream of any size into the proxy and ate the shared Deno account limit
  // (exactly what the proxy protects against — audit 26.09.2026). A streaming body without
  // the header is also capped on the fly, not passed: otherwise the cap was bypassed via chunked.
  const declaredLength = Number(req.headers.get("content-length") ?? "0");
  if (Number.isFinite(declaredLength) && declaredLength > maxBodyBytes) {
    return new Response("Request body too large", { status: 413 });
  }

  const forwardHeaders = buildForwardHeaders(req.headers);
  const hasBody = req.method !== "GET" && req.method !== "HEAD";
  let requestTooLarge = false;
  const cappedRequestBody = hasBody
    ? limitStreamBytes(req.body, maxBodyBytes, () => {
      requestTooLarge = true;
    })
    : undefined;
  const guard = new UpstreamTransferGuard(upstreamTimeoutMs);
  let requestInFlight = true;
  const uploadBody = cappedRequestBody
    ? touchUpload(cappedRequestBody, () => {
      if (requestInFlight) guard.touch();
    })
    : undefined;
  let upstreamResp: Response;
  try {
    upstreamResp = await fetchImpl(target.url, {
      method: req.method,
      headers: forwardHeaders,
      // redirect:"error" is intentional: forwarding a 3xx Location outward would lead the client
      // out of the allowlist, and a TikWM host move will yield an honest 502 below.
      redirect: "error",
      // GET/HEAD cannot have a request body (fetch throws an exception if
      // body is passed for them) — for other methods we forward the body
      // directly as a stream, without buffering it entirely in memory (important for
      // multipart file uploads to Telegram, see docstring above).
      body: uploadBody,
      signal: combineAbortSignals(guard.controller.signal, req.signal),
      // @ts-ignore — Deno requires duplex:"half" for a streaming request body
      // (part of the WHATWG fetch standard for a ReadableStream body).
      duplex: "half",
    });
  } catch (err) {
    requestInFlight = false;
    guard.clear();
    const cause = (err as { cause?: unknown } | null)?.cause;
    const causeTooLarge = cause instanceof BodyTooLargeError ||
      (cause instanceof Error && cause.message.startsWith("Body exceeds "));
    if (requestTooLarge || err instanceof BodyTooLargeError || causeTooLarge) {
      return new Response("Request body too large", { status: 413 });
    }
    if (guard.timedOut || (err instanceof DOMException && err.name === "TimeoutError")) {
      return new Response("Upstream fetch timed out", { status: 504 });
    }
    return new Response("Upstream fetch failed", { status: 502 });
  }
  requestInFlight = false;
  guard.clear();
  if (upstreamResp.status >= 300 && upstreamResp.status < 400) {
    await upstreamResp.body?.cancel();
    return new Response("Upstream redirect not followed", { status: 502 });
  }

  const respHeaders = buildResponseHeaders(upstreamResp.headers);
  const guardedBody = upstreamResp.body ? guardResponseBody(upstreamResp.body, guard) : null;
  if (!guardedBody) guard.clear();
  // HEAD must respond without a body; the response cap leaves a trace in the log.
  const cappedBody = req.method === "HEAD"
    ? null
    : warnOnTruncation(guardedBody, maxBodyBytes, new URL(target.url).host);
  if (req.method === "HEAD" && guardedBody) {
    guard.clear();
    await guardedBody.cancel().catch(() => {});
  }
  return new Response(cappedBody, {
    status: upstreamResp.status,
    headers: respHeaders,
  });
}

// The real server starts only when the file is run directly (deno run/deploy),
// not when imported from proxy_test.ts — otherwise tests would try to bind the port.
if (import.meta.main) {
  const proxySecret = Deno.env.get("LUMEN_PROXY_SECRET");
  Deno.serve((req) => handleRequest(req, fetch, proxySecret));
}
