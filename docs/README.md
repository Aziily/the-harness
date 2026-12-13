# Documentation site

The documentation at `https://harness.lmms-lab.com/docs/` is built with Astro
Starlight. It uses a reading version of the archive design: the homepage's deep-sea navy,
mist-white and cyan/magenta colours, solid backgrounds, the lab fonts (Space Grotesk, Inter, JetBrains Mono) and flat code surfaces,
with no animated background or neon shadows. The page-wide cathode-ray glass from
`archive.css` is the one effect it shares with the homepage. Both languages share this theme.

## Layout

| Path | Purpose |
| --- | --- |
| `docs/src/content/docs/` | Pages. `index.mdx` is the Introduction; a page that uses a component is `.mdx`, the rest Markdown. The site's home page is not a Starlight page (see below). |
| `docs/src/content/docs/zh-cn/` | The Chinese pages, at the same paths, served under `/docs/zh-cn/`. All Chinese pages, including reference translations and the changelog, are maintained directly as Markdown or MDX and committed to Git. Tests require full Chinese coverage. `docs/TRANSLATING.md` has the rules and the term table. |
| `docs/src/content/docs/reference/` | Benches, worker protocol and traces are written by hand; the CLI, configuration keys, skills, services, the agent, configs, embodiments, the environment and the Python API are generated before every build by `scripts/gen_docs_reference.py --write`, and git ignores them. |
| `docs/src/sidebar.json` | The navigation, with the Chinese group labels under `translations`. Keep every page in it, every entry valid, and every Chinese page paired with an English one. |
| `design/site-preview/web/figures/` | The layer stack drawn on the Hairline engine (`hairline-kernel.js`, vendored under its MIT license, `HAIRLINE-LICENSE`). The project page and `HarnessFigure` on the concepts page use these same files; `docs/src/figures/harness.d.ts` holds its types. |
| `docs/src/scripts/figures.ts` | Draws the figure into `[data-figure="harness"]` elements as they approach the viewport. |
| `docs/src/styles/theme.css` | The reading version of the archive design. |
| `docs/src/components/` | Starlight overrides (the header, which is the lab banner; the sidebar's product name; search; footer; theme), `HarnessFigure`, `DemoFigure` (a drawn stand-in where a demo recording will go), and `Diagram` with the two diagrams (`ProcessesDiagram`, `EpisodeDiagram`): static SVG that follows the page theme. |
| `docs/src/integrations/snippets.ts` | A line `--8<-- "path"` inside a code block becomes that repository file. |
| `docs/src/integrations/inline-csp-hashes.ts` | Adds hashes of Starlight's inline scripts to each page's CSP. |
| `docs/vercel.json` | Redirects of moved pages, security and cache headers, and trailing slashes for the Vercel project `harness-site`, which serves the whole `harness.lmms-lab.com` host. `build` copies it to `dist/`, with the docs 404 page as the site's `404.html`. |
| `docs/tools/site.ts` | The whole site with versioned documentation (`deno task site`, see below). |
| `docs/site/` | The version menu (`versions.js`, `versions.css`) that `site.ts` adds to every documentation page. |
| `docs/tools/bundle.ts` | Size budgets for `dist/docs`: 64 KiB gzip JS, 24 KiB gzip CSS and 256 KiB of fonts across the build; per-page HTML limits of 32 KiB gzip for guides, 64 KiB for references and 128 KiB for release history. |
| `docs/tools/registry.ts` | The package registry: validates a worktree of the repository's `registry` branch (`index.json` schema 1, every listed file present, every archive's size and sha256), copies it to `dist/registry/`, and writes the package pages to `dist/packages/` (English) and `dist/packages/zh-cn/` (Chinese) with their stylesheet `packages.css`. Package READMEs and changelogs are rendered by Sätteri with raw HTML shown as text. |

## Dependencies

The public repository runs selected Python, package and terminal checks in GitHub Actions. Local validation of affected contracts remains the PR requirement. Follow
[the testing guide](TESTING.md) before opening or updating a PR. Use Deno 2.9.x.

