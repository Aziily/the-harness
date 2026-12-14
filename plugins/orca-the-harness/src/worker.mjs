import { HarnessHostClient } from "./host-client.mjs";

const DEFAULT_PREFERENCES = Object.freeze({
  channel: "stable",
  cliCommand: "",
  scopeToWorktree: false,
  pollNotifications: true,
});

const DEFAULT_POLL_INTERVAL_MS = 10_000;

let activeState = null;

export function shellQuote(value) {
  const str = String(value ?? "");
  if (!str) return "''";
  if (/^[A-Za-z0-9_./:@-]+$/.test(str)) return str;
  return `'${str.replace(/'/g, `'\\''`)}'`;
}

export function isLocalWorkspacePath(listed) {
  const p = listed?.path;
  if (typeof p !== "string" || !p.trim()) return false;
  if (listed.hostId && listed.hostId !== "local") return false;
  if (/^(?:\\\\wsl(?:\.localhost|\$)\\|\/\/wsl\.localhost\/)/i.test(p)) {
    return false;
  }
  return true;
}

export function normalizeWorkspaceContext(raw, listedWorkspace = null) {
  if (!raw || typeof raw !== "object") return null;
  const terminalIds = Array.isArray(raw.terminalIds)
    ? raw.terminalIds.map(String).filter(Boolean)
    : Array.isArray(raw.terminals)
      ? raw.terminals
          .map((item) => (typeof item === "string" ? item : item?.id))
          .filter(Boolean)
          .map(String)
      : [];
  const inlinePath =
    raw.path ||
    raw.worktreePath ||
    raw.directory ||
    raw.rootPath ||
    raw.cwd ||
    null;
  const worktreePath = inlinePath
    ? String(inlinePath)
    : isLocalWorkspacePath(listedWorkspace)
      ? String(listedWorkspace.path)
      : null;
  const id = raw.workspaceId || raw.id || listedWorkspace?.id || null;
  const name = raw.displayName || raw.name || listedWorkspace?.name || null;
  const branch = raw.branch || listedWorkspace?.branch || null;
  return {
    id: id ? String(id) : null,
    name: name ? String(name) : null,
    branch: branch ? String(branch) : null,
    path: worktreePath,
    terminalIds,
  };
}

function sanitizePreferences(raw) {
  const input = raw && typeof raw === "object" ? raw : {};
  return {
    channel: input.channel === "dev" ? "dev" : "stable",
    cliCommand: typeof input.cliCommand === "string" ? input.cliCommand.trim() : "",
    scopeToWorktree: Boolean(input.scopeToWorktree),
    pollNotifications:
      input.pollNotifications === undefined
        ? DEFAULT_PREFERENCES.pollNotifications
        : Boolean(input.pollNotifications),
  };
}

async function safeHostCall(orca, method, params = {}) {
  if (!orca?.host?.call) return null;
  try {
    return await orca.host.call(method, params);
  } catch {
    return null;
  }
}

async function sendTerminalCommand(orca, terminalId, command) {
  const res = await orca.host.call("terminal.sendText", {
    terminalId,
    text: command,
    enter: true,
  });
  if (res && res.accepted === false) {
    throw new Error(`Orca refused terminal input for ${terminalId}.`);
  }
}

export default async function activate(orca, options = {}) {
  if (activeState) {
    await deactivate();
  }

  const stored = await safeHostCall(orca, "storage.get", { key: "preferences" });
  const rawPrefs =
    stored && typeof stored === "object" && "value" in stored
      ? stored.value
      : stored;
  let preferences = sanitizePreferences(rawPrefs);

  const client =
    options.client ||
    new HarnessHostClient({
      channel: preferences.channel,
      cliCommand: preferences.cliCommand,
      ...(options.clientOptions || {}),
    });

  const seenNotificationIds = new Set();
  let lastNotificationId = 0;
  let notificationsPrimed = false;
  let pollTimer = null;
  let lastRefreshAt = null;

  async function readWorkspaceContext() {
    const raw = await safeHostCall(orca, "workspace.readContext", {});
    if (!raw || typeof raw !== "object") return null;
    const hasInlinePath = Boolean(
      raw.path || raw.worktreePath || raw.directory || raw.rootPath || raw.cwd,
    );
    let matchedWorkspace = null;
    if (
      !hasInlinePath &&
      (typeof orca?.host?.has !== "function" || orca.host.has("workspace.list"))
    ) {
      const listed = await safeHostCall(orca, "workspace.list", {});
      const workspaces = Array.isArray(listed?.workspaces)
        ? listed.workspaces
        : [];
      const targetId = raw.workspaceId || raw.id || null;
      if (targetId) {
        matchedWorkspace =
          workspaces.find((ws) => ws && String(ws.id) === String(targetId)) ||
          null;
      }
      if (!matchedWorkspace) {
        const targetName = raw.displayName || raw.name || "";
        const targetBranch = raw.branch || "";
        if (targetName && targetBranch) {
          const candidates = workspaces.filter(
            (ws) =>
              ws &&
              String(ws.name || "") === String(targetName) &&
              String(ws.branch || "") === String(targetBranch),
          );
          if (candidates.length === 1) {
            matchedWorkspace = candidates[0];
          }
        }
      }
    }
    return normalizeWorkspaceContext(raw, matchedWorkspace);
  }

  async function pollNotificationsOnce({ silent = false } = {}) {
    if (!preferences.pollNotifications) {
      return { forwarded: 0, available: false };
    }
    let connected;
    try {
      connected = await client.connect({ start: false });
    } catch {
      return { forwarded: 0, available: false };
    }
    if (!connected) {
      return { forwarded: 0, available: false };
    }

    let result;
    try {
      result = await client.getAgentNotifications({ after: lastNotificationId });
    } catch {
      return { forwarded: 0, available: false };
    }
    if (!result.available) {
      return { forwarded: 0, available: false };
    }

    const effectiveSilent = silent || !notificationsPrimed;
    notificationsPrimed = true;
    if (!result.notifications.length) {
      return { forwarded: 0, available: true, silent: effectiveSilent };
    }

    let forwarded = 0;
    for (const item of result.notifications) {
      const numericId = Number(item?.id);
      if (Number.isFinite(numericId) && numericId > lastNotificationId) {
        lastNotificationId = numericId;
      }
      const identityKey = item?.identity || item?.name || "";
      const dedupeKey =
        item?.id !== undefined && item?.id !== null
          ? `${identityKey}:${item.id}`
          : `${identityKey}:${item?.kind || ""}:${item?.time || ""}:${item?.body || item?.summary || item?.message || ""}`;
      if (seenNotificationIds.has(dedupeKey)) continue;
      seenNotificationIds.add(dedupeKey);
      if (seenNotificationIds.size > 500) {
        seenNotificationIds.delete(seenNotificationIds.values().next().value);
      }

      if (effectiveSilent) continue;

      const who = item?.name ? ` (${item.name})` : "";
      const kind = item?.kind ? String(item.kind) : "notice";
      const title = String(item?.title || `The Harness${who}: ${kind}`);
      const body = String(
        item?.body || item?.summary || item?.message || "Action needs attention.",
      );
      await safeHostCall(orca, "notifications.show", { title, body });
      forwarded += 1;
    }

    return { forwarded, available: true, silent: effectiveSilent };
  }

  function configurePoller() {
    if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
    const intervalMs =
      options.pollIntervalMs === undefined
        ? DEFAULT_POLL_INTERVAL_MS
        : Number(options.pollIntervalMs);
    if (preferences.pollNotifications && intervalMs > 0) {
      void pollNotificationsOnce({ silent: true });
      pollTimer = setInterval(() => {
        void pollNotificationsOnce();
      }, intervalMs);
      if (typeof pollTimer.unref === "function") {
        pollTimer.unref();
      }
    }
  }

  async function buildSnapshot(params = {}) {
    const workspace = await readWorkspaceContext();
    const status = await client.getStatus();
    if (!status.connected) {
      return {
        connected: false,
        host: null,
        url: null,
        pid: null,
        error: status.error,
        workspace,
        preferences,
        identities: { available: false, items: [] },
        approvals: { available: false, pending: [] },
        sessions: [],
        selected: null,
      };
    }

    const [sessionsRes, approvalsRes, identitiesRes] = await Promise.all([
      client.listSessions({
        all: Boolean(params?.all),
        limit: params?.limit || 50,
      }),
      client.getAgentApprovals(),
      client.listIdentities(),
    ]);

    let selected = null;
    const selectedId =
      params?.selectedSession && String(params.selectedSession).trim();
    if (selectedId) {
      try {
        const detail = await client.getSession(selectedId, {
          lines: params?.lines ?? 30,
        });
        let screen = null;
        if (params?.includeScreen) {
          try {
            screen = await client.observeScreen(detail?.run || selectedId);
          } catch {
            screen = null;
          }
        }
        selected = { detail, screen };
      } catch (err) {
        selected = {
          detail: null,
          screen: null,
          error: err?.message || String(err),
        };
      }
    }

    lastRefreshAt = Date.now();
    return {
      connected: true,
      host: sessionsRes.host || status.host,
      url: status.url,
      pid: status.pid,
      error: null,
      workspace,
      preferences,
      identities: {
        available: identitiesRes.available,
        items: identitiesRes.identities,
      },
      approvals: approvalsRes,
      sessions: sessionsRes.sessions,
      selected,
    };
  }

  async function openTuiInTerminal(params = {}) {
    const workspace = await readWorkspaceContext();
    const cli = client.getCliCommand();
    const folder =
      (params?.folder && String(params.folder).trim()) || workspace?.path || "";
    const command = folder
      ? `${shellQuote(cli)} --folder ${shellQuote(folder)}`
      : shellQuote(cli);

    const explicitTerminalId =
      params?.terminalId && String(params.terminalId).trim();
    if (explicitTerminalId) {
      await sendTerminalCommand(orca, explicitTerminalId, command);
      return { ok: true, terminalId: explicitTerminalId, command };
    }

    const workspaceId =
      (params?.workspaceId && String(params.workspaceId).trim()) ||
      workspace?.id ||
      null;
    if (!workspaceId) {
      throw new Error(
        "No active workspace in Orca. Focus a workspace first.",
      );
    }
    if (
      typeof orca?.host?.has === "function" &&
      !orca.host.has("terminal.create")
    ) {
      throw new Error(
        "Orca terminal.create API unavailable. Update Orca to >=1.4.276.",
      );
    }
    const created = await orca.host.call("terminal.create", {
      workspaceId,
      title: "The Harness",
      command,
    });
    return {
      ok: true,
      terminalId: created?.terminalId || null,
      command,
    };
  }

  async function handleStartHost() {
    const conn = await client.connect({ start: true });
    await pollNotificationsOnce({ silent: true });
    return {
      connected: true,
      host: conn.host,
      url: conn.url,
      pid: conn.pid,
    };
  }

  async function handleSetPreferences(params = {}) {
    const next = sanitizePreferences({ ...preferences, ...params });
    preferences = next;
    client.configure({
      channel: preferences.channel,
      cliCommand: preferences.cliCommand,
    });
    await safeHostCall(orca, "storage.set", {
      key: "preferences",
      value: preferences,
    });
    configurePoller();
    return preferences;
  }

  const panelHandlers = {
    snapshot: (params) => buildSnapshot(params),
    startHost: () => handleStartHost(),
    startTask: (params) =>
      client.startTask({
        text: params?.text,
        workspace: params?.workspace || "auto",
        folder: params?.folder || null,
        budget: params?.budget || null,
      }),
    sendMessage: (params) =>
      client.sendMessage({
        run: params?.run || params?.session || params?.id,
        text: params?.text,
      }),
    stopSession: (params) =>
      client.stopSession({
        id: params?.id || params?.session,
        agent: params?.agent || null,
      }),
    approveSession: (params) =>
      client.approveSession({
        id: params?.id || params?.session,
        accept: Boolean(params?.accept),
        reason: params?.reason || "",
        agent: params?.agent || null,
        remember: params?.remember || "once",
        requestId: params?.requestId || params?.request_id || null,
      }),
    approveAgentRequest: (params) =>
      client.answerAgentApproval({
        id: params?.id ?? params?.code,
        accept: Boolean(params?.accept),
        reason: params?.reason || "",
        scope: params?.scope || "once",
        identity: params?.identity || null,
      }),
    observeScreen: (params) =>
      client.observeScreen(params?.run || params?.session || params?.id),
    readEvents: (params) =>
      client.readEvents(params?.run || params?.session || params?.id, {
        after: params?.after,
        limit: params?.limit,
      }),
    openTuiInTerminal: (params) => openTuiInTerminal(params),
    openDesktopApp: () => client.openDesktopWindow(),
    setPreferences: (params) => handleSetPreferences(params),
  };

  if (orca?.panels?.handle) {
    for (const [name, handler] of Object.entries(panelHandlers)) {
      orca.panels.handle(name, handler);
    }
  }

  const commandHandlers = {
    "the-harness.start-host": async () => {
      const started = await handleStartHost();
      const pidText = started.pid ? ` (pid ${started.pid})` : "";
      await safeHostCall(orca, "notifications.show", {
        title: "The Harness",
        body: `Session host running${pidText}.`,
      });
      return started;
    },
    "the-harness.open-tui": async (params) => openTuiInTerminal(params),
    "the-harness.open-app": async () => client.openDesktopWindow(),
    "the-harness.refresh": async () => {
      const poll = await pollNotificationsOnce();
      const snap = await buildSnapshot({ all: false });
      return {
        connected: snap.connected,
        sessions: snap.sessions.length,
        forwardedNotifications: poll.forwarded,
        refreshedAt: lastRefreshAt || Date.now(),
      };
    },
  };

  if (orca?.commands?.register) {
    for (const [id, handler] of Object.entries(commandHandlers)) {
      orca.commands.register(id, handler);
    }
  }

  configurePoller();

  activeState = {
    stop() {
      if (pollTimer) {
        clearInterval(pollTimer);
        pollTimer = null;
      }
    },
    pollNotificationsOnce,
  };

  return activeState;
}

export async function deactivate() {
  if (activeState) {
    activeState.stop();
    activeState = null;
  }
}
