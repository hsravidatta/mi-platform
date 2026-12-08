"""Printable RCA / post-incident report (drafted by the RCA agent). Print to PDF from the browser."""
from __future__ import annotations

import html


def _e(x) -> str:
    return html.escape(str(x if x is not None else ""))


def _t(ts) -> str:
    s = str(ts or "")
    return s[:16].replace("T", " ")


def _m(v) -> str:
    if v is None:
        return "—"
    v = float(v)
    return f"{round(v * 60)} s" if v < 1 else f"{v:.0f} min" if v < 120 else f"{int(v // 60)} h {int(v % 60):02d} m"


NAMES = {"mi-commander": "MI Commander", "svc-executor": "Executor", "agent-scribe": "Scribe agent", "agent-rca": "RCA agent",
         "agent-summary": "Summary agent", "agent-runbook": "Runbook agent"}


def _ctx(c: dict) -> str:
    if not c:
        return ""
    ch = "".join(f"<tr><td>{_e(x.get('number'))}</td><td>{_e(x.get('short_description'))}</td><td>{_e(x.get('ci'))}</td>"
                 f"<td>{_e(x.get('suspicious') or '')}</td></tr>" for x in c.get("changes", []))
    pr = "".join(f"<li>{_e(x.get('number'))}: {_e(x.get('short_description'))}{' (known error)' if x.get('known_error') else ''}</li>"
                 for x in c.get("problems", []))
    sig = " · ".join(f"{_e(k)} {v}" for k, v in (c.get("signals") or {}).items())
    return (f"<h2>Evidence from the Context agent</h2><p class='muted'>Signals at the time: {sig}</p>"
            + (f"<table><tr><th>Change</th><th>Description</th><th>CI</th><th>Why it was flagged</th></tr>{ch}</table>" if ch else "<p class='muted'>No changes on the impacted CIs in the 72 h before.</p>")
            + (f"<p><b>Open problems</b></p><ul>{pr}</ul>" if pr else ""))


def fishbone_svg(fb: dict | None) -> str:
    """Ishikawa (fishbone) diagram as inline SVG, so it prints and e-mails with the report: three bones above and
    three below a spine ending in the effect; each bone's facts sit in a block beside it (or 'none recorded')."""
    if not fb or not fb.get("bones"):
        return ""
    import textwrap
    bones = list(fb["bones"].items())
    W, H, spine_y, head_x = 1080, 560, 280, 860
    ends = [370, 620, 870 - 20]                  # where each bone meets the spine
    o = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="Fishbone diagram" style="width:100%;max-width:1080px;'
         f'font-family:Segoe UI,Arial,sans-serif">',
         '<defs><marker id="fa" markerWidth="10" markerHeight="8" refX="9" refY="4" orient="auto">'
         '<polygon points="0 0,10 4,0 8" fill="#0e7490"/></marker></defs>',
         f'<line x1="20" y1="{spine_y}" x2="{head_x + 4}" y2="{spine_y}" stroke="#0e7490" stroke-width="3" marker-end="url(#fa)"/>']
    eff = textwrap.wrap(fb.get("effect", ""), 20)[:5]
    bh = 24 + 16 * len(eff)
    o.append(f'<rect x="{head_x + 10}" y="{spine_y - bh / 2}" width="176" height="{bh}" rx="8" fill="#ecfeff" stroke="#0e7490"/>')
    o += [f'<text x="{head_x + 98}" y="{spine_y - bh / 2 + 22 + i * 16}" font-size="12.5" font-weight="700" '
          f'text-anchor="middle" fill="#0f172a">{_e(t)}</text>' for i, t in enumerate(eff)]
    for idx, (name, facts) in enumerate(bones[:6]):
        up, col = idx % 2 == 0, idx // 2
        xe = ends[col]
        xs, ys = xe - 100, (44 if up else H - 44)          # outer end of the bone
        o.append(f'<line x1="{xs}" y1="{ys}" x2="{xe}" y2="{spine_y}" stroke="#64748b" stroke-width="2"/>')
        o.append(f'<text x="{xs}" y="{ys - 12 if up else ys + 24}" font-size="13" font-weight="700" text-anchor="middle" '
                 f'fill="#0f172a">{_e(name)}</text>')
        lines: list[tuple[str, bool]] = []
        for f in (facts or ["none recorded"])[:3]:
            for j, w in enumerate(textwrap.wrap(str(f), 28)[:3]):
                lines.append((("• " if j == 0 else "   ") + w, bool(facts)))
        lines = lines[:7]
        x_text = xs - 8                                      # right-aligned block left of the bone, clear of it
        y0 = ys + 22 if up else ys - 14 - 15 * (len(lines) - 1)
        for j, (t, real) in enumerate(lines):
            o.append(f'<text x="{x_text}" y="{y0 + 15 * j}" font-size="10.5" text-anchor="end" '
                     f'fill="{"#334155" if real else "#94a3b8"}">{_e(t.strip())}</text>')
    o.append("</svg>")
    return "".join(o)


