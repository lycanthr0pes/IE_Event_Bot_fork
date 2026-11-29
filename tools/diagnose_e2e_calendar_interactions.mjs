// E2E Worker の起動失敗を、固定ルートの応答時間とステータスで切り分ける。
import { mkdir, writeFile } from "node:fs/promises";
import { pathToFileURL } from "node:url";

const SCRIPT = "ie-event-bot-e2e";
const WINDOW_MS = 45 * 60 * 1000;
const QUERY_LIMIT = 2000;
const RECORD_LIMIT = 20;
const OUTCOMES = new Set(["ok", "exception", "exceededCpu", "exceededMemory", "canceled", "unknown"]);
const ACCOUNT_ID = /^[0-9a-f]{32}$/i;
const ROUTES = new Set(["POST /discord/interactions", "GET /", "GET /activity"]);

function requestPath(value) {
  if (typeof value !== "string") {
    return null;
  }
  try {
    return new URL(value, "https://worker.invalid").pathname;
  } catch {
    return null;
  }
}

function eventRecord(event, from, to) {
  const meta = event?.$metadata;
  const worker = event?.$workers;
  if (meta?.service !== SCRIPT || (worker?.scriptName && worker.scriptName !== SCRIPT) ||
      (meta.type && meta.type !== "cf-worker-event") ||
      (worker?.eventType && worker.eventType !== "fetch") ||
      !Number.isSafeInteger(event.timestamp) || event.timestamp < from || event.timestamp > to) {
    return null;
  }

  const trigger = /^(GET|POST) (\S+)$/.exec(meta.trigger ?? "");
  const method = worker?.event?.request?.method ?? event.source?.request?.method ?? trigger?.[1];
  const path = requestPath(worker?.event?.request?.url ?? event.source?.request?.url ?? meta.url ?? trigger?.[2]);
  const route = `${method} ${path}`;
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
  };
}

export async function diagnoseCalendarInteractions(env, request = fetch, to = Date.now()) {
  const account = env.CLOUDFLARE_ACCOUNT_ID;
  const token = env.CLOUDFLARE_API_TOKEN;
  if (!ACCOUNT_ID.test(account ?? "") || typeof token !== "string" || !token.trim()) {
    return { error: "calendar_interaction_diagnostics_credentials_invalid" };
  }

  const from = to - WINDOW_MS;
  try {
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
            filters: [{ key: "$metadata.service", operation: "eq", type: "string", value: SCRIPT }],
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

    const records = events.map(event => eventRecord(event, from, to)).filter(Boolean);
    const counts = Object.fromEntries([...ROUTES].map(route => [route, records.filter(row => row.route === route).length]));
    records.sort((first, second) => second.timestamp.localeCompare(first.timestamp));
    return {
      window: { from: new Date(from).toISOString(), to: new Date(to).toISOString() },
      complete: events.length < QUERY_LIMIT,
      counts,
      records: records.slice(0, RECORD_LIMIT),
    };
  } catch {
    return { error: "calendar_interaction_diagnostics_request_failed" };
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const report = await diagnoseCalendarInteractions(process.env);
  const destination = "test-results/e2e-calendar-interaction-diagnostics";
  await mkdir(destination, { recursive: true });
  await writeFile(`${destination}/report.json`, `${JSON.stringify(report, null, 2)}\n`);
  console.log(report.error ?? "e2e_calendar_interaction_diagnostics_collected");
  if (report.error) {
    process.exitCode = 1;
  }
}
