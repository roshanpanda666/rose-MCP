"""Neuron view: a living graph of ROSE's tool calls, drawn on a canvas at http://127.0.0.1:<port>/neuron.

Each tool group is a dendrite and each tool that has been called grows a synapse on it. A call that starts sends
a spike down its dendrite into the soma; enough spikes close together push the soma over threshold and it fires
an action potential. A call that finishes sends a pulse down the axon: teal when it worked, red when it failed.

The drawing lives in rose/assets/neuron-view.js, shared with ROSE Desktop (below "Rose's mind") and the phone
app's mind map. Routes, all laptop only (404 through the tunnel, see fingerprint.is_local):
  /neuron          full-window page (live over server-sent events)
  /neuron/events   the event stream
  /neuron/poll     ?since=<seq> -> {seq, events}: for the dashboard and the phone backend (other processes);
                   &for=phone answers 423 while the phone is locked or lost mode is on
  /neuron/view.js  the shared script
Events come from rose.pulse and carry no args or results.
"""

from __future__ import annotations

import secrets
from pathlib import Path

PATH = "/neuron"
EVENTS_PATH = "/neuron/events"
POLL_PATH = "/neuron/poll"
SCRIPT_PATH = "/neuron/view.js"
SCRIPT_FILE = Path(__file__).parent / "assets" / "neuron-view.js"

_CSP = ("default-src 'none'; script-src 'self' 'nonce-{n}'; style-src 'unsafe-inline'; connect-src 'self'; "
        "base-uri 'none'; frame-ancestors 'none'; form-action 'none'")


def headers(nonce: str) -> dict:
    return {"X-Frame-Options": "DENY", "Content-Security-Policy": _CSP.format(n=nonce), "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"}


def page() -> tuple[str, str]:
    """(html, CSP nonce)."""
    nonce = secrets.token_urlsafe(16)
    return (_HTML.replace("__NONCE__", nonce).replace("__EVENTS__", EVENTS_PATH)
            .replace("__SCRIPT__", SCRIPT_PATH)), nonce


def add_routes(mcp) -> None:
    from starlette.requests import Request
    from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse

    from rose import fingerprint, pulse

    def nope():
        return PlainTextResponse("Not found", 404)

    @mcp.custom_route(PATH, methods=["GET"], include_in_schema=False)
    async def neuron_page(request: Request):
        if not fingerprint.is_local(request):
            return nope()
        html, nonce = page()
        return HTMLResponse(html, headers=headers(nonce))

    @mcp.custom_route(SCRIPT_PATH, methods=["GET"], include_in_schema=False)
    async def neuron_script(request: Request):
        if not fingerprint.is_local(request):
            return nope()
        return Response(SCRIPT_FILE.read_bytes(), media_type="text/javascript",
                        headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"})

    @mcp.custom_route(EVENTS_PATH, methods=["GET"], include_in_schema=False)
    async def neuron_events(request: Request):
        if not fingerprint.is_local(request):
            return nope()
        return StreamingResponse(pulse.stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @mcp.custom_route(POLL_PATH, methods=["GET"], include_in_schema=False)
    async def neuron_poll(request: Request):
        if not fingerprint.is_local(request):
            return nope()
        try:
            since = int(request.query_params.get("since", "0"))
        except ValueError:
            since = 0
        if request.query_params.get("for") == "phone":  # the phone app: same rule as its tool calls
            from starlette.concurrency import run_in_threadpool
            if fingerprint.lost_armed() or await run_in_threadpool(fingerprint.lock_state) == "locked":
                return JSONResponse({"error": "The phone is locked."}, 423)
        return JSONResponse(pulse.poll(since), headers={"Cache-Control": "no-store"})


_HTML = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ROSE · neuron</title>
<style>html,body{margin:0;height:100%;background:#07060c;overflow:hidden}#n{position:fixed;inset:0}</style>
</head><body><div id="n"></div>
<script src="__SCRIPT__"></script>
<script nonce="__NONCE__">
"use strict";
const view = RoseNeuron.mount(document.getElementById("n"));
const es = new EventSource("__EVENTS__");
es.onopen = () => view.status("live · " + location.host, true);
es.onerror = () => view.status("reconnecting…", false);
es.onmessage = (m) => { let e; try { e = JSON.parse(m.data); } catch (_) { return; } view.push(e, !!e.replay); };
</script></body></html>
"""
