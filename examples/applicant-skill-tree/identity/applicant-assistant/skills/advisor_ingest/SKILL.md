---
name: advisor_ingest
description: Import advisor rosters, compare applicant CV context against each lab's past admitted students' average bar for Reach/Target/Safe positioning, incorporate web-researched advisor reputation, and output ranked school/advisor estimates.
---

Read-only `program.py` Behavior Tree skill that ingests professor rosters (`.csv`, `.tsv`, `.json`, `.jsonl`, `.md`), applicant CV context (`applicant_profile.json` or `cv_context.md`), and web-researched lab/reputation intelligence (`research_intel.json`) to produce:

1. **Deduplicated Advisor Dossiers** with missing contact fields flagged.
2. **School & Advisor Positioning (`冲刺 Reach` / `主申 Target` / `保底 Safe` / `待联网调研`)** calibrated against each lab's past incoming students' average profile and the applicant's CV context.
3. **Advisor Reputation Reference** (mentoring style, graduation/placement signals, green flags, red flags, and source confidence).
4. **Web Research Action Queue** for any advisor missing past-student benchmarks or reputation intel.

## Inputs

Receives `(event, waiting, now, chat_busy, **args)`:

- `sources` (str | list[str], optional): folder or files containing advisor rosters (`.csv`/`.tsv`/`.json`/`.jsonl`/`.md`), optional `applicant_profile.json` (CV summary), and optional `research_intel.json` (web-researched lab bars + reputation).
- `applicant_profile` (dict, optional): structured CV context (`gpa`, `gpa_scale`, `first_author_top_pubs`, `total_pubs`, `research_years`, `strong_letters`, `interests`, `background`).
- `applicant_interests` (list[str] | str, optional): research keywords merged with `applicant_profile.interests`.
- `research_intel` (dict | list[dict], optional): lab past-student averages & advisor reputation entries keyed by advisor email or name.
- `max_items` (int, default `40`): maximum rows in the ranked table.
- `mode` (`"escalate"` | `"gate"`, default `"escalate"`).

## Model Workflow (when escalated — Online Positioning & Reputation Loop)

Because `program.py` is strictly read-only and offline, **you** (Ghost Bot's model turn) perform live web research when `web_research_tasks` is non-empty:

1. **Extract CV context first.** Read the applicant's CV from `materials/` (or ask for missing key metrics like GPA, first-author venues, and research keywords) and save a structured `advisors/applicant_profile.json`.
2. **Research each lab's past-student bar (联网调研往届学生平均水平).**
   - Visit the professor's lab homepage (`People` / `Students` / `Alumni`) and look up 3–5 recently admitted PhD/MS students' public homepages or Google Scholar profiles **prior to joining the lab** (how many first-author top-venue papers, total papers, typical prior schools/internships, and where alumni placed).
3. **Research advisor reputation (联网检索导师风评).**
   - Search verifiable public signals first: PhD graduation duration, first-author credit patterns, alumni placement, funding stability, and lab turnover.
   - Check public review platforms (e.g., RateMyProfessors, 导师评价网, 一亩三分地, 知乎, Reddit, OpenReview/GitHub discussions) as **secondary reference**.
   - **Strict anti-rumor rule:** Always cite source URLs/platforms, explicitly distinguish **verifiable facts** from **anonymous forum impressions**, mark `confidence` (`high` / `medium` / `low`), and **never fabricate ratings, gossip, or unverified accusations**.
4. **Persist `advisors/research_intel.json` and re-rank.**
   - Write the structured `past_students_avg` and `reputation` entries to `advisors/research_intel.json`.
   - Re-run `advisor_ingest` to output the final **选校定位预估（冲刺 / 主申 / 保底）+ 导师综合排名 + 风评与避坑摘要**.
5. **Approval boundary:** Never email a professor automatically—draft outreach emails and wait for owner approval.
