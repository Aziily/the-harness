# Community language catalogs

A file here is one community language of the desktop page: `<code>.json`, where `<code>` is a
BCP 47 language code (`ja`, `ko`, `es`, `pt-BR`). English and Simplified Chinese are not files:
the page writes those two into its own calls (`tt(zh, en)`), so they never fall back.

The catalog is keyed by the **English string** the page shows, so a translator copies an entry
only when the wording matters:

```json
{
  "Save": "保存",
  "Cancel": "キャンセル"
}
```

- A key the catalog does not have is read in English, so a partial catalog is a valid start.
- Values are strings; empty values are refused by the page's test
  (`node --test packages/app/ui/static/js/locales.test.mjs`).
- `general.language` takes the code as its value in Settings, or `harness config set
  general.language ja`.
- Strings the page builds with numbers (`formatDuration`) pass through `tt(zh, en)` with both
  forms already written, so they need no catalog entry.

Translation quality is the contributor's: a maintainer merges the file, and a native speaker's
review in the pull request is welcome but not a merge condition.
