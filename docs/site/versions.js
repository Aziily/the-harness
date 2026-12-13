// The version menu at the top of the documentation sidebar: which version of the
// documentation this page is, and the same page in another version. tools/site.ts adds this
// script to every page of every version and writes /docs/versions.json beside it.

const chinese = document.documentElement.lang.toLowerCase().startsWith("zh");
const words = chinese
  ? { version: "版本", latest: "最新发布", dev: "main（未发布）" }
  : { version: "Version", latest: "latest release", dev: "main (unreleased)" };

async function mount() {
  const response = await fetch("/docs/versions.json").catch(() => null);
  if (!response?.ok) return;
  const { versions, prefixes = [] } = await response.json();
  // Vercel serves a version's start page without its trailing slash (/docs/0.81.0 looks
  // like a file name), so the path is compared with one.
  const here = location.pathname.endsWith("/") ? location.pathname : location.pathname + "/";
  const current = versions.filter((entry) => here.startsWith(entry.path)).sort((a, b) => b.path.length - a.path.length)[0];
  if (!current) return;
  const rest = here.slice(current.path.length);

  const label = document.createElement("label");
  label.className = "docs-version";
  const name = document.createElement("span");
  name.textContent = words.version;
  const select = document.createElement("select");
  for (const entry of versions) {
    const option = document.createElement("option");
    option.value = entry.path;
    option.textContent = entry.id === "dev" ? words.dev : entry.latest ? `${entry.id} · ${words.latest}` : entry.id;
    option.selected = entry === current;
    select.append(option);
  }
  // The same page in the chosen version, or that version's start page (in this language)
  // when the page is not there.
  select.addEventListener("change", async () => {
    const version = versions.find((entry) => entry.path === select.value);
    if (!version) return;
    const target = version.path + rest;
    const found = await fetch(target, { method: "HEAD" }).then((reply) => reply.ok, () => false);
    if (found) {
      location.href = target;
      return;
    }
    const prefix = rest.split("/")[0];
    const home = version.path + prefix + "/";
    const localized = prefixes.includes(prefix) &&
      await fetch(home, { method: "HEAD" }).then((reply) => reply.ok, () => false);
    location.href = localized ? home : version.path;
  });
  label.append(name, select);

  const anchor = document.querySelector(".docs-home");
  if (anchor) anchor.after(label);
  else document.querySelector(".sidebar-content, nav.sidebar")?.prepend(label);
}

mount();
