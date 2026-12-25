"""Translation contracts: protected bytes, bounded work, sessions and HTTP."""
import asyncio
import json
from pathlib import Path
import sys
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx
from fastapi import FastAPI, HTTPException
from hub.translate import Protector, Scope, Service, TranslationError, create_router, detect, normalize
from hub.translate_engines import OpenAIEngine

CORPUS = json.loads((ROOT / "tools/translation_qa/corpus.json").read_text(encoding="utf-8"))["cases"]
SCOPE = Scope("community-qa", "player-qa")


class FakeEngine:
    version = "fake-test-only"

    def __init__(self, *, delay=0, answer=None):
        self.calls, self.delay, self.answer = [], delay, answer

    async def translate(self, parts, source, target):
        self.calls.append((parts, source, target))
        await asyncio.sleep(self.delay)
        return self.answer if self.answer is not None else [x.upper() for x in parts]


class Lexicon(unittest.TestCase):
    def test_expansion_is_word_bound_and_source_specific(self):
        self.assertEqual(normalize("q tmb ns equis", "es"), "que también no sé equis")
        self.assertEqual(normalize("idk ngl rn", "en"), "I don't know honestly right now")
        self.assertEqual(normalize("vc tbm n N", "pt"), "você também não N")
        self.assertEqual(normalize("vc idk", "es"), "vc idk")

    def test_pq_question_and_cause(self):
        self.assertEqual(normalize("pq parou?", "pt"), "por que parou?")
        self.assertEqual(normalize("parou pq quebrou", "pt"), "parou porque quebrou")
        self.assertEqual(normalize("pq no?", "es"), "por qué no?")

    def test_tokens_are_never_sent_to_an_engine(self):
        tokens = ["[img:qa:20x30]", "[emo:file:12]", "[dmo:qa.gif]", ":catjam:",
                  "<a:dance:123>", "<@!123>", "<@&456>", "<#789>", "<t:123:R>",
                  "@Alias_QA", "https://example.org/q?pq=1", "www.example.org", "`/kill`", "\ue123", "§a"]
        protector = Protector()
        for token in tokens:
            with self.subTest(token=token):
                spans = protector.split("hola " + token + " gracias")
                self.assertIn(token, [x.text for x in spans if x.protected])
                self.assertNotIn(token, "".join(x.text for x in spans if not x.protected))

    def test_full_reply_header_and_command_arguments_are_opaque(self):
        text = "↪ AliasQA: q dijo :wave: | ns, usa /tp AliasQA 100 64 -20"
        spans = Protector().split(text)
        opaque = [s.text for s in spans if s.protected]
        self.assertIn("↪ AliasQA: q dijo :wave: | ", opaque)
        self.assertIn("/tp AliasQA 100 64 -20", opaque)

    def test_how_a_real_server_talks(self):
        # From MineWave's chat, counted on the server: MCDR commands typed in
        # chat, its technical words, its laughs and Costa Rica's "mae".
        opaque = [s.text for s in Protector().split("mae q peri es ese lol, !!stats scoreboard used diamond_pickaxe") if s.protected]
        self.assertEqual(opaque, ["mae", "peri", "lol", "!!stats scoreboard used diamond_pickaxe"])
        self.assertEqual(normalize("ig im gonna check the schem tho", "en"),
                         "I guess I'm going to check the schem though")
        self.assertEqual(detect("mae voy a picar"), "es")
        self.assertEqual(detect("yeah im just gonna do it"), "en")

    def test_aliases_are_runtime_data_and_use_longest_match(self):
        protected = [x.text for x in Protector(aliases=("SyntheticQA", "SyntheticQA Two")).split("SyntheticQA Two juega") if x.protected]
        self.assertEqual(protected, ["SyntheticQA Two"])


