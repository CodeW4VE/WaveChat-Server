"""Bootstrap native chat using W4VE's public SDK, never its private databases."""
import json
import threading
from pathlib import Path
from .authority_client import AuthorityClient, IncompatibleAuthority, AuthorityUnavailable
from .core_api import create_router
from .core_store import Conflict, CoreStore, identifier
from .game_capture import GameCaptureConsumer, CaptureGap


class NativeChat:
    def __init__(self, client, community, path, denied_errors=(), *, capture_client=None,
                 capture_owner="", capture_origin="", capture_channel="", capture_path=None):
        self.client = client
        self.authority = AuthorityClient(client, community, denied_errors, capture_client=capture_client,
                                         capture_owner=capture_owner, capture_origin=capture_origin)
        self.store = CoreStore(path, community, self.authority.authorize,
                               self.authority.revision)
        from . import presence
        self.presence = presence.Presence()
        self.presence.names = lambda: self.servers
        presence.CURRENT = self.presence
        self.router = create_router(self.store, self.authority, self.presence)
        from .link_api import create_router as create_link_router
        self.link_router = create_link_router(self.authority)
        from .community_api import create_router as create_community_router
        self.community_router = create_community_router(self)
        # Filled by from_config: the channels this community shares, and the
        # hub address a joining server is told to talk to.
        self.channels = []
        self.public_url = ""
        # The channel a joined server publishes its public chat to: the one
        # this hub's own server's chat goes to, so the community reads as one.
        self.publish_channel = capture_channel
        self.servers = {}
        self.servers_bound = threading.Event()
        self.discord_bridge = False     # set by the bridge when it runs
        self.home = ""                  # this hub's own server's instance
        self.capture = None
        self.capture_problem = ""
        self.capture_stop = threading.Event()
        self.capture_thread = None
        if capture_client is not None:
            identifier(capture_channel)
            if capture_path is None or not capture_owner or not capture_origin:
                raise ValueError("capture requires a paired origin, channel and cursor path")
            self.capture = GameCaptureConsumer(capture_client, self.authority, self.store, capture_path, capture_channel)
            self.capture_problem = "game capture consumer has not completed its first poll"

    def from_discord(self, discord_id, name, body, reply_to=None):
        """A line from the Discord bridge channel, for every server's players.

        reply_to: the hub message it answers, when Discord says it is a reply
        to a line the hub knows."""
        from .core_store import BridgeActor, DISCORD_ORIGIN
        channel = self.publish_channel or (self.channels[0][0] if self.channels else "")
        if not channel:
            return None
        actor = BridgeActor(self.authority.community, "discord:" + str(discord_id),
                            str(name)[:64] or "discord", DISCORD_ORIGIN)
        import uuid
        try:
            return self.store.create(actor, channel, body, uuid.uuid4().hex, reply_to)
        except Exception:
            if reply_to is None:
                raise
            # The answered line is gone or hidden: the words still arrive.
            return self.store.create(actor, channel, body, uuid.uuid4().hex)

    def from_upload(self, subject, name, body):
        """A picture a player sent from the game, for every server and Discord.

        Said on the server the player is on right now (the servers' own
        rosters say which), or this hub's own server when none does."""
        from .core_store import VouchedActor
        import uuid
        channel = self.publish_channel or (self.channels[0][0] if self.channels else "")
        if not channel:
            return None
        where = self.presence.where(subject.split(":", 1)[-1])
        origin = where[0] if where else self.home
        actor = VouchedActor(self.authority.community, subject, str(name)[:64], origin)
        return self.store.create(actor, channel, body, uuid.uuid4().hex)

    def react_from_discord(self, discord_id, name, message_id, emoji, active):
        """A reaction added or taken away in Discord, on the line it belongs to."""
        from .core_store import BridgeActor, DISCORD_ORIGIN
        import uuid
        actor = BridgeActor(self.authority.community, "discord:" + str(discord_id),
                            str(name)[:64] or "discord", DISCORD_ORIGIN)
        return self.store.react(actor, message_id, emoji, active, uuid.uuid4().hex)

    def change_from_discord(self, discord_id, name, message_id, body=None):
        """An edit (or, with no body, a deletion) made in Discord, for every server."""
        from .core_store import BridgeActor, DISCORD_ORIGIN
        import uuid
        revision = self.store.revision_of(message_id)
        if revision is None:
            return None
        actor = BridgeActor(self.authority.community, "discord:" + str(discord_id),
                            str(name)[:64] or "discord", DISCORD_ORIGIN)
        if body is None:
            return self.store.delete(actor, message_id, revision, uuid.uuid4().hex)
        return self.store.edit(actor, message_id, body, revision, uuid.uuid4().hex)

    def bind_instance(self, instance):
        """Route every shared channel to and from one paired server."""
        for channel, title in self.channels:
            self.store.configure_channel(channel, title)
            self.store.configure_binding("minecraft:" + instance + ":" + channel,
                                         channel, instance,
                                         ["created", "edited", "deleted", "reaction"],
                                         delivery_mode="live", delivery_ttl=30, migrate_delivery=True)

    def bind_community(self):
        """Every server W4VE says is in the community gets the shared channels.

        W4VE is the truth: a server joined while the hub was down is bound on
        the next start, without anybody telling the hub about it.
        """
        servers = self.authority.community_servers()
        for server in servers:
            if server["enabled"]:
                self.bind_instance(server["instance"])
        self.servers = {server["instance"]: server["name"] for server in servers if server["enabled"]}
        self.servers_bound.set()
        return servers

    def start_binding(self):
        if not self.channels:
            return
        def bind():
            while not self.capture_stop.is_set() and not self.servers_bound.is_set():
                try:
                    self.bind_community()
                except Exception:
                    self.capture_stop.wait(30)
        threading.Thread(target=bind, name="wavechat-community-bind", daemon=True).start()

    def start_capture(self):
        if self.capture is None or self.capture_thread is not None:
            return
        def consume():
            while not self.capture_stop.is_set():
                try:
                    self.capture.tick()
                    self.capture_problem = ""
                except CaptureGap:
                    self.capture_problem = "game capture cursor requires reconciliation"
                except AuthorityUnavailable:
                    self.capture_problem = "W4VE game capture unavailable"
                except Exception:
                    self.capture_problem = "game capture consumer failed; inspect its configuration and storage"
                self.capture_stop.wait(1)
        self.capture_thread = threading.Thread(target=consume, name="wavechat-game-capture", daemon=True)
        self.capture_thread.start()

    def stop_capture(self):
        self.capture_stop.set()
        if self.capture_thread is not None:
            self.capture_thread.join(timeout=10)

    def status(self):
        problem = ""
        try:
            self.authority.require_compatible()
            ready = True
        except IncompatibleAuthority as incompatible:
            ready, problem = False, str(incompatible)
        except Exception:
            ready, problem = False, "W4VE identity service unavailable"
        if ready and self.capture is not None and self.capture_problem:
            ready, problem = False, self.capture_problem
        return {"ready": ready, "community": self.authority.community,
                "problem": problem}