_PHASE = {"check": "dry run", "canary": "canary", "batch": "batch", "verify": "verify", "rollback": "rollback",
          "diagnostic": "diagnostic", "test": "test"}


def _jobs_html(jobs: list, changes: list) -> str:
    if not jobs and not changes:
        return ""
    rows = "".join(
        f"<tr><td>{_e((j.get('started') or '')[11:19])}</td><td>{_e(j.get('step') or '')}</td><td>{_e(_PHASE.get(j.get('phase'), j.get('phase')))}</td>"
        f"<td>{_e(j.get('template'))}</td><td>{_e(', '.join(j.get('hosts') or []))}</td>"
        f"<td><b>{_e(j.get('status'))}</b>{(' — ' + _e(j['explanation'])) if j.get('explanation') else ''}</td>"
        f"<td>{_e(j.get('elapsed') or '')}</td><td>{('<a href=' + chr(34) + _e(j['url']) + chr(34) + '>' + _e(j.get('job_id')) + '</a>') if j.get('url') else _e(j.get('job_id'))}</td></tr>"
        for j in jobs)
    chg = "".join(
        f"<tr><td>{('<a href=' + chr(34) + _e(c['url']) + chr(34) + '>' + _e(c.get('number')) + '</a>') if c.get('url') else _e(c.get('number'))}</td>"
        f"<td>{_e(c.get('short_description') or ('not found in ServiceNow' if c.get('found') is False else ''))}</td>"
        f"<td>{_e(c.get('type') or '')}</td><td>{_e(c.get('state') or '')}{(' · ' + _e(c['close_code'])) if c.get('close_code') else ''}</td>"
        f"<td>{_e(c.get('detail') or c.get('source') or '')}</td></tr>" for c in changes)
    return ("<h2>Remediation executed (AWX)</h2>"
            + (f"<table><tr><th>Time (UTC)</th><th>Step</th><th>Phase</th><th>Job template</th><th>Hosts</th><th>Result</th><th>Seconds</th><th>AWX job</th></tr>{rows}</table>" if rows else "")
            + (f"<p class='muted'>Change records linked to this MI (from ServiceNow, read only):</p><table><tr><th>Change</th>"
               f"<th>Description</th><th>Type</th><th>State</th><th>Linked from</th></tr>{chg}</table>" if chg else ""))


