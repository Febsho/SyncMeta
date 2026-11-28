"""Account/list separation and explicit two-way list destinations."""
import unittest
from unittest.mock import Mock, patch
from src.config import SimklConfig, SyncConfig, AppConfig, SyncPair, MdbListConfig
from src.providers import ADAPTER_TYPES, SimklAdapter, MdbListAdapter, CATEGORY_WATCHLIST
from src.profile_store import normalize_profile_options
from src.simkl_client import SimklClient
from src.cross_sync import CrossSyncService
from tests.test_cross_sync import FakeAdapter


def movie(tmdb=1):
    return {'media_type':'movie','tmdb_id':str(tmdb),'title':f'Movie {tmdb}'}


class ServiceOnlyTests(unittest.TestCase):
    def test_library_is_no_longer_enrolled(self):
        self.assertNotIn('library',ADAPTER_TYPES)

    def test_existing_library_routes_are_disabled_without_deleting_their_definitions(self):
        opts=normalize_profile_options({'sync_pairs':[{'pair_id':'old','source':'simkl','target':'library','categories':['watchlist'],'enabled':True,'auto_sync':True}]})
        self.assertEqual(opts['sync_pairs'][0]['pair_id'],'old')
        self.assertFalse(opts['sync_pairs'][0]['enabled'])
        self.assertFalse(opts['sync_pairs'][0]['auto_sync'])

    def test_two_way_writes_back_to_the_selected_origin_list(self):
        for source_key,source_list,expected in [('trakt','list:me/favorites','list:me/favorites'),('pmdb','list:42','list:42'),('simkl','custom:42','list:42')]:
            with self.subTest(source=source_key):
                source=FakeAdapter(source_key,{'watchlist':[movie(1)]},reads=('watchlist',),writes=('watchlist',))
                target=FakeAdapter('mdblist',{'watchlist':[movie(2)]},reads=('watchlist',),writes=('watchlist',))
                pair=SyncPair(pair_id='lists',source=source_key,target='mdblist',source_lists=[source_list],target_list='list:99',categories=['watchlist'],mode='two_way')
                service=CrossSyncService({source_key:source,'mdblist':target})
                result=service.run_pair(pair)
                self.assertEqual(result.error_count,0)
                self.assertEqual(source.target_lists_used,[expected])
                self.assertEqual(target.target_lists_used,['list:99'])
                source.added.clear();target.added.clear()
                service.run_pair(pair)
                self.assertEqual(source.added,[])
                self.assertEqual(target.added,[])

    def test_mdblist_native_state_never_pulls_curated_selections(self):
        client=Mock();client._config=MdbListConfig(api_key='key')
        client.get_sync_items.return_value=[movie(1)]
        client.get_list_items.return_value=[movie(2)]
        adapter=MdbListAdapter(client,selected_lists=[{'id':42,'name':'Favorites'}])
        result=adapter.fetch('watchlist')
        self.assertEqual([row['tmdb_id'] for row in result],['1'])
        client.get_list_items.assert_not_called()

    def test_mdblist_history_adapter_retains_each_play(self):
        client=Mock();client.get_sync_items.return_value=[dict(movie(1),watched_at='2024-01-01T20:00:00Z'),dict(movie(1),watched_at='2024-03-01T20:00:00Z')]
        result=MdbListAdapter(client).fetch('history')
        self.assertEqual(len(result),2)


class SimklCustomWriteTests(unittest.TestCase):
    def client(self):
        return SimklClient(SimklConfig(client_id='client',access_token='token',auth_version='v2'))

    @patch('src.simkl_client._CUSTOM_LIST_WRITE_LIMITER.wait')
    def test_list_creation_sends_explicit_media_type_and_privacy(self,wait):
        client=self.client();client._post=Mock(return_value={'id':42,'name':'Picks'})
        result=client.create_custom_list('Picks','anime','private')
        self.assertEqual(result['id'],42)
        client._post.assert_called_once_with('/lists',{'name':'Picks','media_type':'anime','privacy':'private'})

    @patch('src.simkl_client._CUSTOM_LIST_WRITE_LIMITER.wait')
    def test_membership_write_does_not_mark_titles_watched(self,wait):
        client=self.client();client._post=Mock(return_value={'added':2,'existing':1,'wrong_type':[],'not_found':[]})
        result=client.change_custom_list_items('42',[movie(),dict(movie(2),is_anime=True)],'add')
        path,payload=client._post.call_args.args
        self.assertEqual(path,'/lists/42/items')
        self.assertEqual(payload['movies'],[{'ids':{'tmdb':'1'}}])
        self.assertEqual(payload['anime'],[{'ids':{'tmdb':'2'}}])
        self.assertNotIn('watched_at',str(payload))
        self.assertEqual(result['added'],3)

    @patch('src.simkl_client._CUSTOM_LIST_WRITE_LIMITER.wait')
    def test_remove_uses_custom_membership_endpoint(self,wait):
        client=self.client();client._post=Mock(return_value={'deleted':1,'not_found':[]})
        result=client.change_custom_list_items('42',[movie()],'remove')
        self.assertEqual(client._post.call_args.args[0],'/lists/42/items/remove')
        self.assertEqual(result['deleted'],1)

    def test_v1_cannot_create_or_write_lists(self):
        client=SimklClient(SimklConfig(client_id='client',access_token='token'))
        client._post=Mock()
        with self.assertRaises(ValueError):client.create_custom_list('Picks','movies')
        with self.assertRaises(ValueError):client.change_custom_list_items('42',[movie()],'add')
        client._post.assert_not_called()

    def test_adapter_filters_auto_foreign_and_unowned_lists(self):
        client=self.client();client.get_custom_lists=Mock(return_value=[
            {'id':1,'name':'Owned','role':'owner','type':'regular'},
            {'id':2,'name':'Auto','role':'owner','type':'auto'},
            {'id':3,'name':'Followed','role':'follower','type':'regular'},
            {'id':4,'name':'Unknown','type':'regular'}])
        adapter=SimklAdapter(client,media_types=['movies'])
        self.assertEqual([row['key'] for row in adapter.target_lists()],['list:1'])
        self.assertEqual(len([row for row in adapter.list_sources() if row['kind']=='list']),4)

    def test_adapter_writes_to_named_list_and_never_native_status(self):
        client=self.client();client.change_custom_list_items=Mock(return_value={'added':1})
        client.add_to_list=Mock();adapter=SimklAdapter(client)
        adapter.add('watchlist',[movie()],'list:42')
        client.change_custom_list_items.assert_called_once_with('42',[movie()],'add')
        client.add_to_list.assert_not_called()

    def test_reverse_source_handle_reads_custom_list(self):
        client=self.client();client.get_custom_list_items=Mock(return_value=[movie()]);client.get_status=Mock()
        result=SimklAdapter(client).fetch('watchlist',['list:42'])
        self.assertEqual(len(result),1)
        client.get_custom_list_items.assert_called_once_with('42')
        client.get_status.assert_not_called()
