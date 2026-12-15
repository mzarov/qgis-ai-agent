import unittest
from types import SimpleNamespace
from unittest import mock

from ai_agent.core.llm import client, transport
from ai_agent.core.llm.client import ApiResponseError, ModelTimeout
from ai_agent.core.llm.failure_kinds import TIMEOUT, turn_failure
from ai_agent.qgis_tools.common.network import Answer


class BlockingResponseTest(unittest.TestCase):
    def setUp(self):
        self.answer = Answer(status=200, body=b"{}")
        for patch in (
            mock.patch.object(client, "send", side_effect=lambda *args, **kwargs: self.answer),
            mock.patch.object(client, "build_network_request", return_value=object()),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def post(self):
        return client.post_json("https://example.test/v1/chat/completions", {}, {})

    def test_http_failures_preserve_status_and_body_despite_qgis_error_code(self):
        body = b'{"error":{"message":"tools are not supported"}}'
        for status in (400, 401, 403, 404, 408, 429, 500, 503):
            with self.subTest(status=status):
                self.answer = Answer(status=status, body=body, failed=True, error="Server replied")
                with self.assertRaises(ApiResponseError) as caught:
                    self.post()
                self.assertEqual(caught.exception.status_code, status)
                self.assertEqual(caught.exception.body, body.decode())

    def test_an_error_object_under_status_200_is_an_api_error(self):
        for body, status in (
            (b'{"error":{"code":429,"message":"slow down"}}', 429),
            (b'{"error":{"type":"invalid_request_error","message":"too long"}}', 400),
            (b'{"error":"upstream failed"}', 502),
        ):
            with self.subTest(body=body):
                self.answer = Answer(status=200, body=body)
                with self.assertRaises(ApiResponseError) as caught:
                    self.post()
                self.assertEqual(caught.exception.status_code, status)
        self.answer = Answer(status=200, body=b'{"choices":[],"error":null}')
        self.assertEqual(self.post(), {"choices": [], "error": None})

    def test_an_http_failure_carries_the_wait_the_server_asked_for(self):
        self.answer = Answer(status=429, body=b"{}", failed=True, headers={"retry-after": "12"})
        with self.assertRaises(ApiResponseError) as caught:
            self.post()
        self.assertEqual(caught.exception.retry_after, 12.0)

    def test_transport_failures_remain_connection_errors_without_http_failure(self):
        for status in (0, 200):
            with self.subTest(status=status):
                self.answer = Answer(status=status, failed=True, error="connection interrupted")
                with self.assertRaisesRegex(ConnectionError, "connection interrupted"):
                    self.post()

    def test_no_http_answer_at_all_is_a_transport_failure_not_a_bad_body(self):
        self.answer = Answer(status=0, body=b"")
        with self.assertRaises(ConnectionError) as caught:
            self.post()
        self.assertNotIn("non-JSON", str(caught.exception))

    def test_an_answer_cut_off_at_the_qgis_network_timeout_names_that_setting(self):
        self.answer = Answer(status=0, body=b"")
        clock = SimpleNamespace(monotonic=mock.Mock(side_effect=[0.0, 60.0]))
        with (
            mock.patch.object(client, "time", clock),
            mock.patch.object(client, "network_timeout_s", return_value=60.0),
            self.assertRaises(ModelTimeout) as caught,
        ):
            self.post()
        self.assertIn("Network", str(caught.exception))
        self.assertIn("60 s", str(caught.exception))
        self.assertEqual(turn_failure(caught.exception).kind, TIMEOUT)

    def test_the_own_timeout_is_named_when_it_is_the_shorter_one(self):
        self.answer = Answer(status=0, body=b"", failed=True, error="Operation canceled")
        clock = SimpleNamespace(monotonic=mock.Mock(side_effect=[0.0, 120.0]))
        with (
            mock.patch.object(client, "time", clock),
            mock.patch.object(client, "network_timeout_s", return_value=600.0),
            self.assertRaises(ModelTimeout) as caught,
        ):
            self.post()
        self.assertNotIn("Network", str(caught.exception))
        self.assertIn("120 s", str(caught.exception))

    def test_successful_json_is_returned(self):
        self.answer = Answer(status=200, body=b'{"answer":"ok"}')
        self.assertEqual(self.post(), {"answer": "ok"})

    def test_successful_http_with_non_json_has_a_response_error(self):
        self.answer = Answer(status=200, body=b"not json")
        with self.assertRaisesRegex(ApiResponseError, "non-JSON") as caught:
            self.post()
        self.assertEqual(caught.exception.status_code, 200)

    def test_a_key_in_a_non_json_body_stays_out_of_the_message(self):
        page = b"<html><body>proxy debug: Bearer sk-ant-FAKE0123456789 api_key=FAKEAPIKEY0123</body></html>"
        self.answer = Answer(status=200, body=page)
        with self.assertRaisesRegex(ApiResponseError, "non-JSON") as caught:
            self.post()
        for secret in ("sk-ant-FAKE0123456789", "FAKEAPIKEY0123"):
            self.assertNotIn(secret, str(caught.exception))


class IdleTimeoutTest(unittest.TestCase):
    def test_a_local_model_gets_minutes_before_its_first_token(self):
        self.assertEqual(client.idle_timeout("http://localhost:11434/v1"), client.LOCAL_TIMEOUT)
        self.assertEqual(client.idle_timeout("https://api.openai.com/v1"), client.DEFAULT_TIMEOUT)

    def test_a_call_without_its_own_limit_takes_the_one_of_its_address(self):
        seen: list[int] = []

        def dispatched(payload, schemas, overrides, timeout, url, *rest):
            seen.append(timeout)
            return "turn"

        with (
            mock.patch.object(transport, "_dispatch", dispatched),
            mock.patch.object(transport, "get_verify_ssl", lambda url: True),
        ):
            transport.call_model([], [], {"url_override": "http://localhost:1234/v1"})
            transport.call_model([], [], {"url_override": "https://api.openai.com/v1"})
            transport.call_model([], [], {"url_override": "http://localhost:1234/v1"}, timeout=7)
        self.assertEqual(seen, [client.LOCAL_TIMEOUT, client.DEFAULT_TIMEOUT, 7])
