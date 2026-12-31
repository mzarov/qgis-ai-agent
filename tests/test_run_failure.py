import json
import unittest

from ai_agent.core.agent.run_failure import (
    CONFIGURED_ENDPOINT,
    RUN_FAILED,
    address_label,
    explain_run_failure,
    host_label,
)
from ai_agent.core.llm import failure_kinds as kinds
from ai_agent.core.llm import turns
from ai_agent.core.llm.client import ApiResponseError, TransportFailure, link_cause
from ai_agent.core.llm.context_window import WORKABLE_WINDOW_LABEL

GEMINI_WRONG_KEY = '[{"error": {"code": 400, "message": "Please pass a valid API key", "status": "INVALID_ARGUMENT"}}]'


class LabelTest(unittest.TestCase):
    def test_the_host_drops_the_scheme_credentials_and_path(self):
        with_credentials = "https://user:secret@api.example.com:8443/v1/"  # pragma: allowlist secret
        self.assertEqual(host_label(with_credentials), "api.example.com:8443")

    def test_the_address_keeps_the_path_but_never_the_query(self):
        self.assertEqual(address_label("https://api.example.com/raw/v/?key=secret#top"), "api.example.com/raw/v")

    def test_an_unreadable_address_is_named_by_its_role(self):
        self.assertEqual(host_label(""), CONFIGURED_ENDPOINT)
        self.assertEqual(address_label("http://[broken"), CONFIGURED_ENDPOINT)


class ExplainTest(unittest.TestCase):
    def test_a_wrong_path_names_the_address_and_the_model_and_holds_retry_back(self):
        failure = explain_run_failure(kinds.NOT_FOUND, "404", "https://api.example.com/raw/v", "deepseek")
        self.assertIn("api.example.com/raw/v", failure.detail)
        self.assertIn("deepseek", failure.detail)
        self.assertTrue(failure.fixed_in_settings)
        self.assertFalse(failure.retry_helps)

    def test_a_refused_key_and_a_missing_setup_wait_for_the_settings(self):
        self.assertFalse(explain_run_failure(kinds.AUTH, "401").retry_helps)
        self.assertFalse(explain_run_failure(kinds.SETUP, "No API URL").retry_helps)

    def test_passing_failures_may_be_retried(self):
        for kind in (kinds.CONNECTION, kinds.TIMEOUT, kinds.BUSY, kinds.QUOTA):
            with self.subTest(kind=kind):
                self.assertTrue(explain_run_failure(kind, "x", "http://localhost:9").retry_helps)

    def test_a_request_past_the_window_names_the_size_a_local_model_needs(self):
        failure = explain_run_failure(kinds.CONTEXT, "context length of only 4096 tokens")
        self.assertIn(WORKABLE_WINDOW_LABEL, failure.detail)
        self.assertFalse(failure.retry_helps)

    def test_a_cut_request_names_the_server_and_the_size_and_offers_retry(self):
        failure = explain_run_failure(kinds.PROMPT_CUT, "read 2050", "http://localhost:11434/v1", "qwen3")
        self.assertIn("localhost:11434", failure.detail)
        self.assertIn(WORKABLE_WINDOW_LABEL, failure.detail)
        self.assertTrue(failure.retry_helps)

    def test_a_connection_counted_by_its_cause_is_explained_as_a_connection(self):
        failure = explain_run_failure("connection_refused", "x", "http://localhost:11434/v1")
        self.assertEqual(failure.kind, kinds.CONNECTION)
        self.assertIn("localhost:11434", failure.detail)

    def test_an_unknown_kind_shows_the_message_itself(self):
        failure = explain_run_failure("", "Something odd")
        self.assertEqual((failure.kind, failure.title, failure.detail), (kinds.OTHER, RUN_FAILED, "Something odd"))
        self.assertTrue(failure.retry_helps)


class KindTest(unittest.TestCase):
    def test_an_unexplained_failure_keeps_its_status_or_its_class_for_the_statistics(self):
        cases = [
            (ApiResponseError(401, "bad key"), kinds.AUTH),
            (ApiResponseError(402, "Insufficient credits"), kinds.QUOTA),
            (ApiResponseError(400, '{"error": {"message": "Your credit balance is too low"}}'), kinds.QUOTA),
            (ApiResponseError(400, GEMINI_WRONG_KEY), kinds.AUTH),
            (ApiResponseError(400, '{"error": "context length of only 4096 tokens"}'), kinds.CONTEXT),
            (ApiResponseError(429, "Request too large: tokens per min, reduce the length"), kinds.BUSY),
            (ApiResponseError(500, "boom"), "http_500"),
            (TransportFailure("Could not reach x: Connection refused", link_cause(1)), "connection_refused"),
            (TransportFailure("Could not reach x", link_cause(103)), "connection_proxy"),
            (TransportFailure("Could not reach x", link_cause(99)), "connection_network"),
            (ConnectionError("cancelled"), kinds.CONNECTION),
            (KeyError("choices"), "keyerror"),
            (json.JSONDecodeError("Expecting value", "", 0), "jsondecodeerror"),
            (type("Ошибка", (Exception,), {})(), kinds.OTHER),
        ]
        for error, kind in cases:
            with self.subTest(kind=kind):
                self.assertEqual(kinds.failure_kind(error), kind)

    def test_the_provider_s_own_error_code_rides_along_but_never_its_text(self):
        cases = [
            (
                json.dumps(
                    {
                        "error": {
                            "message": "bad schema",
                            "type": "invalid_request_error",
                            "code": "invalid_function_parameters",
                        }
                    }
                ),
                "http_400_invalid_function_parameters",
            ),
            (
                json.dumps(
                    {"type": "error", "error": {"type": "invalid_request_error", "message": "roles must alternate"}}
                ),
                "http_400_invalid_request_error",
            ),
            (
                json.dumps([{"error": {"code": 400, "message": "Unknown name", "status": "INVALID_ARGUMENT"}}]),
                "http_400_invalid_argument",
            ),
            (json.dumps({"error": {"code": "req_8f3a2", "type": "Invalid Request"}}), "http_400"),
            (json.dumps({"error": "model 'qwen3' not found, try pulling it first"}), "http_400"),
            (json.dumps({"error": {"code": "x" * 60}}), "http_400"),
            ("[" * 100_000, "http_400"),
        ]
        for text, kind in cases:
            with self.subTest(kind=kind):
                self.assertEqual(kinds.failure_kind(ApiResponseError(400, text)), kind)

    def test_a_bug_of_ours_names_the_file_and_line_it_came_from(self):
        # assertRaises drops the traceback, and the traceback is what names the place.
        kind = ""
        try:
            turns._first_choice({"choices": []})
        except ValueError as error:
            kind = kinds.failure_kind(error)
        self.assertRegex(kind, r"^valueerror_turns_\d+$")
        try:
            raise KeyError("choices")
        except KeyError as error:
            kind = kinds.failure_kind(error)
        self.assertEqual(kind, "keyerror", "a test file is not the plugin")

    def test_the_card_still_reads_an_unexplained_kind_as_a_plain_failure(self):
        failure = explain_run_failure("http_402", "The API returned 402: Insufficient credits")
        self.assertEqual((failure.kind, failure.title, failure.retry_helps), (kinds.OTHER, RUN_FAILED, True))


if __name__ == "__main__":
    unittest.main()
