"""Temporal workflows (deterministic): incident lifecycle, approvals with escalation, API pollers.

Activities are referenced by name so this module imports nothing with side effects.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

# An MI must survive a restart of Postgres, the API or a worker (an upgrade, a host reboot): each step retries with
# backoff for up to 30 minutes (60 for long steps) instead of failing the whole MI after a few seconds of outage.
_RETRY = RetryPolicy(initial_interval=timedelta(seconds=2), backoff_coefficient=2.0,
                     maximum_interval=timedelta(seconds=30), maximum_attempts=0)
SHORT = dict(start_to_close_timeout=timedelta(seconds=60), schedule_to_close_timeout=timedelta(minutes=30),
             retry_policy=_RETRY)
POLL = dict(start_to_close_timeout=timedelta(seconds=90), retry_policy=RetryPolicy(maximum_attempts=2))
LONG = dict(start_to_close_timeout=timedelta(seconds=180), schedule_to_close_timeout=timedelta(minutes=60),
            retry_policy=_RETRY)


# AWX: the dry run may wait on a busy controller; a real run is never retried by Temporal (not idempotent), and a
# lost worker is noticed through the heartbeat within 3 minutes.
AWX_PLAN = dict(start_to_close_timeout=timedelta(minutes=20), retry_policy=RetryPolicy(maximum_attempts=2))
AWX_RUN = dict(start_to_close_timeout=timedelta(minutes=120), heartbeat_timeout=timedelta(minutes=3),
               retry_policy=RetryPolicy(maximum_attempts=1))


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
        mins = req.get("ladder") or [15, 30, 60]
        who = ["primary approver (reminder)", "secondary approver", "Head of IT Ops", "CIO office", "CIO office"]
        ladder = [(m * 60, who[i]) for i, m in enumerate(mins)]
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
        self.ladder: list = [15, 30, 60]
        self.wf: dict = {}
        self.manual: dict | None = None
        self.awaiting_manual = False
        self.monitoring = False
        self.resolve_error: str | None = None
        self.retry_resolve = False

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
        elif cmd.get("command") == "retry_resolve":
            self.retry_resolve = True

    @workflow.query
    def state(self) -> dict:
        return {"stage": self.stage, "alerts": self.alerts, "paused": self.paused,
                "waiting_for_manual_resolution": self.awaiting_manual, "workflow_version": self.wf.get("version"),
                "accepts_resolve": self.awaiting_manual or self.monitoring,
                "resolve_error": self.resolve_error}

    async def _resolve(self, number: str, cause: str) -> None:
        """Resolve in ServiceNow. A failure (data policy, ACL, instance asleep) no longer ends the workflow: it is shown
        in the Cockpit and retried every 2 minutes or at once when someone presses Retry."""
        if not workflow.patched("resolve-retry-v1"):
            await workflow.execute_activity("resolve", args=[number, cause], **SHORT)
            return
        while True:
            try:
                await workflow.execute_activity("resolve", args=[number, cause], **SHORT)
                self.resolve_error = None
                return
            except ActivityError as exc:
                msg = str(getattr(exc, "cause", None) or exc)[:300]
                self.resolve_error = msg
                await workflow.execute_activity("record_event", args=[
                    number, "mi-commander", "resolve_failed",
                    f"Could not resolve in ServiceNow: {msg}. Retrying every 2 minutes; fix the cause or press Retry."],
                    **SHORT)
                self.retry_resolve = False
                try:
                    await workflow.wait_condition(lambda: self.retry_resolve, timeout=timedelta(minutes=2))
                except asyncio.TimeoutError:
                    pass

    async def _agent_steps(self, number: str, hook: str, extra: dict | None = None) -> list[dict]:
        """Agent steps a workflow admin added at this hook, all at once; each may take up to its time limit."""
        if not workflow.patched("agent-steps-v1"):
            return []
        steps = [x for x in self.wf.get("steps", []) if x.get("kind") == "agent_step" and x.get("hook") == hook
                 and x.get("enabled", True)]
        if not steps:
            return []
        tasks = [workflow.execute_activity(
            "run_agent_step", args=[number, x, extra or {}],
            start_to_close_timeout=timedelta(seconds=int((x.get("config") or {}).get("timeout_s", 120)) + 60),
            retry_policy=RetryPolicy(maximum_attempts=1)) for x in steps]
        out = await asyncio.gather(*tasks, return_exceptions=True)
        return [r for r in out if isinstance(r, dict)]

    async def _stage(self, number: str, stage: str, note: str = "") -> None:
        self.stage = stage
        await workflow.execute_activity("set_stage", args=[number, stage, note], **SHORT)

    async def _approve(self, number: str, speed: float, aid: str, tier: int, title: str, why: str,
                       blast: str = "", rollback: str = "", change: str | None = None, step: dict | None = None) -> dict:
        req = {"id": aid, "incident": number, "workflow_id": f"appr-{aid}", "tier": tier, "title": title, "why": why,
               "blast_radius": blast, "rollback": rollback, "change_number": change, "step": step or {}, "speed": speed,
               "ladder": self.ladder}
        return await workflow.execute_child_workflow(ApprovalWorkflow.run, req, id=f"appr-{aid}")

    @workflow.run
    async def run(self, inp: dict) -> dict:
        number, speed = inp["number"], inp.get("speed", 30)
        wf = self.wf = await workflow.execute_activity("load_workflow_def", number, **SHORT)

        def step(sid: str) -> dict:
            return next((x for x in wf.get("steps", []) if x["id"] == sid), {})

        def conf(sid: str, key: str, default):
            return (step(sid).get("config") or {}).get(key, default)

        def on(sid: str) -> bool:
            return bool(step(sid)) and step(sid).get("enabled", True)

        self.ladder = conf("declare", "escalation_minutes", [15, 30, 60])

        # 1. triage
        t = await workflow.execute_activity("triage", args=[number, wf], **LONG)
        declared_by = inp.get("declared_by")       # already accepted as an MI in ServiceNow (MIM Workbench)
        if not t["recommend_mi"] and not declared_by:
            await self._stage(number, "WATCH", "MI criteria not met")
            return {"number": number, "result": "watch"}
        base_ctx = {"impacted_cis": t["impacted_cis"], "impacted_services": t["impacted_services"], "symptoms": t["symptoms"]}
        await self._agent_steps(number, "after_triage", base_ctx)

        # 2. propose and wait for the human decision (MI Cockpit, Teams, ServiceNow MIM Workbench), unless a human
        #    already declared it in ServiceNow
        if declared_by:
            d = {"decision": "approve", "by": declared_by}
        else:
            await workflow.execute_activity("propose_mi", args=[number, t["narrative"]], **SHORT)
            d = await self._approve(number, speed, f"{number}-declare", int(conf("declare", "tier", 2)),
                                    f"Declare Major Incident {number}",
                                    t["narrative"], blast="Mobilises LOB on-call, opens war room, starts comms cadence")
        if d.get("decision") != "approve":
            await workflow.execute_activity("reject_mi", args=[number, d.get("by", "human")], **SHORT)
            return {"number": number, "result": "rejected"}
        await workflow.execute_activity("declare_mi", args=[number, d.get("by", "human")], **SHORT)
        await self._stage(number, "DECLARED")
        if on("warroom"):
            await workflow.execute_activity("open_warroom", args=[number, t["lobs"]], **SHORT)
        if on("summary"):
            await workflow.execute_activity("summarize", args=[number, True], **LONG)
        await self._agent_steps(number, "after_declare", base_ctx)

        # 3. investigate: LOB agents (A2A, separate repos) + runbook agent in parallel
        await self._stage(number, "INVESTIGATING", f"engaging {', '.join(t['lobs'])}")
        ctx = {"number": number, "impacted_cis": t["impacted_cis"], "impacted_services": t["impacted_services"],
               "symptoms": t["symptoms"]}
        lob_tasks = [workflow.execute_activity("investigate_lob", args=[lob, ctx], **LONG) for lob in t["lobs"]]
        extra_task = self._agent_steps(number, "investigate", base_ctx)
        if conf("investigate", "runbook", True):
            rb_task = workflow.execute_activity("run_runbook_agent", args=[number, t["symptoms"]], **LONG)
            results = await asyncio.gather(*lob_tasks, rb_task, extra_task)
            findings, rb = list(results[:-2]) + [f for f in results[-1] if f.get("status") != "skipped"], results[-2]
        else:
            results = await asyncio.gather(*lob_tasks, extra_task)
            findings = list(results[:-1]) + [f for f in results[-1] if f.get("status") != "skipped"]
            rb = {"applies": False, "runbook_id": None, "diagnosis": "Runbook agent disabled in the workflow",
                  "remediation": [], "confidence": 0.0}
        merged = await workflow.execute_activity("commander_merge", args=[number, findings, rb], **SHORT)
        if on("summary"):
            await workflow.execute_activity("summarize", args=[number, True], **LONG)
        await self._agent_steps(number, "before_remediate", {**base_ctx, "hypothesis": merged["hypothesis"],
                                                             "remediation": [x.get("name") for x in merged["remediation"]]})

        # 4. remediate step by step: approval per tier, executor only after approval (change records: your process)
        if merged["remediation"]:
            await self._stage(number, "MITIGATING", f"runbook {merged['runbook']}")
        ran = 0
        awx_failed = ""
        for rstep in merged["remediation"]:
            await workflow.wait_condition(lambda: not self.paused)
            aid = f"{number}-{rstep['id']}"
            approval_id = None
            plan: dict = {}
            blast = "SAP background processing for billing"
            if workflow.patched("awx-remediation-v1"):
                # mapped to an AWX job template? four checks + dry run before anyone is asked to approve
                try:
                    plan = await workflow.execute_activity("awx_plan", args=[number, rstep], **AWX_PLAN)
                except ActivityError as exc:
                    plan = {"mapped": True, "ok": False, "reason": f"the AWX checks did not complete ({exc.cause or exc})"}
                if plan.get("mapped"):
                    if not plan.get("ok"):
                        await workflow.execute_activity("record_event", args=[
                            number, "mi-commander", "step_skipped",
                            f"{rstep['id']} {rstep['name']} not run: {plan.get('reason')}"], **SHORT)
                        continue
                    rstep = {**rstep, "awx": plan}
                    blast = f"{len(plan['targets'])} host(s) via AWX: {', '.join(plan['targets'])}"
            if rstep["tier"] >= 2:
                change = None
                if not workflow.patched("no-change-raise-v1") and rstep["tier"] >= 3 and conf("remediate", "tier3_emergency_change", True):
                    # histories from before change control moved out of the platform (replay only)
                    change = await workflow.execute_activity("create_emergency_change", args=[number, rstep], **SHORT)
                d = await self._approve(number, speed, aid, rstep["tier"], rstep["name"],
                                        f"{merged['hypothesis']} (confidence {merged['confidence']})",
                                        blast=blast, rollback=str(rstep.get("rollback", "")),
                                        change=change, step=rstep)
                if d.get("decision") != "approve":
                    await workflow.execute_activity("record_event", args=[number, "mi-commander", "step_skipped",
                                                                          f"{rstep['id']} rejected; continuing with next step"], **SHORT)
                    continue
                approval_id = aid
            if plan.get("mapped"):
                try:
                    out = await workflow.execute_activity("awx_execute", args=[number, rstep, approval_id], **AWX_RUN)
                except ActivityError as exc:          # worker lost mid-run: people check the hosts, nothing is re-run
                    out = {"ok": False, "reason": f"the AWX run was interrupted ({exc.cause or exc}); check the AWX job"}
                if not out.get("ok"):
                    awx_failed = f"{rstep['id']} {rstep['name']}: {out.get('reason')}"
                    break
            else:
                await workflow.execute_activity("execute_step", args=[number, rstep, approval_id], **SHORT)
            ran += 1
            await workflow.sleep(timedelta(seconds=3))
        verified = True
        fixed_by_agents = bool(merged["remediation"])
        if merged["remediation"] and merged["runbook"] and workflow.patched("verify-fail-manual-v1"):
            if ran and not awx_failed:
                verified = False
                for _ in range(20):
                    v = await workflow.execute_activity("verify", args=[number, merged["runbook"]], **SHORT)
                    if v["passed"]:
                        verified = True
                        break
                    await workflow.sleep(timedelta(seconds=6))
            if not ran or not verified or awx_failed:   # nothing ran, or it didn't restore service: people take over
                fixed_by_agents = False
                await workflow.execute_activity("record_event", args=[
                    number, "mi-commander", "remediation_failed",
                    (f"AWX remediation stopped at {awx_failed}" if awx_failed else
                     "No remediation step ran (rejected, or blocked by the AWX checks)" if not ran else
                     "The runbook ran but recovery could not be verified") +
                    ": engineers lead the fix in the war room."], **SHORT)

        # 4b. no runbook matched: engineers remediate in the war room; the MIM manager marks it resolved
        cause = merged["hypothesis"]
        if not fixed_by_agents:
            self.awaiting_manual = True
            await workflow.execute_activity("record_event", args=[
                number, "mi-commander", "awaiting_manual",
                ("The agents' fix did not restore the service" if merged["remediation"] else "No runbook matched")
                + ": engineers lead the fix in the war room. The Scribe keeps capturing decisions and "
                "actions; when service is back, the MIM manager uses Mark resolved in the MI Cockpit."], **SHORT)
            await workflow.wait_condition(lambda: self.manual is not None)
            self.awaiting_manual = False
            note = (self.manual or {}).get("note") or ""
            cause = note or cause
            await workflow.execute_activity("record_event", args=[
                number, (self.manual or {}).get("by", "human"), "manual_resolution",
                f"Marked resolved by {(self.manual or {}).get('by', 'MIM manager')}: {note or 'service restored'}", "human"], **SHORT)
            await self._stage(number, "MONITORING")
            await workflow.execute_activity("summarize", args=[number, False], **LONG)
            if not workflow.patched("manual-resolve-now-v1"):   # a human confirmed recovery: resolve at once
                await workflow.sleep(_scaled(5 * 60, speed))

        # 5. verify recovery, monitor, resolve
        if fixed_by_agents and merged["runbook"]:
            if not workflow.patched("verify-fail-manual-v1"):     # MIs started before this change: as before
                for _ in range(20):
                    v = await workflow.execute_activity("verify", args=[number, merged["runbook"]], **SHORT)
                    if v["passed"]:
                        break
                    await workflow.sleep(timedelta(seconds=6))
            await self._stage(number, "MONITORING")
            if on("summary"):
                await workflow.execute_activity("summarize", args=[number, False], **LONG)
            window = _scaled(int(conf("monitor", "monitor_minutes", 10)) * 60, speed)
            if workflow.patched("monitor-resolve-v1"):          # Mark resolved ends the monitoring window early
                self.monitoring = True
                try:
                    await workflow.wait_condition(lambda: self.manual is not None, timeout=window)
                except asyncio.TimeoutError:
                    pass
                self.monitoring = False
                if self.manual:
                    note = (self.manual or {}).get("note") or ""
                    await workflow.execute_activity("record_event", args=[
                        number, (self.manual or {}).get("by", "human"), "manual_resolution",
                        f"Recovery confirmed during monitoring by {(self.manual or {}).get('by', 'MIM manager')}: {note or 'service restored'}",
                        "human"], **SHORT)
                    cause = note or cause
            else:
                await workflow.sleep(window)
        await self._agent_steps(number, "before_resolve", {**base_ctx, "cause": cause})
        await self._resolve(number, cause)
        await self._stage(number, "RESOLVED")
        if on("summary"):
            await workflow.execute_activity("summarize", args=[number, True], **LONG)
        if on("rca"):
            await workflow.execute_activity("rca_report", number, **LONG)
        await self._agent_steps(number, "after_resolve", {**base_ctx, "cause": cause})
        return {"number": number, "result": "resolved", "cause": cause}


@workflow.defn(name="ITSMSyncWorkflow")
class ITSMSyncWorkflow:
    """MI intake agent: pulls changed incidents and sweeps open major incidents from ServiceNow (Table API), with a
    watermark kept in workflow state. A ServiceNow outage (hibernating PDI, network) never ends it: it backs off and
    keeps trying, and the error is shown on the Agents page and in the ServiceNow health check."""

    @workflow.run
    async def run(self, watermark: str) -> None:
        fails = 0
        for _ in range(300):
            try:
                watermark = await workflow.execute_activity("poll_itsm", watermark, **POLL)
                fails = 0
            except ActivityError:
                fails += 1
            await workflow.sleep(timedelta(seconds=5 if not fails else min(300, 15 * fails)))
        workflow.continue_as_new(watermark)


@workflow.defn(name="OpsRampPollWorkflow")
class OpsRampPollWorkflow:
    """Pulls alerts from the OpsRamp API (alerts/search) with a watermark kept in workflow state."""

    @workflow.run
    async def run(self, watermark: str) -> None:
        for _ in range(300):
            try:
                watermark = await workflow.execute_activity("poll_opsramp", watermark, **POLL)
            except ActivityError:
                await workflow.sleep(timedelta(seconds=30))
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


@workflow.defn(name="TeamsSyncWorkflow")
class TeamsSyncWorkflow:
    """Every 10 s: channel bindings from ServiceNow, send the Teams outbox, read channels and transcripts."""

    @workflow.run
    async def run(self) -> None:
        for _ in range(500):
            try:
                await workflow.execute_activity("teams_sync", start_to_close_timeout=timedelta(minutes=2),
                                                retry_policy=RetryPolicy(maximum_attempts=1))
            except ActivityError:
                pass                                   # a Graph/Teams error never ends the poller
            await workflow.sleep(timedelta(seconds=10))
        workflow.continue_as_new()


@workflow.defn(name="AwxCatalogWorkflow")
class AwxCatalogWorkflow:
    """Keeps the local AWX job template catalog current: AWX's activity stream every N seconds (one small call), a
    full pass every N hours. The AWX webhook (/api/hooks/awx) syncs at once in between."""

    @workflow.run
    async def run(self) -> None:
        for _ in range(500):
            wait = 60
            try:
                wait = await workflow.execute_activity("awx_catalog_tick", start_to_close_timeout=timedelta(minutes=10),
                                                       retry_policy=RetryPolicy(maximum_attempts=1))
            except ActivityError:
                pass
            await workflow.sleep(timedelta(seconds=int(wait or 60)))
        workflow.continue_as_new()


@workflow.defn
class CommsWorkflow:
    """Comms agent cadence for every open MI (every 20 s): drafts initial / scheduled / milestone / final updates,
    reminds the owner when one is due, refreshes each MI's context pack every 10 minutes."""

    @workflow.run
    async def run(self) -> None:
        for _ in range(400):
            try:
                await workflow.execute_activity("comms_tick", start_to_close_timeout=timedelta(minutes=3),
                                                retry_policy=RetryPolicy(maximum_attempts=1))
            except ActivityError:
                pass
            await workflow.sleep(timedelta(seconds=20))
        workflow.continue_as_new()


ALL = [CommsWorkflow, AwxCatalogWorkflow, TeamsSyncWorkflow, HealthCheckWorkflow, ApprovalWorkflow, MajorIncidentWorkflow, ITSMSyncWorkflow, OpsRampPollWorkflow]
