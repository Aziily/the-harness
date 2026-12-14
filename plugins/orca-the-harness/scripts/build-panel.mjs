import { readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, "..");
const MODEL_PATH = path.join(ROOT, "src", "panel-model.mjs");
const OUTPUT_PATH = path.join(ROOT, "panel.html");

const PANEL_CSS = `
:root {
  color-scheme: dark light;
  --bg: var(--orca-background, #0e1621);
  --surface: var(--orca-card, #142030);
  --raise: var(--orca-muted, #1b2c40);
  --border: var(--orca-border, #25384f);
  --fg: var(--orca-foreground, #e7eef6);
  --muted: var(--orca-muted-foreground, #93a7ba);
  --accent: var(--orca-primary, #38bdf8);
  --accent-fg: var(--orca-primary-foreground, #07131d);
  --outcome-done: #3ddc97;
  --outcome-refused: #f5b14c;
  --outcome-failed: #ff5c7a;
  --outcome-cancelled: #9aabb8;
  --outcome-unknown: #b79cff;
  --outcome-running: #38bdf8;
  --radius: var(--orca-radius, 6px);
  --font-sans: var(--orca-font-sans, -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", system-ui, sans-serif);
  --font-mono: var(--orca-font-mono, ui-monospace, "JetBrains Mono", "SFMono-Regular", Menlo, monospace);
}

:root[data-theme="dark"] {
  color-scheme: dark;
}

:root[data-theme="light"] {
  color-scheme: light;
  --bg: var(--orca-background, #f6f8fa);
  --surface: var(--orca-card, #ffffff);
  --raise: var(--orca-muted, #eef2f6);
  --border: var(--orca-border, #d0d7de);
  --fg: var(--orca-foreground, #1f2328);
  --muted: var(--orca-muted-foreground, #59636e);
  --accent: var(--orca-primary, #0969da);
  --accent-fg: var(--orca-primary-foreground, #ffffff);
  --outcome-done: #1a7f37;
  --outcome-refused: #9a6700;
  --outcome-failed: #cf222e;
  --outcome-cancelled: #59636e;
  --outcome-unknown: #8250df;
  --outcome-running: #0969da;
}

@media (prefers-color-scheme: light) {
  :root:not([data-theme="dark"]) {
    --bg: var(--orca-background, #f6f8fa);
    --surface: var(--orca-card, #ffffff);
    --raise: var(--orca-muted, #eef2f6);
    --border: var(--orca-border, #d0d7de);
    --fg: var(--orca-foreground, #1f2328);
    --muted: var(--orca-muted-foreground, #59636e);
    --accent: var(--orca-primary, #0969da);
    --accent-fg: var(--orca-primary-foreground, #ffffff);
    --outcome-done: #1a7f37;
    --outcome-refused: #9a6700;
    --outcome-failed: #cf222e;
    --outcome-cancelled: #59636e;
    --outcome-unknown: #8250df;
    --outcome-running: #0969da;
  }
}

* {
  box-sizing: border-box;
}

html, body {
  margin: 0;
  padding: 0;
  background: var(--bg);
  color: var(--fg);
  font-family: var(--font-sans);
  font-size: 12px;
  line-height: 1.4;
}

#app {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 10px;
}

.header {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding-bottom: 8px;
  border-bottom: 1px solid var(--border);
}

.header-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
}

.title-group {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.title {
  font-size: 13px;
  font-weight: 600;
  white-space: nowrap;
}

.pill {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 1px 6px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 500;
  background: var(--raise);
  color: var(--muted);
  border: 1px solid var(--border);
  white-space: nowrap;
}

.pill.connected {
  color: var(--outcome-done);
  border-color: color-mix(in srgb, var(--outcome-done) 40%, var(--border));
}

.pill.waiting {
  color: var(--outcome-refused);
  border-color: color-mix(in srgb, var(--outcome-refused) 45%, var(--border));
}

.meta {
  color: var(--muted);
  font-size: 11px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.actions {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

button, input, select {
  font: inherit;
  color: inherit;
}

button {
  background: var(--raise);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 4px 8px;
  cursor: pointer;
  font-size: 11px;
  font-weight: 500;
}

button:hover:not(:disabled) {
  border-color: var(--accent);
}

button:disabled {
  opacity: 0.5;
  cursor: default;
}

button.primary {
  background: var(--accent);
  color: var(--accent-fg);
  border-color: var(--accent);
}

button.danger {
  color: var(--outcome-failed);
  border-color: color-mix(in srgb, var(--outcome-failed) 45%, var(--border));
}

button.approve {
  color: var(--outcome-done);
  border-color: color-mix(in srgb, var(--outcome-done) 45%, var(--border));
}

.error-banner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  padding: 6px 8px;
  border-radius: var(--radius);
  background: color-mix(in srgb, var(--outcome-failed) 14%, var(--surface));
  border: 1px solid color-mix(in srgb, var(--outcome-failed) 45%, var(--border));
  color: var(--fg);
  font-size: 11px;
}

.section {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.section-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
}

.section-title {
  font-size: 11px;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--muted);
}

.toggle-group {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 11px;
  color: var(--muted);
}

.toggle-group label {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  cursor: pointer;
}

.card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 8px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.list {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.row {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 8px;
  padding: 6px 8px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
}

.row.clickable {
  cursor: pointer;
  width: 100%;
  text-align: left;
}

.row.clickable:hover {
  border-color: var(--accent);
}

.row.selected {
  background: var(--raise);
  border-color: var(--accent);
}

.row-main {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
  flex: 1;
}

.row-title {
  display: flex;
  align-items: center;
  gap: 6px;
  font-weight: 500;
  min-width: 0;
}

.row-title > span:last-child {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  min-width: 0;
}

.sym {
  font-family: var(--font-mono);
  font-weight: 700;
  flex-shrink: 0;
}

.sym-done { color: var(--outcome-done); }
.sym-refused { color: var(--outcome-refused); }
.sym-failed { color: var(--outcome-failed); }
.sym-cancelled { color: var(--outcome-cancelled); }
.sym-unknown { color: var(--outcome-unknown); }
.sym-running { color: var(--outcome-running); }

.form-row {
  display: flex;
  gap: 4px;
}

input[type="text"], select {
  background: var(--bg);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 5px 7px;
  font-size: 12px;
  min-width: 0;
}

input[type="text"] {
  flex: 1;
}

input[type="text"]:focus, select:focus {
  outline: none;
  border-color: var(--accent);
}

.empty {
  color: var(--muted);
  font-size: 11px;
  padding: 6px 2px;
}

.log {
  margin: 0;
  padding: 6px;
  border-radius: var(--radius);
  background: var(--bg);
  border: 1px solid var(--border);
  font-family: var(--font-mono);
  font-size: 11px;
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 180px;
  overflow-y: auto;
}

.screen-preview {
  width: 100%;
  border-radius: var(--radius);
  border: 1px solid var(--border);
  display: block;
}
`.trim();

