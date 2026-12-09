import os
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

with patch.dict(os.environ, {
    'SONARR_URL': 'http://sonarr.test',
    'SONARR_API_KEY': 'test-key',
    'SONARR_KEY': 'test-key',
    'SONARR_ROOT_FOLDER': '/stale',
    'SONARR_QUALITY_ID': '7',
}):
    import backend


class FakeResponse:
    def __init__(self, status_code, data=None, text=''):
        self.status_code = status_code
        self.data = data
        self.text = text

    def json(self):
        return self.data


class FakeAsyncClient:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def request(self, method, url, **kwargs):
        path = urlsplit(url).path
        self.calls.append((method, path, kwargs))
        route = (method, path)
        if route not in self.routes:
            raise AssertionError(f'Unexpected request {method} {path}')
        return self.routes[route]

    async def get(self, url, **kwargs):
        return await self.request('GET', url, **kwargs)

    async def post(self, url, **kwargs):
        return await self.request('POST', url, **kwargs)

    async def delete(self, url, **kwargs):
        return await self.request('DELETE', url, **kwargs)

    @property
    def mutations(self):
        return [call for call in self.calls if call[0] != 'GET']


class ShowRestoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.decision = {'action': 'block', 'tvdbId': '123', 'title': 'Matched series'}
        self.decisions = {'356': self.decision, '999': {'action': 'keep'}}
        self.routes = {
            ('GET', '/api/v3/series'): FakeResponse(200, [
                {'id': 356, 'tvdbId': 456, 'title': 'Other series'},
            ]),
            ('GET', '/api/v3/series/lookup'): FakeResponse(200, [
                {'tvdbId': 456, 'title': 'Other series'},
                {'tvdbId': 123, 'title': 'Matched series'},
            ]),
            ('GET', '/api/v3/rootfolder'): FakeResponse(200, [{'path': '/tv'}]),
            ('GET', '/api/v3/qualityprofile'): FakeResponse(200, [{'id': 7}]),
            ('GET', '/api/v3/importlistexclusion'): FakeResponse(200, [
                {'id': 8, 'tvdbId': 456}, {'id': 9, 'tvdbId': 123},
            ]),
            ('POST', '/api/v3/series'): FakeResponse(201),
            ('DELETE', '/api/v3/importlistexclusion/9'): FakeResponse(204),
        }
        self.client = FakeAsyncClient(self.routes)
        self.enterContext(patch.multiple(
            backend, SONARR_URL='http://sonarr.test', SONARR_KEY='test-key',
            SONARR_ROOT_FOLDER='/stale', SONARR_QUALITY_ID='7',
        ))
        self.enterContext(patch.object(backend.httpx, 'AsyncClient', return_value=self.client))
        self.enterContext(patch.object(backend, 'load_show_decisions', return_value=self.decisions))
        self.save = self.enterContext(patch.object(backend, 'save_show_decisions'))

    async def test_legacy_restore_with_stale_config_and_one_root(self):
        result = await backend.unblock_show(356)
        self.assertEqual(result['title'], 'Matched series')
        lookup = next(call for call in self.client.calls if call[1].endswith('/lookup'))
        self.assertEqual(lookup[2]['params'], {'term': 'tvdb:123'})
        post, delete = self.client.mutations
        self.assertEqual(post[:2], ('POST', '/api/v3/series'))
        self.assertEqual(delete[:2], ('DELETE', '/api/v3/importlistexclusion/9'))
        payload = post[2]['json']
        self.assertEqual(payload['title'], 'Matched series')
        self.assertEqual(payload['tvdbId'], 123)
        self.assertEqual(payload['rootFolderPath'], '/tv')
        self.assertEqual(payload['qualityProfileId'], 7)
        self.assertFalse(payload['addOptions']['searchForMissingEpisodes'])
        self.save.assert_called_once_with({'999': {'action': 'keep'}})

    async def test_restore_prefers_valid_original_settings(self):
        self.decision.update(rootFolderPath='/original', qualityProfileId=12)
        self.routes['GET', '/api/v3/rootfolder'] = FakeResponse(200, [
            {'path': '/tv'}, {'path': '/original'},
        ])
        self.routes['GET', '/api/v3/qualityprofile'] = FakeResponse(200, [{'id': 7}, {'id': 12}])
        with patch.object(backend, 'SONARR_ROOT_FOLDER', '/tv'):
            await backend.unblock_show(356)
        payload = self.client.mutations[0][2]['json']
        self.assertEqual(payload['rootFolderPath'], '/original')
        self.assertEqual(payload['qualityProfileId'], 12)

    async def test_stale_original_settings_fall_back_to_valid_config(self):
        self.decision.update(rootFolderPath='/retired', qualityProfileId=12)
        self.routes['GET', '/api/v3/rootfolder'] = FakeResponse(200, [
            {'path': '/tv'}, {'path': '/other'},
        ])
        with patch.object(backend, 'SONARR_ROOT_FOLDER', '/tv'):
            await backend.unblock_show(356)
        payload = self.client.mutations[0][2]['json']
        self.assertEqual(payload['rootFolderPath'], '/tv')
        self.assertEqual(payload['qualityProfileId'], 7)

    async def test_unusable_root_preserves_exclusion_and_history(self):
        for roots in ([], [{'path': '/tv'}, {'path': '/other'}]):
            with self.subTest(roots=roots):
                self.routes['GET', '/api/v3/rootfolder'] = FakeResponse(200, roots)
                with self.assertRaises(backend.HTTPException) as error:
                    await backend.unblock_show(356)
                self.assertEqual(error.exception.status_code, 409)
                self.assertIn('root folder', error.exception.detail)
                self.assertEqual(self.client.mutations, [])
                self.save.assert_not_called()
                self.assertEqual(self.decisions['356']['action'], 'block')

    async def test_invalid_quality_preserves_exclusion_and_history(self):
        self.routes['GET', '/api/v3/qualityprofile'] = FakeResponse(200, [{'id': 10}])
        with self.assertRaises(backend.HTTPException) as error:
            await backend.unblock_show(356)
        self.assertEqual(error.exception.status_code, 409)
        self.assertIn('quality profile', error.exception.detail)
        self.assertEqual(self.client.mutations, [])
        self.save.assert_not_called()

    async def test_wrong_tvdb_match_causes_no_mutation(self):
        self.routes['GET', '/api/v3/series/lookup'] = FakeResponse(200, [
            {'tvdbId': 456, 'title': 'Other series'},
        ])
        with self.assertRaises(backend.HTTPException) as error:
            await backend.unblock_show(356)
        self.assertEqual(error.exception.status_code, 404)
        self.assertEqual(self.client.mutations, [])
        self.save.assert_not_called()

    async def test_failed_add_preserves_exclusion_and_history(self):
        self.routes['POST', '/api/v3/series'] = FakeResponse(400, text='Invalid series')
        with self.assertRaises(backend.HTTPException) as error:
            await backend.unblock_show(356)
        self.assertEqual(error.exception.status_code, 400)
        self.assertEqual([call[0] for call in self.client.mutations], ['POST'])
        self.save.assert_not_called()

    async def test_retry_after_exclusion_failure_does_not_add_again(self):
        self.routes['DELETE', '/api/v3/importlistexclusion/9'] = FakeResponse(500)
        with self.assertRaises(backend.HTTPException):
            await backend.unblock_show(356)
        self.save.assert_not_called()
        self.routes['GET', '/api/v3/series'] = FakeResponse(200, [
            {'id': 812, 'tvdbId': 123, 'title': 'Matched series'},
        ])
        self.routes['DELETE', '/api/v3/importlistexclusion/9'] = FakeResponse(204)
        await backend.unblock_show(356)
        self.assertEqual([call[0] for call in self.client.mutations], ['POST', 'DELETE', 'DELETE'])
        self.save.assert_called_once_with({'999': {'action': 'keep'}})

    async def test_block_records_original_settings_before_delete(self):
        self.routes['GET', '/api/v3/series/356'] = FakeResponse(200, {
            'title': 'Matched series', 'tvdbId': 123,
            'rootFolderPath': '/original', 'qualityProfileId': 12,
        })
        self.routes['DELETE', '/api/v3/series/356'] = FakeResponse(204)
        begin = self.enterContext(patch.object(backend, 'journal_begin'))
        self.enterContext(patch.object(backend, 'journal_entry', return_value=None))
        self.enterContext(patch.object(backend, 'journal_phase'))
        original_request = self.client.request

        async def request(method, url, **kwargs):
            if method == 'DELETE':
                begin.assert_called_once()
                recovery = begin.call_args.args[-1]
                self.assertEqual(recovery['rootFolderPath'], '/original')
                self.assertEqual(recovery['qualityProfileId'], 12)
            return await original_request(method, url, **kwargs)

        with patch.object(self.client, 'request', side_effect=request):
            await backend.block_show(356)
        saved = self.save.call_args.args[0]['356']
        self.assertEqual(saved['rootFolderPath'], '/original')
        self.assertEqual(saved['qualityProfileId'], 12)
        self.assertEqual(saved['tvdbId'], 123)

    async def test_history_keeps_both_item_ids(self):
        self.decisions.clear()
        self.decisions['356'] = {
            **self.decision, 'timestamp': '2026-08-20T18:36:49', 'year': 2021,
        }
        result = await backend.get_show_history()
        item, = result['history']
        self.assertEqual(item['movieId'], 356)
        self.assertEqual(item['showId'], 356)
        self.assertEqual(item['title'], 'Matched series')


if __name__ == '__main__':
    unittest.main()
