"""Native chat routes, independent of music and Discord. Identity comes from W4VE."""
import json
import time
from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool
from .authority_client import AuthorityUnavailable, IncompatibleAuthority
from .core_store import Conflict, Denied, connected_contexts


# 20-dic, security review for strangers: a player's session could post
# 8000-character messages as fast as it liked, past Minecraft's own spam
# kick, and every server, Discord and the database took all of it. Generous
# for a person typing (and for edits), short for a script.
WRITE_LIMITS = ((8, 10.0), (120, 300.0))
REACT_LIMITS = ((30, 10.0), (300, 300.0))


def create_router(store, authority, presence=None, clock=time.monotonic):
    router = APIRouter(prefix="/v2/chat")
    recent = {}

    def slow_down(bound, kind, limits):
        now = clock()
        longest = max(span for _, span in limits)
        hits = [moment for moment in recent.get((kind, bound.subject), ()) if now - moment < longest]
        for count, span in limits:
            if sum(1 for moment in hits if now - moment < span) >= count:
                recent[(kind, bound.subject)] = hits
                raise HTTPException(429, "too many messages, slow down", headers={"Retry-After": str(int(span))})
        hits.append(now)
        recent[(kind, bound.subject)] = hits
        if len(recent) > 20000:
            for key in [key for key, moments in recent.items() if not moments or now - moments[-1] > 300.0]:
                recent.pop(key, None)

    async def payload(request, required, optional=()):
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 16384:
                raise HTTPException(413, "request too large")
            raw.extend(chunk)
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeError, RecursionError):
            raise HTTPException(400, "invalid request") from None
        if not isinstance(data, dict) or not set(required) <= data.keys() or not data.keys() <= set(required) | set(optional):
            raise HTTPException(400, "invalid request fields")
        return data

    def actor(request):
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            raise HTTPException(401, "player session required")
        try:
            return authority.bind(header[7:])
        except Denied:
            raise HTTPException(401, "player session unavailable") from None
        except IncompatibleAuthority as incompatible:
            raise HTTPException(503, str(incompatible)) from None
        except AuthorityUnavailable:
            raise HTTPException(503, "W4VE identity unavailable") from None

    def instance(request):
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            raise HTTPException(401, "instance session required")
        try:
            return authority.bind_instance(header[7:])
        except Denied:
            raise HTTPException(401, "instance session unavailable") from None
        except IncompatibleAuthority as incompatible:
            raise HTTPException(503, str(incompatible)) from None
        except AuthorityUnavailable:
            raise HTTPException(503, "W4VE identity unavailable") from None

    def execute(action):
        try:
            return action()
        except Denied:
            raise HTTPException(403, "operation not allowed") from None
        except Conflict:
            raise HTTPException(409, "operation conflicts with current state") from None
        except IncompatibleAuthority as incompatible:
            raise HTTPException(503, str(incompatible)) from None
        except AuthorityUnavailable:
            raise HTTPException(503, "W4VE identity unavailable") from None
        except (ValueError, TypeError):
            raise HTTPException(400, "invalid operation") from None

    @router.post("/session")
    async def session(request: Request):
        data = await payload(request, {"proof"})
        try:
            bound, expires = await run_in_threadpool(authority.exchange_session, data["proof"])
            return {"token": bound.credential, "community": bound.community, "subject": bound.subject,
                    "name": bound.name, "origin": bound.origin, "connection": bound.connection, "expires": expires}
        except Denied:
            raise HTTPException(401, "player proof refused") from None
        except IncompatibleAuthority as incompatible:
            raise HTTPException(503, str(incompatible)) from None
        except AuthorityUnavailable:
            raise HTTPException(503, "W4VE identity unavailable") from None

    @router.get("/events")
    async def events(request: Request, cursor: int = 0, generation: str = ""):
        return await run_in_threadpool(lambda: execute(lambda: store.events(actor(request), cursor, generation)))

    @router.get('/profile')
    async def own_profile(request: Request):
        return await run_in_threadpool(lambda: execute(lambda: authority.own_profile(actor(request))))

    @router.post('/profile')
    async def update_profile(request: Request):
        data = await payload(request, {'display_name', 'bio', 'revision'})
        return await run_in_threadpool(lambda: execute(lambda: authority.own_profile(actor(request),
            {'display_name': data['display_name'], 'bio': data['bio']}, data['revision'])))

    @router.post("/transport/session")
    async def instance_session(request: Request):
        data = await payload(request, {"proof"})
        try:
            bound, expires = await run_in_threadpool(authority.exchange_instance, data["proof"])
            return {"token": bound.credential, "kind": "instance", "community": bound.community,
                    "instance": bound.instance, "expires": expires}
        except Denied:
            raise HTTPException(401, "instance proof refused") from None
        except IncompatibleAuthority as incompatible:
            raise HTTPException(503, str(incompatible)) from None
        except AuthorityUnavailable:
            raise HTTPException(503, "W4VE identity unavailable") from None

    @router.post("/transport/claim")
    async def claim(request: Request):
        bound = await run_in_threadpool(instance, request)
        data = await payload(request, {"players"}, {"contexts"})
        execute(lambda: authority.validate_roster(data["players"]))
        if "contexts" in data:
            execute(lambda: connected_contexts(data["contexts"], data["players"], complete=True))
        if presence is not None:
            # The server's own list of who is on it: the only presence the
            # hub believes (see presence.py).
            presence.seen(bound.instance, data["players"])
        return await run_in_threadpool(lambda: execute(lambda: {"deliveries": store.claim_deliveries(
            bound.instance, lambda channel: authority.recipients(bound, channel, data["players"]), contexts=data.get("contexts"))}))

    @router.post("/transport/receipt")
    async def receipt(request: Request):
        bound = await run_in_threadpool(instance, request)
        data = await payload(request, {"id", "lease", "players"})
        return await run_in_threadpool(lambda: execute(lambda: store.receipt_delivery(
            bound.instance, data["id"], data["lease"], data["players"])))

    @router.post("/transport/validate")
    async def validate_delivery(request: Request):
        bound = await run_in_threadpool(instance, request)
        data = await payload(request, {"id", "lease"}, {"contexts"})
        return await run_in_threadpool(lambda: execute(lambda: store.delivery_audience(
            bound.instance, data["id"], data["lease"],
            lambda channel, players: authority.recipients(bound, channel, players), contexts=data.get("contexts"))))

    @router.post("/transport/system")
    async def system(request: Request):
        """A server's own lines (joins, leaves, deaths, start and stop), already
        shown to its players, for the other servers and Discord."""
        bound = await run_in_threadpool(instance, request)
        data = await payload(request, {"channel", "name", "text", "nonce"})
        def announce():
            from .core_store import SystemActor
            if not isinstance(data["name"], str) or not 1 <= len(data["name"]) <= 64:
                raise ValueError("invalid server name")
            actor = SystemActor(bound.community, "server:" + bound.instance, data["name"], bound.instance)
            return store.create(actor, data["channel"], data["text"], data["nonce"], already_delivered=True)
        return await run_in_threadpool(lambda: execute(announce))

    @router.post("/transport/capture")
    async def capture(request: Request):
        bound = await run_in_threadpool(instance, request)
        data = await payload(request, {"proof", "channel", "body", "nonce"})
        def captured():
            player = authority.exchange(data["proof"])
            if player.origin != bound.instance or player.community != bound.community:
                raise Denied("capture belongs to another instance")
            player_uuid = player.subject.removeprefix("minecraft:")
            if player_uuid not in authority.recipients(bound, data["channel"], [player_uuid]):
                raise Denied("capture channel is not shared by this instance")
            # Only the paired companion attests that the game already showed it.
            return store.create(player, data["channel"], data["body"], data["nonce"], already_delivered=True)
        return await run_in_threadpool(lambda: execute(captured))

    @router.get("/channels")
    async def channels(request: Request):
        return await run_in_threadpool(lambda: execute(lambda: {"channels": store.channels(actor(request))}))

    @router.get('/history')
    async def history(request: Request, channel: str, before: int = 0, generation: str = '', limit: int = 50):
        return await run_in_threadpool(lambda: execute(lambda: store.history(actor(request), channel, before, generation, limit)))

    @router.get("/filters")
    async def filters(request: Request):
        return await run_in_threadpool(lambda: execute(lambda: store.filters(actor(request))))

    @router.post("/filters")
    async def set_filter(request: Request):
        bound = await run_in_threadpool(actor, request)
        data = await payload(request, {"origin", "mode"})
        return await run_in_threadpool(lambda: execute(lambda: store.set_filter(bound, data["origin"], data["mode"])))

    @router.post("/transport/leave")
    async def leave(request: Request):
        bound = await run_in_threadpool(instance, request)
        data = await payload(request, {"player"}, {"connection"})
        return await run_in_threadpool(lambda: execute(lambda: store.clear_temporary_filters(bound.instance, data["player"], data.get("connection", ""))))

    @router.post("/transport/start")
    async def start(request: Request):
        bound = await run_in_threadpool(instance, request)
        await payload(request, set())
        return await run_in_threadpool(lambda: execute(lambda: store.clear_temporary_filters(bound.instance)))

    @router.get("/messages/{message_id}")
    async def message(request: Request, message_id: str):
        return await run_in_threadpool(lambda: execute(lambda: store.get(actor(request), message_id)))

    @router.post("/messages")
    async def create(request: Request):
        bound = await run_in_threadpool(actor, request)
        slow_down(bound, "write", WRITE_LIMITS)
        data = await payload(request, {"channel", "body", "nonce"}, {"reply_to"})
        return await run_in_threadpool(lambda: execute(lambda: store.create(bound, data["channel"], data["body"], data["nonce"], data.get("reply_to"))))

    @router.post("/messages/{message_id}/edit")
    async def edit(request: Request, message_id: str):
        bound = await run_in_threadpool(actor, request)
        slow_down(bound, "write", WRITE_LIMITS)
        data = await payload(request, {"body", "revision", "nonce"})
        return await run_in_threadpool(lambda: execute(lambda: store.edit(bound, message_id, data["body"], data["revision"], data["nonce"])))

    @router.post("/messages/{message_id}/delete")
    async def delete(request: Request, message_id: str):
        bound = await run_in_threadpool(actor, request)
        data = await payload(request, {"revision", "nonce"})
        return await run_in_threadpool(lambda: execute(lambda: store.delete(bound, message_id, data["revision"], data["nonce"])))

    @router.post("/messages/{message_id}/react")
    async def react(request: Request, message_id: str):
        bound = await run_in_threadpool(actor, request)
        slow_down(bound, "react", REACT_LIMITS)
        data = await payload(request, {"emoji", "active", "nonce"})
        return await run_in_threadpool(lambda: execute(lambda: store.react(bound, message_id, data["emoji"], data["active"], data["nonce"])))

    return router