This directory has its own `deno.json` and `deno.lock`; nothing here enters a Python
environment. Deno has no `package.json` for Astro to crawl, so
`astro.config.mts` lists the integrations Vite must bundle. Markdown goes through
Sätteri, Astro's native processor, so plugins are Sätteri mdast plugins, not remark
plugins. The build also needs Python 3.11 (standard library only) for the reference pages.

## Homepage and shared theme

`design/site-preview/web/` contains the homepage. `tools/homepage.ts` copies its active
assets to `dist/` after Astro builds `/docs/`, and writes the same page with
`<html lang="zh-CN">` to `/zh-cn/`; `app.js` holds both languages' strings and picks them
from the path. `archive.css`, `archive-banner.js`, the fonts in `archive-fonts/` and the banner logo are copies from the monorepo's `docs/brand/archive-design`; update them with its `sync_archive.py` (in the tools/website folder, outside the public export). Studies, anatomy experiments and preview artifacts are excluded. The
figures marked `data-demo` are drawn stand-ins for demo recordings.

The documentation's header is that same banner, not a Starlight header: `src/components/Header.astro`
renders `archive-banner.js` at build time and adds search to its right-hand group, and
`src/styles/theme.css` sets `--sl-nav-height` to the banner's height so the sidebar and contents
start below it. The banner's markup and styles stay the shared ones; change them in
`docs/brand/archive-design`. The monorepo's `tools/website/check_design_standard.py` (outside the
public export) fails when this header stops being the banner or a stylesheet here starts a font
list with anything but the lab's fonts. On phones the banner's menu tile opens the documentation sidebar
instead of the lab's links. The banner's files are served from the site root, which `tools/homepage.ts`
fills after the build, so `astro dev` shows the header without its styles; check it in `dist/`.

The homepage and Starlight use the same `starlight-theme` preference, with one-time
migration of legacy homepage choices. A saved choice wins over an old preview URL.
Both surfaces refresh their theme on history restoration and cross-tab changes.

## Local workflow

Run from this directory:

```sh
deno install --frozen
deno task dev            # http://localhost:4321/docs/
deno task check
deno task test:bundle    # size-budget regression tests
deno task build          # main's documentation at dist/docs, the homepage and dist/vercel.json
deno task site           # the same with every release's documentation (below)
deno task check:bundle
deno task registry       # dist/registry and the pages under dist/packages
deno task preview:local  # local static pages and assets, no account required
deno task preview        # Vercel redirect/header checks (project access required)
```

`deno task check:bundle` reports every oversized page with its path and limit.
Reference pages and release history have separate caps because their complete content
is longer than ordinary guides: the 0.90.0 build's largest API page is about 35 KiB
gzip, and its largest changelog is about 90 KiB. Guides retain the 32 KiB limit.
These are transfer-size checks; they do not measure page-load timing.

`deno task registry [REGISTRY_DIR]` is optional for documentation contributors. It runs after `build` and accepts a local registry export containing `index.json` and every referenced archive, README and changelog. The directory defaults to `HARNESS_REGISTRY_DIR`, then `../../registry`; no private Git checkout is needed for the documentation build or local preview. The public registry is served at `https://harness.lmms-lab.com/registry/`.

The site accepts only packages present under this checkout's `packages/` and validates paths, sizes and checksums. Without an export it writes an empty package index; deployment tasks pass `--require` and need a complete export supplied by the maintainer.

For a fully local preview without a Vercel account, run `deno task preview:local`. It serves the generated pages and root assets; it does not emulate Vercel redirects or headers. Production redirect/header checks and deployment remain maintainer workflows.

`deno task preview` serves the build at `http://localhost:8787/docs/`. The Content
Security Policy applies only to builds; check the browser console on a build, not `dev`.

## Versions

`deno task site` builds what is deployed. Every release tag `vX.Y.Z` is built from its own
tree (its pages, and reference pages generated from its own code) in a worktree under
`.versions/`:

