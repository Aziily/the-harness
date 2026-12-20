---
agent: minor
---
Close the Behavior Tree evolution loop on settled consequences: every wake records the world version and tree at dispatch, is settled later against the consequences that followed it (cut at its deadline, persisted across restarts) with one reward `r = y - c(λ)` that is zero-gain whenever the tree could already have covered it, absorbs reversible handling once through the gated one-shot solidifier, and dead soft leaves are pruned by usage and stored weight.
<!-- zh -->
行为树演化闭环改为按结算后果收口：每次唤醒在出队时记下世界版本和当时的树，之后按它自己的后果结算（截止时刻截断、跨重启不丢），只给一次奖励 `r = y - c(λ)`，树本来就能接住的唤醒一律记为无收益；可逆的处理方式经一次性固化门吸收进树，死掉的软叶按使用情况和存下的权重剪掉。
