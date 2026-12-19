---
agent: minor
---
Add mediated canonical-motif self-wake novelty protection (`safety/novelty.py` persisted outside Git in `<identity>/novelty-state.json` and registered for deterministic self-healing), observed-seq watermark skipping and same-room batch coalescing for stale queued deliveries, strictly convex unreciprocated autonomous outreach cooldown with immediate reset on peer reciprocation, and `ContagionMonitor` runtime health telemetry (`rho_hat`, `subcritical`, `zero_llm_ratio`, `coalesced_stale_deliveries`, `self_wake_suppressed`, `outreach_throttled`) exposed via `Life.state_snapshot()["health"]`.
<!-- zh -->
新增中介规范结构 Motif 自唤醒防刷屏守卫（`safety/novelty.py`，状态独立持久化于 Git 之外的 `<identity>/novelty-state.json` 并接入确定性自愈列表）、基于已观察水位跳过与同房间批次合并的旧消息队列合并、面向单向自主外联的严格凸递增冷却（收到对方真实回复立即清零），以及 `ContagionMonitor` 传染率与健康度遥测（`rho_hat`、`subcritical`、`zero_llm_ratio`、`coalesced_stale_deliveries`、`self_wake_suppressed`、`outreach_throttled`），通过 `Life.state_snapshot()["health"]` 暴露。
