---
agent: minor
---
Autonomous wakes now compete instead of following a fixed order: `paced_own` (still gated by proactive mode and pace) is a modulated selector where a branch written for the current event goes first, learned silence rules filter next, and slow weight, activation, fatigue and open-loop tension decide the rest. Builtin wall-clock cooldowns become a soft `refractory` decorator that the flip clock solves exactly; open threads can shorten it. Rest and silence leaves no longer take blame or credit for later wakes, and a weight pushed down by negative verdicts recovers over hours. Existing trees switch over on the next start with every custom node unchanged.
<!-- zh -->
自主唤醒改为竞争，不再按固定顺序：`paced_own`（仍受主动模式和节奏额度把关）变成调制选择器，针对当前事件写的分支先上，学到的静默规则其次，其余由慢权重、激活、疲劳和未结事务的张力决定。内置的写死冷却改为软性的 `refractory`（不应期），由翻转时钟精确求解，未结事务可以把它提前。静坐和静默节点不再因后续唤醒被扣分或加分；被负面评价压低的权重会在数小时内回升。已有的行为树在下次启动时自动切换，自定义节点一律不变。
