import os
import unittest
from copy import deepcopy
from unittest.mock import patch
from urllib.parse import urlsplit

with patch.dict(os.environ, {
    "SONARR_URL": "http://sonarr.test",
    "SONARR_API_KEY": "test-key",
    "SONARR_KEY": "test-key",
    "SONARR_ROOT_FOLDER": "/configured",
    "SONARR_QUALITY_ID": "7",
}):
    import backend


class FakeResponse:
    def __init__(self, status_code, data=None):
        self.status_code = status_code
        self.data = data

    def json(self):
        return self.data


class FakeSonarr:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def request(self, method, url, **kwargs):
        parsed = urlsplit(url)
        assert parsed.netloc == "sonarr.test", url
        assert kwargs["headers"] == {"X-Api-Key": "test-key"}
        endpoint = (method, parsed.path)
        self.calls.append((endpoint, kwargs))
        if endpoint not in self.routes:
            raise AssertionError(f"Unexpected request {endpoint}")
        response = self.routes[endpoint]
        if isinstance(response, Exception):
            raise response
        if callable(response):
            return response()
        return response

    async def get(self, url, **kwargs):
        return await self.request("GET", url, **kwargs)

    async def post(self, url, **kwargs):
        return await self.request("POST", url, **kwargs)

    async def delete(self, url, **kwargs):
        return await self.request("DELETE", url, **kwargs)


