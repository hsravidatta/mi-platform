"""Temporal workflows (deterministic): incident lifecycle, approvals with escalation, API pollers.

Activities are referenced by name so this module imports nothing with side effects.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

SHORT = dict(start_to_close_timeout=timedelta(seconds=60), retry_policy=RetryPolicy(maximum_attempts=5))
LONG = dict(start_to_close_timeout=timedelta(seconds=180), retry_policy=RetryPolicy(maximum_attempts=3))


def _scaled(business_seconds: float, speed: float) -> timedelta:
    return timedelta(seconds=max(1.0, business_seconds / max(speed, 1.0)))


@workflow.defn(name="ApprovalWorkflow")
class ApprovalWorkflow:
    """Waits for a human decision; reminds and escalates on a ladder; Tier 3 is never auto-approved."""

    def __init__(self) -> None:
        self.decision: dict | None = None

    @workflow.signal
    def decide(self, decision: dict) -> None:
        if self.decision is None:
            self.decision = decision

    @workflow.query
    def status(self) -> dict:
        return {"decided": self.decision is not None, "decision": self.decision}

    @workflow.run
    async def run(self, req: dict) -> dict:
        speed = req.get("speed", 30)
        await workflow.execute_activity("create_approval", req, **SHORT)
        ladder = [(15 * 60, "primary approver (reminder)"), (30 * 60, "secondary approver"), (60 * 60, "Head of IT Ops")]
        for level, (wait_s, who) in enumerate(ladder, start=1):
            try:
                await workflow.wait_condition(lambda: self.decision is not None, timeout=_scaled(wait_s, speed))
                break
            except asyncio.TimeoutError:
                await workflow.execute_activity("escalate_approval", args=[req["id"], level, who], **SHORT)
        await workflow.wait_condition(lambda: self.decision is not None)   # never auto-approve
        await workflow.execute_activity("record_decision", args=[req["id"], self.decision], **SHORT)
        return self.decision or {}


@workflow.defn(name="MajorIncidentWorkflow")
class MajorIncidentWorkflow:
    def __init__(self) -> None:
        self.stage = "DETECTED"
        self.alerts = 0
        self.itsm: dict = {}
        self.paused = False
        self.manual: dict | None = None
        self.awaiting_manual = False

    @workflow.signal
    def itsm_change(self, data: dict) -> None:
        self.itsm = data

    @workflow.signal
    def new_alert(self, alert: dict) -> None:
        self.alerts += 1

    @workflow.signal
    def command(self, cmd: dict) -> None:
        if cmd.get("command") == "pause":
            self.paused = True
        elif cmd.get("command") == "resume":
            self.paused = False
        elif cmd.get("command") == "resolve":      # human-led remediation finished (no runbook matched)
            self.manual = cmd

    @workflow.query
    def state(self) -> dict:
        return {"stage": self.stage, "alerts": self.alerts, "paused": self.paused,
                "waiting_for_manual_resolution": self.awaiting_manual}

    async def _stage(self, number: str, stage: str, note: str = "") -> None:
        self.stage = stage
        await workflow.execute_activity("set_stage", args=[number, stage, note], **SHORT)

    async def _approve(self, number: str, speed: float, aid: str, tier: int, title: str, why: str,
                       blast: str = "", rollback: str = "", change: str | None = None, step: dict | None = None) -> dict:
        req = {"id": aid, "incident": number, "workflow_id": f"appr-{aid}", "tier": tier, "title": title, "why": why,
               "blast_radius": blast, "rollback": rollback, "change_number": change, "step": step or {}, "speed": speed}
        return await workflow.execute_child_workflow(ApprovalWorkflow.run, req, id=f"appr-{aid}")

    @workflow.run
    async def run(self, inp: dict) -> dict:
        number, speed = inp["number"], inp.get("speed", 30)

        # 1. triage
        t = await workflow.execute_activity("triage", number, **LONG)
        if not t["recommend_mi"]:
            await self._stage(number, "WATCH", "MI criteria not met")
            return {"number": number, "result": "watch"}

        # 2. propose and wait for the human decision (MI Cockpit, Teams, ServiceNow MIM Workbench)
        await workflow.execute_activity("propose_mi", args=[number, t["narrative"]], **SHORT)
        d = await self._approve(number, speed, f"{number}-declare", 2, f"Declare Major Incident {number}",
                                t["narrative"], blast="Mobilises LOB on-call, opens war room, starts comms cadence")
        if d.get("decision") != "approve":
            await workflow.execute_activity("reject_mi", args=[number, d.get("by", "human")], **SHORT)
            return {"number": number, "result": "rejected"}
        await workflow.execute_activity("declare_mi", args=[number, d.get("by", "human")], **SHORT)
        await self._stage(number, "DECLARED")
        await workflow.execute_activity("open_warroom", args=[number, t["lobs"]], **SHORT)
        await workflow.execute_activity("summarize", args=[number, True], **LONG)

        # 3. investigate: LOB agents (A2A, separate repos) + runbook agent in parallel
        await self._stage(number, "INVESTIGATING", f"engaging {', '.join(t['lobs'])}")
        ctx = {"number": number, "impacted_cis": t["impacted_cis"], "impacted_services": t["impacted_services"],
               "symptoms": t["symptoms"]}
        lob_tasks = [workflow.execute_activity("investigate_lob", args=[lob, ctx], **LONG) for lob in t["lobs"]]
        rb_task = workflow.execute_activity("run_runbook_agent", args=[number, t["symptoms"]], **LONG)
        results = await asyncio.gather(*lob_tasks, rb_task)
        findings, rb = list(results[:-1]), results[-1]
        merged = await workflow.execute_activity("commander_merge", args=[number, findings, rb], **SHORT)
        await workflow.execute_activity("summarize", args=[number, True], **LONG)

        # 4. remediate step by step: approval per tier, emergency change for tier 3, executor only after approval
        if merged["remediation"]:
            await self._stage(number, "MITIGATING", f"runbook {merged['runbook']}")
        for step in merged["remediation"]:
            await workflow.wait_condition(lambda: not self.paused)
            aid = f"{number}-{step['id']}"
            approval_id = None
            if step["tier"] >= 2:
                change = None
                if step["tier"] >= 3:
                    change = await workflow.execute_activity("create_emergency_change", args=[number, step], **SHORT)
                d = await self._approve(number, speed, aid, step["tier"], step["name"],
                                        f"{merged['hypothesis']} (confidence {merged['confidence']})",
                                        blast="SAP background processing for billing", rollback=str(step.get("rollback", "")),
                                        change=change, step=step)
                if d.get("decision") != "approve":
                    await workflow.execute_activity("record_event", args=[number, "mi-commander", "step_skipped",
                                                                          f"{step['id']} rejected; continuing with next step"], **SHORT)
                    continue
                approval_id = aid
            await workflow.execute_activity("execute_step", args=[number, step, approval_id], **SHORT)
            await workflow.sleep(timedelta(seconds=3))

        # 4b. no runbook matched: engineers remediate in the war room; the MIM manager marks it resolved
        cause = merged["hypothesis"]
        if not merged["remediation"]:
            self.awaiting_manual = True
            await workflow.execute_activity("record_event", args=[
                number, "mi-commander", "awaiting_manual",
                "No runbook matched, so engineers lead remediation in the war room. I keep capturing notes; "
                "the MIM manager marks the incident resolved in the MI Cockpit."], **SHORT)
            await workflow.wait_condition(lambda: self.manual is not None)
            self.awaiting_manual = False
            note = (self.manual or {}).get("note") or ""
            cause = note or cause
            await workflow.execute_activity("record_event", args=[
                number, (self.manual or {}).get("by", "human"), "manual_resolution",
                f"Marked resolved by {(self.manual or {}).get('by', 'MIM manager')}: {note or 'service restored'}", "human"], **SHORT)
            await self._stage(number, "MONITORING")
            await workflow.execute_activity("summarize", args=[number, False], **LONG)
            await workflow.sleep(_scaled(5 * 60, speed))

        # 5. verify recovery, monitor, resolve
        if merged["remediation"] and merged["runbook"]:
            for _ in range(20):
                v = await workflow.execute_activity("verify", args=[number, merged["runbook"]], **SHORT)
                if v["passed"]:
                    break
                await workflow.sleep(timedelta(seconds=6))
            await self._stage(number, "MONITORING")
            await workflow.execute_activity("summarize", args=[number, False], **LONG)
            await workflow.sleep(_scaled(10 * 60, speed))
        await workflow.execute_activity("resolve", args=[number, cause], **SHORT)
        await self._stage(number, "RESOLVED")
        await workflow.execute_activity("summarize", args=[number, True], **LONG)
        await workflow.execute_activity("rca_report", number, **LONG)
        return {"number": number, "result": "resolved", "cause": cause}


@workflow.defn(name="ITSMSyncWorkflow")
class ITSMSyncWorkflow:
    """Pulls changed incidents from ServiceNow (Table API) with a watermark kept in workflow state."""

    @workflow.run
    async def run(self, watermark: str) -> None:
        for _ in range(300):
            watermark = await workflow.execute_activity("poll_itsm", watermark, **SHORT)
            await workflow.sleep(timedelta(seconds=5))
        workflow.continue_as_new(watermark)


@workflow.defn(name="OpsRampPollWorkflow")
class OpsRampPollWorkflow:
    """Pulls alerts from the OpsRamp API (alerts/search) with a watermark kept in workflow state."""

    @workflow.run
    async def run(self, watermark: str) -> None:
        for _ in range(300):
            watermark = await workflow.execute_activity("poll_opsramp", watermark, **SHORT)
            await workflow.sleep(timedelta(seconds=5))
        workflow.continue_as_new(watermark)


@workflow.defn(name="HealthCheckWorkflow")
class HealthCheckWorkflow:
    """Checks every integration on a schedule (interval from Admin → Health); durable, survives restarts."""

    @workflow.run
    async def run(self) -> None:
        for _ in range(200):
            interval = await workflow.execute_activity("health_checks", start_to_close_timeout=timedelta(minutes=3))
            await workflow.sleep(timedelta(seconds=interval))
        workflow.continue_as_new()


ALL = [HealthCheckWorkflow, ApprovalWorkflow, MajorIncidentWorkflow, ITSMSyncWorkflow, OpsRampPollWorkflow]
