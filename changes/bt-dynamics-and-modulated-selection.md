---
agent: minor
---
Add two-timescale cognitive dynamics (`tree/dynamics.py` persisted outside Git in `<identity>/tree-dynamics.json`), optional `selection: "ordered" | "modulated"` on soft Behavior Tree selectors (blocked on `hard` selectors by the Invariant Gate), the zero-LLM `body` posture leaf primitive emitting `TickResult.body_frame`, value-bucketed `_SignalIndex` child dispatch, and exact Rolle-bracketed `Tree.next_flip_time()`.
<!-- zh -->
新增双时间尺度认知动力学模块（`tree/dynamics.py`，运行态独立持久化于 `<identity>/tree-dynamics.json` 保持 Git 工作区干净）、软行为树选择器的 `selection: "ordered" | "modulated"` 调制选择模式（硬不变式选择器由不变量守卫禁止调制）、产出 `TickResult.body_frame` 的零模型调用 `body` 姿态原语、按信号属性分桶的 `_SignalIndex` 派发索引，以及基于 Rolle 极值分段求根的精确 `Tree.next_flip_time()` 翻转时钟。