class ShowUnkeepTests(unittest.IsolatedAsyncioTestCase):
    series = ("GET", "/api/v3/series")
    by_id = ("GET", "/api/v3/series/356")
    lookup = ("GET", "/api/v3/series/lookup")
    roots = ("GET", "/api/v3/rootfolder")
    profiles = ("GET", "/api/v3/qualityprofile")
    add = ("POST", "/api/v3/series")
    exclusions = ("GET", "/api/v3/importlistexclusion")
    delete_exclusion = ("DELETE", "/api/v3/importlistexclusion/9")

    def setUp(self):
        self.match = {
            "id": 812,
            "tvdbId": 123,
            "title": "Matched series",
            "year": 2021,
            "rootFolderPath": "/original",
            "qualityProfileId": 12,
        }
        self.recycled = {**self.match, "id": 356, "tvdbId": 456}
        self.history = {
            "356": {"action": "keep", "tvdbId": "123", "title": "Matched series"},
            "999": {"action": "block", "tvdbId": 456},
        }
        self.routes = {
            self.series: FakeResponse(200, [self.recycled]),
            self.lookup: FakeResponse(200, [self.recycled, self.match]),
            self.roots: FakeResponse(200, [{"path": "/configured"}, {"path": "/original"}]),
            self.profiles: FakeResponse(200, [{"id": 7}, {"id": 12}]),
            self.add: FakeResponse(201),
        }
        self.client = FakeSonarr(self.routes)
        self.enterContext(patch.multiple(
            backend,
            SONARR_URL="http://sonarr.test",
            SONARR_KEY="test-key",
            SONARR_ROOT_FOLDER="/configured",
            SONARR_QUALITY_ID="7",
        ))
        self.enterContext(patch.object(backend.httpx, "AsyncClient", return_value=self.client))
        self.enterContext(patch.object(
            backend, "load_show_decisions", side_effect=lambda: deepcopy(self.history)
        ))
        self.save = self.enterContext(patch.object(
            backend, "save_show_decisions", side_effect=self.save_history
        ))

    def save_history(self, decisions):
        self.history = deepcopy(decisions)

    def endpoints(self):
        return [endpoint for endpoint, _ in self.client.calls]

    async def assert_unkeep_error(self, status):
        before = deepcopy(self.history)
        with self.assertRaises(backend.HTTPException) as caught:
            await backend.unkeep_show(356)
        self.assertEqual(caught.exception.status_code, status)
        self.assertEqual(self.history, before)
        self.save.assert_not_called()

    async def test_keep_actions_capture_restore_identity_and_settings(self):
        self.routes[self.by_id] = FakeResponse(200, {
            **self.match,
            "id": 356,
            "images": [{"coverType": "poster", "remoteUrl": "https://example.test/poster"}],
        })
        for handler, action in (
            (backend.keep_show, "keep"),
            (backend.super_keep_show, "super_keep"),
        ):
            with self.subTest(action=action):
                self.assertEqual(await handler(356), {"ok": True, "action": action})
                entry = self.history["356"]
                self.assertEqual(entry["action"], action)
                for field in ("tvdbId", "title", "year", "rootFolderPath", "qualityProfileId"):
                    self.assertEqual(entry[field], self.match[field])
                self.assertEqual(entry["posterUrl"], "https://example.test/poster")
                self.assertTrue(entry["timestamp"])
        self.assertEqual(self.endpoints(), [self.by_id, self.by_id])

    async def test_failed_keep_capture_preserves_previous_history(self):
        self.routes[self.by_id] = FakeResponse(200, {"title": "Matched series"})
        before = deepcopy(self.history)
        with self.assertRaises(backend.HTTPException) as caught:
            await backend.super_keep_show(356)
        self.assertEqual(caught.exception.status_code, 502)
        self.assertEqual(self.history, before)
        self.save.assert_not_called()

    async def test_present_exact_tvdb_with_new_sonarr_id_clears_without_add(self):
        self.routes[self.series] = FakeResponse(200, [self.recycled, self.match])
        self.assertEqual(await backend.unkeep_show(356), {"ok": True, "action": "unkeep"})
        self.assertEqual(self.endpoints(), [self.series])
        self.save.assert_called_once_with({"999": {"action": "block", "tvdbId": 456}})

    async def test_absent_super_keep_restores_exact_tvdb_with_original_settings(self):
        self.history["356"].update(
            action="super_keep", rootFolderPath="/original", qualityProfileId=12
        )

        def add_response():
            self.save.assert_not_called()
            self.assertEqual(self.history["356"]["action"], "super_keep")
            return FakeResponse(201)

        self.routes[self.add] = add_response
        await backend.unkeep_show(356)
        self.assertEqual(self.endpoints(), [
            self.series, self.lookup, self.roots, self.profiles, self.add,
        ])
        self.assertEqual(self.client.calls[1][1]["params"], {"term": "tvdb:123"})
        payload = self.client.calls[-1][1]["json"]
        self.assertEqual(payload["tvdbId"], 123)
        self.assertEqual(payload["title"], self.match["title"])
        self.assertEqual(payload["rootFolderPath"], "/original")
        self.assertEqual(payload["qualityProfileId"], 12)
        self.assertFalse(payload["addOptions"]["searchForMissingEpisodes"])
        self.assertFalse(payload["addOptions"]["searchForCutoffUnmetEpisodes"])
        self.assertNotIn("356", self.history)
        self.assertEqual(self.history["999"], {"action": "block", "tvdbId": 456})

    async def test_legacy_title_and_year_do_not_establish_tvdb_identity(self):
        self.history["356"] = {
            "action": "keep",
            "title": self.match["title"],
            "year": self.match["year"],
        }
        self.routes[self.series] = FakeResponse(200, [self.match])
        await self.assert_unkeep_error(409)
        self.assertEqual(self.endpoints(), [self.series])

    async def test_unkeep_rejects_a_block_decision(self):
        self.history["356"]["action"] = "block"
        await self.assert_unkeep_error(404)
        self.assertEqual(self.endpoints(), [])

    async def test_wrong_tvdb_lookup_preserves_history(self):
        self.routes[self.lookup] = FakeResponse(200, [self.recycled])
        await self.assert_unkeep_error(404)
        self.assertEqual(self.endpoints(), [self.series, self.lookup])

    async def test_unkeep_needs_stored_or_configured_root_even_with_one_root(self):
        self.routes[self.roots] = FakeResponse(200, [{"path": "/other"}])
        await self.assert_unkeep_error(409)
        self.assertEqual(self.endpoints(), [self.series, self.lookup, self.roots])

    async def test_invalid_quality_profile_preserves_history(self):
        self.routes[self.profiles] = FakeResponse(200, [{"id": 12}])
        await self.assert_unkeep_error(409)
        self.assertNotIn(self.add, self.endpoints())

    async def test_add_failure_preserves_history_and_uses_configured_settings(self):
        self.routes[self.add] = FakeResponse(400)
        await self.assert_unkeep_error(400)
        payload = self.client.calls[-1][1]["json"]
        self.assertEqual(payload["rootFolderPath"], "/configured")
        self.assertEqual(payload["qualityProfileId"], 7)

    async def test_retry_after_add_timeout_when_sonarr_committed(self):
        self.routes[self.add] = backend.httpx.ReadTimeout("response lost")
        await self.assert_unkeep_error(502)
        self.routes[self.series] = FakeResponse(200, [self.match])
        await backend.unkeep_show(356)
        self.assertEqual(self.endpoints().count(self.add), 1)
        self.save.assert_called_once_with({"999": {"action": "block", "tvdbId": 456}})

    async def test_newer_decision_survives_restore(self):
        newer = {"action": "super_keep", "tvdbId": 123}

        def add_response():
            self.history["356"] = newer
            return FakeResponse(201)

        self.routes[self.add] = add_response
        await backend.unkeep_show(356)
        self.assertEqual(self.history["356"], newer)
        self.save.assert_not_called()

    async def test_unblock_retains_single_root_fallback_and_exact_exclusion_removal(self):
        self.history["356"]["action"] = "block"
        self.routes[self.roots] = FakeResponse(200, [{"path": "/legacy"}])
        self.routes[self.exclusions] = FakeResponse(200, [
            {"id": 8, "tvdbId": 456},
            {"id": 9, "tvdbId": 123},
        ])
        self.routes[self.delete_exclusion] = FakeResponse(204)
        result = await backend.unblock_show(356)
        self.assertEqual(result["title"], self.match["title"])
        self.assertEqual(self.endpoints()[-3:], [
            self.exclusions, self.add, self.delete_exclusion,
        ])
        self.assertEqual(self.client.calls[-2][1]["json"]["rootFolderPath"], "/legacy")
        self.assertNotIn("356", self.history)


if __name__ == "__main__":
    unittest.main()
