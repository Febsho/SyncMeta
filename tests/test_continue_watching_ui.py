import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import web
from src.config import AppConfig, SyncPair
from src.cross_sync import CrossSyncService
from src.profile_store import ProfileStore
from src.providers import TraktAdapter, SimklAdapter, MdbListAdapter


class ContinueWatchingTests(unittest.TestCase):
    def test_account_resume_can_be_saved_but_collection_cannot(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ProfileStore(Path(tmp)/'profiles.json')
            pid = store.create_profile('secret',{}, {})['profile_id']
            with patch.object(web,'_profile_store',store), patch.object(web,'_current_profile_id',return_value=pid):
                client=web.app.test_client()
                pair={'source':'trakt','target':'simkl','categories':['resume','watchlist']}
                response=client.post('/api/profile/pairs/save',json={'scope':'account','pairs':[pair]})
                self.assertEqual(response.status_code,200,response.json)
                stored=store.get_private_profile_by_id(pid)['options']['sync_pairs'][0]
                self.assertEqual(set(stored['categories']),{'resume','watchlist'})
                pair['categories']=['collection']
                response=client.post('/api/profile/pairs/save',json={'scope':'account','pairs':[pair]})
                self.assertEqual(response.status_code,400)
    def test_anilist_has_no_paused_playback_capability(self):
        from src.providers import ADAPTER_TYPES
        for key in ('trakt','simkl','pmdb','mdblist'):
            self.assertIn('resume',ADAPTER_TYPES[key].reads)
            self.assertIn('resume',ADAPTER_TYPES[key].writes)
            self.assertIn('watchlist',ADAPTER_TYPES[key].reads)
            self.assertIn('watchlist',ADAPTER_TYPES[key].writes)
        self.assertNotIn('resume',ADAPTER_TYPES['anilist'].reads)
        self.assertNotIn('resume',ADAPTER_TYPES['anilist'].writes)
    def test_retired_account_collection_is_not_silently_converted_to_progress(self):
        config=AppConfig()
        config.sync.sync_pairs=[
            {'pair_id':'old','source':'trakt','target':'simkl','categories':['collection']},
            {'pair_id':'mixed','source':'trakt','target':'simkl','categories':['history','collection','resume']},
            {'pair_id':'list','source':'trakt','target':'pmdb','categories':['collection'],'source_lists':['list:me/faves'],'target_list':'list:123'},
        ]
        pairs={pair.pair_id:pair for pair in web._sync_pairs_from_config(config)}
        self.assertNotIn('old',pairs)
        self.assertEqual(set(pairs['mixed'].categories),{'history','resume'})
        self.assertEqual(pairs['list'].categories,['collection'])
    def test_resume_position_round_trips_without_creating_watchlist_entries(self):
        item={'media_type':'movie','tmdb_id':'42','ids':{'tmdb':42},'position_ms':35000,'runtime_ms':100000}
        for source_type in (TraktAdapter,SimklAdapter,MdbListAdapter):
            for target_type in (TraktAdapter,SimklAdapter,MdbListAdapter):
                if source_type is target_type:continue
                source_client=Mock();source_client.get_playback_progress.return_value=[item]
                target_client=Mock();positions=[];target_client.get_playback_progress.side_effect=lambda:list(positions)
                def save(row):
                    positions[:]=[row];return True
                target_client.save_playback_progress.side_effect=save
                source,target=source_type(source_client),target_type(target_client)
                pair=SyncPair.from_dict({'source':source.key,'target':target.key,'categories':['resume']})
                service=CrossSyncService({source.key:source,target.key:target})
                first=service.run_pair(pair)
                self.assertEqual(first.added,1,first.to_dict())
                self.assertEqual(positions[0]['position_ms'],35000)
                self.assertEqual(service.run_pair(pair).added,0)
                target_client.add_to_watchlist.assert_not_called()
                target_client.add_to_history.assert_not_called()
    def test_direct_anilist_navigation_resolves_hosted_and_manual_ids(self):
        from urllib.parse import parse_qs,urlparse
        with patch.object(web,'_current_private_profile',return_value=None), patch.dict(os.environ,{'ANILIST_CLIENT_ID':'','ANILIST_CLIENT_SECRET':''}):
            client=web.app.test_client()
            self.assertEqual(client.get('/api/anilist/auth/open').status_code,400)
            response=client.get('/api/anilist/auth/open?client_id=123')
            self.assertEqual(response.status_code,302)
            query=parse_qs(urlparse(response.location).query)
            self.assertEqual(query['client_id'],['123'])
            self.assertEqual(query['response_type'],['token'])
            with patch.dict(os.environ,{'ANILIST_CLIENT_ID':'hosted'}):
                response=client.get('/api/anilist/auth/open?client_id=ignored')
                self.assertEqual(parse_qs(urlparse(response.location).query)['client_id'],['hosted'])
