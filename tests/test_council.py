"""Council tests: detectors, lane keys and members, fan-out, chair fallback, server.

Runs offline against a local fake router. Use:
    python3 -m unittest discover -s tests -v
"""

import http.client
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from council.core import Config, CouncilError, Lane, ask, load_config
from council.route import choose_lane
from council.server import CouncilServer, load_token

PUB_MEMBERS = ("pub/a", "pub/b", "pub/c")
PRIV_MEMBERS = ("priv/a", "priv/b")


class FakeRouter:
    """Records every request; behaviour per model: 'ok', 'empty', 'redirect' or an HTTP status."""

    def __init__(self):
        self.requests = []
        self.behavior = {}
        self.fail_chairs = False
        self.lock = threading.Lock()
        router = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                model, messages = body["model"], body["messages"]
                is_chair = any("chairing" in str(m.get("content")) for m in messages)
                with router.lock:
                    router.requests.append({
                        "path": self.path,
                        "model": model,
                        "auth": self.headers.get("Authorization"),
                        "no_memory": self.headers.get("x-omniroute-no-memory"),
                        "messages": messages,
                    })
                mode = router.behavior.get(model, "ok")
                if is_chair and router.fail_chairs:
                    mode = 500
                if mode == "redirect":
                    self.send_response(302)
                    self.send_header("Location", "/redirected")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if isinstance(mode, int):
                    self._reply(mode, {"error": "boom secret-body"})
                    return
                if mode == "empty":
                    content = "   "
                elif is_chair:
                    content = "synthesis"
                else:
                    content = "member reply"
                reply = {"choices": [{"message": {"role": "assistant", "content": content}}]}
                if mode == "reroute":
                    reply["model"] = "elsewhere/other-model"
                self._reply(200, reply)

            def _reply(self, status, obj):
                payload = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.base_url = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def make_cfg(base_url):
    return Config(
        base_url=base_url,
        default_lane="public",
        timeout_s=10,
        lanes={
            "public": Lane(PUB_MEMBERS, "pub/chair"),
            "private": Lane(PRIV_MEMBERS, "priv/chair"),
        },
    )


class KeyedTestCase(unittest.TestCase):
    def setUp(self):
        self.router = FakeRouter()
        self.addCleanup(self.router.close)
        self.cfg = make_cfg(self.router.base_url)
        patcher = mock.patch.dict(
            os.environ,
            {"COUNCIL_PUBLIC_KEY": "pub-key", "COUNCIL_PRIVATE_KEY": "priv-key"},
            clear=True,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def msgs(self, text="hello there"):
        return [{"role": "user", "content": text}]


class DetectorTests(unittest.TestCase):
    def test_more_secret_formats_force_private(self):
        for text in (
            '{"password": "x"}', "AWS_SECRET_ACCESS_KEY=abc", "AGE-SECRET-KEY-1QQQQ",
            "-----BEGIN PGP PRIVATE KEY BLOCK-----", "gho_" + "a" * 24, "xoxb-" + "1" * 12,
            "bearer " + "a" * 24, "postgres://u:pw@db.example.com/x",
        ):
            self.assertEqual(choose_lane(text, "public").lane, "private", text)

    def test_secrets_force_private_even_when_public_requested(self):
        samples = [
            "-----BEGIN RSA PRIVATE KEY-----\nabc",
            "use op://vault/item/field please",
            "key sk-abcdefghijklmnop1234",
            "token ghp_" + "a" * 36,
            "github_pat_" + "A" * 30,
            "AKIA" + "ABCDEFGHIJKLMNOP",
            "Authorization: Bearer abcdefghijklmnopqrstuvwxyz",
            "password=hunter2",
            "api_key: 'xyz123'",
            "token=abc",
        ]
        for text in samples:
            with self.subTest(text=text[:24]):
                for requested in (None, "auto", "public"):
                    decision = choose_lane(text, requested)
                    self.assertEqual(decision.lane, "private")
                    self.assertTrue(decision.reasons)
                    self.assertNotIn("hunter2", " ".join(decision.reasons))

    def test_empty_assignments_are_not_secrets(self):
        for text in ["password=", 'token: ""', "secret = \"\""]:
            with self.subTest(text=text):
                self.assertEqual(choose_lane(text, None).lane, "public")

    def test_internal_hits_force_private_only_when_auto(self):
        samples = [
            "reach 100.98.84.18 now",
            "host 192.168.1.20",
            "host 10.1.2.3",
            "host 172.16.0.9",
            "box.tailnet.ts.net",
            "nas.local",
            "gw.lan",
            "ops@example.com",
        ]
        for text in samples:
            with self.subTest(text=text):
                self.assertEqual(choose_lane(text, None).lane, "private")
                self.assertEqual(choose_lane(text, "auto").lane, "private")
                public = choose_lane(text, "public")
                self.assertEqual(public.lane, "public")
                self.assertEqual(public.reasons, [])

    def test_reasons_are_names_not_matched_text(self):
        decision = choose_lane("reach 100.98.84.18 or ops@example.com", None)
        joined = " ".join(decision.reasons)
        self.assertNotIn("100.98.84.18", joined)
        self.assertNotIn("example.com", joined)
        self.assertTrue(decision.reasons)

    def test_non_internal_addresses_stay_public(self):
        self.assertEqual(choose_lane("172.32.0.1 and 100.128.0.1", None).lane, "public")

    def test_requested_private_and_default(self):
        decision = choose_lane("plain text", "private")
        self.assertEqual(decision.lane, "private")
        self.assertEqual(choose_lane("plain text", None, "private").lane, "private")
        self.assertEqual(choose_lane("plain text", "auto").lane, "public")

    def test_invalid_requested_lane_raises(self):
        with self.assertRaises(ValueError):
            choose_lane("x", "cloud")

    def test_load_config_from_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "council.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({
                    "base_url": "http://127.0.0.1:9/v1/",
                    "lanes": {"private": {"members": ["x/one"], "chair": "x/one"}},
                }, fh)
            cfg = load_config(path)
        self.assertEqual(cfg.base_url, "http://127.0.0.1:9/v1")
        self.assertEqual(cfg.lanes["private"].members, ("x/one",))
        self.assertEqual(cfg.lanes["public"].members[0], "codex/gpt-6-sol")