const PANEL_CONTROLLER_JS = `
const state = {
  snapshot: null,
  selectedSession: null,
  showAll: false,
  scopeToWorktree: false,
  bindWorktree: true,
  workspaceKind: "auto",
  taskDraft: "",
  messageDraft: "",
  includeScreen: false,
  busy: false,
  prefsLoaded: false,
  error: null,
};

function callWorker(method, params = {}) {
  const orca = window.orca;
  if (orca?.plugin?.request) {
    return orca.plugin.request(method, params);
  }
  if (orca?.host?.call) {
    return orca.host
      .call("plugin.request", { name: method, input: params })
      .then((res) =>
        res && typeof res === "object" && "output" in res ? res.output : res,
      );
  }
  if (orca?.panels?.request) {
    return orca.panels.request(method, params);
  }
  if (orca?.request) {
    return orca.request(method, params);
  }
  return Promise.reject(
    new Error("Orca plugin bridge unavailable. Update Orca to >=1.4.276."),
  );
}

function applyColorScheme(scheme) {
  const mode = String(scheme || "").toLowerCase();
  if (mode.includes("light")) {
    document.documentElement.dataset.theme = "light";
  } else if (mode.includes("dark")) {
    document.documentElement.dataset.theme = "dark";
  }
}

function initTheme() {
  const media = window.matchMedia?.("(prefers-color-scheme: light)");
  applyColorScheme(media?.matches ? "light" : "dark");
  if (media?.addEventListener) {
    media.addEventListener("change", (evt) => {
      applyColorScheme(evt.matches ? "light" : "dark");
    });
  }
  try {
    window.orca?.on?.("theme", (evt) => {
      applyColorScheme(evt?.colorScheme || evt?.theme || evt?.mode);
    });
  } catch {
    // Ignore when running outside Orca frame bridge.
  }
}

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "className") {
      node.className = value;
    } else if (key.startsWith("on") && typeof value === "function") {
      node.addEventListener(key.slice(2).toLowerCase(), value);
    } else if (key === "checked" || key === "disabled" || key === "value" || key === "selected") {
      node[key] = value;
    } else {
      node.setAttribute(key, String(value));
    }
  }
  for (const child of children) {
    if (child === null || child === undefined || child === false) continue;
    node.append(typeof child === "string" ? document.createTextNode(child) : child);
  }
  return node;
}

async function runAction(fn) {
  state.busy = true;
  state.error = null;
  render();
  try {
    await fn();
  } catch (err) {
    state.error = err?.message || String(err);
  } finally {
    state.busy = false;
    render();
  }
}

async function refresh() {
  const snapshot = await callWorker("snapshot", {
    all: state.showAll,
    selectedSession: state.selectedSession,
    includeScreen: state.includeScreen,
  });
  state.snapshot = snapshot;
  if (snapshot?.preferences?.scopeToWorktree !== undefined && !state.prefsLoaded) {
    state.scopeToWorktree = Boolean(snapshot.preferences.scopeToWorktree);
    state.prefsLoaded = true;
  }
}

function render() {
  const root = document.getElementById("app");
  root.replaceChildren();

  const vm = buildViewModel(state.snapshot || {}, {
    selectedSession: state.selectedSession,
    scopeToWorktree: state.scopeToWorktree,
  });

  // Header
  const statusPill = el(
    "span",
    { className: "pill " + (vm.host.connected ? "connected" : "") },
    vm.host.label,
  );
  const titleGroup = el(
    "div",
    { className: "title-group" },
    el("span", { className: "title" }, "The Harness"),
    statusPill,
    vm.identity ? el("span", { className: "pill" }, vm.identity.name) : null,
  );

  const headerActions = el(
    "div",
    { className: "actions" },
    !vm.host.connected
      ? el(
          "button",
          {
            className: "primary",
            disabled: state.busy,
            onClick: () =>
              runAction(async () => {
                await callWorker("startHost", {});
                await refresh();
              }),
          },
          "Start",
        )
      : null,
    el(
      "button",
      {
        disabled: state.busy,
        onClick: () => runAction(() => refresh()),
      },
      "Refresh",
    ),
    el(
      "button",
      {
        disabled: state.busy,
        onClick: () => runAction(() => callWorker("openTuiInTerminal", {})),
      },
      "TUI",
    ),
    el(
      "button",
      {
        disabled: state.busy,
        onClick: () => runAction(() => callWorker("openDesktopApp", {})),
      },
      "App",
    ),
  );

  const metaParts = [vm.host.meta];
  if (vm.host.version) metaParts.push("v" + vm.host.version);
  if (vm.workspace?.label) metaParts.push(vm.workspace.label);

  root.append(
    el(
      "header",
      { className: "header" },
      el("div", { className: "header-row" }, titleGroup),
      el("div", { className: "meta" }, metaParts.filter(Boolean).join(" · ")),
      headerActions,
    ),
  );

  if (state.error) {
    root.append(
      el(
        "div",
        { className: "error-banner", role: "alert" },
        el("span", {}, state.error),
        el(
          "button",
          {
            onClick: () => {
              state.error = null;
              render();
            },
          },
          "Dismiss",
        ),
      ),
    );
  }

  // Approvals (human-only L4 gate)
  if (vm.counts.approvals > 0) {
    const approvalList = el(
      "div",
      { className: "list" },
      ...vm.approvals.map((item) =>
        el(
          "div",
          { className: "row" },
          el(
            "div",
            { className: "row-main" },
            el(
              "div",
              { className: "row-title" },
              el("span", { className: "sym sym-refused" }, "⊘"),
              el("span", {}, item.title),
            ),
            el("div", { className: "meta" }, item.detail),
          ),
          el(
            "div",
            { className: "actions" },
            el(
              "button",
              {
                className: "approve",
                disabled: state.busy,
                onClick: () =>
                  runAction(async () => {
                    if (item.kind === "session") {
                      await callWorker("approveSession", {
                        id: item.id,
                        agent: item.agent,
                        accept: true,
                        remember: "once",
                        requestId: item.requestId,
                      });
                    } else {
                      await callWorker("approveAgentRequest", {
                        id: item.id,
                        identity: item.identity,
                        accept: true,
                        scope: "once",
                      });
                    }
                    await refresh();
                  }),
              },
              "Approve once",
            ),
            el(
              "button",
              {
                className: "danger",
                disabled: state.busy,
                onClick: () =>
                  runAction(async () => {
                    if (item.kind === "session") {
                      await callWorker("approveSession", {
                        id: item.id,
                        agent: item.agent,
                        accept: false,
                        reason: "Rejected in Orca",
                        requestId: item.requestId,
                      });
                    } else {
                      await callWorker("approveAgentRequest", {
                        id: item.id,
                        identity: item.identity,
                        accept: false,
                        reason: "Rejected in Orca",
                      });
                    }
                    await refresh();
                  }),
              },
              "Reject",
            ),
          ),
        ),
      ),
    );

    root.append(
      el(
        "section",
        { className: "section" },
        el(
          "div",
          { className: "section-header" },
          el(
            "span",
            { className: "section-title" },
            "Approvals (" + vm.counts.approvals + ")",
          ),
        ),
        approvalList,
      ),
    );
  }

  // New Task form (when host is connected)
  if (vm.host.connected) {
    const taskInput = el("input", {
      type: "text",
      value: state.taskDraft,
      placeholder: "New task",
      onInput: (e) => {
        state.taskDraft = e.target.value;
      },
    });
    const workspaceSelect = el(
      "select",
      {
        value: state.workspaceKind,
        onChange: (e) => {
          state.workspaceKind = e.target.value;
        },
      },
      ...WORKSPACE_KINDS.map((kind) =>
        el("option", { value: kind, selected: kind === state.workspaceKind }, kind),
      ),
    );

    const taskForm = el(
      "form",
      {
        className: "card",
        onSubmit: (e) => {
          e.preventDefault();
          const text = state.taskDraft.trim();
          if (!text) return;
          runAction(async () => {
            const created = await callWorker("startTask", {
              text,
              workspace: state.workspaceKind,
              folder:
                state.bindWorktree && vm.workspace?.path
                  ? vm.workspace.path
                  : null,
            });
            state.taskDraft = "";
            if (created?.session || created?.run) {
              state.selectedSession = created.session || created.run;
            }
            await refresh();
          });
        },
      },
      el("div", { className: "form-row" }, taskInput, el("button", { className: "primary", type: "submit", disabled: state.busy }, "Run")),
      el(
        "div",
        { className: "header-row" },
        workspaceSelect,
        vm.workspace?.path
          ? el(
              "label",
              { className: "toggle-group" },
              el("input", {
                type: "checkbox",
                checked: state.bindWorktree,
                onChange: (e) => {
                  state.bindWorktree = e.target.checked;
                },
              }),
              "Bind worktree",
            )
          : null,
      ),
    );

    root.append(
      el(
        "section",
        { className: "section" },
        el(
          "div",
          { className: "section-header" },
          el("span", { className: "section-title" }, "New Task"),
        ),
        taskForm,
      ),
    );
  }

  // Sessions list
  const sessionToggles = el(
    "div",
    { className: "toggle-group" },
    vm.workspace
      ? el(
          "label",
          {},
          el("input", {
            type: "checkbox",
            checked: state.scopeToWorktree,
            onChange: (e) => {
              state.scopeToWorktree = e.target.checked;
              runAction(async () => {
                await callWorker("setPreferences", {
                  scopeToWorktree: state.scopeToWorktree,
                });
                await refresh();
              });
            },
          }),
          "Worktree",
        )
      : null,
    el(
      "label",
      {},
      el("input", {
        type: "checkbox",
        checked: state.showAll,
        onChange: (e) => {
          state.showAll = e.target.checked;
          runAction(() => refresh());
        },
      }),
      "All",
    ),
  );

  const sessionsBody =
    vm.sessions.length === 0
      ? el("div", { className: "empty" }, vm.emptyLabels.sessions)
      : el(
          "div",
          { className: "list" },
          ...vm.sessions.map((session) =>
            el(
              "button",
              {
                type: "button",
                className: "row clickable" + (session.selected ? " selected" : ""),
                onClick: () => {
                  state.selectedSession =
                    state.selectedSession === session.id ? null : session.id;
                  state.includeScreen = false;
                  runAction(() => refresh());
                },
              },
              el(
                "div",
                { className: "row-main" },
                el(
                  "div",
                  { className: "row-title" },
                  el(
                    "span",
                    { className: "sym sym-" + session.outcome.token },
                    session.outcome.symbol,
                  ),
                  el("span", {}, session.title),
                ),
                el("div", { className: "meta" }, session.secondLine),
              ),
            ),
          ),
        );

  root.append(
    el(
      "section",
      { className: "section" },
      el(
        "div",
        { className: "section-header" },
        el(
          "span",
          { className: "section-title" },
          "Sessions (" + vm.counts.sessions + ")",
        ),
        sessionToggles,
      ),
      sessionsBody,
    ),
  );

  // Selected session detail
  if (vm.selected) {
    const sel = vm.selected;
    const detailActions = el(
      "div",
      { className: "actions" },
      el(
        "button",
        {
          disabled: state.busy,
          onClick: () => {
            state.includeScreen = true;
            runAction(() => refresh());
          },
        },
        "Screen",
      ),
      sel.pendingApproval
        ? el(
            "button",
            {
              className: "approve",
              disabled: state.busy,
              onClick: () =>
                runAction(async () => {
                  await callWorker("approveSession", {
                    id: sel.pendingApproval.id,
                    agent: sel.pendingApproval.agent,
                    accept: true,
                    remember: "once",
                    requestId: sel.pendingApproval.requestId,
                  });
                  await refresh();
                }),
            },
            "Approve once",
          )
        : null,
      sel.pendingApproval
        ? el(
            "button",
            {
              className: "danger",
              disabled: state.busy,
              onClick: () =>
                runAction(async () => {
                  await callWorker("approveSession", {
                    id: sel.pendingApproval.id,
                    agent: sel.pendingApproval.agent,
                    accept: false,
                    reason: "Rejected in Orca",
                    requestId: sel.pendingApproval.requestId,
                  });
                  await refresh();
                }),
            },
            "Reject",
          )
        : null,
      sel.live
        ? el(
            "button",
            {
              className: "danger",
              disabled: state.busy,
              onClick: () =>
                runAction(async () => {
                  await callWorker("stopSession", { id: sel.id });
                  await refresh();
                }),
            },
            "Stop",
          )
        : null,
    );

    const msgInput = el("input", {
      type: "text",
      value: state.messageDraft,
      placeholder: "Send message",
      onInput: (e) => {
        state.messageDraft = e.target.value;
      },
    });

    const msgForm = sel.live
      ? el(
          "form",
          {
            className: "form-row",
            onSubmit: (e) => {
              e.preventDefault();
              const text = state.messageDraft.trim();
              if (!text) return;
              runAction(async () => {
                await callWorker("sendMessage", { run: sel.run, text });
                state.messageDraft = "";
                await refresh();
              });
            },
          },
          msgInput,
          el("button", { type: "submit", disabled: state.busy }, "Send"),
        )
      : null;

    const screenNode = sel.screen?.dataUrl
      ? el("img", {
          className: "screen-preview",
          src: sel.screen.dataUrl,
          alt: "Session screen",
          onError: (e) => {
            e.target.replaceWith(el("div", { className: "meta" }, "Screen preview blocked by frame policy."));
          },
        })
      : null;

    root.append(
      el(
        "section",
        { className: "section" },
        el(
          "div",
          { className: "section-header" },
          el("span", { className: "section-title" }, sel.title),
          el("span", { className: "pill" }, sel.outcome.symbol + " " + sel.outcome.label),
        ),
        el(
          "div",
          { className: "card" },
          detailActions,
          sel.error ? el("div", { className: "meta" }, sel.error) : null,
          screenNode,
          el(
            "pre",
            { className: "log" },
            sel.lines.length ? sel.lines.join("\\n") : vm.emptyLabels.progress,
          ),
          msgForm,
        ),
      ),
    );
  }
}

async function boot() {
  initTheme();
  render();
  await runAction(() => refresh());
}

void boot();
`.trim();

export async function generatePanelHtml() {
  const modelSource = await readFile(MODEL_PATH, "utf8");
  const inlinedModel = modelSource.replace(/^export\s+/gm, "").trim();
  return `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>The Harness</title>
<style>
${PANEL_CSS}
</style>
</head>
<body>
<main id="app"></main>
<script type="module">
// Generated from src/panel-model.mjs via scripts/build-panel.mjs
${inlinedModel}

${PANEL_CONTROLLER_JS}
</script>
</body>
</html>
`;
}

async function main() {
  const checkOnly = process.argv.includes("--check");
  const expected = await generatePanelHtml();

  if (checkOnly) {
    let actual = null;
    try {
      actual = await readFile(OUTPUT_PATH, "utf8");
    } catch {
      console.error('panel.html is missing. Run "npm run build" to generate it.');
      process.exit(1);
    }
    if (actual !== expected) {
      console.error('panel.html is out of date. Run "npm run build" to regenerate it.');
      process.exit(1);
    }
    console.log("panel.html is up to date.");
    return;
  }

  await writeFile(OUTPUT_PATH, expected, "utf8");
  console.log("Generated panel.html.");
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch((err) => {
    console.error(err);
    process.exit(1);
  });
}
