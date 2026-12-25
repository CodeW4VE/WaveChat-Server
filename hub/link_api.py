"""Linking a player's Minecraft and Discord accounts, from the game side.

The player is whoever the paired server says is connected (a native chat
session); nothing in a request names an account. The Discord side of the same
link lives in `link_commands.py`, behind the bot.
"""
import json
from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool
from .authority_client import AuthorityUnavailable, IncompatibleAuthority, LinkThrottled
from .core_store import Denied


def create_router(authority):
    router = APIRouter(prefix="/v2/link")

    async def body(request, required):
        raw = await request.body()
        if len(raw) > 2048:
            raise HTTPException(413, "request too large")
        try:
            data = json.loads(raw or b"{}")
        except (ValueError, UnicodeError):
            raise HTTPException(400, "invalid request") from None
        if not isinstance(data, dict) or set(data) != set(required):
            raise HTTPException(400, "invalid request fields")
        return data

    async def run(request, action):
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            raise HTTPException(401, "player session required")
        try:
            actor = await run_in_threadpool(authority.bind, header[7:])
            return await run_in_threadpool(action, actor)
        except LinkThrottled:
            raise HTTPException(429, "too many wrong codes, try again in a few minutes") from None
        except Denied:
            raise HTTPException(403, "that code is not valid or has expired") from None
        except ValueError:
            raise HTTPException(400, "that is not a link code") from None
        except IncompatibleAuthority as incompatible:
            raise HTTPException(503, str(incompatible)) from None
        except AuthorityUnavailable:
            raise HTTPException(503, "W4VE identity unavailable") from None

    @router.get("/status")
    async def status(request: Request):
        link = await run(request, authority.link_status)
        return {"linked": link is not None, **(link or {})}

    @router.post("/code")
    async def code(request: Request):
        await body(request, ())
        return await run(request, authority.link_code)

    @router.post("/confirm")
    async def confirm(request: Request):
        data = await body(request, ("code",))
        from .link_commands import looks_like_code
        if not looks_like_code(data["code"]):
            raise HTTPException(400, "a link code is six letters and numbers, like 4K7-29P")
        return await run(request, lambda actor: authority.link_confirm(actor, data["code"]))

    @router.post("/remove")
    async def remove(request: Request):
        await body(request, ())
        return {"removed": await run(request, authority.unlink)}

    return router
