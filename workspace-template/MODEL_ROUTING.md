# MODEL_ROUTING.md — which model, which thinking level

OWNER agreed this on 2026-11-26. Read it before spawning any subagent or long job.
Goal: work faster and spend fewer tokens without losing quality where quality matters.

## Video production override

- For video production, use Claude Opus for research, natural spoken Sinhala scripting, shot planning, editing decisions and QC. GPT and Gemini are backup brains only (see below). Keep common English terms (e.g. AI, software) in English. Do not route video work to Qwen. This does not change routing for unrelated jobs. Run mechanical media commands directly. See `projects/pipeline-v2/WORKFLOW.md`.

## Rule 1 — Plan first, with the best model on high
- Every new multi-step job starts here in main: Opus 5.5 with thinking **high**.
- The plan splits the job into steps. Give each step a model and a thinking level (table below).
- If a step's difficulty isn't clear, use the next tier up. A failed cheap run that has to be redone, especially a GPU render, costs more than doing it right the first time.

## Rule 2 — Execute with the cheapest available model that is good enough

Delegate with Claude Code's Task tool (subagents) and set the subagent's `model` to match the work:

| Kind of delegated work | Model |
|---|---|
| Deterministic checklist work with exact steps, sorting, format conversion, and short structured extraction | `haiku` |
| Writing, translation, synthesis, standard coding, and editing decisions | `sonnet` |
| Hard debugging, multi-constraint reasoning, and independent review of high-impact decisions | `opus` |

- Use the lightest tier that fits the task.
- Backup brains (added 2026-12-02): if Claude hits its limit or is down, pepa.py hands the job to GPT (Codex CLI) and then Gemini (Gemini CLI), whichever is logged in (order and models in the web page's Settings). If Claude already ran steps before failing, OWNER decides with /gpt or /gemini. Each backup needs OWNER's own login once (`codex login`, `gemini`).
- Keep the main chat focused on planning, approvals, and final review. Give each subagent a self-contained brief.
- Long-running work (renders, batches) runs as `pepa-job` background jobs that report back with `~/pepa/bot/pepa-send`.

## Rule 3 — Track model choice and results
- Note in the daily note which steps ran on which model, and check each subagent's result before reporting it.

## Rule 4 — Review the routing
- After each video job, write a line in the daily note: which steps ran on which model, any reruns, and whether a cheaper tier failed.
- If a tier keeps failing on a kind of step, move that step up a tier in the table and record the date.

## Fable (added 2026-12-08)
- OWNER, 2026-12-08 13:25: "stop using fable for everything". Do not put helpers on Fable by default. Use the tiers above (haiku / sonnet / opus); use Fable only when he names it for a specific job, and only for that job's hardest step.