FIX_DOCS = "https://docs.w4ve.xyz/guide/w4ve/fixes.html"


def from_config(config):
    if not config.NATIVE_CHAT_ENABLED:
        return None, "native chat is not configured"
    community, resources = config.COMMUNITY, []
    pairing = getattr(config, "PAIRING_CONFIG", "")
    # 20-dic, clean VPS: an http address gave "pairing configuration is
    # invalid or missing" and nothing in the logs. W4VE does not write the
    # pairing for an http address on purpose, so say that, with the way out.
    public_url = str(getattr(config, "PUBLIC_URL", "") or "")
    if not public_url.startswith("https://"):
        return None, ("[HTTPS-NEEDED] community chat needs an https:// public address, this hub has "
                      f"{public_url or 'none'}. Fix: give it one (`w4ve configure wavechat-server "
                      "--set public_url=https://...`, a free name.sslip.io works) or turn it off "
                      f"(`--set native_chat=no`). {FIX_DOCS}#https-needed")
    if pairing and not Path(pairing).exists():
        return None, ("[PAIRING-STALE] the pairing file W4VE writes is not there yet. Fix: "
                      f"`w4ve configure wavechat-server` and `w4ve restart`. {FIX_DOCS}#pairing-stale")
    if pairing:
        try:
            path = Path(pairing)
            if path.stat().st_size > 16384:
                raise ValueError("large pairing config")
            binding = json.loads(path.read_text(encoding="utf-8"))
            if (binding.get("schema") != 1 or binding.get("owner") != "wavechat-server"
                    or binding.get("audience") != "wavechat" or "secret" in binding
                    or binding.get("public_url") != config.PUBLIC_URL):
                raise ValueError("invalid consumer binding")
            if community and community != binding["community"]:
                raise ValueError("community mismatch")
            community = identifier(binding["community"])
            identifier(binding["instance"])
            resources = binding["resources"]
            if not isinstance(resources, list) or not 1 <= len(resources) <= 64:
                raise ValueError("invalid resources")
            channels = []
            for resource in resources:
                rid = resource["id"]
                if not rid.startswith("channel:"):
                    raise ValueError("unexpected resource")
                channels.append((identifier(rid[len("channel:"):]), resource["name"]))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            reason = ("it was written for another public address" if "binding" in str(exc)
                      else str(exc) or exc.__class__.__name__)
            return None, (f"[PAIRING-STALE] the pairing file does not match this hub ({reason}). Fix: "
                          f"`w4ve configure wavechat-server` and `w4ve restart`. {FIX_DOCS}#pairing-stale")
    if not community or not config.IDENTITY_TOKEN:
        return None, "native chat requires a community and W4VE service credential"
    try:
        from w4ve_client import W4VE, Denied
        client = W4VE(root=config.ROOT, address=config.IDENTITY_ADDRESS or None,
                      token=config.IDENTITY_TOKEN, timeout=2)
        capture_channel = getattr(config, "CAPTURE_CHANNEL", "")
        capture_options = {}
        if capture_channel:
            if not pairing or not getattr(config, "EVENTS_TOKEN", ""):
                return None, "game capture requires local pairing and a W4VE event reader grant"
            if capture_channel not in {channel for channel, _ in channels}:
                return None, "game capture channel is not declared by this pairing"
            capture_options = {"capture_client": W4VE(root=config.ROOT,
                address=getattr(config, "EVENTS_ADDRESS", "") or None,
                token=config.EVENTS_TOKEN, timeout=2), "capture_owner": "wavechat-server",
                "capture_origin": binding["instance"], "capture_channel": capture_channel,
                "capture_path": config.CAPTURE_DB}
        native = NativeChat(client, community, config.CHAT_DB, (Denied,), **capture_options)
        native.public_url = config.PUBLIC_URL
        if pairing:
            native.channels = channels
            native.home = binding["instance"]
            native.bind_instance(binding["instance"])
        return native, ""
    except ImportError:
        return None, "W4VE client SDK is unavailable"
    except (ValueError, OSError, Conflict):
        return None, "native chat configuration or data directory is invalid"
