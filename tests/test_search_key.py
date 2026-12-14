import json
import unittest
from unittest import mock

from qgis.PyQt.QtWidgets import QWidget

from ai_agent.config import search
from ai_agent.qgis_tools.web import http as http_module
from ai_agent.qgis_tools.web import search_web as search_module
from ai_agent.qgis_tools.web import serper
from ai_agent.qgis_tools.web.http import StatusFailure
from ai_agent.qgis_tools.web.search_web import SearchWebTool
from ai_agent.ui import search_settings
from tests.test_credentials import MemorySettings

KEY = "serper-test"  # pragma: allowlist secret
FOUND = json.dumps(
    {
        "organic": [
            {
                "title": "EPSG:32639",
                "link": "https://epsg.io/32639",
                "snippet": "WGS 84 /\n UTM zone 39N",
                "position": 1,
            },
            {"title": "No address", "snippet": "dropped"},
        ]
    }
)


class SearchCase(unittest.TestCase):
    def setUp(self):
        MemorySettings.values = {}
        self.stored = {}
        for patcher in (
            mock.patch.object(search, "QgsSettings", MemorySettings),
            mock.patch.object(search.credentials, "read", lambda scope: self.stored.get(scope, "")),
            mock.patch.object(search.credentials, "write", self.stored.__setitem__),
            mock.patch.object(search.credentials, "remove", lambda scope: self.stored.pop(scope, None)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _keyed(self):
        search.set_provider(search.SEARCH_SERPER)
        search.set_key(KEY)


class ProviderSettingTest(SearchCase):
    def test_the_built_in_search_is_the_default_and_an_unknown_value_falls_back(self):
        self.assertEqual(search.get_provider(), search.SEARCH_BUILT_IN)
        search.set_provider(search.SEARCH_SERPER)
        self.assertEqual(search.get_provider(), search.SEARCH_SERPER)
        search.set_provider("bing")
        self.assertEqual(search.get_provider(), search.SEARCH_BUILT_IN)

    def test_the_key_lives_in_the_credential_store_and_an_empty_one_removes_it(self):
        search.set_key(f"  {KEY} ")
        self.assertEqual(self.stored, {search.KEY_SCOPE: KEY})
        self.assertNotIn(KEY, json.dumps(MemorySettings.values))
        search.set_key("")
        self.assertEqual(search.get_key(), "")


class KeyedSearchTest(SearchCase):
    def _search(self, answer):
        with (
            mock.patch.object(serper, "post_json", side_effect=answer) as posted,
            mock.patch.object(search_module, "get_text") as built_in,
        ):
            try:
                return SearchWebTool().execute({"query": "kazan utm"}), posted, built_in
            except ValueError as failure:
                return failure, posted, built_in

    def test_the_chosen_service_answers_and_the_built_in_one_is_not_asked(self):
        self._keyed()
        result, posted, built_in = self._search([FOUND])
        self.assertEqual(result["engine"], "serper")
        self.assertEqual(
            result["results"],
            [{"title": "EPSG:32639", "url": "https://epsg.io/32639", "snippet": "WGS 84 / UTM zone 39N"}],
        )
        url, body, headers = posted.call_args.args
        self.assertEqual((url, body["q"]), (serper.ENDPOINT, "kazan utm"))
        self.assertEqual(headers, {"X-API-KEY": KEY})
        built_in.assert_not_called()

    def test_a_failure_names_its_cause_and_never_moves_the_query_to_another_service(self):
        self._keyed()
        failures = (
            (StatusFailure("HTTP 403", 403, '{"message": "Unauthorized."}'), "refused the search key"),
            (
                StatusFailure("HTTP 400", 400, '{"message": "Not enough credits"}'),
                "refused the search: Not enough credits.",
            ),
            (StatusFailure("HTTP 500", 500, "<html>oops</html>"), "did not answer"),
            (ValueError("Could not fetch: timed out."), "did not answer"),
        )
        for answer, said in failures:
            with self.subTest(said=said):
                failure, _posted, built_in = self._search(answer)
                self.assertIn(said, str(failure))
                self.assertNotIn(KEY, str(failure))
                built_in.assert_not_called()

    def test_the_service_without_a_key_asks_for_one_and_sends_nothing(self):
        search.set_provider(search.SEARCH_SERPER)
        failure, posted, built_in = self._search([FOUND])
        self.assertIn("no key is stored", str(failure))
        posted.assert_not_called()
        built_in.assert_not_called()

    def test_no_results_is_an_error_that_does_not_blame_the_engine(self):
        self._keyed()
        failure, _posted, _built_in = self._search(['{"organic": []}'])
        self.assertIn("Nothing found", str(failure))

    def test_the_plan_line_names_the_service_that_gets_the_query(self):
        self.assertIn("DuckDuckGo", SearchWebTool().summarize_call({"query": "kazan"}))
        self._keyed()
        self.assertIn("Serper", SearchWebTool().summarize_call({"query": "kazan"}))
        self.assertEqual(SearchWebTool().prepare({"query": " kazan "})["query"], "kazan")

    def test_the_built_in_search_never_reads_the_key(self):
        search.set_key(KEY)
        with (
            mock.patch.object(serper, "post_json") as posted,
            mock.patch.object(search_module, "get_text", return_value="<html></html>"),
            self.assertRaises(ValueError) as caught,
        ):
            SearchWebTool().execute({"query": "kazan"})
        posted.assert_not_called()
        self.assertIn("Settings → Web search", str(caught.exception))


class PostTest(unittest.TestCase):
    def setUp(self):
        for patcher in (
            mock.patch.object(http_module, "request_uses_proxy", return_value=False),
            mock.patch.object(http_module, "_resolved_addresses", return_value={"93.184.216.34"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _post(self, hop):
        with mock.patch.object(http_module, "_download_once", return_value=hop) as download:
            try:
                return http_module.post_json(
                    "https://public.example/search", {"query": "x"}, {"Authorization": "k"}
                ), download
            except ValueError as failure:
                return failure, download

    def test_the_body_and_headers_reach_the_request(self):
        text, download = self._post(http_module._Hop(b'{"ok": true}', 200, content_type="application/json"))
        self.assertEqual(text, '{"ok": true}')
        post = download.call_args.kwargs["post"]
        self.assertEqual((json.loads(post.payload), post.headers), ({"query": "x"}, (("Authorization", "k"),)))

    def test_a_redirect_is_never_followed_with_the_key(self):
        failure, download = self._post(http_module._Hop(b"", 307, "https://public.example/elsewhere"))
        self.assertIn("redirect", str(failure))
        self.assertEqual(download.call_count, 1)

    def test_a_refusal_carries_its_status(self):
        failure, _download = self._post(http_module._Hop(b'{"message": "Unauthorized."}', 403))
        self.assertIsInstance(failure, StatusFailure)
        self.assertEqual((failure.status, failure.body), (403, '{"message": "Unauthorized."}'))


class SearchPageTest(SearchCase):
    def _page(self):
        return search_settings.SearchSettings(QWidget().palette())

    def test_the_service_needs_its_key_before_it_is_saved(self):
        page = self._page()
        page._choose(search.SEARCH_SERPER)
        with self.assertRaises(ValueError):
            page.save()
        self.assertEqual(search.get_provider(), search.SEARCH_BUILT_IN)
        page.key_edit.setText(KEY)
        page.save()
        self.assertEqual((search.get_provider(), search.get_key()), (search.SEARCH_SERPER, KEY))

    def test_the_stored_key_is_shown_masked_and_an_emptied_field_removes_it(self):
        self._keyed()
        page = self._page()
        self.assertEqual(page.key_edit.text(), KEY)
        page._choose(search.SEARCH_BUILT_IN)
        page.key_edit.setText("")
        page.save()
        self.assertEqual((search.get_provider(), search.get_key()), (search.SEARCH_BUILT_IN, ""))

    def test_a_choice_marks_the_page_changed(self):
        page = self._page()
        seen = []
        page.changed.connect(lambda: seen.append(True))
        page._choose(search.SEARCH_SERPER)
        page._choose(search.SEARCH_SERPER)
        self.assertEqual(len(seen), 1)
