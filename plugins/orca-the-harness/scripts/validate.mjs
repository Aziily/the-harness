import { readFile, stat } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const DEFAULT_ROOT = path.resolve(__dirname, "..");

const SEMVER_RE = /^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$/;
const PLUGIN_ID_RE = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;
const ENGINES_ORCA_RE = /^>=\d+\.\d+\.\d+$/;
const SECRET_PATTERNS = [
  /sk-[A-Za-z0-9]{16,}/,
  /ghp_[A-Za-z0-9]{20,}/,
  /X-Session-API-Key/i,
  /Bearer\s+[A-Za-z0-9._-]{16,}/i,
];

async function pathExists(target) {
  try {
    await stat(target);
    return true;
  } catch {
    return false;
  }
}

export async function validatePlugin(rootDir = DEFAULT_ROOT) {
  const errors = [];
  const manifestPath = path.join(rootDir, "orca-plugin.json");

  let rawManifest;
  try {
    rawManifest = await readFile(manifestPath, "utf8");
  } catch {
    return { ok: false, errors: ["Missing orca-plugin.json at plugin root."] };
  }

  for (const pattern of SECRET_PATTERNS) {
    if (pattern.test(rawManifest)) {
      errors.push(`orca-plugin.json matched forbidden secret pattern: ${pattern}`);
    }
  }

  let manifest;
  try {
    manifest = JSON.parse(rawManifest);
  } catch (err) {
    return {
      ok: false,
      errors: [`orca-plugin.json is not valid JSON: ${err.message}`],
    };
  }

  if (manifest.manifestVersion !== 2) {
    errors.push(`manifestVersion must be 2 (got ${manifest.manifestVersion}).`);
  }
  if (manifest.execution !== "trusted-worker") {
    errors.push(`execution must be "trusted-worker" (got ${manifest.execution}).`);
  }
  if (manifest.pluginApi !== 1) {
    errors.push(`pluginApi must be 1 (got ${manifest.pluginApi}).`);
  }
  if ("publisher" in manifest) {
    errors.push('Deprecated field "publisher" must not be present in v2 manifest.');
  }
  if (typeof manifest.id !== "string" || !PLUGIN_ID_RE.test(manifest.id)) {
    errors.push(`Invalid plugin id: ${manifest.id}`);
  }
  if (typeof manifest.name !== "string" || !manifest.name.trim()) {
    errors.push("Manifest name is required.");
  }
  if (typeof manifest.version !== "string" || !SEMVER_RE.test(manifest.version)) {
    errors.push(`Manifest version must be valid semver (got ${manifest.version}).`);
  }
  if (typeof manifest.license !== "string" || !manifest.license.trim()) {
    errors.push("Manifest license is required.");
  }
  if (
    !manifest.engines ||
    typeof manifest.engines.orca !== "string" ||
    !ENGINES_ORCA_RE.test(manifest.engines.orca)
  ) {
    errors.push("Manifest engines.orca must match >=x.y.z.");
  }

  if (typeof manifest.main !== "string" || !manifest.main.trim()) {
    errors.push("Manifest main entry point is required for trusted-worker.");
  } else {
    const mainPath = path.join(rootDir, manifest.main);
    if (!(await pathExists(mainPath))) {
      errors.push(`Manifest main file does not exist: ${manifest.main}`);
    }
  }

  if (!Array.isArray(manifest.capabilities)) {
    errors.push("Manifest capabilities must be an array.");
  } else {
    for (const cap of manifest.capabilities) {
      if (!cap || typeof cap !== "object" || typeof cap.kind !== "string" || !cap.kind.trim()) {
        errors.push(`Each capability must be an object with a non-empty "kind" string: ${JSON.stringify(cap)}`);
      }
    }
  }

  const contributes = manifest.contributes || {};
  if (Array.isArray(contributes.panels)) {
    for (const panel of contributes.panels) {
      if (!panel?.id || !panel?.title || !panel?.entry) {
        errors.push(`Panel contribution missing id/title/entry: ${JSON.stringify(panel)}`);
        continue;
      }
      const entryPath = path.join(rootDir, panel.entry);
      if (!(await pathExists(entryPath))) {
        errors.push(`Panel entry file does not exist: ${panel.entry}`);
      } else if (panel.ui === "html") {
        const html = await readFile(entryPath, "utf8");
        if (/<script\b[^>]*\bsrc\s*=/i.test(html)) {
          errors.push(`${panel.entry} must not load external <script src=...>.`);
        }
        if (/<link\b[^>]*\bhref\s*=/i.test(html)) {
          errors.push(`${panel.entry} must not load external <link href=...>.`);
        }
        if (/https?:\/\//i.test(html)) {
          errors.push(`${panel.entry} must not contain external http(s):// URLs under strict CSP.`);
        }
      }
    }
  }

  if (Array.isArray(contributes.mcpServers)) {
    for (const server of contributes.mcpServers) {
      if (!server?.name || (!server.command && !server.url)) {
        errors.push(`Invalid mcpServers entry: ${JSON.stringify(server)}`);
      }
    }
  }

  if (
    contributes.skills !== undefined &&
    (!Array.isArray(contributes.skills) || contributes.skills.length > 0)
  ) {
    errors.push("contributes.skills is reserved in Orca v2 and must be omitted or empty.");
  }

  return { ok: errors.length === 0, errors, manifest };
}

async function main() {
  const result = await validatePlugin(DEFAULT_ROOT);
  if (!result.ok) {
    for (const err of result.errors) {
      console.error(`ERROR: ${err}`);
    }
    process.exit(1);
  }
  console.log(
    `orca-plugin.json v2 validation passed (${result.manifest.id}@${result.manifest.version}).`,
  );
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch((err) => {
    console.error(err);
    process.exit(1);
  });
}