class AskTests(KeyedTestCase):
    def test_private_reroute_stops_before_the_chair(self):
        self.router.behavior[PRIV_MEMBERS[0]] = "reroute"
        with self.assertRaises(CouncilError):
            ask(self.msgs(), "private", self.cfg)
        self.assertNotIn("priv/chair", [r["model"] for r in self.router.requests])

    def test_public_reroute_is_reported(self):
        self.router.behavior[PUB_MEMBERS[0]] = "reroute"
        result = ask(self.msgs(), "public", self.cfg)
        self.assertEqual(result.rerouted, {PUB_MEMBERS[0]: "elsewhere/other-model"})

    def test_unscannable_parts_are_rejected_before_any_request(self):
        for message in (
            {"role": "assistant", "content": "x", "tool_calls": [{"a": 1}]},
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "x"}}]},
            {"role": "tool", "content": "x"},
        ):
            with self.assertRaises(ValueError):
                ask([message], None, make_cfg(self.router.base_url))
        self.assertEqual(self.router.requests, [])

    def test_public_fan_out_then_chair(self):
        result = ask(self.msgs(), None, self.cfg)
        self.assertEqual(result.lane, "public")
        self.assertEqual(result.answer, "synthesis")
        self.assertEqual(result.chair, "pub/chair")
        self.assertEqual(result.answered, list(PUB_MEMBERS))
        self.assertEqual(result.failed, {})
        self.assertEqual(len(self.router.requests), 4)
        for req in self.router.requests:
            self.assertEqual(req["auth"], "Bearer pub-key")
            self.assertIsNone(req["no_memory"])
        chair_user = self.router.requests[-1]["messages"][1]["content"]
        answers_part = chair_user.split("## Member answers", 1)[1]
        self.assertIn("### Member A", answers_part)
        self.assertIn("### Member C", answers_part)
        self.assertNotIn("pub/", answers_part)

    def test_private_lane_uses_private_key_members_and_no_memory(self):
        result = ask(self.msgs(), "private", self.cfg)
        self.assertEqual(result.lane, "private")
        self.assertEqual(result.chair, "priv/chair")
        self.assertEqual(len(self.router.requests), 3)
        for req in self.router.requests:
            self.assertEqual(req["auth"], "Bearer priv-key")
            self.assertEqual(req["no_memory"], "true")
            self.assertTrue(req["model"].startswith("priv/") or req["model"] == "priv/chair")

    def test_secret_forces_private_even_when_public_requested(self):
        result = ask(self.msgs("password=hunter2"), "public", self.cfg)
        self.assertEqual(result.lane, "private")
        self.assertTrue(all(r["auth"] == "Bearer priv-key" for r in self.router.requests))
        self.assertNotIn("hunter2", json.dumps(result.reasons))

    def test_missing_private_key_makes_no_request(self):
        del os.environ["COUNCIL_PRIVATE_KEY"]
        with self.assertRaises(CouncilError):
            ask(self.msgs(), "private", self.cfg)
        self.assertEqual(self.router.requests, [])

    def test_missing_private_key_never_falls_back_to_public(self):
        del os.environ["COUNCIL_PRIVATE_KEY"]
        with self.assertRaises(CouncilError):
            ask(self.msgs("password=hunter2"), None, self.cfg)
        self.assertEqual(self.router.requests, [])

    def test_identical_keys_refuse_private_lane(self):
        os.environ["COUNCIL_PRIVATE_KEY"] = "pub-key"
        with self.assertRaises(CouncilError):
            ask(self.msgs(), "private", self.cfg)
        self.assertEqual(self.router.requests, [])

    def test_partial_member_failure_is_recorded_without_body(self):
        self.router.behavior["pub/b"] = 500
        result = ask(self.msgs(), None, self.cfg)
        self.assertEqual(result.failed, {"pub/b": "HTTPError 500"})
        self.assertEqual(result.answered, ["pub/a", "pub/c"])
        self.assertNotIn("secret-body", json.dumps(result.failed))

    def test_empty_content_counts_as_failure(self):
        self.router.behavior["pub/c"] = "empty"
        result = ask(self.msgs(), None, self.cfg)
        self.assertEqual(result.failed, {"pub/c": "EmptyResponse"})

    def test_single_answer_skips_synthesis(self):
        self.router.behavior["pub/b"] = 500
        self.router.behavior["pub/c"] = 503
        result = ask(self.msgs(), None, self.cfg)
        self.assertEqual(result.answer, "member reply")
        self.assertIsNone(result.chair)
        self.assertEqual(result.answered, ["pub/a"])
        self.assertEqual(len(self.router.requests), 3)

    def test_chair_failure_falls_back_to_next_answering_member(self):
        self.router.behavior["pub/chair"] = 500
        result = ask(self.msgs(), None, self.cfg)
        self.assertEqual(result.chair, "pub/a")
        self.assertEqual(result.answer, "synthesis")
        self.assertEqual(result.failed, {"chair:pub/chair": "HTTPError 500"})

    def test_all_chair_attempts_fail_returns_first_answer(self):
        self.router.fail_chairs = True
        result = ask(self.msgs(), None, self.cfg)
        self.assertEqual(result.answer, "member reply")
        self.assertIsNone(result.chair)
        self.assertEqual(len([k for k in result.failed if k.startswith("chair:")]), 2)

    def test_redirect_is_refused_not_followed(self):
        self.router.behavior["pub/a"] = "redirect"
        result = ask(self.msgs(), None, self.cfg)
        self.assertEqual(result.failed.get("pub/a"), "HTTPError 302")
        self.assertFalse(any(r["path"].endswith("/redirected") for r in self.router.requests))

    def test_all_members_failing_raises(self):
        for model in PUB_MEMBERS:
            self.router.behavior[model] = 500
        with self.assertRaises(CouncilError):
            ask(self.msgs(), None, self.cfg)


