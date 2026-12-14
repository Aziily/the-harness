import assert from "node:assert/strict";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { generatePanelHtml } from "../scripts/build-panel.mjs";
import { validatePlugin } from "../scripts/validate.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, "..");

test("orca-plugin.json v2 passes manifest and CSP validation", async () => {
  const result = await validatePlugin(ROOT);
  assert.deepEqual(result.errors, []);
  assert.equal(result.ok, true);
  assert.equal(result.manifest.manifestVersion, 2);
  assert.equal(result.manifest.execution, "trusted-worker");
  assert.equal(result.manifest.pluginApi, 1);
  assert.equal(result.manifest.main, "src/worker.mjs");
  assert.equal(
    result.manifest.repository,
    "https://github.com/EvolvingLMMs-Lab/the-harness",
  );
  assert.deepEqual(
    result.manifest.capabilities.map((c) => c.kind),
    ["workspace:read", "terminal:send", "notifications:show", "storage:own"],
  );
  assert.deepEqual(result.manifest.contributes.mcpServers, [
    { name: "harness", command: "harness", args: ["mcp"] },
  ]);
  assert.equal(result.manifest.contributes.skills, undefined);
});

test("validatePlugin rejects non-empty contributes.skills reserved by Orca v2", async () => {
  const tmpDir = await mkdtemp(path.join(os.tmpdir(), "orca-harness-manifest-"));
  try {
    const manifest = JSON.parse(
      await readFile(path.join(ROOT, "orca-plugin.json"), "utf8"),
    );
    manifest.contributes.skills = [{ path: "skills", providers: ["codex"] }];
    await writeFile(
      path.join(tmpDir, "orca-plugin.json"),
      JSON.stringify(manifest, null, 2),
      "utf8",
    );
    const result = await validatePlugin(tmpDir);
    assert.equal(result.ok, false);
    assert.ok(
      result.errors.some((err) => err.includes("contributes.skills")),
      `Expected contributes.skills error, got: ${result.errors.join("; ")}`,
    );
  } finally {
    await rm(tmpDir, { recursive: true, force: true });
  }
});

test("panel.html matches scripts/build-panel.mjs generated output", async () => {
  const expected = await generatePanelHtml();
  const actual = await readFile(path.join(ROOT, "panel.html"), "utf8");
  assert.equal(actual, expected);
  assert.match(actual, /--orca-background/);
  assert.match(actual, /on\?\.\("theme"/);
  assert.doesNotMatch(actual, /appearance\.read/);
});
