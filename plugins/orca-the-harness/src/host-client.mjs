import { execFile as nodeExecFile } from "node:child_process";
import * as nodeFs from "node:fs";
import * as nodeFsPromises from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { promisify } from "node:util";

const execFileAsync = promisify(nodeExecFile);

const LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "::1", "[::1]"]);
const HEAVY_EVENT_KEYS = new Set([
  "image",
  "images",
  "frames",
  "screenshot",
  "observation",
  "cameras",
  "png",
  "jpeg",
]);

function expandHome(rawPath, homedir) {
  if (!rawPath) return "";
  if (rawPath === "~") return homedir;
  if (rawPath.startsWith("~/") || rawPath.startsWith("~\\")) {
    return path.join(homedir, rawPath.slice(2));
  }
  return rawPath;
}

export function resolveDataDir({
  channel = "stable",
  env = process.env,
  homedir = os.homedir(),
} = {}) {
  const fromEnv = env?.HARNESS_DATA;
  if (fromEnv && String(fromEnv).trim()) {
    return path.resolve(expandHome(String(fromEnv).trim(), homedir));
  }
  const folderName = channel === "dev" ? ".harness-dev" : ".harness";
  return path.resolve(path.join(homedir, folderName));
}

export function assertLoopbackUrl(rawUrl) {
  let parsed;
  try {
    parsed = new URL(String(rawUrl));
  } catch {
    throw new Error(`Refused invalid session host URL: ${String(rawUrl)}`);
  }
  if (parsed.protocol !== "http:") {
    throw new Error(`Refused non-http session host URL: ${parsed.origin}`);
  }
  if (!LOOPBACK_HOSTS.has(parsed.hostname.toLowerCase())) {
    throw new Error(`Refused non-loopback session host URL: ${parsed.origin}`);
  }
  return parsed.origin;
}

export async function readHostAddress({
  dataDir,
  fsImpl = nodeFsPromises,
} = {}) {
  const file = path.join(dataDir, "host", "host.json");
  let raw;
  try {
    raw = await fsImpl.readFile(file, "utf8");
  } catch {
    return null;
  }
  try {
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object") return null;
    if (typeof parsed.url !== "string" || typeof parsed.token !== "string") {
      return null;
    }
    if (!parsed.url.trim() || !parsed.token.trim()) return null;
    return {
      url: parsed.url.trim(),
      token: parsed.token.trim(),
      pid: typeof parsed.pid === "number" ? parsed.pid : null,
      file,
    };
  } catch {
    return null;
  }
}

function isExecutableFile(filePath, fsSync) {
  try {
    fsSync.accessSync(filePath, nodeFs.constants.X_OK);
    return fsSync.statSync(filePath).isFile();
  } catch {
    return false;
  }
}

export function resolveCliCommand({
  channel = "stable",
  customCommand = "",
  env = process.env,
  homedir = os.homedir(),
  fsSync = nodeFs,
  platform = process.platform,
} = {}) {
  const trimmedCustom = String(customCommand || "").trim();
  if (trimmedCustom) {
    return expandHome(trimmedCustom, homedir);
  }

  const baseNames =
    channel === "dev"
      ? ["harness-dev", "the-harness-dev"]
      : ["harness", "the-harness"];
  const names =
    platform === "win32"
      ? baseNames.flatMap((n) => [`${n}.exe`, `${n}.cmd`, n])
      : baseNames;

  const pathDirs = String(env?.PATH || "")
    .split(path.delimiter)
    .map((entry) => entry.trim())
    .filter(Boolean);

  const extraDirs = [
    path.join(homedir, ".local", "bin"),
    "/opt/homebrew/bin",
    "/usr/local/bin",
    path.join(homedir, ".npm-global", "bin"),
    path.join(homedir, ".volta", "bin"),
    path.join(homedir, ".asdf", "shims"),
    ...(env?.APPDATA ? [path.join(String(env.APPDATA), "npm")] : []),
  ];

  const searchDirs = [...new Set([...pathDirs, ...extraDirs])];
  for (const dir of searchDirs) {
    for (const name of names) {
      const candidate = path.join(dir, name);
      if (isExecutableFile(candidate, fsSync)) {
        return candidate;
      }
    }
  }

  return names[0];
}

