"""List discovery/provisioning must preserve selection, ownership and retry safety."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.config import SyncPair
from src.list_sync import provision_lists
from src.profile_store import ProfileStore
from src.providers import ProviderAdapter


class ListsAdapter(ProviderAdapter):
    supports_target_lists = True
    def __init__(self, key, rows=None):
        self.key = key
        self.rows = rows or [{'media_type': 'movie', 'tmdb_id': '1'}]
        self.created = []
        self.complete = True
        self.fail = set()
    def list_sources(self):
        return [{'key': f'list:{i}', 'label': f'List {i}', 'category': 'watchlist', 'kind': 'list', 'static': True} for i in (1, 2)] + [{'key': 'watchlist', 'kind': 'status'}]
    def target_lists(self):
        return self.list_sources()[:2]
    def fetch(self, category, keys):
        if keys[0] in self.fail:
            raise RuntimeError('List unavailable')
        return self.rows
    def last_read_complete(self):
        return self.complete
    def create_target_list(self, name, visibility, **kwargs):
        row = {'key': f'list:{100 + len(self.created)}', 'label': name}
        self.created.append((name, visibility, kwargs))
        return row


class ListBatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = ProfileStore(Path(self.tmp.name) / 'profiles.json')
        self.pid = self.store.create_profile('batch-tests', {}, {})['profile_id']
        self.source = ListsAdapter('mdblist')
        self.target = ListsAdapter('pmdb')
        self.adapters = {'mdblist': self.source, 'pmdb': self.target}
    def connect(self, **kwargs):
        return provision_lists(self.store, self.pid, self.adapters,
                               [{'provider': 'mdblist', 'id': 'list:1'}, {'provider': 'mdblist', 'id': 'list:2'}],
                               destination='pmdb', **kwargs)
    def pairs(self):
        return self.store.get_private_profile_by_id(self.pid)['options']['sync_pairs']
    def test_many_lists_create_independent_private_destinations_and_retry_reuses(self):
        self.assertTrue(all(row['status'] == 'connected' for row in self.connect()))
        self.assertEqual(len(self.pairs()), 2)
        self.assertEqual([row[1] for row in self.target.created], ['private', 'private'])
        self.assertTrue(all(row['routes'][0]['status'] == 'existing' for row in self.connect()))
        self.assertEqual(len(self.target.created), 2)
        restored = ProfileStore(Path(self.tmp.name) / 'profiles.json')
        self.assertEqual(len(restored.get_private_profile_by_id(self.pid)['options']['list_sync_routes']), 2)
    def test_failed_selection_preserves_success_and_retry_only_creates_missing(self):
        self.source.fail = {'list:2'}
        result = self.connect()
        self.assertEqual([row['status'] for row in result], ['connected', 'error'])
        self.source.fail.clear()
        self.connect()
        self.assertEqual(len(self.target.created), 2)
    def test_incomplete_read_creates_nothing(self):
        self.source.complete = False
        self.assertTrue(all(row['status'] == 'error' for row in self.connect()))
        self.assertEqual(self.target.created, [])
    def test_reject_native_status_before_creating_anything(self):
        with self.assertRaises(ValueError):
            provision_lists(self.store, self.pid, self.adapters, [{'provider': 'mdblist', 'id': 'watchlist'}], destination='pmdb')
        self.assertEqual(self.target.created, [])
    def test_public_visibility_and_saved_privacy_preserved_on_retry(self):
        self.connect(visibility='public')
        self.assertTrue(all(row[1] == 'public' for row in self.target.created))
        self.assertTrue(all(row['status'] == 'error' for row in self.connect(visibility='private')))
        self.assertEqual(len(self.target.created), 2)
    def test_two_way_requires_owned_writable_source(self):
        self.source.target_lists = lambda: []
        self.assertTrue(all(row['status'] == 'error' for row in self.connect(mode='two_way')))
        self.assertEqual(self.target.created, [])
    def test_existing_destination_requires_single_source(self):
        with self.assertRaises(ValueError):
            self.connect(target_list='list:1')
    def test_simkl_mixed_lists_infer_and_split_media_types(self):
        self.source.rows = [{'media_type': 'movie', 'tmdb_id': '1'}, {'media_type': 'tv', 'tmdb_id': '2'}, {'media_type': 'tv', 'mal_id': 3}]
        simkl = ListsAdapter('simkl')
        self.adapters['simkl'] = simkl
        with patch('src.cross_sync.CrossSyncService._enrich_identity', side_effect=lambda row, provider: row):
            result = provision_lists(self.store, self.pid, self.adapters, [{'provider': 'mdblist', 'id': 'list:1'}], destination='simkl')
        self.assertEqual(result[0]['status'], 'connected')
        self.assertEqual({row[2]['media_type'] for row in simkl.created}, {'movies', 'tv', 'anime'})
        self.assertEqual({pair['list_media_type'] for pair in self.pairs()}, {'movies', 'tv', 'anime'})
        self.assertTrue(all(pair['interval_seconds'] >= 86400 for pair in self.pairs()))
    def test_native_pair_preserved_by_list_provisioning(self):
        native = SyncPair.from_dict({'pair_id': 'native', 'source': 'trakt', 'target': 'pmdb', 'categories': ['history']}).to_dict()
        self.store.update_sync_pairs(self.pid, [native])
        self.connect()
        self.assertIn('native', [pair['pair_id'] for pair in self.pairs()])
    def test_search_excludes_native_and_merges_remote_without_duplicates(self):
        import web
        self.source.search_lists = lambda query: [{'key': 'list:3', 'label': query, 'kind': 'list'}, {'key': 'list:1', 'label': 'duplicate', 'kind': 'list'}]
        with patch.object(web, '_current_profile_id', return_value=self.pid), patch.object(web, '_profile_store', self.store), patch.object(web, '_build_provider_adapters', return_value=self.adapters):
            response = web.app.test_client().post('/api/profile/list-sync/search', json={'provider': 'mdblist', 'query': 'List'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual({row['id'] for row in response.json['results']}, {'list:1', 'list:2', 'list:3'})
    def test_connect_endpoint_reports_partial_results(self):
        import web
        self.source.fail = {'list:2'}
        with patch.object(web, '_current_profile_id', return_value=self.pid), patch.object(web, '_profile_store', self.store), patch.object(web, '_build_provider_adapters', return_value=self.adapters):
            response = web.app.test_client().post('/api/profile/list-sync/connect', json={'sources': [{'provider': 'mdblist', 'id': 'list:1'}, {'provider': 'mdblist', 'id': 'list:2'}], 'destination_provider': 'pmdb'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual((response.json['connected'], response.json['failed']), (1, 1))

    def test_media_filter_is_enforced_during_actual_sync(self):
        from tests.test_cross_sync import FakeAdapter, _movie
        from src.cross_sync import CrossSyncService
        source = FakeAdapter('mdblist', {'watchlist': [_movie('1'), {'media_type': 'tv', 'tmdb_id': '2'}]})
        target = FakeAdapter('simkl')
        pair = SyncPair.from_dict({'source': 'mdblist', 'target': 'simkl', 'categories': ['watchlist'], 'list_media_type': 'movies'})
        result = CrossSyncService({'mdblist': source, 'simkl': target}).run_pair(pair)
        self.assertEqual(result.added, 1)
        self.assertEqual(target.added[0][1][0]['tmdb_id'], '1')

    def test_mdblist_mixed_metadata_and_current_search_endpoint(self):
        from unittest.mock import Mock
        from src.mdblist_client import MdbListClient
        from src.config import MdbListConfig
        client = MdbListClient(MdbListConfig(api_key='test'))
        response = Mock()
        response.json.return_value = [{'id': 10, 'name': 'Mixed movies and shows', 'mediatype': 'mixed'}]
        with patch.object(client, '_get', return_value=response) as get:
            rows = client.search_public_lists('Mixed')
        self.assertEqual(rows[0]['id'], 10)
        get.assert_called_once_with('/lists/search', {'query': 'Mixed'})

    def test_mdblist_failed_list_marks_partial_read_without_losing_good_rows(self):
        from tests.test_cross_sync import MdbListProviderTests, _movie
        helpers = MdbListProviderTests()
        client = helpers.FakeMdbClient({10: [_movie('1')], 11: [_movie('2')]}, failing=(10,))
        adapter = helpers._adapter(client=client, selected_lists=[{'id': 10}, {'id': 11}])
        self.assertEqual([row['tmdb_id'] for row in adapter.fetch('watchlist', ['list:10','list:11'])], ['2'])
        self.assertFalse(adapter.last_read_complete())

    def test_trakt_fresh_creation_does_not_reuse_public_list(self):
        from src.config import TraktConfig
        from src.trakt_client import TraktClient
        client = TraktClient(TraktConfig(client_id='test', access_token='test'))
        with patch.object(client, 'get_personal_lists_metadata', side_effect=AssertionError('Must create a fresh destination')), patch.object(client, '_post', return_value={'name':'Selected list','ids':{'slug':'new-list'}}) as post:
            result = client.get_or_create_personal_list('Selected list', privacy='private', fresh=True)
        self.assertEqual(result['slug'], 'new-list')
        self.assertEqual(post.call_args.args[1]['privacy'], 'private')

    def test_automatic_routes_receive_due_schedule(self):
        self.connect(auto_sync=True)
        profile = self.store.get_private_profile_by_id(self.pid)
        self.assertEqual(set(profile['pair_sync_schedule']), {pair['pair_id'] for pair in self.pairs()})
        self.assertTrue(all(row['next_sync_at'] for row in profile['pair_sync_schedule'].values()))

    def test_trakt_custom_lists_read_every_page(self):
        from src.config import TraktConfig
        from src.trakt_client import TraktClient
        client = TraktClient(TraktConfig(client_id='test', access_token='test'))
        row = {'type': 'movie', 'movie': {'title':'Movie','ids':{'tmdb':1}}}
        with patch.object(client, '_get', side_effect=[[row] * 100, [row]]) as get:
            self.assertEqual(len(client.get_list_items('owner','my-list')), 101)
        self.assertEqual([call.kwargs['params']['page'] for call in get.call_args_list], [1,2])

    def test_saving_account_routes_preserves_hidden_legacy_list_config(self):
        import web
        legacy = SyncPair.from_dict({'pair_id':'legacy-list', 'source':'mdblist', 'target':'trakt', 'categories':['watchlist'], 'source_lists':['list:1']}).to_dict()
        self.store.update_sync_pairs(self.pid, [legacy])
        with patch.object(web, '_current_profile_id', return_value=self.pid), patch.object(web, '_profile_store', self.store):
            response = web.app.test_client().post('/api/profile/pairs/save', json={'scope':'account','pairs':[]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.pairs()[0]['pair_id'], 'legacy-list')
