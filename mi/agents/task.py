"""Task agent: the platform's own general-purpose agent for workflow agent steps.

It does what the step's skills say: runs each pack's steps through the governed tool plane (only the tools granted to
the step), then reports. With an LLM (Admin → AI models, mode live/record) it writes the report by following the
packs' instructions and the step's task, from the tool results only; in rules mode the report is the results, one
line each. Read-only, like every agent: it proposes, people decide.
"""
from __future__ import annotations

import json
from typing import Any

from mi import skills
from mi.config import settings

AGENT = "agent-task"


def _short(v: Any, n: int = 220) -> str:
    s = v if isinstance(v, str) else json.dumps(v, default=str, ensure_ascii=False)
    return s if len(s) <= n else s[: n - 1] + "…"


def _signal(r: dict) -> bool:
    """Does a result say something is wrong? (heuristic for the rules-mode status)"""
    s = json.dumps(r.get("result"), default=str).lower()
    return any(w in s for w in ('"degraded"', '"down"', '"warning": true', '"stopped"', '"inactive"', '"failed"', "critical"))


def run(number: str, st: dict, packs: list[dict], facts: dict, task: str = "") -> dict:
    results = skills.run_steps(AGENT, packs, facts, number)
    lines = [f"{'✓' if r['ok'] else '✕'} {r['label']}: " + (_short(r.get("result")) if r["ok"] else r.get("error", ""))
             for r in results]
    flagged = [r for r in results if r["ok"] and _signal(r)]
    report = None
    if settings.llm_mode in ("live", "record") and results:
        try:
            from mi.clients.llm import complete
            sys = ("You are a read-only agent in an IT major incident. Follow these skills' instructions. Use ONLY the "
                   "tool results given; never invent facts; say what is unknown. Answer in at most 6 short lines.\n\n"
                   + "\n\n".join(f"## Skill: {p['name']}\n{p['instructions']}" for p in packs)
                   + (f"\n\n## Task for this step\n{task}" if task else ""))
            user = json.dumps({"incident": {k: facts.get(k) for k in ("number", "title", "priority", "impacted_cis", "hosts", "service")},
                               "tool_results": [{k: r.get(k) for k in ("label", "tool", "args", "result", "error")} for r in results]},
                              default=str)[:24000]
            report = complete("fast", sys, user, 500, agent=AGENT, incident=number)
            if report and report.lstrip().startswith(("{", "[")):    # an echo of the input (emulated model), not a report
                report = None
        except Exception:
            report = None
    if not results:
        hyp = "No skill steps to run (the attached skills have no steps, or none applies to this incident)."
    elif flagged:
        hyp = "Found: " + "; ".join(f"{r['label']} → {_short(r['result'], 160)}" for r in flagged[:3])
    else:
        hyp = f"Checked {len(results)} thing(s); nothing abnormal reported" + (
            f" ({sum(1 for r in results if not r['ok'])} check(s) could not run)" if any(not r["ok"] for r in results) else "")
    return {"status": "signal" if flagged else "informational", "hypothesis": hyp, "confidence": 0.6 if flagged else 0.3,
            "evidence": [f"{r['tool']}" for r in results if r["ok"]][:10], "report": report or "\n".join(lines),
            "results": results}
