// E2E Worker に到達した Activity リクエストの経路と署名ヘッダーの有無を集計する。
import { createHash, randomBytes } from "node:crypto";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { pathToFileURL } from "node:url";

const SCRIPT = "ie-event-bot-e2e";
const WINDOW_MS = 3 * 60 * 60 * 1000;
const QUERY_LIMIT = 2000;
const RECORD_LIMIT = 60;
const OUTCOMES = new Set(["ok", "exception", "exceededCpu", "exceededMemory", "canceled", "unknown"]);
const ACCOUNT_ID = /^[0-9a-f]{32}$/i;
const ROUTES = new Set(["POST /discord/interactions", "GET /", "GET /activity"]);
const DISCORD_WORKER_ZONES = new Set(["discordsays.com", "discordsez.com"]);
const SIGNATURE_HEADERS = ["x-signature-ed25519", "x-signature-timestamp", "x-discord-proxy-payload"];
const CONTROL_QUERY = "__calendar_rca";

function parseRequestUrl(value) {
  if (typeof value !== "string") {
    return null;
  }
  try {
    return new URL(value, "https://worker.invalid");
  } catch {
    return null;
  }
}

function activityMetadata(request, url, controls) {
  const headerList = request?.headers;
  const headers = headerList && typeof headerList === "object"
    ? new Map((Array.isArray(headerList) ? headerList.map(entry => [entry?.name, entry?.value]) : Object.entries(headerList))
      .filter(([name]) => typeof name === "string").map(([name, value]) => [name.toLowerCase(), value]))
    : null;
  const zone = headers?.get("cf-worker");
  const asn = request?.cf?.asn;
  return {
    signature_headers: Object.fromEntries(SIGNATURE_HEADERS.map(name => [name, headers?.has(name) ?? null])),
    worker_zone: zone ? (DISCORD_WORKER_ZONES.has(zone) ? "discord" : "other_worker") : (headers ? "absent" : "unobserved"),
    network: Number.isSafeInteger(asn) && asn > 0 ? (asn === 13335 ? "cloudflare" : "other") : "unobserved",
    frame_id: url?.searchParams.has("frame_id") ?? null,
    instance_id: url?.searchParams.has("instance_id") ?? null,
    launch_ticket: url?.searchParams.has("discord_proxy_ticket") ?? null,
    referer: headers?.has("referer") ?? null,
    control: controls.get(url?.searchParams.get(CONTROL_QUERY)) ?? null,
  };
}

function eventRecord(event, from, to, controls) {
  const meta = event?.$metadata;
  const worker = event?.$workers;
  if (meta?.service !== SCRIPT || (worker?.scriptName && worker.scriptName !== SCRIPT) ||
      (meta.type && meta.type !== "cf-worker-event") ||
      (worker?.eventType && worker.eventType !== "fetch") ||
      !Number.isSafeInteger(event.timestamp) || event.timestamp < from || event.timestamp > to) {
    return null;
  }

  const trigger = /^(GET|POST) (\S+)$/.exec(meta.trigger ?? "");
  const request = worker?.event?.request;
  const source = event.source?.request;
  const method = request?.method ?? source?.method ?? trigger?.[1];
  const url = parseRequestUrl(request?.url ?? source?.url ?? meta.url ?? trigger?.[2]);
  const route = `${method} ${url?.pathname}`;
  if (!ROUTES.has(route)) {
    return null;
  }

  const status = meta.statusCode ?? worker?.event?.response?.status ?? event.source?.response?.status;
  const wall = worker?.wallTimeMs;
  return {
    timestamp: new Date(event.timestamp).toISOString(),
    route,
    status: Number.isSafeInteger(status) && status >= 100 && status <= 599 ? status : null,
    outcome: OUTCOMES.has(worker?.outcome) ? worker.outcome : "unknown",
    wall_ms: typeof wall === "number" && Number.isFinite(wall) && wall >= 0 ? wall : null,
    ...(method === "GET" ? activityMetadata({ headers: request?.headers ?? source?.headers, cf: request?.cf ?? source?.cf }, url, controls) : {}),
  };
}

