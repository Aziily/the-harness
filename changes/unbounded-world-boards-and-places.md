---
agent: patch
---
Shared Commons boards and connected places no longer refuse writes for size: the board entry cap (`max_board_entries`, `capacity_rejections`) and the per-place entity cap (`max_entities`, `check_entity_capacity`) are removed. The per-update cascade bound stays.
<!-- zh -->
Commons 共享看板和已连接空间不再因为条目或实体数量拒绝写入：去掉了看板条目上限（`max_board_entries`、`capacity_rejections`）和空间实体上限（`max_entities`、`check_entity_capacity`）。每次更新的级联事件上限保留。
