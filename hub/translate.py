"""Optional translation Lego. No imports, startup work or changes to live chat.

Mount create_router(service, authenticate) explicitly. Engines receive only plain
text spans: protected bytes never leave this layer. A service belongs to one
event loop and should use one isolated, bounded worker for neural inference.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import json
import re
import time
from typing import Awaitable, Callable, Protocol

from fastapi import APIRouter, HTTPException, Request

VERSION = "translate-c2"
LANGUAGES = frozenset(("es", "en", "pt"))

# Protocol syntax. Original token contents never reach the model; a verified
# opaque marker carries their position. Quote headers are wholly opaque.
# URL punctuation is deliberately included: byte preservation beats guessing.
STRUCTURAL = re.compile(
    r"↪[^\n]*?\|[ \t]*|\[(?:img|emo|dmo):[^\]\r\n]*\]"
    r"|<a?:[\w-]+:\d+>|<[@#][!&]?\d+>|<t:\d+(?::[A-Za-z])?>"
    r"|(?:https?://|www\.)[^\s<>]+|`[^`\r\n]*`"
    r"|(?<!\w)@[\w.\-]+|(?<!\w):[\w+\-]+:"
    r"|(?<!\w)/(?:[\w.\-]+)(?:[ \t]+[^\n|]*)?"
    # MCDR's commands are typed in plain chat (`!!stats scoreboard used`):
    # one translated word and the command is gone.
    r"|(?<!\S)!![\w.\-]+(?:[ \t]+[^\n|]*)?"
    r"|[\ue000-\uf8ff]|§[0-9a-fk-or]", re.IGNORECASE)

DEFAULT_GLOSSARY = (
    "world eaters", "world eater", "mob farms", "mob farm", "mob switch",
    "raid farm", "iron farm", "gold farm", "slime farm", "tree farm",
    "shulker farm", "wither farm", "enderman farm", "guardian farm",
    "spawn chunks", "spawn proof", "chunk loader", "chunk loading",
    "item sorter", "storage tech", "shulker box", "shulkers", "shulker",
    "bedrock breaker", "bedrock breaking", "sand duper", "tnt duper",
    "redstone", "slimestone", "litematica", "minihud", "tweakeroo", "creepers", "creeper", "spawn", "storage",
    "carpet", "fabric", "sodium", "lithium", "schematic", "schematics",
    "nether", "overworld", "elytra", "pvp", "pve", "afk", "gg", "brb",
    "tp", "tps", "mspt", "rng", "wtf", "smp", "cmp", "minecraft",
    # Heard on a real server (MineWave, 2026: the words at least five
    # different players use): technical names nobody translates in game.
    "perimeters", "perimeter", "peri", "schems", "schem", "litematic", "mobswitch",
    "chunk loaders", "chunk loader", "loaders", "wiring", "mcdr", "scoreboard",
    "netherite", "deco", "mirror", "backup", "pb",
    # Words of a place, kept as they are: "mae" is Costa Rica's "dude".
    "mae",
)
# Words that say which language a chat line is in, and nothing else. A line
# with no clear winner is not guessed at: it is left as it is.
MARKERS = {
    "es": {"que", "de", "el", "la", "los", "las", "y", "en", "por", "para", "pero", "no", "es", "con",
           "una", "un", "como", "esta", "este", "yo", "tu", "si", "ya", "hay", "porque", "pq", "tmb",
           "también", "donde", "dónde", "qué", "cómo", "mi", "me", "lo", "hace", "hacer",
           "voy", "tengo", "estoy", "pues", "mae", "xq", "ahora", "bueno", "nada", "algo"},
    "en": {"the", "and", "is", "are", "you", "to", "of", "in", "it", "that", "this", "what", "where",
           "how", "why", "with", "for", "my", "me", "i", "we", "they", "do", "does", "can", "be", "have",
           "just", "yeah", "im", "dont", "its", "so", "but", "not", "like", "need", "think"},
    "pt": {"que", "de", "o", "a", "os", "as", "e", "em", "por", "para", "mas", "não", "nao", "é", "com",
           "uma", "um", "como", "você", "voce", "eu", "isso", "tá", "ta", "aqui", "onde", "fazer", "muito"},
}


def detect(text):
    """es, en or pt when the words agree clearly; None otherwise."""
    words = re.findall(r"[a-záéíóúñãõâêôçü]+", STRUCTURAL.sub(" ", text.lower()))
    if not words:
        return None
    scores = {lang: sum(word in marks for word in words) for lang, marks in MARKERS.items()}
    best = max(scores, key=scores.get)
    ranked = sorted(scores.values(), reverse=True)
    if ranked[0] < 1 or ranked[0] == ranked[1]:
        return None
    return best


EXPRESSIVE = re.compile(r"(?<!\w)(?:x+d+|(?:js){2,}|(?:ja){2,}|(?:ha){2,}|k{3,}|rs(?:rs)+"
                        r"|lol|lmao|lmfao|uwu|owo|smh|sob|skull)(?!\w)", re.I)

# Conservative, explicit-source rules. Not a language detector or a universal
# slang dictionary. pq is context-dependent; a question mark selects 'why'.
SLANG = {
    "es": {"q": "que", "tmb": "también", "tb": "también", "xq": "porque",
           "ns": "no sé", "dnd": "dónde", "toy": "estoy", "tas": "estás",
           "bn": "bien", "ntp": "no te preocupes", "pls": "por favor",
           "plz": "por favor", "thx": "gracias", "oka": "okay", "oki": "okay",
           # In game "picar" is to mine, never to bite or sting.
           "picar": "minar", "picando": "minando", "picado": "minado", "picó": "minó",
           "picamos": "minamos", "picaste": "minaste"},
    "en": {"idk": "I don't know", "ngl": "honestly", "imo": "in my opinion",
           "tbh": "to be honest", "rn": "right now", "u": "you",
           "ur": "your", "pls": "please", "plz": "please", "thx": "thanks",
           "ty": "thank you", "btw": "by the way", "omw": "on my way",
           "dw": "don't worry", "cya": "see you",
           # The rest of what players type most (MineWave's chat, counted).
           "ig": "I guess", "alr": "alright", "imma": "I'm going to", "cus": "because",
           "cuz": "because", "bc": "because", "ofc": "of course", "fr": "for real",
           "ik": "I know", "tho": "though", "wanna": "want to", "gonna": "going to",
           "kinda": "kind of", "im": "I'm", "dont": "don't", "thats": "that's",
           "didnt": "didn't", "doesnt": "doesn't", "cant": "can't", "whats": "what's",
           "theres": "there's", "isnt": "isn't", "ye": "yeah", "yea": "yeah", "yuh": "yeah",
           "oka": "okay", "oki": "okay", "nah": "no", "sec": "second"},
    "pt": {"vc": "você", "vcs": "vocês", "tbm": "também", "tb": "também",
           "q": "que", "blz": "beleza", "vlw": "valeu", "obg": "obrigado",
           "kd": "cadê", "hj": "hoje", "agr": "agora", "pfv": "por favor",
           "msm": "mesmo", "dps": "depois", "n": "não", "nn": "não",
           "bora": "vamos"},
}


class TranslationError(Exception):
    def __init__(self, code: str, status: int = 503):
        self.code, self.status = code, status
        super().__init__(code)


class Engine(Protocol):
    version: str

    async def translate(self, parts: list[str], source: str, target: str) -> list[str]: ...


@dataclass(frozen=True)
class Scope:
    community: str
    subject: str


@dataclass(frozen=True)
class Span:
    text: str
    protected: bool


def normalize(text: str, source: str, *, question: bool | None = None) -> str:
    words = dict(SLANG[source])
    if source in ("es", "pt"):
        words["pq"] = ("por qué" if source == "es" else "por que") if ("?" in text if question is None else question) else "porque"
    def replace(match):
        word = match.group()
        # N is also a coordinate/direction; do not interpret uppercase N as não.
        if source == "pt" and word == "N":
            return word
        replacement = words.get(word.casefold(), word)
        if word[:1].isupper() and not word.isupper():
            replacement = replacement[:1].upper() + replacement[1:]
        return replacement
    return re.sub(r"\b[^\W\d_]+\b", replace, text)


class Protector:
    def __init__(self, terms=DEFAULT_GLOSSARY, aliases=()):
        # Aliases are supplied in memory by the community's verified directory;
        # no real names belong in the checked-in technical glossary.
        literals = set(terms) | set(aliases)
        if len(literals) > 4096 or any(not isinstance(x, str) or not 1 <= len(x) <= 80 for x in literals):
            raise ValueError("invalid translation glossary")
        self.terms = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(x) for x in sorted(literals, key=len, reverse=True)) + r")(?!\w)", re.I) if literals else None
        self.revision = hashlib.sha256(json.dumps(sorted(literals), ensure_ascii=False).encode()).hexdigest()[:16]

    def split(self, text: str) -> list[Span]:
        # Structural spans win over overlapping glossary/alias matches.
        def inner(value):
            matches = list(EXPRESSIVE.finditer(value))
            if self.terms:
                matches.extend(self.terms.finditer(value))
            spans, cursor = [], 0
            for match in sorted(matches, key=lambda m: (m.start(), -m.end())):
                if match.start() < cursor:
                    continue
                spans.append(Span(value[cursor:match.start()], False))
                spans.append(Span(match.group(), True))
                cursor = match.end()
            spans.append(Span(value[cursor:], False))
            return spans
        spans, cursor = [], 0
        for match in STRUCTURAL.finditer(text):
            spans.extend(inner(text[cursor:match.start()]))
            spans.append(Span(match.group(), True))
            cursor = match.end()
        spans.extend(inner(text[cursor:]))
        return [s for s in spans if s.text]


class Service:
    def __init__(self, engine: Engine, *, protector=None, timeout=4.0,
                 max_jobs=1, cache_entries=512, cache_ttl=900.0,
                 requests_per_minute=30, clock=time.monotonic):
        if timeout <= 0 or max_jobs < 1 or cache_entries < 0 or cache_ttl <= 0 or requests_per_minute < 1:
            raise ValueError("invalid translation limits")
        self.engine, self.protector = engine, protector or Protector()
        self.timeout, self.max_jobs = timeout, max_jobs
        self.cache_entries, self.cache_ttl = cache_entries, cache_ttl
        self.requests_per_minute, self.clock = requests_per_minute, clock
        self.cache, self.pending, self.rates = OrderedDict(), {}, OrderedDict()

    def _rate(self, scope):
        key, now = (scope.community, scope.subject), self.clock()
        # Evict only expired identities; do not let rotating actors reset limits.
        for old, (_, since) in list(self.rates.items()):
            if now - since >= 60:
                del self.rates[old]
        count, since = self.rates.get(key, (0, now))
        if count >= self.requests_per_minute or (key not in self.rates and len(self.rates) >= 2048):
            raise TranslationError("rate_limited", 429)
        self.rates[key] = (count + 1, since)

    async def translate(self, text: str, source: str, target: str, scope: Scope):
        started = self.clock()
        if not isinstance(scope, Scope) or not scope.community or not scope.subject:
            raise TranslationError("session_required", 401)
        if source == "auto" and isinstance(text, str):
            # "What somebody else wrote": its language is not told, so it is
            # read from the words, and a line that does not say is left alone.
            source = detect(text) or target
        if source not in LANGUAGES or target not in LANGUAGES:
            raise TranslationError("unsupported_language", 422)
        if not isinstance(text, str) or not 1 <= len(text) <= 2000 or not text.strip():
            raise TranslationError("invalid_text", 422)
        try:
            encoded = text.encode("utf-8")
        except UnicodeError:
            raise TranslationError("invalid_text", 422) from None
        if len(encoded) > 8000 or any(ord(c) < 32 and c not in "\n\t" for c in text):
            raise TranslationError("invalid_text", 422)
        self._rate(scope)
        key = (scope.community, source, target, self.engine.version, self.protector.revision,
               VERSION, hashlib.sha256(encoded).digest())
        now = self.clock()
        if key in self.cache:
            expires, answer = self.cache.pop(key)
            if expires > now:
                self.cache[key] = (expires, answer)
                return {**answer, "cached": True, "elapsed_ms": round((self.clock() - started) * 1000, 2)}
        if source == target:
            return {"translation": text, "source": source, "target": target, "engine": self.engine.version,
                    "cached": False, "unchanged": True, "normalized": False, "protected_spans": 0,
                    "elapsed_ms": round((self.clock() - started) * 1000, 2)}
        shared = key in self.pending
        if not shared:
            if len(self.pending) >= self.max_jobs:
                raise TranslationError("busy", 503)
            task = asyncio.create_task(self._work(text, source, target))
            self.pending[key] = task
            def finished(done):
                self.pending.pop(key, None)
                if not done.cancelled() and done.exception() is None and self.cache_entries:
                    self.cache[key] = (self.clock() + self.cache_ttl, done.result())
                    self.cache.move_to_end(key)
                    while len(self.cache) > self.cache_entries:
                        self.cache.popitem(last=False)
            task.add_done_callback(finished)
        # Shield retains the slot while an uncancellable CPU worker is running.
        # Timed-out requests cannot create an unbounded hidden thread queue.
        try:
            answer = await asyncio.wait_for(asyncio.shield(self.pending[key]), self.timeout)
        except asyncio.TimeoutError:
            raise TranslationError("timeout", 504) from None
        except TranslationError:
            raise
        except Exception:
            raise TranslationError("engine_unavailable", 503) from None
        return {**answer, "cached": shared, "elapsed_ms": round((self.clock() - started) * 1000, 2)}

    async def _work(self, text, source, target):
        spans = self.protector.split(text)
        question = any("?" in span.text for span in spans if not span.protected)
        layout, parts, changed = [], [], False
        for span in spans:
            if span.protected or not re.search(r"[^\W\d_]", span.text):
                layout.append((span.text, None, ""))
                continue
            # Retain the exact boundary whitespace; trim model padding later.
            match = re.fullmatch(r"([\s,.;:!?…¡¿()\[\]\"'“”‘’]*)(.*?)(\s*)", span.text, re.S)
            left, core, right = match.groups()
            clean = normalize(core, source, question=question)
            changed |= clean != core
            layout.append((left, len(parts), right))
            parts.append(clean)
        if len(parts) > 64:
            raise TranslationError("too_many_spans", 422)
        protected = [s.text for s in spans if s.protected]
        # A short collision-free marker keeps grammatical context. No fuzzy
        # restoration: if any marker is missing, duplicated, altered or moved,
        # discard that output and translate isolated plain spans instead.
        prefix = "MWX"
        while prefix.casefold() in text.casefold():
            prefix += "Q"
        markers = [f"{prefix}{i}X" for i in range(len(protected))]
        opaque_index = 0
        masked = []
        for span in spans:
            if span.protected:
                masked.append(markers[opaque_index])
                opaque_index += 1
            else:
                masked.append(normalize(span.text, source, question=question))
        strategy = "unchanged"
        result = text
        if parts:
            output = await self.engine.translate(["".join(masked)], source, target)
            self._valid_output(output, 1)
            marker_pattern = re.compile(re.escape(prefix) + r"\d+X", re.I)
            found = list(marker_pattern.finditer(output[0]))
            if ([m.group().casefold() for m in found] == [m.casefold() for m in markers]
                    and prefix.casefold() not in marker_pattern.sub("", output[0]).casefold()):
                cursor, chunks = 0, []
                for match, original in zip(found, protected):
                    chunks.extend((output[0][cursor:match.start()], original))
                    cursor = match.end()
                chunks.append(output[0][cursor:])
                result, strategy = "".join(chunks), "context_markers"
            else:
                output = await self.engine.translate(parts, source, target)
                self._valid_output(output, len(parts))
                # Don't leak a damaged marker out of the discarded first pass.
                if any(prefix.casefold() in value.casefold() for value in output):
                    raise TranslationError("invalid_engine_output", 502)
                result = "".join(left if index is None else left + output[index].strip() + right
                                 for left, index, right in layout)
                strategy = "segmented_fallback"
        if len(result) > 6000:
            raise TranslationError("invalid_engine_output", 502)
        # Protected bytes are inserted directly from original span objects.
        return {"translation": result, "source": source, "target": target,
                "engine": self.engine.version, "unchanged": result == text,
                "normalized": changed, "protected_spans": len(protected), "strategy": strategy}

    @staticmethod
    def _valid_output(output, count):
        if (not isinstance(output, list) or len(output) != count
                or any(not isinstance(x, str) or not x.strip() or len(x) > 6000
                       or STRUCTURAL.search(x) or any(ord(c) < 32 and c not in "\n\t" for c in x) for x in output)):
            raise TranslationError("invalid_engine_output", 502)
        try:
            for value in output:
                value.encode("utf-8")
        except UnicodeError:
            raise TranslationError("invalid_engine_output", 502) from None


def create_router(service: Service, authenticate: Callable[[str], Awaitable[Scope]]):
    """authenticate must revalidate a player session on EVERY request, also hits.

    Request text is client-provided; this endpoint never fetches a hidden message
    by ID. Integration needing message IDs must check chat.read before this call.
    """
    router = APIRouter()

    @router.post("/v2/translate")
    async def translate(request: Request):
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer ") or not 1 <= len(header[7:]) <= 4096:
            raise HTTPException(401, "session_required")
        # Don't read untrusted input until the caller has a verified session.
        scope = await authenticate(header[7:])
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 12288:
                raise HTTPException(413, "request_too_large")
            raw.extend(chunk)
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeError, RecursionError):
            raise HTTPException(400, "invalid_json") from None
        if not isinstance(payload, dict) or set(payload) != {"text", "source", "target"}:
            raise HTTPException(422, "invalid_fields")
        if any(not isinstance(payload[k], str) for k in payload):
            raise HTTPException(422, "invalid_fields")
        try:
            answer = await service.translate(payload["text"], payload["source"], payload["target"], scope)
        except TranslationError as error:
            raise HTTPException(error.status, error.code, headers={"Cache-Control": "no-store"}) from None
        from fastapi.responses import JSONResponse
        return JSONResponse(answer, headers={"Cache-Control": "no-store"})

    return router


def native_authenticator(authority):
    """Adapter to the hub's existing authority; no new credential or IDs."""
    async def authenticate(token):
        from starlette.concurrency import run_in_threadpool
        from .authority_client import AuthorityUnavailable
        from .core_store import Denied
        try:
            actor = await run_in_threadpool(authority.bind, token)
            return Scope(actor.community, actor.subject)
        except Denied:
            raise HTTPException(401, "session_unavailable") from None
        except AuthorityUnavailable:
            raise HTTPException(503, "identity_unavailable") from None
    return authenticate
