---
core: minor
app: minor
---
The page reads a community language's catalog (`packages/app/ui/static/locales/<code>.json`) keyed by the English string, falling back to English for what it lacks. Settings keeps the Language dropdown, which now lists shipped community languages such as `ja`; the terminal falls back to English for them instead of the OS locale. English and Chinese keep the strings their call sites already hold, so no call site changes and a partial catalog works.
<!-- zh -->
页面按英文原文读取社区语言字典（`packages/app/ui/static/locales/<code>.json`），缺的词回落到英文。设置里的语言仍是下拉框，新增已随包提供的社区语言（如 `ja`）；终端对这些语言回落英文，不再跟随系统语言。中英文仍用调用处已写好的原文，调用处一行没改，部分翻译的字典也能用。
