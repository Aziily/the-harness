---
core: patch
---
Stop silently downgrading `reasoning_effort="max"` to `"high"` on direct DeepSeek (`api.deepseek.com`) endpoints, and expose `"max"` in DeepSeek's `effort_levels()`.
<!-- zh -->
直连 DeepSeek（`api.deepseek.com`）时，不再把 `reasoning_effort="max"` 悄悄降为 `"high"`；DeepSeek 的 `effort_levels()` 也提供 `"max"`。
