export const WORKSPACE_KINDS = Object.freeze([
  "auto",
  "workspace",
  "browser",
  "desktop",
  "display",
]);

export const OUTCOMES = Object.freeze({
  done: Object.freeze({ symbol: "✓", token: "done", label: "Done" }),
  refused: Object.freeze({ symbol: "⊘", token: "refused", label: "Refused" }),
  failed: Object.freeze({ symbol: "✕", token: "failed", label: "Failed" }),
  cancelled: Object.freeze({
    symbol: "■",
    token: "cancelled",
    label: "Cancelled",
  }),
  unknown: Object.freeze({ symbol: "?", token: "unknown", label: "Unknown" }),
  running: Object.freeze({ symbol: "●", token: "running", label: "Running" }),
  waiting: Object.freeze({
    symbol: "⊘",
    token: "refused",
    label: "Approval",
  }),
  idle: Object.freeze({ symbol: "○", token: "cancelled", label: "Idle" }),
  paused: Object.freeze({ symbol: "‖", token: "cancelled", label: "Paused" }),
  input: Object.freeze({ symbol: "◐", token: "refused", label: "Input" }),
});

export const EMPTY_LABELS = Object.freeze({
  sessions: "No sessions",
  approvals: "No pending approvals",
  progress: "No output",
});

function isApprovalWaiting(status, waiting) {
  const normStatus = String(status || "").trim().toUpperCase();
  const normWait = String(waiting || "").trim().toLowerCase();
  return (
    normStatus === "WAITING_FOR_CONFIRMATION" ||
    normWait === "approval" ||
    normWait.startsWith("approval:")
  );
}

function localizedText(value) {
  if (typeof value === "string") return value.trim();
  if (value && typeof value === "object" && !Array.isArray(value)) {
    if (typeof value.en === "string" && value.en.trim()) {
      return value.en.trim();
    }
    if (typeof value.zh === "string" && value.zh.trim()) {
      return value.zh.trim();
    }
    for (const entry of Object.values(value)) {
      if (typeof entry === "string" && entry.trim()) return entry.trim();
    }
  }
  return "";
}

export function statusOutcome(status, waiting = null) {
  const normWait = String(waiting || "").trim().toLowerCase();
  const normStatus = String(status || "").trim().toUpperCase();
  if (isApprovalWaiting(normStatus, normWait)) {
    return OUTCOMES.waiting;
  }
  if (normStatus === "WAITING_FOR_INPUT" || normWait === "agent question") {
    return OUTCOMES.input;
  }
  if (normStatus === "IDLE") {
    return OUTCOMES.idle;
  }
  if (normStatus === "PAUSED") {
    return OUTCOMES.paused;
  }
  if (
    normStatus === "FINISHED" ||
    normStatus === "DONE" ||
    normStatus === "COMPLETED" ||
    normStatus === "SUCCEEDED"
  ) {
    return OUTCOMES.done;
  }
  if (
    normStatus === "REFUSED" ||
    normStatus === "REJECTED" ||
    normStatus === "DENIED"
  ) {
    return OUTCOMES.refused;
  }
  if (normStatus === "FAILED" || normStatus === "ERROR") {
    return OUTCOMES.failed;
  }
  if (
    normStatus === "INTERRUPTED" ||
    normStatus === "CANCELLED" ||
    normStatus === "STOPPED" ||
    normStatus === "CLOSED"
  ) {
    return OUTCOMES.cancelled;
  }
  if (
    normStatus === "RUNNING" ||
    normStatus === "STARTING" ||
    normStatus === "WORKING" ||
    normStatus === "ACTIVE"
  ) {
    return OUTCOMES.running;
  }
  return OUTCOMES.unknown;
}

function normalizePath(value) {
  if (!value) return "";
  return String(value).replace(/\\/g, "/").replace(/\/+$/, "").toLowerCase();
}

function pathMatches(candidatePath, worktreePath) {
  const cand = normalizePath(candidatePath);
  const wt = normalizePath(worktreePath);
  if (!cand || !wt) return false;
  return cand === wt || cand.startsWith(`${wt}/`) || wt.startsWith(`${cand}/`);
}

