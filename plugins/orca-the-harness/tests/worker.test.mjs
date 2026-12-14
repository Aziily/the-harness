import assert from "node:assert/strict";
import { mkdtemp, mkdir, rm, writeFile } from "node:fs/promises";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import { HarnessHostClient } from "../src/host-client.mjs";
import activate, {
  deactivate,
  isLocalWorkspacePath,
  normalizeWorkspaceContext,
  shellQuote,
} from "../src/worker.mjs";

async function startMockSessionHost() {
  const token = "worker-test-secret";
  const requests = [];
  const state = {
    notifications: [
      {
        id: 10,
        kind: "approval",
        name: "Ghost",
        title: "Ghost needs approval",
        body: "Historical notification",
        time: 1000,
      },
    ],
  };

  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url, "http://127.0.0.1");
    if (req.headers["x-session-api-key"] !== token) {
      res.writeHead(401, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ error: "unauthorized" }));
      return;
    }

    let body = null;
    if (req.method === "POST") {
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      const raw = Buffer.concat(chunks).toString("utf8");
      body = raw ? JSON.parse(raw) : {};
    }
    requests.push({ method: req.method, path: url.pathname, query: url.search, body });

    const json = (data, status = 200) => {
      res.writeHead(status, { "Content-Type": "application/json" });
      res.end(JSON.stringify(data));
    };

    if (url.pathname === "/api/host") {
      return json({ pid: 9999, version: "0.90.0", running: true });
    }
    if (url.pathname === "/api/sessions") {
      return json({
        host: { pid: 9999, version: "0.90.0" },
        sessions: [
          {
            id: "sess-1",
            title: "Verify login page",
            status: "WAITING_FOR_CONFIRMATION",
            waiting: "approval",
            live: true,
            directory: "/work/repo-wt",
            agents: [
              {
                id: "main",
                status: "WAITING_FOR_CONFIRMATION",
                waiting: "approval: physical input in Safari (click)",
                approval_id: "apr-session-1",
              },
            ],
          },
        ],
      });
    }
    if (url.pathname === "/api/sessions/show") {
      return json({
        id: "sess-1",
        run: "sess-1",
        title: "Verify login page",
        status: "WAITING_FOR_CONFIRMATION",
        waiting: "approval",
        live: true,
        agents: [
          {
            id: "main",
            status: "WAITING_FOR_CONFIRMATION",
            waiting: "approval: physical input in Safari (click)",
            approval_id: "apr-session-1",
            lines: ["Opened browser"],
          },
        ],
      });
    }
    if (url.pathname === "/api/sessions/approve") {
      return json({ agent: body.agent || "main", ok: true });
    }
    if (url.pathname === "/api/agent/approvals") {
      if (req.method === "POST") return json({ ok: true, id: body.id });
      return json({
        pending: [{ id: "req-7", title: "Send Feishu message", detail: "feishu: team-room" }],
      });
    }
    if (url.pathname === "/api/agent/identities") {
      return json([{ id: "default", name: "Ghost", current: true }]);
    }
    if (url.pathname === "/api/agent/notifications") {
      const after = Number(url.searchParams.get("after") || 0);
      return json({
        notifications: state.notifications.filter((n) => n.id > after),
      });
    }
    return json({ error: "not found" }, 404);
  });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address();
  const dataDir = await mkdtemp(path.join(os.tmpdir(), "orca-worker-test-"));
  await mkdir(path.join(dataDir, "host"), { recursive: true });
  await writeFile(
    path.join(dataDir, "host", "host.json"),
    JSON.stringify({ url: `http://127.0.0.1:${port}`, token, pid: 9999 }),
    "utf8",
  );

  return {
    server,
    dataDir,
    requests,
    state,
    async close() {
      await new Promise((resolve) => server.close(resolve));
      await rm(dataDir, { recursive: true, force: true });
    },
  };
}

