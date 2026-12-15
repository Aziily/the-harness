# Ghost Bot Applicant Skill Tree / 申请者全流程技能树

面向硕博（MS/PhD）、科研实习、联培与奖学金申请者的 **Ghost Bot 生长行为树（Skill Tree）模板包**。开箱覆盖申请季最耗时、最容易出错的四个环节：

1. **材料处理（`material_audit`）**：自动分类 CV、SOP/PS、成绩单、论文、推荐信、语言成绩与面试 PPT；按项目/院校子目录检查缺项，标记 `draft`/`v1` 等草稿文件名和未导出 PDF 的 `.docx` 文档。
2. **导入导师信息、选校定位与风评参考（`advisor_ingest`）**：一键解析 `CSV / TSV / JSON / JSONL / Markdown` 导师清单并去重；结合申请者 CV 上下文（`applicant_profile.json`）与 Ghost Bot 联网调研到的**实验室往届学生平均水平**（一作顶会数、总论文数、GPA 均线、毕业去向），给出**冲刺（Reach）/ 主申（Target）/ 保底（Safe）选校预估**；同时检索公开**导师风评**（指导风格、毕业率、风险提示，严格标注来源与置信度）并输出综合排名，对尚未调研的导师自动生成联网检索清单。
3. **日期预约（`schedule_booking`）**：解析面试邀约邮件、截止日期和 `.ics` / JSON 日程，自动做**双时区换算**（如 `EST/PST/CET` ↔ `Asia/Shanghai`），检测与已有日程的冲突，推荐无冲突时段并排好 `T-48h` / `T-24h` 筹备块。
4. **PPT 制作（`slide_deck_planner`）**：结合导师近期论文与申请者代表作，按演讲时长（如 10/15/20 分钟）生成逐页时间预算、核心论点、配图建议、**导师契合度衔接页**及 2 页 Backup Q&A 的 PPT 脚本，唤醒 Ghost Bot 后即可渲染为 `.pptx` 或侧边栏交互预览。

> **安全边界（L4 内置约束）**：全部 4 个行为树技能均为纯 Python 标准库、100% 只读实现，通过 Ghost Bot `stage_entries` 加载门控与自测后方可使用；任何对外发送邮件、确认面试时间或覆写原稿的操作均需经过 Ghost Bot 审批卡确认。

---

## 技能树结构（Skill Tree Topology）

```mermaid
flowchart TD
    D["dispatch (事件调度)"] --> ROOT["applicant_copilot<br/>Selector · 申请季全流程技能树"]
    ROOT --> B1["applicant_slides_branch<br/>Sequence · 面试前 PPT 流水线"]
    ROOT --> B2["applicant_schedule_branch<br/>Selector · 日期预约与截止提醒"]
    ROOT --> B3["applicant_advisor_branch<br/>Selector · 导师信息导入与匹配"]
    ROOT --> B4["applicant_materials_branch<br/>Selector · 申请材料巡检"]

    B1 --> N1["interview_slides_gate<br/>calendar.due (interview_prep)<br/>-> schedule_booking (gate)"]
    B1 --> N2["interview_slides_blueprint<br/>-> slide_deck_planner (escalate)"]

    B2 --> N3["interview_email_booking<br/>email.received<br/>-> schedule_booking (escalate)"]
    B2 --> N4["deadline_calendar_check<br/>calendar.due<br/>-> schedule_booking (escalate)"]

    B3 --> N5["advisor_roster_import<br/>folder.changed (place: advisors)<br/>-> advisor_ingest (escalate)"]

    B4 --> N6["materials_completeness_audit<br/>folder.changed (place: materials)<br/>-> material_audit (escalate)"]
```

---

## 一键领养与启用（Quick Start）

### 方式 A：作为独立申请助手身份领养（推荐）

从 GitHub 仓库或本地目录直接领养完整身份（包含人设 `SOUL.md`、4 个只读技能及全部 11 个行为树节点）：

```bash
# 从 GitHub 仓库直接领养
the-harness agent adopt github:EvolvingLMMs-Lab/the-harness#examples/applicant-skill-tree --id applicant

# 或从本地克隆目录领养
the-harness agent adopt examples/applicant-skill-tree --id applicant

# 运行 4 个技能的本地自测并通过加载门控（promoted -> own_test）
the-harness agent adopt --test --identity applicant
```

领养后：
1. 在 Ghost Bot 桌面端切换到 **Applicant Copilot (申请助手)** 身份。
2. 打开 **设置 → 技能树（Skill Tree）**，即可看到完整的 4 分支技能树（默认安全停用，按需逐项启用，并支持导出 SVG/PNG）。
3. 在 **场所（Places）** 中添加你的本地申请目录（如把导师表格目录命名为 `advisors`，申请材料目录命名为 `materials`），即可在文件更新或日程到期时自动触发对应分支。

### 方式 B：只向现有身份安装单个技能

