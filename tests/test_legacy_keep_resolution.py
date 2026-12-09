import os
import unittest
from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock, patch

with patch.dict(os.environ, {
    "SONARR_URL": "http://sonarr.test",
    "SONARR_API_KEY": "test-key",
    "SONARR_KEY": "test-key",
    "SONARR_ROOT_FOLDER": "/configured",
    "SONARR_QUALITY_ID": "7",
}):
    import backend


class ShowUnkeepTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.decision = {"action": "keep", "title": "Matched series", "year": 2021}
        self.match = {"id": 356, "tvdbId": 123, "title": "Matched series", "year": 2021}
        self.other = {"action": "block", "tvdbId": 456}
        self.history = {"356": self.decision.copy(), "999": self.other.copy()}
        self.response = MagicMock(status_code=200)
        self.response.json.return_value = [self.match]
        self.client = MagicMock()
        self.client.__aenter__.return_value = self.client
        self.client.get = AsyncMock(return_value=self.response)
        self.client.post = AsyncMock(side_effect=AssertionError("Unexpected POST"))
        self.client.delete = AsyncMock(side_effect=AssertionError("Unexpected DELETE"))
        self.enterContext(patch.multiple(
            backend, SONARR_URL="http://sonarr.test", SONARR_KEY="test-key",
        ))
        self.open_client = self.enterContext(
            patch.object(backend.httpx, "AsyncClient", return_value=self.client)
        )
        self.enterContext(patch.object(
            backend, "load_show_decisions", side_effect=lambda: deepcopy(self.history),
        ))
        self.save = self.enterContext(patch.object(
            backend, "save_show_decisions", side_effect=self.save_history,
        ))

    def save_history(self, history):
        self.history = deepcopy(history)

    def assert_catalog_read_only(self, count=1):
        self.assertEqual(self.client.get.await_count, count)
        for call in self.client.get.await_args_list:
            self.assertEqual(call.args, ("http://sonarr.test/api/v3/series",))
            self.assertEqual(call.kwargs, {"headers": {"X-Api-Key": "test-key"}, "timeout": 30})
        self.client.post.assert_not_called()
        self.client.delete.assert_not_called()

    async def assert_unkeep_error(self, status, show_id=356):
        before = deepcopy(self.history)
        with self.assertRaises(backend.HTTPException) as caught:
            await backend.unkeep_show(show_id)
        self.assertEqual(caught.exception.status_code, status)
        self.assertEqual(self.history, before)
        self.save.assert_not_called()

    async def test_resolvable_legacy_keep_clears_only_its_own_history(self):
        self.history["356"]["title"] = "  MATCHED\tSeries "
        self.response.json.return_value = [
            {**self.match, "id": "356", "year": "2021", "tvdbId": "123"},
            {**self.match, "id": 812, "year": 2020, "tvdbId": 456},
        ]
        self.assertEqual(await backend.unkeep_show(356), {"ok": True, "action": "unkeep"})
        self.assert_catalog_read_only()
        self.save.assert_called_once_with({"999": self.other})

    async def test_resolvable_legacy_super_keep_accepts_null_tvdb_id(self):
        self.history["356"].update(action="super_keep", tvdbId=None)
        self.assertEqual(await backend.unkeep_show(356), {"ok": True, "action": "unkeep"})
        self.assert_catalog_read_only()
        self.save.assert_called_once_with({"999": self.other})

    async def test_unresolved_legacy_keep_preserves_history(self):
        for label, catalog in {
            "absent": [],
            "same title and year at another ID": [{**self.match, "id": 812}],
            "recycled ID with another title": [{**self.match, "title": "Other series"}],
            "same ID and title with wrong year": [{**self.match, "year": 2020}],
            "title and year match on a different row": [
                {**self.match, "title": "Other series", "tvdbId": 456},
                {**self.match, "id": 812},
            ],
            "duplicate title and year": [self.match, {**self.match, "id": 812, "tvdbId": 456}],
            "duplicate original ID": [self.match, {**self.match, "year": 2020, "tvdbId": 456}],
            "conflicting TVDb ID": [self.match, {**self.match, "id": 812, "year": 2020}],
            "missing TVDb ID": [{**self.match, "tvdbId": None}],
            "zero TVDb ID": [{**self.match, "tvdbId": 0}],
            "boolean TVDb ID": [{**self.match, "tvdbId": True}],
        }.items():
            with self.subTest(label=label):
                self.client.get.reset_mock()
                self.response.json.return_value = catalog
                await self.assert_unkeep_error(409)
                self.assert_catalog_read_only()

    async def test_invalid_legacy_evidence_never_opens_sonarr_client(self):
        for fields in (
            {"title": " \t "},
            {"title": None},
            {"year": None},
            {"year": 0},
            {"year": True},
            {"tvdbId": ""},
            {"tvdbId": 0},
            {"tvdbId": "invalid"},
        ):
            with self.subTest(fields=fields):
                self.history["356"] = {**self.decision, **fields}
                await self.assert_unkeep_error(409)
        self.history["0"] = self.decision.copy()
        await self.assert_unkeep_error(409, show_id=0)
        self.open_client.assert_not_called()

    async def test_failed_catalog_read_preserves_history(self):
        self.client.get.side_effect = backend.httpx.ReadTimeout("catalog read timed out")
        await self.assert_unkeep_error(502)
        self.assert_catalog_read_only()

    async def test_malformed_catalog_preserves_history(self):
        self.response.json.return_value = [self.match, None]
        await self.assert_unkeep_error(502)
        self.assert_catalog_read_only()

    async def test_newer_decision_survives_legacy_verification(self):
        newer = {**self.decision, "action": "super_keep", "tvdbId": 456}

        async def read_catalog(*args, **kwargs):
            self.history["356"] = newer.copy()
            return self.response

        self.client.get.side_effect = read_catalog
        await backend.unkeep_show(356)
        self.assert_catalog_read_only()
        self.assertEqual(self.history["356"], newer)
        self.save.assert_not_called()

    async def test_stored_tvdb_id_can_match_at_a_different_sonarr_id(self):
        self.history["356"]["tvdbId"] = "123"
        self.response.json.return_value = [
            {**self.match, "tvdbId": 456},
            {**self.match, "id": 812},
        ]
        self.assertEqual(await backend.unkeep_show(356), {"ok": True, "action": "unkeep"})
        self.assert_catalog_read_only()
        self.save.assert_called_once_with({"999": self.other})

    async def test_absent_stored_tvdb_id_still_uses_restore(self):
        self.history["356"]["tvdbId"] = 123
        original = deepcopy(self.history["356"])
        with patch.object(backend, "restore_sonarr_show", new_callable=AsyncMock) as restore:
            await backend.unkeep_show(356)
        restore.assert_awaited_once_with(
            original, remove_exclusion=False, allow_single_root=False,
        )
        self.save.assert_called_once_with({"999": self.other})

    async def test_unkeep_rejects_block_decision(self):
        self.history["356"]["action"] = "block"
        await self.assert_unkeep_error(404)
        self.open_client.assert_not_called()


if __name__ == "__main__":
    unittest.main()
