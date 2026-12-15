---
title: "申请者技能树模板"
description: "一键领养面向硕博与科研申请者的 Ghost Bot 技能树：材料巡检、导师信息导入、跨时区日期预约与定制面试 PPT 策划。"
---

仓库内置了一套可直接领养的 **Applicant Copilot（申请助手）** 技能树模板，位于
[`examples/applicant-skill-tree`](https://github.com/EvolvingLMMs-Lab/the-harness/tree/main/examples/applicant-skill-tree)。
包内包含专属人设（`SOUL.md`）、4 个纯标准库只读 Behavior Tree 技能、11 个节点组成的 4 分支生长行为树（`reactions.json`）以及开箱即试的模拟申请工作区。

## 四大分支能力

| 分支 | 技能 | 触发事件 | 自动完成的任务 |
|---|---|---|---|
| 材料处理 | `material_audit` | `folder.changed`（`place: materials`） | 分类 CV、SOP、成绩单、论文、推荐信、语言成绩与 PPT；按项目查缺项，标出 `draft`/`v1` 草稿名和未导出 PDF 的 `.docx`。 |
| 导师导入 | `advisor_ingest` | `folder.changed`（`place: advisors`） | 解析 `.csv`/`.tsv`/`.json`/`.jsonl`/`.md` 导师表，自动去重、标记缺失邮箱/主页，并按申请者研究方向计算匹配度排序。 |
| 日期预约 | `schedule_booking` | `email.received`、`calendar.due` | 追踪截止日倒计时，自动做双时区换算（如美东/欧陆 ↔ 北京时间），排查已有日程冲突并排好 T-48h/T-24h 筹备块。 |
| PPT 制作 | `slide_deck_planner` | `Sequence` 串联 `schedule_booking`（`interview_prep`） | 按面试时长与目标导师方向生成逐页时间预算、导师契合衔接页和 2 页 Backup Q&A 大纲，随后由 Ghost Bot 生成 `.pptx` 或侧边栏预览。 |

## 两条命令完成领养与自测

```bash
the-harness agent adopt github:EvolvingLMMs-Lab/the-harness#examples/applicant-skill-tree --id applicant
the-harness agent adopt --test --identity applicant
```

按照 Ghost Bot 的安全机制（[带走身份](/docs/zh-cn/use/take-it-with-you/)），领养来的技能先以**提议**态保存，只有在本机通过自测与加载门控（`adopt --test`）后才会启用；生长行为树节点初始均为**停用**状态。领养完成后，在桌面端打开 **设置 → 技能树**（或终端 `/library`）即可浏览完整 4 分支拓扑、按需启用，并支持导出 SVG/PNG。

## 接入你的申请目录

1. 在 Ghost Bot **场所（Places）** 中添加本地文件夹（例如将材料目录命名为 `materials`，导师列表目录命名为 `advisors`）。
2. 如需自动解析教授面试邀约，可按需接入邮箱空间（IMAP/SMTP），邮件到达后会自动经过 `interview_email_booking` 节点。
3. 所有对外动作（如给导师发套磁信、回复确认面试时间）都受 Ghost Bot 审批卡保护，绝不会未经确认自动发出。

## 用内置模拟工作区体验

模板附带 `examples/applicant-skill-tree/sample-workspace/`（含草稿 CV、MIT CSAIL 文书、3 位导师 CSV、冲突面试时段及研究履历 JSON），可直接运行离线端到端测试验证全部 4 条链路：

```bash
python3 -m unittest discover -s examples/applicant-skill-tree/tests -v
```