export function filterSessionsForWorkspace(
  sessions,
  workspace,
  scopeToWorktree = false,
) {
  const list = Array.isArray(sessions) ? sessions : [];
  if (!scopeToWorktree || !workspace) {
    return list;
  }
  const wtPath = workspace.path || "";
  const wtName = String(workspace.name || "").trim().toLowerCase();
  if (!wtPath && !wtName) {
    return list;
  }

  return list.filter((session) => {
    if (!session || typeof session !== "object") return false;
    const candidates = [
      session.directory,
      session.project,
      session.metadata?.folder,
      session.metadata?.cwd,
      session.metadata?.workspace_folder,
    ].filter(Boolean);

    if (wtPath && candidates.some((item) => pathMatches(item, wtPath))) {
      return true;
    }
    if (wtName) {
      const haystacks = [
        ...candidates.map((c) => normalizePath(c).split("/").pop() || ""),
        String(session.project || "").toLowerCase(),
        String(session.title || "").toLowerCase(),
      ];
      if (haystacks.some((h) => h === wtName || h.includes(wtName))) {
        return true;
      }
    }
    return false;
  });
}

function formatSessionApprovalDetail(session, agent) {
  const waitText = String(
    agent?.waiting_detail ||
      agent?.waiting ||
      session?.waiting_detail ||
      session?.waiting ||
      "approval",
  ).trim();
  if (agent?.id && agent.id !== "main") {
    const agentLabel = agent.title
      ? `${agent.id} (${agent.title})`
      : String(agent.id);
    return waitText === "approval"
      ? `${agentLabel} · approval`
      : `${agentLabel}: ${waitText}`;
  }
  return waitText || "approval";
}

export function collectPendingApprovals(sessions, agentApprovals) {
  const items = [];
  const seenKeys = new Set();

  for (const session of Array.isArray(sessions) ? sessions : []) {
    if (!session || typeof session !== "object") continue;
    const agents = Array.isArray(session.agents) ? session.agents : [];
    const waitingAgents = agents.filter((agent) =>
      isApprovalWaiting(agent?.status, agent?.waiting),
    );

    if (waitingAgents.length > 0) {
      for (const agent of waitingAgents) {
        const key = `session:${session.id}:${agent.id || "main"}`;
        if (seenKeys.has(key)) continue;
        seenKeys.add(key);
        items.push({
          kind: "session",
          id: String(session.id),
          agent: agent.id ? String(agent.id) : null,
          title: String(session.title || session.id),
          detail: formatSessionApprovalDetail(session, agent),
          requestId:
            agent.approval_id ||
            agent.request_id ||
            session.approval_id ||
            session.request_id ||
            null,
        });
      }
    } else if (isApprovalWaiting(session.status, session.waiting)) {
      const key = `session:${session.id}:main`;
      if (!seenKeys.has(key)) {
        seenKeys.add(key);
        items.push({
          kind: "session",
          id: String(session.id),
          agent: null,
          title: String(session.title || session.id),
          detail: String(
            session.waiting_detail || session.waiting || "approval",
          ),
          requestId: session.approval_id || session.request_id || null,
        });
      }
    }
  }

  const pendingAgentRows = Array.isArray(agentApprovals?.pending)
    ? agentApprovals.pending
    : [];
  for (const req of pendingAgentRows) {
    if (!req || typeof req !== "object") continue;
    const reqId = req.id ?? req.code;
    if (reqId === undefined || reqId === null) continue;
    const key = `agent:${reqId}`;
    if (seenKeys.has(key)) continue;
    seenKeys.add(key);
    items.push({
      kind: "agent",
      id: reqId,
      identity: req.identity ? String(req.identity) : null,
      title:
        localizedText(req.title) ||
        localizedText(req.what) ||
        localizedText(req.action) ||
        localizedText(req.summary) ||
        String(reqId),
      detail:
        localizedText(req.detail) ||
        localizedText(req.target) ||
        localizedText(req.what) ||
        localizedText(req.reason) ||
        localizedText(req.place) ||
        localizedText(req.command) ||
        localizedText(req.scope) ||
        String(reqId),
    });
  }

  return items;
}

function sessionSecondLine(session) {
  const parts = [];
  if (session.waiting) {
    parts.push(`waiting: ${session.waiting}`);
  } else if (session.status) {
    parts.push(String(session.status).toLowerCase());
  }
  if (session.id) parts.push(String(session.id).slice(0, 14));
  const folder = session.metadata?.folder || session.project || session.directory;
  if (folder) {
    const base = String(folder).replace(/\\/g, "/").replace(/\/+$/, "").split("/").pop();
    if (base) parts.push(base);
  }
  return parts.join(" · ");
}