def render(b: dict) -> str:
    m = b.get("metrics", {})
    rc = b.get("root_cause", {})
    li = lambda xs: "".join(f"<li>{_e(x)}</li>" for x in xs) or "<li class='muted'>None recorded</li>"  # noqa: E731
    imp = b.get("impact") or {}
    impact_rows = "".join(f"<tr><th>{_e(k.replace('_', ' ').capitalize())}</th><td>{_e(', '.join(str(x) for x in v if x) if isinstance(v, list) else v)}</td></tr>"
                          for k, v in imp.items())
    tl = "".join(f"<tr><td class='nw'>{_t(e['ts'])}</td><td>{_e(NAMES.get(e['actor'], e['actor']))}</td><td>{_e(e['text'])}</td></tr>"
                 for e in b.get("timeline", []))
    ap = "".join(f"<tr><td>{_e(a['id'])}</td><td>T{a['tier']}</td><td>{_e(a['title'])}</td><td>{_e(a['status'])}</td>"
                 f"<td>{_e(a['by'] or '')}</td><td>{_e(a['change'] or '')}</td><td>{_e(a['wait_min'])}</td></tr>"
                 for a in b.get("approvals", []))
    pa = "".join(f"<tr><td>{_e(p['action'])}</td><td>{_e(p['owner'])}</td><td>{_e(p.get('due_days'))} days</td>"
                 f"<td>{_e(p.get('status'))}</td></tr>" for p in b.get("preventive_actions", []))
    wr = b.get("war_room") or {}
    caps = "".join(f"<tr><td class='nw'>{_t(c['ts'])}</td><td>{_e(c['author'])}<div class='muted'>{_e(c['team'])}</div></td>"
                   f"<td>{_e(c['text'])}</td><td>{_e(', '.join(c['tags']))}</td></tr>" for c in wr.get("captured", []))
    members = ", ".join(f"{_e(x['name'])} ({_e(x['team'])})" for x in wr.get("members", []) if x.get("status") == "joined")
    hist = b.get("historical")
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>RCA {_e(b['incident'])}</title><style>
body{{font:14px/1.55 system-ui,-apple-system,Segoe UI,sans-serif;color:#0f172a;max-width:960px;margin:24px auto;padding:0 20px}}
h1{{font-size:24px;margin:0}}h2{{font-size:16px;margin:26px 0 8px;border-bottom:1px solid #e2e8f0;padding-bottom:4px}}
.muted{{color:#64748b;font-size:12px}}.pill{{display:inline-block;padding:2px 8px;border-radius:999px;background:#f1f5f9;font-size:12px;margin-right:6px}}
table{{width:100%;border-collapse:collapse;font-size:13px}}th,td{{text-align:left;padding:6px 8px;border-bottom:1px solid #f1f5f9;vertical-align:top}}
th{{color:#475569;font-weight:600}}.nw{{white-space:nowrap}}.kpi{{display:grid;grid-template-columns:repeat(4,1fr);gap:10px}}
.kpi div{{background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;padding:10px}}.kpi b{{font-size:20px;display:block}}
.box{{background:#f8fafc;border-left:3px solid #0e7490;padding:10px 14px;border-radius:4px}}ol li{{margin:4px 0}}
.bar{{display:flex;gap:10px;margin:14px 0}}button,a.btn{{font:inherit;padding:6px 12px;border:1px solid #cbd5e1;border-radius:6px;background:#fff;color:#0f172a;text-decoration:none;cursor:pointer}}
@media print{{.bar{{display:none}}body{{margin:0}}}}</style></head><body>
<div class="bar"><a class="btn" href="/#/history">← History</a><a class="btn" href="/#/mi/{_e(b['incident'])}">MI workspace</a><button onclick="print()">Print / save as PDF</button></div>
<div class="muted">Post-incident report · {'historical record (synthetic)' if hist else 'drafted by the RCA agent'} · {_e(b.get('status'))}</div>
<h1>{_e(b['incident'])} · {_e(b.get('title'))}</h1>
<div style="margin-top:6px"><span class="pill">P{_e(b.get('priority'))}</span>{''.join(f"<span class='pill'>{_e(s)}</span>" for s in b.get('services') or [])}
{f"<span class='pill'>Problem {_e(b['problem'])}</span>" if b.get('problem') else ''}</div>
<h2>Summary</h2><div class="box">{_e(b.get('narrative'))}</div>
<h2>Key numbers</h2><div class="kpi">
<div><span class="muted">Total duration</span><b>{_m(m.get('total_duration_min'))}</b></div>
<div><span class="muted">Detect → declare</span><b>{_m(m.get('detect_to_declare_min'))}</b></div>
<div><span class="muted">Declare → cause</span><b>{_m(m.get('declare_to_cause_min'))}</b></div>
<div><span class="muted">Cause → mitigated</span><b>{_m(m.get('cause_to_mitigated_min'))}</b></div></div>
{f"<h2>Business impact</h2><table>{impact_rows}</table>" if impact_rows else ''}
<h2>Root cause</h2><p><b>{_e(rc.get('statement'))}</b>{f" <span class='muted'>(confidence {_e(rc.get('confidence'))})</span>" if rc.get('confidence') else ''}</p>
{f"<p class='muted'>Matches known error {_e(rc.get('known_error'))}: {_e(rc.get('known_error_title'))}</p>" if rc.get('known_error') else ''}
<h2>Five whys</h2><ol>{li(b.get('five_whys', []))}</ol>
{f"<h2>Fishbone (contributing factors by category)</h2><div class='box' style='overflow-x:auto'>{fishbone_svg(b.get('fishbone'))}</div><p class='muted'>Built from records only (changes, alerts, findings, approvals, war-room notes, timings); the problem owner confirms or completes it.</p>" if b.get('fishbone') else ''}
{f"<h2>Contributing factors</h2><ul>{li(b.get('contributing_factors', []))}</ul>" if not hist else ''}
{f"<h2>Ruled out</h2><ul>{li(b.get('ruled_out', []))}</ul>" if b.get('ruled_out') else ''}
{_ctx(b.get('context') or {})}
{f"<h2>What went well</h2><ul>{li(b.get('went_well', []))}</ul><h2>What to improve</h2><ul>{li(b.get('to_improve', []))}</ul>" if not hist else ''}
{f"<h2>War room: SME contributions captured by the Scribe agent</h2><p class='muted'>Joined: {members or '—'}</p><table><tr><th>Time</th><th>Who</th><th>Said</th><th>Tagged</th></tr>{caps}</table>" if caps else ''}
{_jobs_html(b.get('remediation_jobs') or [], b.get('linked_changes') or [])}
{("<h2>Knowledge consulted</h2><ol>" + "".join(f"<li><a href=" + chr(34) + _e(r.get('url')) + chr(34) + f">{_e(r.get('title'))}</a> <span class='muted'>({_e(r.get('origin') or r.get('source'))})</span><br><span class='muted'>{_e((r.get('excerpt') or '')[:220])}</span></li>" for r in b.get('references') or []) + "</ol>") if b.get('references') else ''}
{f"<h2>Approvals and actions</h2><table><tr><th>Approval</th><th>Tier</th><th>Action</th><th>Status</th><th>By</th><th>Change</th><th>Wait (min)</th></tr>{ap}</table>" if ap else ''}
{f"<h2>Timeline</h2><table><tr><th>Time (UTC)</th><th>Who</th><th>What</th></tr>{tl}</table>" if tl else ''}
<h2>Preventive actions</h2><table><tr><th>Action</th><th>Owner</th><th>Due</th><th>Status</th></tr>{pa}</table>
<p class="muted" style="margin-top:24px">Generated {_e(_t(b.get('generated_at')))} UTC from the MI event log, approvals, war room and ServiceNow records.
A draft until the problem owner reviews it.</p></body></html>"""
