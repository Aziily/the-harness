---
core: minor
agent: minor
app: minor
---
Move skill sources and user-installed skills into a shared global catalog (`$HARNESS_DATA/skills` and `$HARNESS_DATA/skill-sources.json`) governed by each Ghost Bot's `[access]` policy:
- Migrate legacy per-identity `skill-sources.json` and `installed` skills under a re-entrant in-process + OS file lock on startup and explicit writes (never inside GET handlers), staging copies atomically, backing up `skill-sources.json` to `.migrated.bak`, preserving same-name collisions and custom/tested programs locally, and adding explicit `access.skills.deny` entries for identities that did not originally own each migrated skill so upgrading never widens access.
- Isolate executable skill adoption per identity: `the-harness agent adopt --test` records a per-identity SHA-256 approval in `<identity>/global-skill-approvals.json` instead of promoting `program.proposed.py` globally, so one bot's self-test never activates executable code for other bots and any file edit invalidates the approval.
- Add `Share to Global` (`promote_skill`), global skill file inspection (`/api/app/skill?scope=global`), and global skill discovery in `addons.user_skills()`, slash commands, and runtime context.
<!-- zh -->
将技能来源与用户安装的技能统一迁移至全局目录（`$HARNESS_DATA/skills` 与 `$HARNESS_DATA/skill-sources.json`），并由每个 Ghost Bot 独立的 `[access]` 策略控制可见与执行权限：
- 仅在启动和显式写入路径下通过进程内 + 跨进程文件锁执行旧版按身份技能来源与 `installed` 技能迁移（GET 请求绝不修改磁盘），使用原子暂存拷贝、将旧版 `skill-sources.json` 备份为 `.migrated.bak`、原地保留同名冲突与已自测程序，并为原本未持有该技能的身份自动写入 `access.skills.deny`，确保升级不会扩大既有权限。
- 按身份隔离全局可执行技能审批：`the-harness agent adopt --test` 在 `<identity>/global-skill-approvals.json` 中记录对应 SHA-256 批准，不再在全局目录中直接将 `program.proposed.py` 替换为 `program.py`，避免一个身份自测通过导致其他身份可执行且文件内容变更即自动失效。
- 新增习得技能一键**共享到全局**（`promote_skill`）、全局技能文件查看接口（`/api/app/skill?scope=global`），以及 `addons.user_skills()`、斜杠命令与运行时上下文对已授权全局技能的统一发现。
