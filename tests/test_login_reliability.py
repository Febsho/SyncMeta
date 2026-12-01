"""Exercise login transitions without external account access or provider writes."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests
import web
from src.config import SimklConfig, TraktConfig, AniListConfig
from src.profile_store import ProfileStore, normalize_credentials
from src.simkl_client import SimklClient, SimklApiError
from src.trakt_client import TraktClient
from src.anilist_client import AniListClient
from src.connection_health import check_provider
from src.oauth_credentials import hosted_oauth_status


class LoginReliabilityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = ProfileStore(Path(tmp.name) / 'profiles.json')
        self.pid = self.store.create_profile('login-tests', {}, {})['profile_id']
        self.signed_in = True
        self.now = 1000
        patches = [patch.object(web, '_profile_store', self.store),
                   patch.object(web, '_current_profile_id', side_effect=lambda: self.pid if self.signed_in else None),
                   patch.object(web, '_current_private_profile', side_effect=lambda: self.store.get_private_profile_by_id(self.pid) if self.signed_in else None),
                   patch.dict(os.environ, {f'{p}_CLIENT_{kind}': '' for p in ('SIMKL','SIMKL_V2','ANILIST','TRAKT','MDBLIST') for kind in ('ID','SECRET')}),
                   patch.object(web.time, 'time', side_effect=lambda: self.now)]
        for item in patches:
            item.start(); self.addCleanup(item.stop)
        self.client = web.app.test_client()
    def start_simkl(self):
        with patch.object(SimklClient, 'request_device_authorization', return_value={
            'device_code':'opaque', 'user_code':'ABCD-1234', 'verification_uri_complete':'https://simkl.com/pin?user_code=ABCD-1234',
            'interval':5, 'expires_in':900}):
            response = self.client.post('/api/simkl/device/start', json={'v2_client_id':'id', 'v2_client_secret':'secret'})
        self.assertEqual(response.status_code, 200)
        handle = response.json['device_handle']
        return handle, web._simkl_device_authorizations[handle]
    def poll_simkl(self, handle):
        return self.client.post('/api/simkl/device/check', json={'device_handle':handle})
    def test_simkl_early_polls_never_reach_provider(self):
        handle, state = self.start_simkl()
        with patch.object(state['client'], 'poll_device_authorization') as poll:
            self.assertEqual(self.poll_simkl(handle).json['status'], 'pending')
        poll.assert_not_called()
    def test_simkl_slow_down_increases_interval_and_waits(self):
        handle, state = self.start_simkl()
        self.now += 5
        with patch.object(state['client'], 'poll_device_authorization', return_value={'status':'pending','error':'slow_down'}) as poll:
            self.assertEqual(self.poll_simkl(handle).json['interval'], 10)
            self.now += 6
            self.assertEqual(self.poll_simkl(handle).json['status'], 'pending')
        self.assertEqual(poll.call_count, 1)
    def test_simkl_terminal_errors_remove_flow(self):
        for status in ('failed','expired'):
            handle, state = self.start_simkl(); self.now += 5
            with patch.object(state['client'], 'poll_device_authorization', return_value={'status':status}):
                self.assertEqual(self.poll_simkl(handle).json['status'], status)
            self.assertNotIn(handle, web._simkl_device_authorizations)
    def test_simkl_approved_saves_v2_tokens_and_manual_app(self):
        handle, state = self.start_simkl(); self.now += 5
        state['client']._config.access_token = 'new-token'
        state['client']._config.refresh_token = 'refresh'
        with patch.object(state['client'], 'poll_device_authorization', return_value={'status':'approved'}):
            response = self.poll_simkl(handle)
        self.assertTrue(response.json['saved'])
        self.assertNotIn('access_token', response.json)
        row = self.store.get_private_profile_by_id(self.pid)['credentials']['simkl']
        self.assertEqual((row['auth_version'],row['v2_client_id'],row['v2_client_secret'],row['access_token']), ('v2','id','secret','new-token'))
    def test_simkl_first_setup_returns_unsaved_tokens_instead_of_crashing(self):
        self.signed_in = False
        handle, state = self.start_simkl(); self.now += 5
        state['client']._config.access_token = 'new-token'; state['client']._config.refresh_token = 'refresh'
        with patch.object(state['client'], 'poll_device_authorization', return_value={'status':'approved'}):
            response = self.poll_simkl(handle)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json['saved'])
        self.assertEqual(response.json['access_token'], 'new-token')
    def test_simkl_poll_includes_server_secret_but_public_clients_do_not(self):
        for secret in ('secret',''):
            client = SimklClient(SimklConfig(client_id='id',client_secret=secret))
            with patch.object(client, '_oauth2_post', return_value={'access_token':'a','refresh_token':'r'}) as post:
                client.poll_device_authorization('device')
            self.assertEqual(post.call_args.args[1].get('client_secret',''), secret)
    def test_simkl_v1_hosted_app_does_not_advertise_working_v2_login(self):
        with patch.dict(os.environ, {'SIMKL_CLIENT_ID':'old-id','SIMKL_CLIENT_SECRET':'old-secret'}):
            self.assertFalse(hosted_oauth_status()['simkl'])
    def test_anilist_token_flow_requires_no_secret_and_fills_real_username(self):
        response = self.client.post('/api/anilist/auth/start', json={'client_id':'id','flow':'token'})
        self.assertIn('response_type=token', response.json['authorize_url'])
        with patch.object(AniListClient, 'get_viewer', return_value={'id':42,'name':'ActualAccount'}), patch.object(web, 'anilist_exchange_code_for_token') as exchange:
            response = self.client.post('/api/anilist/auth/check', json={'client_id':'id','access_token':'valid-token'})
        exchange.assert_not_called()
        self.assertTrue(response.json['saved'])
        self.assertEqual(response.json['username'],'ActualAccount')
        row = self.store.get_private_profile_by_id(self.pid)['credentials']['anilist']
        self.assertEqual((row['username'], row['access_token']), ('ActualAccount','valid-token'))
    def test_anilist_invalid_token_does_not_replace_existing_credentials(self):
        self.store.update_anilist_auth(self.pid,'id','','old-token',username='Existing')
        with patch.object(AniListClient, 'get_viewer', side_effect=ValueError('Invalid token')):
            response = self.client.post('/api/anilist/auth/check', json={'client_id':'id','access_token':'bad-token'})
        self.assertEqual(response.status_code,400)
        self.assertEqual(self.store.get_private_profile_by_id(self.pid)['credentials']['anilist']['access_token'],'old-token')
    def test_anilist_hosted_id_alone_is_sufficient_for_token_flow(self):
        with patch.dict(os.environ, {'ANILIST_CLIENT_ID':'hosted'}):
            self.assertTrue(hosted_oauth_status()['anilist'])
            response = self.client.post('/api/anilist/auth/start', json={'flow':'token'})
        self.assertEqual(response.status_code, 200)
    def test_anilist_viewer_rejects_graphql_errors_even_with_http_200(self):
        client = AniListClient(AniListConfig(access_token='bad'))
        response = Mock(); response.json.return_value = {'data':None,'errors':[{'message':'Unauthorized'}]}
        with patch.object(client._session,'post',return_value=response), self.assertRaises(ValueError):
            client.get_viewer()
    def test_trakt_terminal_json_errors_are_not_pending(self):
        for error in ('expired_token','access_denied','invalid_client'):
            with patch.object(TraktClient,'poll_device_token',return_value={'error':error}):
                response = self.client.post('/api/trakt/device/check',json={'client_id':'id','client_secret':'secret','device_code':'code'})
            self.assertEqual(response.json['status'],'failed')
    def test_trakt_slow_down_is_exposed_to_browser(self):
        with patch.object(TraktClient,'poll_device_token',return_value={'error':'slow_down'}):
            response = self.client.post('/api/trakt/device/check',json={'client_id':'id','client_secret':'secret','device_code':'code'})
        self.assertEqual((response.json['status'],response.json['error']), ('pending','slow_down'))
    def test_trakt_http_device_errors_normalize_without_retry(self):
        for code, error in ((400,'authorization_pending'),(410,'expired_token'),(418,'access_denied'),(429,'slow_down')):
            client = TraktClient(TraktConfig(client_id='id',client_secret='secret'))
            response = Mock(status_code=code); response.json.side_effect=ValueError()
            with patch.object(client,'_request',side_effect=requests.HTTPError(response=response)) as request:
                self.assertEqual(client.poll_device_token('code')['error'],error)
            self.assertEqual(request.call_count,1)
    def test_trakt_approval_also_persists_manual_app_credentials(self):
        with patch.object(TraktClient,'poll_device_token',return_value={'access_token':'a','refresh_token':'r'}):
            response = self.client.post('/api/trakt/device/check',json={'client_id':'id','client_secret':'secret','device_code':'code'})
        self.assertTrue(response.json['saved'])
        row=self.store.get_private_profile_by_id(self.pid)['credentials']['trakt']
        self.assertEqual((row['client_id'],row['client_secret']),('id','secret'))
    def test_health_checks_include_refresh_state_and_persist_callbacks(self):
        creds = normalize_credentials({'simkl':{'client_id':'id','access_token':'a','auth_version':'v2','refresh_token':'r'},
                                      'mdblist':{'client_id':'mdb','client_secret':'secret','access_token':'a','refresh_token':'r'}})
        with patch('src.connection_health.SimklClient') as client:
            callback=Mock(); self.assertEqual(check_provider('simkl',creds,simkl_token_callback=callback)['status'],'healthy')
            config=client.call_args.args[0]
            self.assertEqual((config.auth_version,config.refresh_token),('v2','r'))
            self.assertIs(config.token_refreshed_callback, callback)
        with patch('src.connection_health.MdbListClient') as client:
            callback=Mock(); self.assertEqual(check_provider('mdblist',creds,mdblist_token_callback=callback)['status'],'healthy')
            self.assertEqual(client.call_args.args[0].refresh_token,'r')
            self.assertIs(client.call_args.kwargs['token_refreshed_callback'],callback)

    def test_mdblist_public_pkce_redirects_without_secret(self):
        response = self.client.post('/api/mdblist/auth/start', json={'client_id':'id','redirect_uri':'http://localhost/'})
        self.assertEqual(response.status_code,200)
        self.assertIn('code_challenge',response.json['authorize_url'])

    def test_mdblist_callback_rejects_missing_or_wrong_state(self):
        from urllib.parse import urlparse, parse_qs
        for state in ('', 'wrong-state'):
            self.client.post('/api/mdblist/auth/start', json={'client_id':'id','client_secret':'secret','redirect_uri':'http://localhost/'})
            with patch('web.MdbListClient.exchange_code_for_token') as exchange:
                response=self.client.get('/?code=code&state='+state)
            exchange.assert_not_called()
            self.assertIn('invalid authorization state',response.get_data(as_text=True))
