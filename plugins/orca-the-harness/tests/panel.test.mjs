import assert from "node:assert/strict";
import test from "node:test";

import {
  EMPTY_LABELS,
  OUTCOMES,
  buildViewModel,
  collectPendingApprovals,
  filterSessionsForWorkspace,
  statusOutcome,
} from "../src/panel-model.mjs";

test("OUTCOMES carries The Harness's 5 outcome symbols", () => {
  assert.equal(OUTCOMES.done.symbol, "✓");
  assert.equal(OUTCOMES.refused.symbol, "⊘");
  assert.equal(OUTCOMES.failed.symbol, "✕");
  assert.equal(OUTCOMES.cancelled.symbol, "■");
  assert.equal(OUTCOMES.unknown.symbol, "?");
});

test("statusOutcome maps waiting and status strings", () => {
  assert.equal(statusOutcome("RUNNING", "approval"), OUTCOMES.waiting);
  assert.equal(
    statusOutcome("WAITING_FOR_CONFIRMATION", "approval: physical input in Safari (click)"),
    OUTCOMES.waiting,
  );
  assert.equal(statusOutcome("WAITING_FOR_CONFIRMATION"), OUTCOMES.waiting);
  assert.equal(statusOutcome("WAITING_FOR_INPUT", "agent question"), OUTCOMES.input);
  assert.equal(statusOutcome("WAITING_FOR_INPUT"), OUTCOMES.input);
  assert.equal(statusOutcome("IDLE", "message"), OUTCOMES.idle);
  assert.equal(statusOutcome("PAUSED", "resume"), OUTCOMES.paused);
  assert.equal(statusOutcome("FINISHED"), OUTCOMES.done);
  assert.equal(statusOutcome("DONE"), OUTCOMES.done);
  assert.equal(statusOutcome("INTERRUPTED"), OUTCOMES.cancelled);
  assert.equal(statusOutcome("CANCELLED"), OUTCOMES.cancelled);
  assert.equal(statusOutcome("ERROR"), OUTCOMES.failed);
  assert.equal(statusOutcome("FAILED"), OUTCOMES.failed);
  assert.equal(statusOutcome("RUNNING"), OUTCOMES.running);
  assert.equal(statusOutcome("SOMETHING_NEW"), OUTCOMES.unknown);

  assert.equal(OUTCOMES.idle.symbol, "○");
  assert.equal(OUTCOMES.paused.symbol, "‖");
  assert.equal(OUTCOMES.input.symbol, "◐");
});

test("filterSessionsForWorkspace matches active worktree path or name", () => {
  const sessions = [
    { id: "s1", title: "Worktree check", directory: "/repo/wt-feature" },
    { id: "s2", title: "Other project", directory: "/other/project" },
    { id: "s3", title: "Nested dir", metadata: { folder: "/repo/wt-feature/packages/ui" } },
  ];
  const workspace = {
    name: "wt-feature",
    path: "/repo/wt-feature/",
  };

  const unfiltered = filterSessionsForWorkspace(sessions, workspace, false);
  assert.equal(unfiltered.length, 3);

  const filtered = filterSessionsForWorkspace(sessions, workspace, true);
  assert.deepEqual(
    filtered.map((s) => s.id),
    ["s1", "s3"],
  );
});