export async function diagnoseCalendarInteractions(env, request = fetch, to = Date.now(), controls = new Map()) {
  const account = env.CLOUDFLARE_ACCOUNT_ID;
  const token = env.CLOUDFLARE_API_TOKEN;
  if (!ACCOUNT_ID.test(account ?? "") || typeof token !== "string" || !token.trim()) {
    return { error: "calendar_interaction_diagnostics_credentials_invalid" };
  }

  const from = to - WINDOW_MS;
  try {
    const filter = { key: "$metadata.service", operation: "eq", type: "string", value: SCRIPT };
    const response = await request(
      `https://api.cloudflare.com/client/v4/accounts/${account}/workers/observability/telemetry/query`,
      {
        method: "POST",
        headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
        body: JSON.stringify({
          queryId: "e2e-calendar-interaction-diagnostics", dry: true, view: "events", limit: QUERY_LIMIT,
          timeframe: { from, to },
          parameters: {
            datasets: ["cloudflare-workers"], filterCombination: "and",
            filters: [filter],
          },
        }),
        redirect: "error",
        signal: AbortSignal.timeout(30_000),
      },
    );

    if (!response.ok) {
      return { error: "calendar_interaction_diagnostics_api_failed", status: response.status };
    }
    const data = await response.json();
    const events = data?.result?.events?.events;
    if (data?.success !== true || !Array.isArray(events) || events.length > QUERY_LIMIT) {
      return { error: "calendar_interaction_diagnostics_response_invalid" };
    }

    const records = events.map(event => eventRecord(event, from, to, controls)).filter(Boolean);
    const counts = Object.fromEntries([...ROUTES].map(route => [route, records.filter(row => row.route === route).length]));
    records.sort((first, second) => second.timestamp.localeCompare(first.timestamp));
    const activityRecords = records.filter(row => row.signature_headers);
    const headerKeys = activityRecords.some(row => row.signature_headers[SIGNATURE_HEADERS[0]] !== null)
      ? undefined
      : await discoverHeaderKeys(account, token, from, to, filter, request);
    return {
      window: { from: new Date(from).toISOString(), to: new Date(to).toISOString() },
      complete: events.length < QUERY_LIMIT,
      counts,
      header_keys: headerKeys,
      records: records.slice(0, RECORD_LIMIT),
    };
  } catch {
    return { error: "calendar_interaction_diagnostics_request_failed" };
  }
}

async function discoverHeaderKeys(account, token, from, to, filter, request) {
  try {
    const response = await request(
      `https://api.cloudflare.com/client/v4/accounts/${account}/workers/observability/telemetry/keys`,
      {
        method: "POST",
        headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
        body: JSON.stringify({
          datasets: ["cloudflare-workers"], from, to, filters: [filter], limit: 100,
          keyNeedle: { value: "headers|\\.cf\\.asn$", isRegex: true, matchCase: false },
        }),
        redirect: "error",
        signal: AbortSignal.timeout(10_000),
      },
    );
    if (!response.ok) {
      return { available: false, status: response.status };
    }
    const data = await response.json();
    if (data?.success !== true || !Array.isArray(data.result)) {
      return { available: false };
    }
    const keys = data.result.map(entry => typeof entry?.key === "string" ? entry.key.toLowerCase() : "");
    return {
      available: true,
      truncated: keys.length >= 100,
      header_collection: keys.some(key => /(?:^|\.)request\.headers(?:\.|$)/.test(key)),
      signature_headers: Object.fromEntries(SIGNATURE_HEADERS.map(name => [name, keys.some(key => key.endsWith(`.headers.${name}`))])),
      worker_zone: keys.some(key => key.endsWith(".headers.cf-worker")),
      edge_asn: keys.some(key => key.endsWith(".cf.asn")),
    };
  } catch {
    return { available: false };
  }
}

function pinnedE2eOrigin(env) {
  const url = parseRequestUrl(env.E2E_WORKER_URL);
  if (url?.protocol !== "https:" || !/^ie-event-bot-e2e\.[a-z0-9-]+\.workers\.dev$/.test(url.host) ||
      url.username || url.password || url.pathname !== "/" || url.search || url.hash ||
      createHash("sha256").update(url.origin).digest("hex") !== env.E2E_WORKER_URL_SHA256?.trim().toLowerCase()) {
    return null;
  }
  return url.origin;
}

export async function collectUnsignedControls(env, readConfig = readFile, request = fetch) {
  const config = await readConfig(new URL("../workers/wrangler.e2e.jsonc", import.meta.url), "utf8").catch(() => "");
  const appIds = [...config.matchAll(/^\s*"DISCORD_APPLICATION_ID"\s*:\s*"(\d{17,20})"/gm)];
  const origins = {
    direct: pinnedE2eOrigin(env),
    discord_proxy: appIds.length === 1 ? `https://${appIds[0][1]}.discordsays.com` : null,
  };
  const controls = new Map();
  const results = await Promise.all(Object.entries(origins).map(async ([kind, origin]) => {
    if (!origin) {
      return [kind, { error: "endpoint_unavailable" }];
    }
    const probe = randomBytes(16).toString("hex");
    const url = new URL("/activity", origin);
    url.searchParams.set(CONTROL_QUERY, probe);
    controls.set(probe, kind);
    try {
      const response = await request(url, { method: "GET", redirect: "manual", signal: AbortSignal.timeout(8_000) });
      await response.body?.cancel();
      return [kind, { status: response.status }];
    } catch {
      return [kind, { error: "request_failed" }];
    }
  }));
  return { controls, results: Object.fromEntries(results) };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const { controls, results } = await collectUnsignedControls(process.env);
  const report = { ...(await diagnoseCalendarInteractions(process.env, fetch, Date.now(), controls)), unsigned_controls: results };
  const destination = "test-results/e2e-calendar-interaction-diagnostics";
  await mkdir(destination, { recursive: true });
  await writeFile(`${destination}/report.json`, `${JSON.stringify(report, null, 2)}\n`);
  console.log(report.error ?? "e2e_calendar_interaction_diagnostics_collected");
  if (report.error) {
    process.exitCode = 1;
  }
}