class Translation(unittest.IsolatedAsyncioTestCase):
    async def test_all_72_invented_cases_preserve_structural_and_game_tokens(self):
        for case in CORPUS:
            with self.subTest(case=case["id"]):
                engine = FakeEngine()
                service = Service(engine)
                answer = await service.translate(case["text"], case["source"], case["target"], SCOPE)
                opaque = [s.text for s in service.protector.split(case["text"]) if s.protected]
                cursor = 0
                for token in opaque:
                    index = answer["translation"].find(token, cursor)
                    self.assertGreaterEqual(index, cursor)
                    cursor = index + len(token)
                passed = " ".join(p for parts, _, _ in engine.calls for p in parts)
                for token in opaque:
                    self.assertNotIn(token, passed)
                self.assertFalse(answer["cached"])

    async def test_expression_case_and_whitespace_remain_exact(self):
        answer = await Service(FakeEngine()).translate("  hola xD jsjs KKK :wave:  ", "es", "en", SCOPE)
        self.assertEqual(answer["translation"], "  HOLA xD jsjs KKK :wave:  ")

    async def test_question_context_survives_a_protected_term_and_link_question_mark_does_not_count(self):
        engine = FakeEngine()
        service = Service(engine)
        await service.translate("pq paró el world eater?", "es", "en", SCOPE)
        self.assertTrue(engine.calls[0][0][0].startswith("por qué"))
        await service.translate("paró pq falló https://example.org/?q=1", "es", "en", SCOPE)
        self.assertIn("porque", engine.calls[1][0][0])

    async def test_punctuation_after_tokens_is_not_erased_by_model(self):
        answer = await Service(FakeEngine(answer=["espera"])).translate("brb, wait", "en", "es", SCOPE)
        self.assertEqual(answer["translation"], "brb, espera")

    async def test_altered_missing_duplicate_and_reordered_markers_fall_back(self):
        for first in ("lost all markers", "MWX0X MWX0X MWX1X", "MWX1X MWX0X", "MWX 0X MWX1X"):
            class Damage(FakeEngine):
                async def translate(self, parts, source, target):
                    self.calls.append(parts)
                    return [first] if len(self.calls) == 1 else ["hello"]
            engine = Damage()
            answer = await Service(engine).translate(":wave: hola [img:qa:1x1]", "es", "en", SCOPE)
            self.assertEqual(answer["translation"], ":wave: hello [img:qa:1x1]")
            self.assertEqual(answer["strategy"], "segmented_fallback")
            self.assertEqual(len(engine.calls), 2)

    async def test_user_supplied_marker_never_collides(self):
        text = "MWX0X hola :wave:"
        answer = await Service(FakeEngine()).translate(text, "es", "en", SCOPE)
        self.assertEqual(answer["translation"], "MWX0X HOLA :wave:")

    async def test_same_language_and_only_tokens_do_no_inference(self):
        engine = FakeEngine()
        service = Service(engine)
        for text, source, target in (("hola", "es", "es"), ("gg xD [img:qa:1x1]", "es", "en")):
            answer = await service.translate(text, source, target, SCOPE)
            self.assertEqual(answer["translation"], text)
        self.assertEqual(engine.calls, [])

    async def test_cache_scoped_by_community_language_and_engine_and_expires(self):
        ticks = [100.0]
        engine = FakeEngine()
        service = Service(engine, cache_entries=2, cache_ttl=5, clock=lambda: ticks[0])
        await service.translate("hola", "es", "en", SCOPE)
        self.assertTrue((await service.translate("hola", "es", "en", SCOPE))["cached"])
        await service.translate("hola", "es", "en", Scope("other", "same"))
        await service.translate("hola", "es", "pt", SCOPE)
        self.assertEqual(len(service.cache), 2)
        ticks[0] += 6
        self.assertFalse((await service.translate("hola", "es", "pt", SCOPE))["cached"])
        engine.version = "updated-model"
        self.assertFalse((await service.translate("hola", "es", "pt", SCOPE))["cached"])
        self.assertEqual(len(engine.calls), 5)

    async def test_simultaneous_duplicates_share_exactly_one_inference(self):
        engine = FakeEngine(delay=.03)
        service = Service(engine)
        answers = await asyncio.gather(*(service.translate("hola", "es", "en", SCOPE) for _ in range(12)))
        self.assertEqual(len(engine.calls), 1)
        self.assertEqual(sum(x["cached"] for x in answers), 11)

    async def test_timeout_keeps_capacity_until_worker_really_finishes(self):
        engine = FakeEngine(delay=.10)
        service = Service(engine, timeout=.02)
        with self.assertRaisesRegex(TranslationError, "timeout"):
            await service.translate("hola", "es", "en", SCOPE)
        with self.assertRaisesRegex(TranslationError, "busy"):
            await service.translate("otro", "es", "en", SCOPE)
        self.assertEqual(len(engine.calls), 1)
        self.assertEqual(len(service.pending), 1)
        await asyncio.sleep(.12)
        self.assertFalse(service.pending)
        self.assertTrue((await service.translate("hola", "es", "en", SCOPE))["cached"])

    async def test_slow_cpu_worker_leaves_event_loop_responsive(self):
        class CPU:
            version = "sleeping-worker"
            async def translate(self, parts, source, target):
                await asyncio.to_thread(time.sleep, .08)
                return parts
        task = asyncio.create_task(Service(CPU()).translate("hola", "es", "en", SCOPE))
        await asyncio.sleep(.01)
        self.assertFalse(task.done())
        await task

    async def test_bad_engine_cannot_create_a_ping_token_or_link(self):
        for answer in (["@everyone"], ["[img:evil:1x1]"], ["https://bad.example"], [], [""], "oops", [None]):
            with self.subTest(answer=answer), self.assertRaisesRegex(TranslationError, "invalid_engine_output"):
                await Service(FakeEngine(answer=answer)).translate("hola :wave:", "es", "en", SCOPE)

    async def test_model_errors_are_not_cached_and_slots_recover(self):
        class Broken(FakeEngine):
            async def translate(self, *args):
                raise RuntimeError("do not expose this message")
        service = Service(Broken())
        with self.assertRaisesRegex(TranslationError, "engine_unavailable"):
            await service.translate("hola", "es", "en", SCOPE)
        self.assertFalse(service.cache)
        self.assertFalse(service.pending)

    async def test_input_and_rate_limits(self):
        service = Service(FakeEngine(), requests_per_minute=1)
        await service.translate("hola", "es", "en", SCOPE)
        with self.assertRaisesRegex(TranslationError, "rate_limited"):
            await service.translate("hola", "es", "en", SCOPE)
        for text in ("", "  ", "x" * 2001, "bad\0text", "\ud800"):
            with self.subTest(text=repr(text)), self.assertRaisesRegex(TranslationError, "invalid_text"):
                await Service(FakeEngine()).translate(text, "es", "en", SCOPE)


