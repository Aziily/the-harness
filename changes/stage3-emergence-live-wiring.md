---
agent: patch
---
Seat one-shot absorption leaves produced by `settle_due_wakes` ahead of the triggering wake branch inside ordered selectors (and honor an explicit `before` slot when given), so newly absorbed zero-model leaves are never shadowed behind the wake branch they replace.
<!-- zh -->
将 `settle_due_wakes` 结算吸收生成的零模型叶置于有序选择器中原触发唤醒分支之前（同时支持显式 `before` 槽位），避免新吸收的零模型叶被原唤醒分支遮蔽。
