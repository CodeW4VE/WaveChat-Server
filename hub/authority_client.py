"""WaveChat domain adapter over W4VE's public client SDK, without private-file reads."""
from dataclasses import dataclass, field
import re
from .core_store import Actor, CapturedActor, Denied, Conflict, identifier


@dataclass(frozen=True)
class Instance:
    community: str
    instance: str
    credential: str = field(repr=False, compare=False)


class AuthorityUnavailable(Exception):
    pass


class IncompatibleAuthority(AuthorityUnavailable):
    def __init__(self):
        super().__init__("W4VE identity capabilities are incompatible; update W4VE")


REQUIRED_CAPABILITIES = ("player_proof", "instance_sessions", "connection_context",
                         "resource_recipients", "policy_revision")


class AuthorityClient:
    def __init__(self, client, community, denied_errors=(), *, capture_client=None,
                 capture_owner="", capture_origin=""):
        self.client = client
        self.community = identifier(community)
        self.denied_errors = denied_errors
        self.audience = "wavechat"
        self.capture_client = capture_client
        self.capture_owner = capture_owner
        self.capture_origin = capture_origin
        # Called with each link that took an older one away, from whichever
        # side it was made, so the account that lost it can be told.
        self.link_listeners = []

    def captured_actor(self, epoch, boot, event_id, channel):
        """Resolve a trusted reference with a different, event-reader credential."""
        if self.capture_client is None or not self.capture_owner or not self.capture_origin:
            raise AuthorityUnavailable("W4VE captured chat is not configured")
        for value in (epoch, boot, event_id):
            if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value):
                raise ValueError("invalid capture reference")
        identifier(channel)
        try:
            answer = self.capture_client.game_event_authorize_chat(
                epoch, boot, event_id, self.capture_owner, "channel:" + channel)
        except self.denied_errors:
            raise Denied("capture unavailable") from None
        except Exception:
            raise AuthorityUnavailable("W4VE captured chat unavailable") from None
        try:
            if (answer["ok"] is not True or answer["allowed"] is not True
                    or answer["kind"] != "captured-chat" or answer["community"] != self.community
                    or answer["origin"] != self.capture_origin or answer["audience"] != self.audience
                    or answer["resource"] != "channel:" + channel):
                raise Denied("captured actor or channel is not authorized")
            event, data = answer["event"], answer["event"]["data"]
            if (type(event["schema"]) is not int or event["schema"] != 1
                    or event["boot"] != boot or event["id"] != event_id or event["kind"] != "player.chat"
                    or type(event["occurred"]) is not int or event["occurred"] < 0
                    or not isinstance(data["uuid"], str) or not re.fullmatch(r"[0-9a-f]{32}", data["uuid"])
                    or answer["subject"] != "minecraft:" + data["uuid"]
                    or answer["name"] != data["name"] or answer["connection"] != data["connection"]
                    or not isinstance(data["name"], str) or not re.fullmatch(r"[A-Za-z0-9_]{1,16}", data["name"])
                    or not isinstance(data["connection"], str) or not re.fullmatch(r"[0-9a-f]{32}", data["connection"])
                    or not isinstance(data["text"], str) or not 1 <= len(data["text"]) <= 256
                    or not isinstance(data["signature_sha256"], str)
                    or (data["signature_sha256"] and not re.fullmatch(r"[0-9a-f]{64}", data["signature_sha256"]))
                    or not isinstance(answer["policy_revision"], str) or not answer["policy_revision"]):
                raise ValueError()
            actor = CapturedActor(self.community, answer["subject"], data["name"], self.capture_origin,
                                  "", data["connection"], epoch, boot, event_id, self.capture_owner,
                                  channel, data["text"], event["occurred"], data["signature_sha256"])
            return actor, answer["policy_revision"]
        except (KeyError, TypeError, ValueError):
            raise AuthorityUnavailable("invalid W4VE capture response") from None

    def _raw_call(self, method, *args):
        try:
            return getattr(self.client, method)(*args)
        except self.denied_errors:
            raise Denied("player session unavailable") from None
        except Exception:
            # SDK/network failure must never fall back to a permissive policy.
            raise AuthorityUnavailable("W4VE identity service unavailable") from None

    def require_compatible(self):
        answer = self._raw_call("identity_health")
        if (not isinstance(answer, dict) or answer.get("ok") is not True
                or answer.get("service") != "identity" or type(answer.get("schema")) is not int
                or answer["schema"] != 1):
            raise IncompatibleAuthority()
        capabilities = answer.get("capabilities")
        if (not isinstance(capabilities, dict) or any(
                type(capabilities.get(name)) is not int or capabilities[name] != 1
                for name in REQUIRED_CAPABILITIES)):
            raise IncompatibleAuthority()

    def _call(self, method, *args):
        # No positive cache: guardian/API replacement must not leave previously
        # issued sessions operating on a runtime with weaker guarantees.
        self.require_compatible()
        return self._raw_call(method, *args)

    def _profile(self, credential):
        if not isinstance(credential, str) or not 1 <= len(credential) <= 128:
            raise Denied("W4VE player session required")
        claims = self._call("identity_inspect", credential, self.audience)
        if not isinstance(claims, dict):
            raise AuthorityUnavailable("invalid identity service response")
        if claims.get("community") != self.community or claims.get("audience") != self.audience:
            raise Denied("player belongs to another community")
        try:
            identifier(claims["subject"])
            identifier(claims["origin"])
            # Legacy sessions explicitly return an empty context. An absent
            # field means the runtime did not preserve the signed connection.
            connection = claims["connection"]
            if not isinstance(connection, str) or (connection and not re.fullmatch(r"[0-9a-f]{32}", connection)):
                raise ValueError("invalid connection context")
            claims["connection"] = connection
            if (not isinstance(claims["name"], str) or not 1 <= len(claims["name"]) <= 64
                    or not isinstance(claims["policy_revision"], str) or not claims["policy_revision"]):
                raise ValueError("invalid profile")
        except (ValueError, KeyError, TypeError):
            raise AuthorityUnavailable("invalid identity service response") from None
        return claims

    def bind(self, credential):
        claims = self._profile(credential)
        return Actor(self.community, claims["subject"], claims["name"], claims["origin"], credential, claims["connection"])

    def exchange(self, proof):
        return self.exchange_session(proof)[0]

    def own_profile(self, actor, update=None, revision=None):
        self._claims(actor)
        health = self._raw_call('identity_health')
        capability = health.get('capabilities', {}).get('editable_profiles') if isinstance(health, dict) else None
        if type(capability) is not int or capability != 1:
            raise IncompatibleAuthority()
        try:
            if update is None:
                result = self.client.identity_profile(actor.credential, self.audience)
            else:
                result = self.client.identity_update_profile(actor.credential, self.audience, update, revision)
        except self.denied_errors:
            raise Denied('profile operation unavailable') from None
        except Exception as error:
            if getattr(error, 'status', None) == 409:
                raise Conflict('profile revision changed') from None
            if getattr(error, 'status', None) == 400:
                raise ValueError('invalid profile update') from None
            raise AuthorityUnavailable('W4VE profile unavailable') from None
        if (not isinstance(result, dict) or result.get('community') != actor.community
                or result.get('subject') != actor.subject or result.get('account_name') != actor.name
                or not isinstance(result.get('display_name'), str) or len(result['display_name']) > 48
                or not isinstance(result.get('bio'), str) or len(result['bio']) > 500
                or type(result.get('revision')) is not int or not 0 <= result['revision'] < 2 ** 31):
            raise AuthorityUnavailable('invalid W4VE profile response')
        return {key: result[key] for key in ('community', 'subject', 'account_name', 'display_name', 'bio', 'revision')}

    def exchange_session(self, proof):
        result = self._call("identity_session", proof, self.audience)
        if (not isinstance(result, dict) or not isinstance(result.get("token"), str)
                or type(result.get("expires")) is not int or result["expires"] <= 0):
            raise AuthorityUnavailable("invalid identity service response")
        return self.bind(result["token"]), result["expires"]

    def _claims(self, actor):
        if isinstance(actor, CapturedActor):
            verified, revision = self.captured_actor(actor.epoch, actor.boot, actor.event_id, actor.channel)
            if verified != actor:
                raise Denied("actor does not match stored capture")
            return {"policy_revision": revision}
        if not isinstance(actor, Actor) or not actor.credential:
            raise Denied("W4VE player session required")
        claims = self._profile(actor.credential)
        if (actor.community, actor.subject, actor.name, actor.origin, actor.connection) != (
                claims["community"], claims["subject"], claims["name"], claims["origin"], claims["connection"]):
            raise Denied("actor does not match verified session")
        return claims

    def authorize(self, actor, channel, operation):
        if isinstance(actor, CapturedActor):
            if channel != actor.channel or operation not in ("chat.read", "chat.publish"):
                return False
            self._claims(actor)
            return True
        self._claims(actor)
        result = self._call("identity_authorize", actor.credential, self.audience,
                            "channel:" + identifier(channel), operation)
        return result.get("allowed") is True

    def revision(self, actor):
        return self._claims(actor)["policy_revision"]

    def bind_instance(self, credential):
        if not isinstance(credential, str) or not 1 <= len(credential) <= 128:
            raise Denied("W4VE instance session required")
        claims = self._call("identity_instance_inspect", credential, self.audience)
        if not isinstance(claims, dict):
            raise AuthorityUnavailable("invalid instance identity response")
        if (claims.get("kind") != "instance" or claims.get("community") != self.community
                or claims.get("audience") != self.audience):
            raise Denied("instance belongs to another community or role")
        try:
            identifier(claims["instance"])
            if type(claims["expires"]) is not int or not isinstance(claims["policy_revision"], str):
                raise ValueError("invalid instance claims")
        except (ValueError, KeyError, TypeError):
            raise AuthorityUnavailable("invalid instance identity response") from None
        return Instance(self.community, claims["instance"], credential)

    def exchange_instance(self, proof):
        result = self._call("identity_instance_session", proof, self.audience)
        if (not isinstance(result, dict) or not isinstance(result.get("token"), str)
                or type(result.get("expires")) is not int or result["expires"] <= 0):
            raise AuthorityUnavailable("invalid instance identity response")
        return self.bind_instance(result["token"]), result["expires"]

    def recipients(self, instance, channel, players):
        if not isinstance(instance, Instance) or self.bind_instance(instance.credential) != instance:
            raise Denied("verified instance required")
        self.validate_roster(players)
        result = self._call("identity_instance_recipients", instance.credential, self.audience,
                            "channel:" + identifier(channel), "chat.read", players)
        if (not isinstance(result, dict) or not isinstance(result.get("players"), list)
                or any(player not in players for player in result["players"])
                or len(set(result["players"])) != len(result["players"])):
            raise AuthorityUnavailable("invalid recipient authorization response")
        return result["players"]

    @staticmethod
    def validate_roster(players):
        if (not isinstance(players, list) or len(players) > 100
                or any(not isinstance(player, str) or not re.fullmatch(r"[0-9a-f]{32}", player) for player in players)):
            raise ValueError("invalid connected roster")

    # ---------------------------------------------------------- account links
    #
    # Minecraft <-> Discord, proven by a code typed across (W4VE `account_links`).
    # The player half always goes with a verified player session; the Discord
    # half is vouched for by this service, because it holds the bot token and
    # only the bot is told who ran a command in Discord.

    def _links(self, method, *args):
        health = self._raw_call("identity_health")
        capability = health.get("capabilities", {}).get("account_links") if isinstance(health, dict) else None
        if type(capability) is not int or capability != 1:
            raise IncompatibleAuthority()
        try:
            result = getattr(self.client, method)(*args)
        except self.denied_errors:
            raise Denied("link refused") from None
        except Exception as error:
            status = getattr(error, "status", None)
            if status == 429:
                raise LinkThrottled() from None
            if status == 400:
                raise ValueError("invalid link request") from None
            raise AuthorityUnavailable("W4VE account links unavailable") from None
        if not isinstance(result, dict):
            raise AuthorityUnavailable("invalid account link response")
        return result

    @staticmethod
    def _code(result):
        if (not isinstance(result.get("code"), str) or not re.fullmatch(r"[2-9A-Z]{3}-[2-9A-Z]{3}", result["code"])
                or type(result.get("expires")) is not int):
            raise AuthorityUnavailable("invalid account link code")
        return {"code": result["code"], "expires": result["expires"]}

    LINK_KEYS = ("subject", "minecraft_name", "discord_id", "discord_name")

    @classmethod
    def _link(cls, result):
        if not all(isinstance(result.get(name), str) for name in cls.LINK_KEYS):
            raise AuthorityUnavailable("invalid account link response")
        return {name: result[name] for name in cls.LINK_KEYS}

    def _made(self, result):
        """A link just made, with the older links it replaced (an older W4VE
        does not say, which reads as none)."""
        link = self._link(result)
        replaced = result.get("replaced", [])
        if not isinstance(replaced, list) or len(replaced) > 2:
            raise AuthorityUnavailable("invalid account link response")
        link["replaced"] = [self._link(old) for old in replaced if isinstance(old, dict)]
        if link["replaced"]:
            for listener in list(self.link_listeners):
                try:
                    listener(link)
                except Exception as error:  # noqa: BLE001 - a notice never undoes a link
                    print("[wavechat] link notice failed: %s" % error)
        return link

    def _player(self, actor):
        if not isinstance(actor, Actor) or not actor.credential or actor.community != self.community:
            raise Denied("verified player required")
        return actor.credential

    def link_code(self, actor):
        return self._code(self._links("identity_link_code", self._player(actor), self.audience))

    def link_confirm(self, actor, code):
        return self._made(self._links("identity_link_confirm", self._player(actor), self.audience, code))

    def link_status(self, actor):
        result = self._links("identity_link_status", self._player(actor), self.audience)
        return self._link(result) if result.get("linked") is True else None

    def unlink(self, actor):
        return self._links("identity_unlink", self._player(actor), self.audience).get("removed") is True

    def discord_link_code(self, discord_id, discord_name):
        return self._code(self._links("identity_discord_link_code", self.community, discord_id, discord_name))

    def discord_link_confirm(self, code, discord_id, discord_name):
        return self._made(self._links("identity_discord_link_confirm", self.community, code,
                                      discord_id, discord_name))

    def discord_link_status(self, discord_id):
        result = self._links("identity_discord_link_status", self.community, discord_id)
        return self._link(result) if result.get("linked") is True else None

    def discord_unlink(self, discord_id):
        return self._links("identity_discord_unlink", self.community, discord_id).get("removed") is True

    def links(self, subjects=(), discord_ids=()):
        result = self._links("identity_links", self.community, list(subjects), list(discord_ids))
        if not isinstance(result.get("links"), list):
            raise AuthorityUnavailable("invalid account link lookup")
        return [self._link(row) for row in result["links"]]


    # ----------------------------------------------------------- community servers
    #
    # Other servers join this hub's community by spending a code its operator
    # asked W4VE for. The hub only relays the code: W4VE decides, and the code
    # is all the joining server has to show.

    def _community(self, method, *args):
        health = self._raw_call("identity_health")
        capability = health.get("capabilities", {}).get("community_servers") if isinstance(health, dict) else None
        if type(capability) is not int or capability != 1:
            raise IncompatibleAuthority()
        try:
            result = getattr(self.client, method)(*args)
        except self.denied_errors:
            raise Denied("join refused") from None
        except Exception as error:
            status = getattr(error, "status", None)
            if status == 429:
                raise LinkThrottled() from None
            if status in (400, 409):
                raise ValueError(str(error) or "invalid join request") from None
            raise AuthorityUnavailable("W4VE community servers unavailable") from None
        if not isinstance(result, dict):
            raise AuthorityUnavailable("invalid community response")
        return result

    def community_servers(self):
        result = self._community("identity_servers", self.community)
        rows = result.get("servers")
        if not isinstance(rows, list):
            raise AuthorityUnavailable("invalid server listing")
        servers = []
        for row in rows:
            if (not isinstance(row, dict) or not isinstance(row.get("instance"), str)
                    or not isinstance(row.get("name"), str) or type(row.get("enabled")) is not bool):
                raise AuthorityUnavailable("invalid server listing")
            # Colour and label arrived later; an older W4VE gets the defaults.
            color = row.get("color") if isinstance(row.get("color"), str) else "gray"
            label = row.get("label") if isinstance(row.get("label"), str) else row["name"]
            servers.append({"instance": row["instance"], "name": row["name"], "enabled": row["enabled"],
                            "color": color, "label": label})
        return servers

    def join_server(self, code):
        result = self._community("identity_join_server", code)
        if (result.get("community") != self.community or result.get("audience") != self.audience
                or not all(isinstance(result.get(name), str) for name in ("instance", "secret", "name"))
                or not 32 <= len(result["secret"]) <= 256):
            raise AuthorityUnavailable("invalid join response")
        return {name: result[name] for name in ("instance", "secret", "name")}


class LinkThrottled(Exception):
    """Too many wrong codes from the same account; it passes on its own."""