| Path | Version |
| --- | --- |
| `/docs/` | the newest release: what `pip install the-harness` installs |
| `/docs/dev/` | `main`, unreleased |
| `/docs/X.Y.Z/` | each older release |

A repository with no release tag builds `main` at `/docs/` only. The homepage, the banner, the
site's social links, the theme provider and the version menu come from the current tree for every version. Trees from before
`HARNESS_DOCS_BASE` get their base written into their `astro.config.mts`; in a version below
`/docs/X/`, links written as `/docs/...` are rewritten to stay in that version (script bodies
are not touched, so their CSP hashes hold). The menu sits under the product name in the
sidebar; it reads `/docs/versions.json` and opens the same page in the chosen version, or
that version's start page when the page does not exist there. Versions other than the
newest release carry `noindex`. A release needs nothing here: pushing its tag is enough, and
the next deployment lists it.

## Deployment

Production is the Vercel project `harness-site` in the team `luodians-projects`, with
`harness.lmms-lab.com` as its domain (a DNS-only CNAME to `cname.vercel-dns.com` on the
Cloudflare `lmms-lab.com` zone, like `www`). The project has no Git connection and no
build: the deploy uploads the local `dist/` as it is. That holds the documentation under
`/docs/` (every version), the homepage at `/` and `/zh-cn/`, the package pages under
`/packages/` and the package registry under `/registry/` (what `harness install` reads).
`build` removes the registry and the package pages of an earlier build, and the deploy
tasks run the registry step themselves, from `$HARNESS_REGISTRY_DIR`, before they upload:
every deployment carries the registry as that checkout has it now, never the copy an
earlier build left in `dist/`. Deploy with the tasks; uploading `dist/` by hand skips that.
The deploy runs as the Vercel CLI user, who must be a member of the team (`VERCEL_TOKEN`,
or `vercel whoami`); the team and project IDs are in the `deno.json` tasks.

The workflow `.github/workflows/docs.yml` runs `deno task deploy` on its own: after the
release workflow has published a version, when the `registry` branch moves (a package was
published and pushed), and by hand from the Actions tab (production or preview). It builds
from the default branch with the `registry` branch checked out next to it, uses the
repository secret `VERCEL_TOKEN`, and then checks that `/docs/` serves the newest release and
that `/registry/index.json` is the one it built. The commands below are for a deployment by
hand.

From this directory, with `HARNESS_REGISTRY_DIR` naming the registry checkout:

```sh
deno task deploy           # site, then registry --require, then a production deployment
deno task deploy:preview   # the same as a preview deployment
deno task deploy:status
deno task deploy:rollback
```

`registry --require` stops the deployment when there is no registry, so a deployment always
carries it. Deploy from a clean checkout with LF line endings (`core.autocrlf=false`).

After a deployment, `/` and `/zh-cn/` should return the homepage, pages under `/docs/`
and `/packages/` should return 200 with the security headers from `vercel.json`, a moved
page such as `/docs/home/` should redirect, an unknown path should return the docs 404
page with status 404, `/docs/versions.json` should list every release, and
`/registry/index.json` should match the registry branch, with a five-minute cache while
the archives are cached as immutable.

Until 2026-11-08 the site was the Cloudflare Worker `harness-docs`; it still exists on
the account without a domain.

## Add a community language

Add a key such as `ja: { label: "日本語", lang: "ja" }` to `locales` in
`src/locales.ts`, which supplies the Starlight configuration. Use a lowercase
URL prefix that is not an English section or a version name. Copy
`src/content/docs/getting-started/quickstart.md` to
`src/content/docs/ja/getting-started/quickstart.md` and translate the title
and body. Keep the filename and directory structure. The Desktop App guide
(`getting-started/desktop-app.md`) is another useful starting point.

Starlight supplies English for missing community pages. Do not copy English
placeholders. English and Simplified Chinese must still match after reference
generation. Run `deno task reference`, `deno test tools/locales.test.ts` and
`deno task check`. Build and preview both a translated and an untranslated
page in light and dark themes. The standalone homepage and package catalog
retain their own English and Chinese content.