function createMockOrca({ workspace = null, workspaces = [], initialStorage = {} } = {}) {
  const panelHandlers = new Map();
  const commandHandlers = new Map();
  const hostCalls = [];
  const storage = new Map(Object.entries(initialStorage));

  const orca = {
    panels: {
      handle(name, handler) {
        panelHandlers.set(name, handler);
      },
    },
    commands: {
      register(id, handler) {
        commandHandlers.set(id, handler);
      },
    },
    host: {
      has(method) {
        return [
          "workspace.readContext",
          "workspace.list",
          "storage.get",
          "storage.set",
          "terminal.create",
          "terminal.sendText",
          "notifications.show",
        ].includes(method);
      },
      async call(method, params) {
        hostCalls.push({ method, params });
        if (method === "workspace.readContext") return workspace;
        if (method === "workspace.list") return { workspaces, truncated: false };
        if (method === "storage.get") return { value: storage.get(params.key) ?? null };
        if (method === "storage.set") {
          storage.set(params.key, params.value);
          return { ok: true };
        }
        if (method === "terminal.create") {
          const allowed = new Set(["workspaceId", "title", "command"]);
          for (const key of Object.keys(params || {})) {
            if (!allowed.has(key)) throw new Error(`invalid_params: ${key}`);
          }
          if (!params?.workspaceId || typeof params.workspaceId !== "string") {
            throw new Error("invalid_params");
          }
          return { terminalId: "term-created-1" };
        }
        if (method === "terminal.sendText") {
          const allowed = new Set(["terminalId", "text", "enter"]);
          for (const key of Object.keys(params || {})) {
            if (!allowed.has(key)) throw new Error(`invalid_params: ${key}`);
          }
          if (!params?.terminalId || typeof params.text !== "string") {
            throw new Error("invalid_params");
          }
          return { accepted: true };
        }
        if (method === "notifications.show") {
          const allowed = new Set(["title", "body"]);
          for (const key of Object.keys(params || {})) {
            if (!allowed.has(key)) throw new Error(`invalid_params: ${key}`);
          }
          if (!params?.title) throw new Error("invalid_params");
          return { delivered: true };
        }
        return null;
      },
    },
  };

  return { orca, panelHandlers, commandHandlers, hostCalls, storage };
}

test("shellQuote safely quotes paths with spaces and apostrophes", () => {
  assert.equal(shellQuote("/simple/path"), "/simple/path");
  assert.equal(shellQuote("/my work/it's here"), "'/my work/it'\\''s here'");
});

test("normalizeWorkspaceContext extracts common worktree fields and filters non-local paths", () => {
  const ctx = normalizeWorkspaceContext({
    id: "wt-1",
    name: "feat-orca",
    branch: "feat/orca",
    worktreePath: "/Users/dev/wt",
    terminalIds: ["term-1"],
  });
  assert.deepEqual(ctx, {
    id: "wt-1",
    name: "feat-orca",
    branch: "feat/orca",
    path: "/Users/dev/wt",
    terminalIds: ["term-1"],
  });

  const realLocal = normalizeWorkspaceContext(
    {
      workspaceId: "ws-local",
      branch: "main",
      displayName: "goldfish",
      terminals: [{ id: "t-1", title: "zsh" }],
    },
    { id: "ws-local", path: "/Users/dev/goldfish", hostId: "local" },
  );
  assert.deepEqual(realLocal, {
    id: "ws-local",
    name: "goldfish",
    branch: "main",
    path: "/Users/dev/goldfish",
    terminalIds: ["t-1"],
  });

  assert.equal(isLocalWorkspacePath({ path: "/repo", hostId: "local" }), true);
  assert.equal(isLocalWorkspacePath({ path: "/repo", hostId: null }), true);
  assert.equal(isLocalWorkspacePath({ path: "/srv/repo", hostId: "ssh:box" }), false);
  assert.equal(
    isLocalWorkspacePath({ path: "\\\\wsl.localhost\\Ubuntu\\repo", hostId: "local" }),
    false,
  );
});

