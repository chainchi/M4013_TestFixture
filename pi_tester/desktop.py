"""Remote desktop in the browser: /desktop serves noVNC (the Ubuntu package) and
/desktop/ws carries its WebSocket straight to the VNC server on the Pi (display :1,
127.0.0.1:5901). Same access rule as the terminal (a desktop is a full shell too):
the Cloudflare login, the Ethernet cable or the Wi-Fi LAN, never the setup hotspot."""

import asyncio
import os

from aiohttp import WSMsgType, web

from . import terminal

NOVNC_DIR = "/usr/share/novnc"
VNC_HOST, VNC_PORT = "127.0.0.1", 5901

_DENIED = terminal._DENIED.replace("<title>Terminal</title>", "<title>Desktop</title>") \
    .replace("Terminal not available here", "Remote desktop not available here") \
    .replace("The terminal is a full shell", "The remote desktop is a full shell") \
    .replace("/terminal</b>", "/desktop</b>")

_MISSING = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Desktop</title><body style="font:18px/1.5 system-ui,sans-serif;max-width:640px;margin:40px auto;padding:0 16px">
<h1>Remote desktop is not set up</h1><p>{why}</p>
<p>It needs the <code>novnc</code> package and a VNC server on display :1
(<code>pi-vnc.service</code>). See README, Remote desktop.</p><p><a href="/">Back</a></p>"""


def _deny(req):
    return web.Response(status=403, content_type="text/html", text=_DENIED.format(peer=req.remote))


async def h_page(req):
    if not terminal.allowed(req):
        return _deny(req)
    if not os.path.isfile(os.path.join(NOVNC_DIR, "vnc.html")):
        return web.Response(status=503, content_type="text/html", text=_MISSING.format(why="noVNC is not installed."))
    # path is relative to the page (/desktop/vnc.html -> /desktop/ws); resize=scale fits the picture to the window
    # without resizing the Pi screen (a remote resize drops other viewers while they connect)
    raise web.HTTPFound("/desktop/vnc.html?autoconnect=1&reconnect=1&resize=scale&path=ws")


async def h_file(req):
    if not terminal.allowed(req):
        return _deny(req)
    root = os.path.realpath(NOVNC_DIR)
    p = os.path.realpath(os.path.join(root, req.match_info["tail"]))
    if not p.startswith(root + os.sep) or not os.path.isfile(p):
        raise web.HTTPNotFound()
    return web.FileResponse(p, headers={"Cache-Control": "no-cache"})


async def h_ws(req):
    if not terminal.allowed(req):
        return _deny(req)
    try:
        r, w = await asyncio.wait_for(asyncio.open_connection(VNC_HOST, VNC_PORT), 5)
    except (OSError, asyncio.TimeoutError):
        return web.Response(status=503, text="the VNC server (display :1) is not running")
    ws = web.WebSocketResponse(protocols=("binary",), heartbeat=30, max_msg_size=4 * 1024 * 1024)
    await ws.prepare(req)
    print(f"desktop: opened by {terminal._who(req)}", flush=True)

    async def vnc_to_ws():
        while data := await r.read(65536):
            await ws.send_bytes(data)
        await ws.close()

    pump = asyncio.create_task(vnc_to_ws())
    try:
        async for m in ws:
            if m.type == WSMsgType.BINARY:
                w.write(m.data)
                await w.drain()
            elif m.type == WSMsgType.ERROR:
                break
    except (ConnectionError, OSError):
        pass
    finally:
        pump.cancel()
        w.close()
        print(f"desktop: closed by {terminal._who(req)}", flush=True)
    return ws


ROUTES = [
    web.get("/desktop", h_page),
    web.get("/desktop/ws", h_ws),
    web.get("/desktop/{tail:.+}", h_file),
]
