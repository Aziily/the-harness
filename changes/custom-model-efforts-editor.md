---
core: patch
app: patch
---
### Add compact `efforts` editor for custom models in Settings (#826 Phase 2)

- Add a compact **Efforts** (`思考强度`) dialog in **Settings › Models & Providers** for `custom` provider entries so users can toggle standard reasoning effort presets or add custom provider effort IDs (or clear them to `[]`) via `POST /api/app/models` (`action: "save"`).
- Export pure effort-list helpers (`STANDARD_EFFORTS`, `splitCustomEfforts`, `parseEffortsInput`, `buildEffortSavePayload`) in `packages/app/ui/static/js/models.js` with Node unit tests.
- Prune stale `effort_default` values in `harness.model_list.entry()` when the saved `efforts` list no longer contains that default.
