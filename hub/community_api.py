"""Other servers joining this hub's community, with a code and nothing else.

The operator of the paired server runs `w4ve community invite cmp` and gets a
code; on the new server `w4ve join <this hub> <code>` posts it here. W4VE
decides whether the code is good. What comes back is the identity file the
companion mod reads, so the new server's players are the same players as
everywhere else in the community, and nobody copied an ID between machines.
"""
import json
import re
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from .authority_client import AuthorityUnavailable, IncompatibleAuthority, LinkThrottled
from .core_store import Denied
from .presence import board_entries

INVITE = re.compile(r"W4-[2-9A-Z]{4}-[2-9A-Z]{4}")


def create_router(native):
    router = APIRouter(prefix="/v2/community")

    @router.post("/join")
    async def join(request: Request):
        raw = await request.body()
        if len(raw) > 512:
            raise HTTPException(413, "request too large")
        try:
            data = json.loads(raw or b"{}")
        except (ValueError, UnicodeError):
            raise HTTPException(400, "invalid request") from None
        if not isinstance(data, dict) or set(data) != {"code"} or not isinstance(data["code"], str):
            raise HTTPException(400, "invalid request fields")
        code = data["code"].strip().upper()
        if not INVITE.fullmatch(code):
            raise HTTPException(400, "a join code looks like W4-7K2P-9QXM")
        if not native.channels or not native.public_url:
            raise HTTPException(503, "this hub is not paired with its own server yet")
        try:
            joined = await run_in_threadpool(native.authority.join_server, code)
        except LinkThrottled:
            raise HTTPException(429, "too many wrong codes, try again in ten minutes") from None
        except Denied:
            raise HTTPException(403, "that code is not valid, was already used, or has expired") from None
        except ValueError as refused:
            raise HTTPException(409, str(refused) or "that join was refused") from None
        except IncompatibleAuthority as incompatible:
            raise HTTPException(503, str(incompatible)) from None
        except AuthorityUnavailable:
            raise HTTPException(503, "W4VE identity unavailable") from None
        try:
            await run_in_threadpool(native.bind_instance, joined["instance"])
            native.servers[joined["instance"]] = joined["name"]
        except Exception:
            # The server is in the community either way; the next start of
            # the hub binds it from W4VE's list.
            pass
        identity = {"schema": 1, "owner": "wavechat-server", "audience": "wavechat",
                    "community": native.authority.community, "instance": joined["instance"],
                    "secret": joined["secret"], "public_url": native.public_url,
                    "resources": [{"id": "channel:" + cid, "name": title} for cid, title in native.channels]}
        channel = native.publish_channel or native.channels[0][0]
        return JSONResponse({"name": joined["name"], "identity": identity, "channel": channel,
                             "companion": native.public_url.rstrip("/") + "/dl/latest.json"},
                            headers={"Cache-Control": "no-store"})

    @router.get("/servers")
    async def servers():
        """Names players type and see: `/chat cmp off`, the [cmp] label."""
        try:
            listed = await run_in_threadpool(native.authority.community_servers)
        except (AuthorityUnavailable, IncompatibleAuthority, Denied):
            listed = [{"instance": instance, "name": name, "enabled": True, "color": "gray", "label": name}
                      for instance, name in native.servers.items()]
        servers = [{"instance": row["instance"], "name": row["name"],
                    "color": row["color"], "label": row["label"]}
                   for row in listed if row["enabled"]]
        if native.discord_bridge:
            # Discord is one more place lines come from: [dc] in blue, the
            # way MineWave has always shown it, and /chat discord off works.
            servers.append({"instance": "discord", "name": "discord", "color": "blue", "label": "dc"})
        return {"servers": servers}

    def instance(request):
        """The community server asking, from its W4VE instance session."""
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            raise HTTPException(401, "instance session required")
        try:
            return native.authority.bind_instance(header[7:])
        except Denied:
            raise HTTPException(401, "instance session unavailable") from None
        except IncompatibleAuthority as incompatible:
            raise HTTPException(503, str(incompatible)) from None
        except AuthorityUnavailable:
            raise HTTPException(503, "W4VE identity unavailable") from None

    @router.post("/presence")
    async def presence(request: Request):
        """A server's own list of who is on it, for the community board."""
        raw = await request.body()
        if len(raw) > 16384:
            raise HTTPException(413, "request too large")
        bound = await run_in_threadpool(instance, request)
        try:
            data = json.loads(raw or b"{}")
            if not isinstance(data, dict) or set(data) != {"players"}:
                raise ValueError
            board_entries(data["players"])
        except (ValueError, UnicodeError, RecursionError):
            raise HTTPException(400, "invalid presence report") from None
        native.presence.report(bound.instance, data["players"])
        return {"ok": True}

    @router.get("/board")
    async def board(request: Request):
        """Every server of the community and who is on it, for a server to show.

        `players` is None for a server whose W4VE has not reported lately:
        unknown is not the same as empty, and the board should say so.
        """
        bound = await run_in_threadpool(instance, request)
        try:
            listed = await run_in_threadpool(native.authority.community_servers)
        except (AuthorityUnavailable, IncompatibleAuthority, Denied):
            listed = [{"instance": key, "name": name, "enabled": True, "color": "gray", "label": name}
                      for key, name in native.servers.items()]
        servers = [{"instance": row["instance"], "name": row["name"], "color": row["color"],
                    "label": row["label"], "players": native.presence.board(row["instance"])}
                   for row in listed if row["enabled"]]
        return JSONResponse({"you": bound.instance, "servers": servers},
                            headers={"Cache-Control": "no-store"})

    return router