class HTTPContract(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.revoked, self.auth_calls = False, 0
        self.service = Service(FakeEngine())
        async def authenticate(token):
            self.auth_calls += 1
            if token != "qa-session" or self.revoked:
                raise HTTPException(401, "session_unavailable")
            return SCOPE
        app = FastAPI()
        app.include_router(create_router(self.service, authenticate))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://qa")
        self.headers = {"Authorization": "Bearer qa-session"}
        self.payload = {"text": "q haces xd", "source": "es", "target": "en"}

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_contract_and_cache_headers(self):
        response = await self.client.post("/v2/translate", json=self.payload, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.json()["translation"], "QUE HACES xd")

    async def test_auth_is_required_and_revocation_wins_over_cached_result(self):
        no_session = await self.client.post("/v2/translate", json=self.payload)
        self.assertEqual(no_session.status_code, 401)
        self.assertEqual(self.auth_calls, 0)
        self.assertEqual((await self.client.post("/v2/translate", json=self.payload, headers=self.headers)).status_code, 200)
        self.revoked = True
        self.assertEqual((await self.client.post("/v2/translate", json=self.payload, headers=self.headers)).status_code, 401)
        self.assertEqual(len(self.service.engine.calls), 1)

    async def test_bounded_body_strict_fields_and_no_auto_guessing(self):
        # "auto" is allowed since 22-oct (translating what others wrote), but
        # it only ever means "the words say it clearly" (see WhichLanguage);
        # any other unknown language is still refused.
        variants = [({**self.payload, "community": "forged"}, 422),
                    ({**self.payload, "source": "xx"}, 422),
                    ({**self.payload, "text": 1}, 422),
                    ({**self.payload, "source": []}, 422)]
        for payload, status in variants:
            response = await self.client.post("/v2/translate", json=payload, headers=self.headers)
            self.assertEqual(response.status_code, status)
        response = await self.client.post("/v2/translate", content="{" * 13000, headers=self.headers)
        self.assertEqual(response.status_code, 413)
        response = await self.client.post("/v2/translate", content="{", headers=self.headers)
        self.assertEqual(response.status_code, 400)


class PaidAdapterContract(unittest.IsolatedAsyncioTestCase):
    async def test_explicit_budget_structured_output_and_no_storage(self):
        requests = []
        def handler(request):
            data = json.loads(request.content)
            requests.append(data)
            return httpx.Response(200, json={"status":"completed", "output":[{"type":"message", "content":[
                {"type":"output_text", "text":json.dumps({"translations":["hello"]})}]}],
                "usage":{"input_tokens":100, "output_tokens":10}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            engine = OpenAIEngine(client, "synthetic-test-key", max_requests=1)
            self.assertEqual(await engine.translate(["hola"], "es", "en"), ["hello"])
            with self.assertRaisesRegex(TranslationError, "budget_exhausted"):
                await engine.translate(["hola"], "es", "en")
        self.assertEqual(len(requests), 1)
        self.assertIs(requests[0]["store"], False)
        self.assertNotIn("tools", requests[0])
        self.assertEqual(requests[0]["reasoning"], {"effort":"none"})
        self.assertEqual(engine.usage["input_tokens"], 100)

    async def test_refusal_incomplete_invalid_json_and_provider_errors_fail_closed(self):
        replies = [(200, {"status":"incomplete"}),
                   (200, {"status":"completed", "output":[{"type":"message", "content":[{"type":"refusal"}]}]}),
                   (200, {"status":"completed", "output":[{"type":"message", "content":[{"type":"output_text", "text":"bad json"}]}]}),
                   (429, {"detail":"never expose provider body"})]
        for status, body in replies:
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(status, json=body))) as client:
                with self.assertRaises(TranslationError) as error:
                    await OpenAIEngine(client, "synthetic-test-key").translate(["hola"], "es", "en")
                self.assertNotIn("never expose", str(error.exception))



class WhichLanguage(unittest.TestCase):
    """For "translate what I receive": the sender's language is read from the
    words, and a line that does not say clearly is not guessed at."""

    def test_clear_lines(self):
        from hub.translate import detect
        self.assertEqual(detect("donde dejaste las shulkers que necesito"), "es")
        self.assertEqual(detect("where is the world eater, I need it"), "en")
        self.assertEqual(detect("você não sabe onde isso está"), "pt")

    def test_unclear_lines_are_left_alone(self):
        from hub.translate import detect
        for line in ("gg", "xd", ":kekw: https://example.com", "world eater"):
            self.assertIsNone(detect(line), line)

    def test_auto_with_nothing_to_go_on_returns_the_line_unchanged(self):
        class Never:
            version = "never"
            async def translate(self, parts, source, target):
                raise AssertionError("an unclear line must not reach the engine")
        answer = asyncio.run(Service(Never()).translate("gg", "auto", "es", Scope("c", "minecraft:x")))
        self.assertEqual((answer["translation"], answer["unchanged"]), ("gg", True))


if __name__ == "__main__":
    unittest.main(verbosity=2)