test("worker registers panel & command handlers, serves offline snapshot passively, and executes actions", async () => {
  const mockHost = await startMockSessionHost();
  const offlineDir = await mkdtemp(path.join(os.tmpdir(), "orca-worker-offline-"));
  try {
    // 1. Offline host: snapshot stays passive (never spawns CLI).
    let spawned = false;
    const offlineOrca = createMockOrca({
      workspace: {
        id: "w1",
        name: "the-harness",
        branch: "main",
        path: "/work/repo wt",
        terminalIds: ["term-42"],
      },
    });
    const offlineClient = new HarnessHostClient({
      dataDir: offlineDir,
      cliCommand: "harness",
      execFileImpl: async () => {
        spawned = true;
        return { stdout: "", stderr: "" };
      },
    });

    await activate(offlineOrca.orca, { client: offlineClient, pollIntervalMs: 0 });
    const offlineSnap = await offlineOrca.panelHandlers.get("snapshot")({});
    assert.equal(offlineSnap.connected, false);
    assert.equal(spawned, false);

    // TUI command creates a dedicated terminal via terminal.create (never clobbers terminalIds[0]).
    const tuiRes = await offlineOrca.commandHandlers.get("the-harness.open-tui")();
    assert.equal(tuiRes.terminalId, "term-created-1");
    assert.equal(tuiRes.command, "harness --folder '/work/repo wt'");
    const createCall = offlineOrca.hostCalls.find((c) => c.method === "terminal.create");
    assert.deepEqual(createCall.params, {
      workspaceId: "w1",
      title: "The Harness",
      command: "harness --folder '/work/repo wt'",
    });
    assert.equal(
      offlineOrca.hostCalls.filter((c) => c.method === "terminal.sendText").length,
      0,
    );
    await deactivate();

    // 2. Online host: snapshot, L4 approvals, notification forwarding (deduped).
    const onlineOrca = createMockOrca({
      workspace: {
        id: "w2",
        name: "repo-wt",
        branch: "feat/plugin",
        path: "/work/repo-wt",
        terminalIds: ["term-9"],
      },
    });
    const onlineClient = new HarnessHostClient({
      dataDir: mockHost.dataDir,
      cliCommand: "harness",
    });

    await activate(onlineOrca.orca, { client: onlineClient, pollIntervalMs: 0 });
    const snap = await onlineOrca.panelHandlers.get("snapshot")({
      selectedSession: "sess-1",
    });
    assert.equal(snap.connected, true);
    assert.equal(snap.sessions.length, 1);
    assert.equal(snap.approvals.pending.length, 1);
    assert.equal(snap.selected.detail.id, "sess-1");

    // Human-only L4 session approval forwards agent + request_id
    await onlineOrca.panelHandlers.get("approveSession")({
      id: "sess-1",
      agent: "main",
      accept: true,
      remember: "once",
      requestId: "apr-session-1",
    });
    const sessionApproveReq = mockHost.requests.find(
      (r) => r.path === "/api/sessions/approve",
    );
    assert.equal(sessionApproveReq.body.id, "sess-1");
    assert.equal(sessionApproveReq.body.agent, "main");
    assert.equal(sessionApproveReq.body.accept, true);
    assert.equal(sessionApproveReq.body.remember, "once");
    assert.equal(sessionApproveReq.body.request_id, "apr-session-1");

    // Human-only L4 Ghost Bot approval
    await onlineOrca.panelHandlers.get("approveAgentRequest")({
      id: "req-7",
      accept: false,
      reason: "Rejected in Orca",
    });
    const agentApproveReq = mockHost.requests.find(
      (r) => r.method === "POST" && r.path === "/api/agent/approvals",
    );
    assert.equal(agentApproveReq.body.id, "req-7");
    assert.equal(agentApproveReq.body.accept, false);

    // First refresh primes historical notifications silently; new ones forward once with row title/body
    const r1 = await onlineOrca.commandHandlers.get("the-harness.refresh")();
    assert.equal(r1.forwardedNotifications, 0);
    assert.equal(
      onlineOrca.hostCalls.filter((c) => c.method === "notifications.show").length,
      0,
    );

    mockHost.state.notifications.push({
      id: 11,
      kind: "approval",
      name: "Ghost",
      title: "Ghost needs approval",
      body: "Confirm publishing release note",
      time: 1001,
    });

    const r2 = await onlineOrca.commandHandlers.get("the-harness.refresh")();
    const r3 = await onlineOrca.commandHandlers.get("the-harness.refresh")();
    assert.equal(r2.forwardedNotifications, 1);
    assert.equal(r3.forwardedNotifications, 0);
    const notifCalls = onlineOrca.hostCalls.filter(
      (c) => c.method === "notifications.show",
    );
    assert.equal(notifCalls.length, 1);
    assert.equal(notifCalls[0].params.title, "Ghost needs approval");
    assert.equal(notifCalls[0].params.body, "Confirm publishing release note");
    assert.equal("message" in notifCalls[0].params, false);

    await deactivate();
  } finally {
    await deactivate();
    await mockHost.close();
    await rm(offlineDir, { recursive: true, force: true });
  }
});