const WIN_CMD_META_RE = /[\r\n&|<>^%!"]/;

function quoteWindowsCmdToken(token) {
  const value = String(token ?? "");
  if (WIN_CMD_META_RE.test(value)) {
    throw new Error(`Unsafe character in Windows command argument: ${value}`);
  }
  return /\s/.test(value) ? `"${value}"` : value;
}

export function buildCliExecSpec(
  cli,
  args = [],
  { platform = process.platform, env = process.env } = {},
) {
  const exe = String(cli || "");
  const argv = Array.isArray(args) ? args.map((item) => String(item)) : [];
  if (platform === "win32" && /\.(?:cmd|bat)$/i.test(exe)) {
    const cmdLine = [
      quoteWindowsCmdToken(exe),
      ...argv.map(quoteWindowsCmdToken),
    ].join(" ");
    return {
      file: env?.ComSpec || env?.COMSPEC || "cmd.exe",
      args: ["/d", "/s", "/c", `"${cmdLine}"`],
      options: { windowsVerbatimArguments: true },
    };
  }
  return { file: exe, args: argv, options: {} };
}

function shortValue(value, limit = 400) {
  if (typeof value === "string") {
    if (value.startsWith("data:image")) return "<image>";
    if (value.length > 1000 && !value.slice(0, 1000).includes(" ")) {
      return "<binary>";
    }
    return value.length <= limit ? value : `${value.slice(0, limit)}...`;
  }
  if (
    typeof value === "number" ||
    typeof value === "boolean" ||
    value === null ||
    value === undefined
  ) {
    return value;
  }
  let text = JSON.stringify(value);
  text = text.replace(
    /data:image\/[a-z+.-]+;base64,[A-Za-z0-9+/=]+/gi,
    "<image>",
  );
  return text.length <= limit ? text : `${text.slice(0, limit)}...`;
}

export function compactEvent(record) {
  if (!record || typeof record !== "object") return {};
  const out = {
    seq: record.seq ?? null,
    event: record.event ?? null,
    time: record.time ?? null,
  };
  for (const [key, value] of Object.entries(record)) {
    if (key in out || HEAVY_EVENT_KEYS.has(key)) continue;
    out[key] = shortValue(value);
  }
  return out;
}

class HostHttpError extends Error {
  constructor(message, { status = 0, code = "", fix = "" } = {}) {
    super(message);
    this.name = "HostHttpError";
    this.status = status;
    this.code = code;
    this.fix = fix;
  }
}

export class HarnessHostClient {
  constructor({
    channel = "stable",
    dataDir = null,
    cliCommand = "",
    env = process.env,
    homedir = os.homedir(),
    fetchImpl = globalThis.fetch,
    execFileImpl = execFileAsync,
    fsImpl = nodeFsPromises,
    fsSync = nodeFs,
    platform = process.platform,
    timeoutMs = 15000,
  } = {}) {
    this.channel = channel === "dev" ? "dev" : "stable";
    this.dataDirOverride = dataDir;
    this.cliCommand = cliCommand;
    this.env = env;
    this.homedir = homedir;
    this.fetchImpl = fetchImpl;
    this.execFileImpl = execFileImpl;
    this.fsImpl = fsImpl;
    this.fsSync = fsSync;
    this.platform = platform;
    this.timeoutMs = timeoutMs;
    this._connection = null;
  }

  configure({ channel, cliCommand, dataDir } = {}) {
    let changed = false;
    if (channel && (channel === "stable" || channel === "dev") && channel !== this.channel) {
      this.channel = channel;
      changed = true;
    }
    if (cliCommand !== undefined && cliCommand !== this.cliCommand) {
      this.cliCommand = String(cliCommand || "");
      changed = true;
    }
    if (dataDir !== undefined && dataDir !== this.dataDirOverride) {
      this.dataDirOverride = dataDir;
      changed = true;
    }
    if (changed) {
      this._connection = null;
    }
  }

  getDataDir() {
    if (this.dataDirOverride) {
      return path.resolve(expandHome(String(this.dataDirOverride), this.homedir));
    }
    return resolveDataDir({
      channel: this.channel,
      env: this.env,
      homedir: this.homedir,
    });
  }

  getCliCommand() {
    return resolveCliCommand({
      channel: this.channel,
      customCommand: this.cliCommand,
      env: this.env,
      homedir: this.homedir,
      fsSync: this.fsSync,
      platform: this.platform,
    });
  }

  async _execCli(cli, args, { timeout }) {
    const spec = buildCliExecSpec(cli, args, {
      platform: this.platform,
      env: this.env,
    });
    return this.execFileImpl(spec.file, spec.args, {
      env: this.env,
      timeout,
      ...spec.options,
    });
  }

  async readAddress() {
    return readHostAddress({
      dataDir: this.getDataDir(),
      fsImpl: this.fsImpl,
    });
  }

  async _fetchWithTimeout(url, options, timeoutMs) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    if (typeof timer.unref === "function") timer.unref();
    try {
      return await this.fetchImpl(url, {
        ...options,
        signal: controller.signal,
      });
    } finally {
      clearTimeout(timer);
    }
  }

  async _probeAddress(address) {
    if (!address) return null;
    // Security invariant: never swallow non-loopback URL refusals.
    const origin = assertLoopbackUrl(address.url);
    let response;
    try {
      response = await this._fetchWithTimeout(
        `${origin}/api/host`,
        {
          method: "GET",
          headers: {
            "X-Session-API-Key": address.token,
            Accept: "application/json",
          },
        },
        Math.min(this.timeoutMs, 5000),
      );
    } catch {
      return null;
    }
    if (!response.ok) {
      return null;
    }
    let host;
    try {
      host = await response.json();
    } catch {
      return null;
    }
    if (!host || typeof host !== "object") {
      return null;
    }
    return {
      url: origin,
      token: address.token,
      pid: address.pid ?? host?.pid ?? null,
      host,
    };
  }

  async connect({ start = false } = {}) {
    const existing = await this.readAddress();
    const probed = await this._probeAddress(existing);
    if (probed) {
      this._connection = probed;
      return probed;
    }

    this._connection = null;
    if (!start) {
      return null;
    }

    const cli = this.getCliCommand();
    try {
      await this._execCli(cli, ["host", "start"], { timeout: 60000 });
    } catch (err) {
      const stderr = String(err?.stderr || "").trim();
      const detail = stderr || err?.message || String(err);
      throw new Error(
        `Failed to start session host via "${cli} host start": ${detail}. Install with "npm install -g @lmmslab/harness" or set a custom CLI path.`,
      );
    }

    const startedAddress = await this.readAddress();
    const started = await this._probeAddress(startedAddress);
    if (!started) {
      throw new Error(
        `Session host did not respond after "${cli} host start". Run "${cli} doctor" to inspect local setup.`,
      );
    }
    this._connection = started;
    return started;
  }

  async getStatus() {
    try {
      const conn = await this.connect({ start: false });
      if (!conn) {
        return { connected: false, host: null, url: null, pid: null, error: null };
      }
      return {
        connected: true,
        host: conn.host,
        url: conn.url,
        pid: conn.pid,
        error: null,
      };
    } catch (err) {
      return {
        connected: false,
        host: null,
        url: null,
        pid: null,
        error: err?.message || String(err),
      };
    }
  }

  async _ensureConnection() {
    if (this._connection) return this._connection;
    const conn = await this.connect({ start: false });
    if (!conn) {
      throw new HostHttpError("Session host is not running. Start it first.", {
        status: 0,
        code: "host_offline",
      });
    }
    return conn;
  }

  async requestJson(route, { method = "GET", body = null, timeoutMs } = {}) {
    const conn = await this._ensureConnection();
    const headers = {
      "X-Session-API-Key": conn.token,
      Accept: "application/json",
    };
    const init = { method, headers };
    if (body !== null && body !== undefined) {
      headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }

    let response;
    try {
      response = await this._fetchWithTimeout(
        `${conn.url}${route}`,
        init,
        timeoutMs ?? this.timeoutMs,
      );
    } catch (err) {
      this._connection = null;
      throw new HostHttpError(
        `Session host unreachable on ${route}: ${err?.message || String(err)}`,
        { status: 0, code: "host_unreachable" },
      );
    }

    if (response.status === 401 || response.status === 403) {
      this._connection = null;
    }

    const rawText = await response.text();
    let payload = null;
    if (rawText) {
      try {
        payload = JSON.parse(rawText);
      } catch {
        payload = { raw: rawText };
      }
    }

    if (!response.ok) {
      const msg =
        (payload && (payload.error || payload.message)) ||
        `HTTP ${response.status} on ${route}`;
      const fix = payload && payload.fix ? ` ${payload.fix}` : "";
      throw new HostHttpError(`${msg}${fix}`.trim(), {
        status: response.status,
        code: (payload && payload.code) || "",
        fix: (payload && payload.fix) || "",
      });
    }

    return payload;
  }

  async listSessions({ all = false, limit = 50 } = {}) {
    const safeLimit = Math.max(1, Math.min(200, Number(limit) || 50));
    const data = await this.requestJson(
      `/api/sessions?all=${all ? 1 : 0}&limit=${safeLimit}`,
    );
    return {
      host: data?.host ?? this._connection?.host ?? null,
      sessions: Array.isArray(data?.sessions) ? data.sessions : [],
    };
  }

  async getSession(id, { lines = 30 } = {}) {
    const sessionId = String(id || "").trim();
    if (!sessionId) throw new Error("Session id is required.");
    const safeLines = Math.max(0, Math.min(200, Number(lines) || 30));
    return this.requestJson(
      `/api/sessions/show?id=${encodeURIComponent(sessionId)}&lines=${safeLines}`,
    );
  }

  async readEvents(runOrSession, { after = -1, limit = 50 } = {}) {
    const target = String(runOrSession || "").trim();
    if (!target) throw new Error("Session or run id is required.");
    const safeAfter = Number.isInteger(after) ? after : -1;
    const safeLimit = Math.max(1, Math.min(500, Number(limit) || 50));
    const records = await this.requestJson(
      `/api/events?run=${encodeURIComponent(target)}&after=${safeAfter}`,
    );
    const list = Array.isArray(records) ? records : [];
    const taken = list.slice(0, safeLimit);
    const last = taken.at(-1);
    return {
      events: taken.map(compactEvent),
      next_after: last && typeof last.seq === "number" ? last.seq : safeAfter,
      more: list.length > safeLimit,
    };
  }

  async startTask({ text, workspace = "auto", folder = null, budget = null } = {}) {
    const prompt = String(text || "").trim();
    if (!prompt) throw new Error("Task text is required.");
    const body = {
      text: prompt,
      workspace: String(workspace || "auto").trim() || "auto",
    };
    if (folder && String(folder).trim()) {
      body.folder = String(folder).trim();
    }
    if (budget && typeof budget === "object") {
      body.budget = budget;
    }
    return this.requestJson("/api/tasks", {
      method: "POST",
      body,
      timeoutMs: Math.max(this.timeoutMs, 60000),
    });
  }

  async sendMessage({ run, text } = {}) {
    const target = String(run || "").trim();
    const message = String(text || "").trim();
    if (!target) throw new Error("Run or session id is required.");
    if (!message) throw new Error("Message text is required.");
    return this.requestJson("/api/conversations/message", {
      method: "POST",
      body: { run: target, text: message },
    });
  }

  async stopSession({ id, agent = null } = {}) {
    const sessionId = String(id || "").trim();
    if (!sessionId) throw new Error("Session id is required.");
    return this.requestJson("/api/sessions/stop", {
      method: "POST",
      body: { id: sessionId, agent: agent || null },
    });
  }

  async approveSession({
    id,
    accept,
    reason = "",
    agent = null,
    remember = "once",
    requestId = null,
  } = {}) {
    const sessionId = String(id || "").trim();
    if (!sessionId) throw new Error("Session id is required.");
    const body = {
      id: sessionId,
      agent: agent || null,
      accept: Boolean(accept),
      reason: String(reason || ""),
      remember: remember || "once",
    };
    if (requestId) {
      body.request_id = String(requestId);
    }
    return this.requestJson("/api/sessions/approve", {
      method: "POST",
      body,
    });
  }

  async observeScreen(runOrSession) {
    const target = String(runOrSession || "").trim();
    if (!target) throw new Error("Run or session id is required.");
    const conn = await this._ensureConnection();
    let response;
    try {
      response = await this._fetchWithTimeout(
        `${conn.url}/api/app/screen?run=${encodeURIComponent(target)}`,
        {
          method: "GET",
          headers: {
            "X-Session-API-Key": conn.token,
          },
        },
        this.timeoutMs,
      );
    } catch (err) {
      this._connection = null;
      throw new HostHttpError(
        `Session host unreachable on /api/app/screen: ${err?.message || String(err)}`,
        { status: 0, code: "host_unreachable" },
      );
    }
    if (response.status === 401 || response.status === 403) {
      this._connection = null;
      throw new HostHttpError(`HTTP ${response.status} on /api/app/screen`, {
        status: response.status,
        code: "unauthorized",
      });
    }
    if (response.status === 404 || response.status === 204) {
      return null;
    }
    if (!response.ok) {
      throw new HostHttpError(`HTTP ${response.status} on /api/app/screen`, {
        status: response.status,
      });
    }
    const buffer = Buffer.from(await response.arrayBuffer());
    if (!buffer.length) return null;
    const rawType = response.headers.get("content-type") || "image/jpeg";
    const mimeType = rawType.split(";")[0].trim() || "image/jpeg";
    if (!/^image\/[a-z0-9.+-]+$/i.test(mimeType)) {
      throw new HostHttpError(
        `Unexpected content-type on /api/app/screen: ${mimeType}`,
        { status: response.status, code: "invalid_content_type" },
      );
    }
    return {
      mimeType,
      dataUrl: `data:${mimeType};base64,${buffer.toString("base64")}`,
    };
  }

  async getAgentApprovals(identity = null) {
    const query = identity ? `?identity=${encodeURIComponent(String(identity))}` : "";
    try {
      const data = await this.requestJson(`/api/agent/approvals${query}`);
      return {
        available: true,
        pending: Array.isArray(data?.pending) ? data.pending : [],
      };
    } catch (err) {
      if (err instanceof HostHttpError && err.status === 404) {
        return { available: false, pending: [] };
      }
      throw err;
    }
  }

  async answerAgentApproval({
    id,
    accept,
    reason = "",
    scope = "once",
    identity = null,
  } = {}) {
    if (id === undefined || id === null || String(id).trim() === "") {
      throw new Error("Approval id is required.");
    }
    const body = {
      id,
      accept: Boolean(accept),
      reason: String(reason || ""),
      scope: String(scope || "once"),
    };
    if (identity) {
      body.identity = String(identity);
    }
    return this.requestJson("/api/agent/approvals", {
      method: "POST",
      body,
    });
  }

  async getAgentNotifications({ after = 0 } = {}) {
    const safeAfter = Math.max(0, Number(after) || 0);
    try {
      const data = await this.requestJson(
        `/api/agent/notifications?after=${safeAfter}`,
      );
      return {
        available: true,
        notifications: Array.isArray(data?.notifications)
          ? data.notifications
          : [],
      };
    } catch (err) {
      if (err instanceof HostHttpError && err.status === 404) {
        return { available: false, notifications: [] };
      }
      throw err;
    }
  }

  async listIdentities() {
    try {
      const data = await this.requestJson("/api/agent/identities");
      const list = Array.isArray(data)
        ? data
        : Array.isArray(data?.identities)
          ? data.identities
          : [];
      return { available: true, identities: list };
    } catch (err) {
      if (err instanceof HostHttpError && err.status === 404) {
        return { available: false, identities: [] };
      }
      throw err;
    }
  }

  async stopHost({ force = false } = {}) {
    const result = await this.requestJson("/api/host/stop", {
      method: "POST",
      body: { force: Boolean(force) },
    });
    this._connection = null;
    return result;
  }

  async openDesktopWindow() {
    const cli = this.getCliCommand();
    try {
      const { stdout } = await this._execCli(cli, ["app"], { timeout: 30000 });
      return {
        ok: true,
        address: String(stdout || "").trim(),
      };
    } catch (err) {
      const stderr = String(err?.stderr || "").trim();
      const detail = stderr || err?.message || String(err);
      throw new Error(
        `Failed to open desktop app via "${cli} app": ${detail}. Run "${cli} install app" if the desktop app package is not installed.`,
      );
    }
  }
}