test("collectPendingApprovals combines real host session rows and Ghost Bot bilingual requests", () => {
  const sessions = [
    {
      id: "sess-1",
      title: "Browser login",
      status: "WAITING_FOR_CONFIRMATION",
      waiting: "approval",
      approvals: ["main", "a1"],
      agents: [
        {
          id: "main",
          status: "WAITING_FOR_CONFIRMATION",
          waiting: "approval: physical input in Safari (click)",
          approval_id: "req-sensitive-1",
        },
        {
          id: "a1",
          title: "Verify form",
          status: "WAITING_FOR_CONFIRMATION",
          waiting: "approval",
          approval_id: "req-sub-2",
        },
      ],
    },
    {
      id: "sess-2",
      title: "Idle session",
      status: "IDLE",
      waiting: "message",
      agents: [],
    },
  ];
  const agentApprovals = {
    available: true,
    pending: [
      {
        id: "apr_42",
        identity: "default",
        title: { en: "Post PR comment", zh: "发表 PR 评论" },
        detail: { en: "github: EvolvingLMMs-Lab/the-harness#42", zh: "github: #42" },
        what: "github.comment",
        target: "EvolvingLMMs-Lab/the-harness#42",
      },
    ],
  };

  const approvals = collectPendingApprovals(sessions, agentApprovals);
  assert.equal(approvals.length, 3);
  assert.deepEqual(approvals[0], {
    kind: "session",
    id: "sess-1",
    agent: "main",
    title: "Browser login",
    detail: "approval: physical input in Safari (click)",
    requestId: "req-sensitive-1",
  });
  assert.deepEqual(approvals[1], {
    kind: "session",
    id: "sess-1",
    agent: "a1",
    title: "Browser login",
    detail: "a1 (Verify form) · approval",
    requestId: "req-sub-2",
  });
  assert.deepEqual(approvals[2], {
    kind: "agent",
    id: "apr_42",
    identity: "default",
    title: "Post PR comment",
    detail: "github: EvolvingLMMs-Lab/the-harness#42",
  });
});

test("buildViewModel keeps pending approvals visible and populates selected.pendingApproval with approval_id", () => {
  const snapshot = {
    connected: true,
    pid: 4242,
    host: { version: "0.90.0" },
    workspace: { name: "wt-a", path: "/work/wt-a", branch: "feat/a", terminalIds: ["t1"] },
    identities: {
      available: true,
      items: [{ id: "ghost", name: "Ghost", current: true }],
    },
    approvals: { available: true, pending: [] },
    sessions: [
      {
        id: "s-other",
        title: "Desktop task",
        status: "WAITING_FOR_CONFIRMATION",
        waiting: "approval",
        directory: "/work/wt-b",
        live: true,
        agents: [],
      },
    ],
    selected: {
      detail: {
        id: "s-other",
        run: "s-other",
        title: "Desktop task",
        status: "WAITING_FOR_CONFIRMATION",
        waiting: "approval",
        live: true,
        agents: [
          {
            id: "main",
            status: "WAITING_FOR_CONFIRMATION",
            waiting: "approval: physical input in Safari (click)",
            approval_id: "req-99",
            lines: ["Waiting for click approval"],
          },
        ],
      },
      screen: null,
    },
  };

  const vm = buildViewModel(snapshot, { scopeToWorktree: true, selectedSession: "s-other" });
  assert.equal(vm.host.connected, true);
  assert.equal(vm.host.label, "Connected");
  assert.equal(vm.host.meta, "pid 4242");
  assert.equal(vm.identity.name, "Ghost");
  assert.equal(vm.counts.sessions, 0);
  assert.equal(vm.counts.totalSessions, 1);
  assert.equal(vm.counts.approvals, 1);
  assert.equal(vm.emptyLabels.sessions, EMPTY_LABELS.sessions);
  assert.equal(vm.emptyLabels.approvals, EMPTY_LABELS.approvals);
  assert.deepEqual(vm.selected.pendingApproval, {
    kind: "session",
    id: "s-other",
    agent: "main",
    title: "Desktop task",
    detail: "approval: physical input in Safari (click)",
    requestId: "req-99",
  });
  assert.equal(vm.selected.agents[0].approvalId, "req-99");
});

test("buildViewModel handles disconnected state concisely", () => {
  const vm = buildViewModel({ connected: false, error: null });
  assert.equal(vm.host.connected, false);
  assert.equal(vm.host.label, "Stopped");
  assert.equal(vm.host.meta, "Host stopped");
  assert.equal(vm.sessions.length, 0);
  assert.equal(vm.approvals.length, 0);
});