test("worker resolves workspace.list path for local vs remote/WSL workspaces, persists {value} prefs, and avoids cross-identity notification id collisions", async () => {
  const mockHost = await startMockSessionHost();
  mockHost.state.notifications = [
    { id: 1, kind: "approval", name: "Ghost", title: "Ghost", body: "Initial history", time: 100 },
  ];
  try {
    // 1. Local workspace via workspace.readContext + workspace.list resolves local path via terminal.create
    const localOrca = createMockOrca({
      workspace: {
        workspaceId: "ws-1",
        branch: "feat/orca",
        displayName: "goldfish",
        terminals: [{ id: "term-local", title: "zsh" }],
      },
      workspaces: [
        { id: "ws-1", name: "goldfish", branch: "feat/orca", path: "/Users/dev/goldfish", hostId: "local" },
      ],
    });
    const client1 = new HarnessHostClient({ dataDir: mockHost.dataDir, cliCommand: "harness" });
    await activate(localOrca.orca, { client: client1, pollIntervalMs: 0 });
    const localTui = await localOrca.commandHandlers.get("the-harness.open-tui")();
    assert.equal(localTui.command, "harness --folder /Users/dev/goldfish");
    assert.equal(localTui.terminalId, "term-created-1");
    assert.equal(localOrca.hostCalls.filter((c) => c.method === "terminal.sendText").length, 0);

    // Persist preferences via storage.set and verify wrapped { value } storage.get across reactivation
    await localOrca.panelHandlers.get("setPreferences")({ scopeToWorktree: true, channel: "dev" });
    await deactivate();

    const reloadedOrca = createMockOrca({
      initialStorage: Object.fromEntries(localOrca.storage),
      workspace: {
        workspaceId: "ws-remote",
        branch: "main",
        displayName: "remote-wt",
        terminals: [{ id: "term-ssh", title: "zsh" }],
      },
      workspaces: [
        { id: "ws-remote", name: "remote-wt", branch: "main", path: "/srv/remote-wt", hostId: "ssh:box" },
        { id: "ws-wsl", name: "wsl-wt", branch: "main", path: "\\\\wsl.localhost\\Ubuntu\\repo", hostId: "local" },
      ],
    });
    const clientOptions = {
      dataDir: mockHost.dataDir,
      fsSync: {
        accessSync() {
          throw new Error("no host binary probe in unit test");
        },
      },
    };
    await activate(reloadedOrca.orca, { clientOptions, pollIntervalMs: 0 });
    const snap = await reloadedOrca.panelHandlers.get("snapshot")({});
    assert.equal(snap.preferences.scopeToWorktree, true);
    assert.equal(snap.preferences.channel, "dev");
    assert.equal(snap.workspace.path, null);

    // Remote SSH workspace uses terminal.create and omits remote path
    const sshTui = await reloadedOrca.commandHandlers.get("the-harness.open-tui")();
    assert.equal(sshTui.command, "harness-dev");

    // Prime historical id=1 silently, then push two new rows sharing id=2 across identities
    const primeRes = await reloadedOrca.commandHandlers.get("the-harness.refresh")();
    assert.equal(primeRes.forwardedNotifications, 0);
    mockHost.state.notifications.push(
      { id: 2, kind: "approval", name: "Ghost", title: "Ghost needs approval", body: "Ghost prompt", time: 101 },
      { id: 2, kind: "approval", name: "Helper", title: "Helper needs approval", body: "Helper prompt", time: 102 },
    );

    const refreshRes = await reloadedOrca.commandHandlers.get("the-harness.refresh")();
    assert.equal(refreshRes.forwardedNotifications, 2);
    const notifBodies = reloadedOrca.hostCalls
      .filter((c) => c.method === "notifications.show")
      .map((c) => c.params.body);
    assert.deepEqual(notifBodies, ["Ghost prompt", "Helper prompt"]);
    await deactivate();

    // 2. WSL UNC workspace path is also treated as non-local
    const wslOrca = createMockOrca({
      workspace: {
        workspaceId: "ws-wsl",
        branch: "main",
        displayName: "wsl-wt",
        terminals: [{ id: "term-wsl", title: "bash" }],
      },
      workspaces: [
        { id: "ws-wsl", name: "wsl-wt", branch: "main", path: "\\\\wsl.localhost\\Ubuntu\\repo", hostId: "local" },
      ],
    });
    const client3 = new HarnessHostClient({ dataDir: mockHost.dataDir, cliCommand: "harness" });
    await activate(wslOrca.orca, { client: client3, pollIntervalMs: 0 });
    const wslTui = await wslOrca.commandHandlers.get("the-harness.open-tui")();
    assert.equal(wslTui.command, "harness");
    await deactivate();
  } finally {
    await deactivate();
    await mockHost.close();
  }
});