export function buildViewModel(snapshot, uiState = {}) {
  const snap = snapshot && typeof snapshot === "object" ? snapshot : {};
  const connected = Boolean(snap.connected);
  const allSessions = Array.isArray(snap.sessions) ? snap.sessions : [];
  const workspace = snap.workspace || null;
  const scopeToWorktree = Boolean(
    uiState.scopeToWorktree ?? snap.preferences?.scopeToWorktree ?? false,
  );
  const selectedId = uiState.selectedSession
    ? String(uiState.selectedSession)
    : null;

  const filteredSessions = filterSessionsForWorkspace(
    allSessions,
    workspace,
    scopeToWorktree,
  );
  // Approvals always span all sessions and Ghost Bot requests regardless of filter.
  const approvals = collectPendingApprovals(allSessions, snap.approvals);

  const identityItems = Array.isArray(snap.identities?.items)
    ? snap.identities.items
    : [];
  const currentIdentity =
    identityItems.find((item) => item?.current) || identityItems[0] || null;

  const sessions = filteredSessions.map((session) => {
    const outcome = statusOutcome(session.status, session.waiting);
    return {
      id: String(session.id),
      run: String(session.run || session.id),
      title: String(session.title || session.id),
      secondLine: sessionSecondLine(session),
      status: String(session.status || ""),
      waiting: session.waiting || null,
      live: Boolean(session.live),
      agentsCount: Array.isArray(session.agents) ? session.agents.length : 0,
      outcome,
      selected: selectedId !== null && String(session.id) === selectedId,
    };
  });

  let selected = null;
  if (snap.selected?.detail) {
    const detail = snap.selected.detail;
    const agents = Array.isArray(detail.agents) ? detail.agents : [];
    const primaryAgent = agents[0] || null;
    const lines = Array.isArray(primaryAgent?.lines)
      ? primaryAgent.lines.map(String)
      : [];
    const selectedApprovals = collectPendingApprovals([detail], null);
    selected = {
      id: String(detail.id || selectedId || ""),
      run: String(detail.run || detail.id || selectedId || ""),
      title: String(detail.title || detail.id || selectedId || ""),
      status: String(detail.status || ""),
      waiting: detail.waiting || null,
      live: Boolean(detail.live),
      outcome: statusOutcome(detail.status, detail.waiting),
      pendingApproval:
        selectedApprovals.length === 1 ? selectedApprovals[0] : null,
      lines,
      agents: agents.map((a) => ({
        id: String(a.id || "main"),
        status: String(a.status || ""),
        waiting: a.waiting || null,
        approvalId: a.approval_id || a.request_id || null,
        outcome: statusOutcome(a.status, a.waiting),
      })),
      screen: snap.selected.screen || null,
      error: snap.selected.error || null,
    };
  } else if (snap.selected?.error) {
    selected = {
      id: selectedId || "",
      run: selectedId || "",
      title: selectedId || "",
      status: "ERROR",
      waiting: null,
      live: false,
      outcome: OUTCOMES.failed,
      pendingApproval: null,
      lines: [],
      agents: [],
      screen: null,
      error: String(snap.selected.error),
    };
  }

  return {
    host: {
      connected,
      label: connected ? "Connected" : "Stopped",
      meta: connected
        ? snap.pid
          ? `pid ${snap.pid}`
          : snap.url || ""
        : snap.error || "Host stopped",
      version: snap.host?.version ? String(snap.host.version) : "",
    },
    identity: currentIdentity
      ? {
          id: String(currentIdentity.id || ""),
          name: String(currentIdentity.name || currentIdentity.id || ""),
        }
      : null,
    workspace: workspace
      ? {
          label: workspace.name || workspace.branch || workspace.path || null,
          branch: workspace.branch || null,
          path: workspace.path || null,
          hasTerminal:
            Array.isArray(workspace.terminalIds) &&
            workspace.terminalIds.length > 0,
        }
      : null,
    approvals,
    sessions,
    selected,
    emptyLabels: EMPTY_LABELS,
    counts: {
      approvals: approvals.length,
      sessions: sessions.length,
      totalSessions: allSessions.length,
    },
  };
}