class ServerTests(KeyedTestCase):
    TOKEN = "srv-token-value"

    def setUp(self):
        super().setUp()
        self.server = CouncilServer(("127.0.0.1", 0), self.cfg, self.TOKEN)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def call(self, method, path, body=None, token=TOKEN):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method)
        if token is not None:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.read(), resp.headers
        except urllib.error.HTTPError as exc:
            body = exc.read()
            exc.close()
            return exc.code, body, exc.headers

    def chat(self, model, **extra):
        body = {"model": model, "messages": self.msgs()}
        body.update(extra)
        return self.call("POST", "/v1/chat/completions", body)

    def test_healthz_needs_no_auth(self):
        status, body, _ = self.call("GET", "/healthz", token=None)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True})

    def test_models_requires_auth_and_lists_lanes(self):
        status, _, _ = self.call("GET", "/v1/models", token=None)
        self.assertEqual(status, 401)
        status, _, _ = self.call("GET", "/v1/models", token="wrong")
        self.assertEqual(status, 401)
        status, body, _ = self.call("GET", "/v1/models")
        self.assertEqual(status, 200)
        ids = {m["id"] for m in json.loads(body)["data"]}
        self.assertEqual(ids, {"council", "council-private", "council-public"})

    def test_chat_public_model_returns_council_block(self):
        status, body, _ = self.chat("council-public")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["choices"][0]["message"]["content"], "synthesis")
        self.assertEqual(data["council"]["lane"], "public")
        self.assertEqual(data["council"]["chair"], "pub/chair")
        self.assertEqual(data["council"]["failed"], {})

    def test_chat_private_model_uses_private_lane(self):
        status, body, _ = self.chat("council-private")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["council"]["lane"], "private")
        self.assertTrue(all(r["auth"] == "Bearer priv-key" for r in self.router.requests))

    def test_unknown_model_is_404(self):
        status, _, _ = self.chat("gpt-4o")
        self.assertEqual(status, 404)

    def test_stream_sends_one_chunk_then_done(self):
        status, body, headers = self.chat("council", stream=True)
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "text/event-stream")
        text = body.decode()
        self.assertIn('"content": "synthesis"', text)
        self.assertTrue(text.rstrip().endswith("data: [DONE]"))

    def test_bad_json_and_bad_messages_are_400(self):
        status, _, _ = self.call("POST", "/v1/chat/completions", None)
        self.assertEqual(status, 400)
        status, _, _ = self.call("POST", "/v1/chat/completions", {"model": "council", "messages": "x"})
        self.assertEqual(status, 400)

    def test_oversized_body_is_413(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        conn.putrequest("POST", "/v1/chat/completions")
        conn.putheader("Authorization", f"Bearer {self.TOKEN}")
        conn.putheader("Content-Length", str(3 * 1024 * 1024))
        conn.endheaders()
        self.assertEqual(conn.getresponse().status, 413)
        conn.close()

    def test_server_refuses_to_start_without_token(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(CouncilError):
                load_token()
        with mock.patch.dict(os.environ, {"COUNCIL_SERVER_TOKEN": "  "}, clear=True):
            with self.assertRaises(CouncilError):
                load_token()


if __name__ == "__main__":
    unittest.main()