```bash
the-harness skills add examples/applicant-skill-tree/identity/applicant-assistant/skills/material_audit
the-harness skills add examples/applicant-skill-tree/identity/applicant-assistant/skills/advisor_ingest
the-harness skills add examples/applicant-skill-tree/identity/applicant-assistant/skills/schedule_booking
the-harness skills add examples/applicant-skill-tree/identity/applicant-assistant/skills/slide_deck_planner
the-harness agent adopt --test
```

---

## 四大场景日常用法

### 1. 材料处理（`material_audit`）
- 把 CV、SOP、成绩单、论文 PDF、推荐信草稿放入 `materials/`（可按项目建子目录，如 `materials/MIT-CSAIL/`）。
- 行为树自动扫描并输出：
  - 各类型文件统计（`cv` / `statement` / `transcript` / `paper` / `recommendation` / `scores` / `slides`）；
  - 全局及分项目缺失的核心材料；
  - 含 `draft` / `v1` / `草稿` 的命名告警，以及缺少对应 PDF 导出的 `.docx` 文件。
- **常用对话指令**：
  > 「帮我检查 `materials/` 里 MIT CSAIL 还缺哪些材料，把草稿简历转成标准命名的 PDF 放到 `materials/out/`，不要覆盖原文件。」

### 2. 导入导师信息（`advisor_ingest`）
- 支持直接丢入从 Notion / Excel / CSRankings 导出的 `.csv` / `.tsv`、`.json` / `.jsonl` 或 Markdown 笔记到 `advisors/`。
- 自动识别中英文表头别名（`导师`/`name`、`院校`/`university`、`研究方向`/`areas`、`邮箱`/`email`、`截止日期`/`deadline` 等），去重并按你的研究关键词计算匹配度。
- **常用对话指令**：
  > 「导入 `advisors/target_advisors.csv`，按 `multimodal, world model, robotics` 排个匹配度，把缺邮箱的导师标出来，帮我写好每个人的档案卡。」

### 3. 日期预约（`schedule_booking`）
- 绑定邮箱（IMAP/SMTP）或将截止日与候选面试时段记录在 `schedule/` 中。
- 收到导师约面试邮件或临近截止日期时：
  - 自动换算目标实验室时区与本地时区（默认 `Asia/Shanghai`）；
  - 与现有日历日程比对冲突，标出深夜时段，推荐最佳无冲突时段；
  - 为 `<= 7 天` 的节点自动给出 `T-48h` 定稿与 `T-24h` 彩排建议，并在得到你审批后再发送确认邮件。
- **常用对话指令**：
  > 「导师给了美东 12 月 18 日 09:00 和 10:30 两个面试时段，帮我对照我现有日程查冲突、换算成北京时间，选好之后起草确认邮件让我审批。」

### 4. PPT 制作（`slide_deck_planner`）
- 在面试筹备日程到期（`calendar.due` 且 `kind: "interview_prep"`）时，技能树通过 `Sequence` 先经 `schedule_booking (gate)` 核对时间与导师，再交由 `slide_deck_planner` 生成逐页大纲：
  - 严格按演讲时长（如 15 分钟）分配每页时间预算；
  - 自动生成「研究主线 → 1–2 个核心项目（痛点/方法/定量结果）→ **目标导师与课题组契合页** → 未来研究计划 → 2 页 Backup Q&A」完整脚本；
  - 提示缺失定量指标或超页风险，随后由 Ghost Bot 生成 `.pptx` 文件并在侧边栏渲染可视化预览。
- **常用对话指令**：
  > 「基于 `slides/research_profile.json` 和 Prof. Alice Chen 的方向，给我做一套 15 分钟博士面试中文 PPT 大纲，并生成 `.pptx` 和侧边栏预览。」

---

## 目录结构

```text
examples/applicant-skill-tree/
├── package.toml                        # 可领养身份包清单
├── README.md                           # 本说明文档
├── sample-workspace/                   # 开箱即试的模拟申请工作区
│   ├── advisors/target_advisors.csv
│   ├── materials/{CV_Applicant_draft_v2.docx,Transcript_2026.pdf,MIT-CSAIL/SOP_MIT_CSAIL.pdf}
│   ├── schedule/deadlines_and_interviews.json
│   └── slides/research_profile.json
├── identity/applicant-assistant/
│   ├── IDENTITY.md                     # 身份卡
│   ├── SOUL.md                         # 申请助手人设与安全原则
│   ├── reactions.json                  # Format 8 生长行为树（4 分支 / 11 节点）
│   └── skills/
│       ├── material_audit/{SKILL.md,program.py,test.py}
│       ├── advisor_ingest/{SKILL.md,program.py,test.py}
│       ├── schedule_booking/{SKILL.md,program.py,test.py}
│       └── slide_deck_planner/{SKILL.md,program.py,test.py}
└── tests/
    └── test_applicant_skill_tree.py    # 端到端离线验证（adopt + adopt --test + 4 项技能）
```

## 运行离线测试

```bash
python3 -m unittest discover -s examples/applicant-skill-tree/tests -v
```
