"""AG-UI endpoints (hybrid: only where people work with agents; see mi/agui.py)."""
from __future__ import annotations

from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import StreamingResponse

from mi import agui

router = APIRouter()
HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}     # nginx: don't buffer the stream


def _user(request: Request) -> dict:
    from mi.api.app import need_user
    return need_user(request)


@router.post("/agui/commander")
async def commander(request: Request, body: dict = Body(...)) -> StreamingResponse:
    """AG-UI run of the MI Commander: RunAgentInput in, AG-UI events out (SSE). forwardedProps.incident scopes it to
    one MI; resume answers the approval interrupts of the previous run."""
    u = _user(request)
    try:
        inp = agui.T.RunAgentInput.model_validate({"state": {}, "tools": [], "context": [], "forwardedProps": {},
                                                   "messages": [], **body})
    except Exception as exc:
        raise HTTPException(400, f"not an AG-UI RunAgentInput: {exc}".splitlines()[0][:300])
    from mi.api.app import decide_as

    async def decide(aid: str, decision: str, reason: str):
        return await decide_as(u, aid, decision, reason)

    return StreamingResponse(agui.commander(inp, u, decide), media_type=agui.CONTENT_TYPE, headers=HEADERS)


@router.get("/agui/mi/{number}/stream")
async def mi_stream(number: str, request: Request) -> StreamingResponse:
    """Live AG-UI stream of one MI: steps per stage, tool calls, findings, approvals, shared state."""
    _user(request)
    return StreamingResponse(agui.live(number, request.is_disconnected), media_type=agui.CONTENT_TYPE, headers=HEADERS)
