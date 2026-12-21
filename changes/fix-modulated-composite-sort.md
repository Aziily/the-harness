---
agent: patch
---
Propagate effective event specificity and pure silence-absorber priority from the winning path of composite children under modulated Behavior Tree selectors (respecting ordered first-match, nested modulated ranking, sequence/parallel composition, subtree delegation, and temporal/gamma gates) so grouped quiet rules outrank generic catch-all wakes without granting false absorber priority to wake-first composites.
<!-- zh -->
修复调制型行为树选择器对复合子节点的排序逻辑：按当前事件与门控（顺序首个命中、嵌套调制排序、序列/并行组合、子树委托及冷却/不应期/动态阈值）递归透传复合节点实际选中叶的事件特异性与纯静默吸收特征，使归组静默规则稳定优先于通用兜底唤醒，同时避免首位命中唤醒的复合节点误获静默吸收优先级。
