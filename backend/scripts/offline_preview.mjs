// No server, no port of the application, no .env, no secrets. The build goes to a temporary
// folder; miniapp/dist is not touched.
import { spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const ORIGIN = "https://app.example.test";
const BACKEND = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const MINIAPP = path.resolve(BACKEND, "../miniapp");
const checkOnly = process.argv.includes("--check");
const headless = process.argv.includes("--headless"); // for testing this tool itself
const temp = fs.mkdtempSync(path.join(os.tmpdir(), "ta-preview-"));
const dist = path.join(temp, "dist");
const cleanUp = () => fs.rmSync(temp, { recursive: true, force: true, maxRetries: 10, retryDelay: 200 });

if (checkOnly) {
  fs.mkdirSync(dist);
  fs.writeFileSync(path.join(dist, "index.html"), "<!doctype html>");
} else {
  console.log("Сборка интерфейса во временную папку…");
  const env = { ...process.env, VITE_FLIGHTS_ENABLED: "true", VITE_TRAINS_ENABLED: "true" };
  const vite = path.join(MINIAPP, "node_modules/vite/bin/vite.js");
  const built = spawnSync(process.execPath, [vite, "build", "--outDir", dist, "--logLevel", "error"], { cwd: MINIAPP, env, stdio: "inherit" });
  if (built.status !== 0) { cleanUp(); process.exit(1); }
}

// --- the application -----------------------------------------------------------------------
// Only what Windows needs: no setting of this computer reaches the application.
const env = { PYTHONPATH: BACKEND, PYTHONIOENCODING: "utf8", PYTHONDONTWRITEBYTECODE: "1", SYSTEMROOT: process.env.SYSTEMROOT, TEMP: temp, TMP: temp };
const app = spawn(path.join(BACKEND, ".venv/Scripts/python.exe"), [path.join(BACKEND, "scripts/offline_preview_app.py"), dist], { cwd: BACKEND, env, stdio: ["pipe", "pipe", "pipe"] });
let problems = "";
app.stderr.on("data", (data) => { problems = (problems + data).slice(-4000); });
app.on("exit", (code) => { if (code) { console.error(problems); cleanUp(); process.exit(1); } });
let next = 0, buffer = "";
const waiting = new Map();
app.stdout.setEncoding("utf8").on("data", (data) => {
  buffer += data;
  for (let end; (end = buffer.indexOf("\n")) >= 0; buffer = buffer.slice(end + 1)) {
    const answer = JSON.parse(buffer.slice(0, end));
    waiting.get(answer.id)(answer);
    waiting.delete(answer.id);
  }
});
const ask = (request) => new Promise((resolve) => {
  waiting.set(++next, resolve);
  app.stdin.write(JSON.stringify({ ...request, id: next }) + "\n");
});
const json = async (method, url, body, headers = {}) => {
  const answer = await ask({ method, path: url, body: JSON.stringify(body), headers: { "Content-Type": "application/json", ...headers } });
  return { status: answer.status, body: JSON.parse(Buffer.from(answer.body, "base64").toString("utf8")) };
};
/** Where a link of the application's own /out leads, or why it is refused. */
const follow = async (url) => {
  const { origin, pathname, search } = new URL(url);
  if (origin !== ORIGIN) return `ОШИБКА: ссылка в обход /out: ${origin}`;
  const answer = await ask({ method: "GET", path: pathname + search });
  const target = answer.headers.find(([name]) => name === "location")?.[1];
  return target === undefined ? `отказ, HTTP ${answer.status}` : target;
};

// --- --check: the links only ------------------------------------------------------------------
if (checkOnly) {
  const token = (await json("POST", "/api/v1/auth/guest", {})).body.access_token;
  const day = (days) => new Date(Date.now() + days * 864e5).toISOString().slice(0, 10);
  const ddmm = (value) => value.slice(8) + value.slice(5, 7);
  const out = day(40), back = day(47);
  const cases = [
    ["В одну сторону, Economy", {}, `ZRH${ddmm(out)}PAR1`],
    ["Туда-обратно, Economy", { return_date: back }, `ZRH${ddmm(out)}PAR${ddmm(back)}1`],
    ["В одну сторону, Business", { cabin: "business" }, `ZRH${ddmm(out)}PARc1`],
    ["Туда-обратно, Business", { return_date: back, cabin: "business" }, `ZRH${ddmm(out)}PAR${ddmm(back)}c1`],
    ["2 взрослых, 1 ребёнок", { adults: 2, children: 1 }, `ZRH${ddmm(out)}PAR21`],
    ["2 взрослых, 1 ребёнок, 1 младенец", { adults: 2, children: 1, infants: 1 }, `ZRH${ddmm(out)}PAR211`],
    ["Обратное направление", { origin: "PAR", destination: "ZRH" }, `PAR${ddmm(out)}ZRH1`],
  ];
  let failed = 0;
  const line = (ok, name, text) => { failed += ok ? 0 : 1; console.log(`${ok ? "OK    " : "ОШИБКА"} ${name}: ${text}`); };
  let last = "";
  for (const [name, change, expected] of cases) {
    const search = { origin: "ZRH", destination: "PAR", depart_date: out, return_date: null, cabin: "economy", adults: 1, children: 0, infants: 0, ...change };
    const answer = await json("POST", "/api/v1/flights/search-link", search, { Authorization: `Bearer ${token}` });
    const target = answer.body.url ? await follow((last = answer.body.url)) : `HTTP ${answer.status}`;
    line(target === `https://www.aviasales.com/search/${expected}` && answer.body.partner === false, name, target);
  }
  const changed = await follow(last.replace("PAR", "LON"));
  line(changed.includes("400"), "Изменённая ссылка", changed);
  console.log(failed ? `Ошибок: ${failed}` : "Все ссылки верны. Это обычные ссылки, не партнёрские. Запросов в интернет не было.");
  process.exitCode = failed ? 1 : 0;
  app.on("exit", cleanUp);
  app.stdin.end();
} else {
  await preview();
}

// --- the visible window -------------------------------------------------------------------------
async function preview() {
  const edge = ["ProgramFiles(x86)", "ProgramFiles"].map((name) => path.join(process.env[name] ?? "", "Microsoft/Edge/Application/msedge.exe")).find(fs.existsSync);
  if (edge === undefined) throw new Error("Microsoft Edge не найден");
  const profile = path.join(temp, "profile");
  const browser = spawn(edge, [
    ...(headless ? ["--headless=new"] : []), "--no-first-run", "--no-default-browser-check", "--disable-sync", "--disable-background-networking",
    "--remote-debugging-port=0", "--host-resolver-rules=MAP * ~NOTFOUND", `--user-data-dir=${profile}`, "about:blank",
  ], { stdio: "ignore" });
  const portFile = path.join(profile, "DevToolsActivePort");
  while (!fs.existsSync(portFile) || !fs.readFileSync(portFile, "utf8").includes("\n")) await new Promise((r) => setTimeout(r, 100));
  const [port, socketPath] = fs.readFileSync(portFile, "utf8").split("\n");
  const socket = new WebSocket(`ws://127.0.0.1:${port}${socketPath}`);
  await new Promise((resolve, reject) => { socket.onopen = resolve; socket.onerror = reject; });
  let id = 0;
  const replies = new Map();
  const send = (method, params = {}, sessionId) => new Promise((resolve) => { replies.set(++id, resolve); socket.send(JSON.stringify({ id, method, params, sessionId })); });
  const { targetInfos } = await new Promise((resolve) => { socket.onmessage = (e) => resolve(JSON.parse(e.data).result); socket.send(JSON.stringify({ id: ++id, method: "Target.getTargets" })); });
  const page = targetInfos.find((target) => target.type === "page").targetId;

  const answerPage = async ({ requestId, request }, session) => {
    const url = new URL(request.url);
    const fulfil = (status, headers, body) => send("Fetch.fulfillRequest", { requestId, responseCode: status, responseHeaders: headers.map(([name, value]) => ({ name, value })), body }, session);
    if (url.origin !== ORIGIN) return send("Fetch.failRequest", { requestId, errorReason: "BlockedByClient" }, session);
    if (url.pathname === "/preview-follow") {
      const target = await follow(url.searchParams.get("url"));
      console.log("Переход:", target);
      return fulfil(200, [["Content-Type", "text/plain; charset=utf-8"]], Buffer.from(target).toString("base64"));
    }
    const answer = await ask({ method: request.method, path: url.pathname + url.search, body: request.postData, headers: request.headers });
    return fulfil(answer.status, answer.headers, answer.body);
  };
  socket.onmessage = (event) => {
    const message = JSON.parse(event.data);
    if (message.id) { replies.get(message.id)?.(message.result); replies.delete(message.id); }
    else if (message.method === "Fetch.requestPaused") void answerPage(message.params, message.sessionId);
    else if (message.method === "Target.targetDestroyed" && message.params.targetId === page) void send("Browser.close");
  };
  const { sessionId } = await send("Target.attachToTarget", { targetId: page, flatten: true });
  await send("Target.setDiscoverTargets", { discover: true });
  await send("Page.enable", {}, sessionId);
  await send("Fetch.enable", { patterns: [{ urlPattern: "*" }] }, sessionId);
  // External links are shown, never opened; a badge says that the data is made up.
  await send("Page.addScriptToEvaluateOnNewDocument", { source: `
    window.open = (url) => { fetch("/preview-follow?url=" + encodeURIComponent(url)).then((r) => r.text()).then((t) => alert("Ссылка ведёт сюда (не открыта):\\n\\n" + t)); return null; };
    addEventListener("DOMContentLoaded", () => {
      const badge = document.createElement("div");
      badge.textContent = "ТЕСТОВЫЕ ДАННЫЕ · БЕЗ СЕТИ";
      Object.assign(badge.style, { position: "fixed", right: "8px", bottom: "8px", zIndex: 9999, padding: "4px 8px", background: "#b00020", color: "#fff", font: "12px sans-serif", borderRadius: "6px", pointerEvents: "none" });
      document.body.append(badge);
    });` }, sessionId);
  await send("Page.navigate", { url: `${ORIGIN}/` }, sessionId);
  console.log("Открыто окно Edge с тестовыми данными. Чтобы закончить, закройте его.");
  if (headless) console.log(`CDP ${port}`);
  browser.on("exit", () => { app.on("exit", () => { cleanUp(); process.exit(0); }); app.stdin.end(); });
}
