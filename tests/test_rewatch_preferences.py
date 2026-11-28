"""Regressions for destination preferences and repeat-safe history imports."""
import unittest
from unittest.mock import Mock, patch

from src.anilist_client import AniListClient
from src.anilist_progress import plan_repeat_counts
from src.config import AniListConfig
from src.profile_store import normalize_profile_options
from src.providers import enrich_identity
from src.sync.history import plan_history, REASON_REWATCH_DISABLED
from src.sync.models import RouteBaseline, ItemState


def episode(stamp, episode=1, **extra):
    return dict(title='Anime', media_type='tv', tmdb_id='100',
                ids={'tmdb': '100'}, season=1, episode=episode,
                watched_at=stamp, **extra)


def entry(episode_number=1, repeat=0):
    return episode('2024-01-01T20:00:00Z', episode_number,
                   anilist_id=10, anilist_repeat=repeat, anilist_episode_count=2,
                   anilist_status='COMPLETED', anilist_derived=True)


class RewatchPreferenceTests(unittest.TestCase):
    def test_preferences_are_opt_in_and_unknown_services_are_ignored(self):
        opts = normalize_profile_options({'sync_rewatches': {'trakt': True, 'pmdb': 'false', 'simkl': True}})
        self.assertEqual(opts['sync_rewatches'], {'trakt': True, 'pmdb': False, 'anilist': False, 'mdblist': False})
        self.assertFalse(any(normalize_profile_options({})['sync_rewatches'].values()))
        self.assertFalse(any(normalize_profile_options({'sync_rewatches': []})['sync_rewatches'].values()))

    def test_off_imports_first_viewing_but_not_second(self):
        result = plan_history(route_id='r', source_rows=[episode('2024-01-01T20:00:00Z'), episode('2024-02-01T20:00:00Z')],
                              destination_rows=[], baseline=RouteBaseline('r','history'),
                              target_records_plays=True, sync_rewatches=False)
        self.assertEqual(len(result.plan.additions), 1)
        self.assertEqual(result.plan.skipped[0].reason, REASON_REWATCH_DISABLED)

    def test_truncated_live_history_does_not_reimport_older_baseline_play(self):
        old = episode('2024-01-01T20:00:00Z')
        recent = episode('2024-02-01T20:00:00Z')
        baseline = RouteBaseline('r', 'history')
        baseline.items['tv:tmdb:100:s1e1'] = ItemState(plays=(old['watched_at'], recent['watched_at']))
        for _ in range(3):
            result = plan_history(route_id='r', source_rows=[old,recent], destination_rows=[recent],
                                  baseline=baseline,target_records_plays=True)
            self.assertEqual(len(result.plan.additions),0)

    def test_anime_offset_is_not_applied_again_on_another_route(self):
        mapping={'themoviedb_id':{'tv':100}, 'season':{'tmdb':1}, 'episode_offset':{'tmdb':12}}
        with patch('src.fribb_client.lookup_by_anilist',return_value=mapping):
            source=episode('2024-01-01T20:00:00Z', anilist_id=10, is_anime=True)
            first=enrich_identity(source)
            second=enrich_identity(first)
        self.assertEqual(first['episode'],13)
        self.assertEqual(second['episode'],13)
        self.assertTrue(second['_syncmeta_tmdb_coordinates'])


class AniListRepeatTests(unittest.TestCase):
    def history(self):
        return [episode(stamp, number) for number in (1,2) for stamp in ('2024-01-01T20:00:00Z','2024-02-01T20:00:00Z')]

    def test_complete_second_pass_sets_absolute_count(self):
        updates=plan_repeat_counts(self.history(),[entry(1),entry(2)])
        self.assertEqual([r['_syncmeta_repeat_count'] for r in updates],[1])
        self.assertEqual(plan_repeat_counts(self.history(),[entry(1,1),entry(2,1)]),[])

    def test_incomplete_rewatch_does_not_increment(self):
        self.assertEqual(plan_repeat_counts(self.history()[:-1],[entry(1),entry(2)]),[])

    def test_repeated_copies_and_rounded_dates_are_not_rewatches(self):
        history=[episode('2024-01-01T20:00:00Z',n) for n in (1,2)]
        history += [episode('2024-01-01T20:00:10Z',n) for n in (1,2)]
        self.assertEqual(plan_repeat_counts(history,[entry(1),entry(2)]),[])

    def test_derived_history_cannot_create_repeat_counts(self):
        rows=[{**r,'anilist_derived':True} for r in self.history()]
        self.assertEqual(plan_repeat_counts(rows,[entry(1),entry(2)]),[])

    def test_planner_respects_anilist_destination_preference(self):
        for enabled, expected in ((False,0),(True,1)):
            plan=plan_history(route_id='r',source_rows=self.history(),destination_rows=[entry(1),entry(2)],
                              baseline=RouteBaseline('r','history'),target_records_plays=False,
                              destination_provider='anilist',sync_rewatches=enabled)
            repeats=[a for a in plan.plan.additions if '_syncmeta_repeat_count' in a.item]
            self.assertEqual(len(repeats),expected)

    def test_client_sends_absolute_repeat_and_preserves_status(self):
        client=AniListClient(AniListConfig(username='test',access_token='token'))
        client.list_entries_for_progress=Mock(return_value=[entry(1)])
        client.save_entry=Mock(return_value={'id':10})
        result=client.apply_history_progress([{**entry(), '_syncmeta_repeat_count':2}])
        client.save_entry.assert_called_once_with(10,'COMPLETED',repeat=2)
        self.assertEqual(result['added'],1)

    def test_client_does_not_reduce_manual_repeat_count(self):
        client=AniListClient(AniListConfig(username='test',access_token='token'))
        client.list_entries_for_progress=Mock(return_value=[entry(1,3)])
        client.save_entry=Mock()
        client.apply_history_progress([{**entry(), '_syncmeta_repeat_count':2}])
        client.save_entry.assert_not_called()


class HistoryFailureSafetyTests(unittest.TestCase):
    def test_failed_planning_never_falls_back_to_unledgered_history_writes(self):
        from tests.test_cross_sync import FakeAdapter
        from src.config import SyncPair
        from src.cross_sync import CrossSyncService
        for mode in ('one_way', 'two_way'):
            with self.subTest(mode=mode):
                source=FakeAdapter('trakt',{'history':[episode('2024-01-01T20:00:00Z')]},reads=('history',),writes=('history',))
                target=FakeAdapter('pmdb',{},reads=('history',),writes=('history',))
                service=CrossSyncService({'trakt':source,'pmdb':target})
                pair=SyncPair(pair_id='r',source='trakt',target='pmdb',categories=['history'],mode=mode)
                with patch('src.cross_sync.plan_history',side_effect=RuntimeError('ledger failure')):
                    result=service.run_pair(pair)
                self.assertGreater(result.error_count,0)
                self.assertEqual(source.added,[])
                self.assertEqual(target.added,[])


class MDBListPlayTests(unittest.TestCase):
    def test_current_play_feed_keeps_parent_identity_episode_coordinates_and_event_ids(self):
        from src.mdblist_client import MdbListClient
        payload={'episodes':[{'play_id':7,'watched_at':'2024-01-01T20:00:00Z',
                   'episode':{'season':2,'number':3,'ids':{'tmdb':999},
                              'show':{'title':'Anime','ids':{'tmdb':100}}}},
                  {'play_id':8,'watched_at':'2024-02-01T20:00:00Z',
                   'episode':{'season':2,'number':3,'ids':{'tmdb':999},
                              'show':{'title':'Anime','ids':{'tmdb':100}}}}]}
        rows=MdbListClient._from_sync_payload(payload,'history')
        self.assertEqual(len(rows),2)
        self.assertEqual([r['tmdb_id'] for r in rows],['100','100'])
        self.assertEqual([r['_syncmeta_event_id'] for r in rows],['mdblist:7','mdblist:8'])
        plan=plan_history(route_id='r',source_rows=rows,destination_rows=rows,
                          baseline=RouteBaseline('r','history'),target_records_plays=True)
        self.assertFalse(plan.plan.additions)

    def test_history_reader_requests_all_plays_and_follows_cursor(self):
        from src.mdblist_client import MdbListClient
        from src.config import MdbListConfig
        client=MdbListClient(MdbListConfig(api_key='test'))
        first=Mock(headers={});first.json.return_value={'movies':[{'play_id':1,'watched_at':'2024-01-01T20:00:00Z','movie':{'ids':{'tmdb':100}}}], 'pagination':{'next_cursor':'next'}}
        second=Mock(headers={});second.json.return_value={'movies':[], 'pagination':{'next_cursor':None}}
        client._get=Mock(side_effect=[first,second])
        rows=client.get_sync_items('history')
        self.assertEqual(len(rows),1)
        self.assertEqual(client._get.call_args_list[0].args[1]['plays'],'all')
        self.assertEqual(client._get.call_args_list[1].args[1]['cursor'],'next')
        self.assertEqual(client._get.call_args_list[1].args[1]['plays'],'all')

    def test_backdated_history_only_write_is_confirmed(self):
        from src.mdblist_client import MdbListClient
        result=MdbListClient._write_totals({'updated':{'movies':0},'history_only':{'movies':1}},'added',1)
        self.assertEqual(result['added'],1)


class TraktHistoryCompatibilityTests(unittest.TestCase):
    def test_watched_snapshots_include_second_page_and_explicit_progress(self):
        from src.trakt_client import TraktClient
        from src.config import TraktConfig
        client=TraktClient(TraktConfig())
        client._get=Mock(side_effect=[[{'show':{'ids':{'tmdb':n}}} for n in range(100)], [{'show':{'ids':{'tmdb':999}}}]])
        rows=client._get_paginated_watched('shows')
        self.assertEqual(len(rows),101)
        self.assertEqual(client._get.call_args_list[1].kwargs['params'], {'page':2,'limit':100,'extended':'progress'})

    def test_stable_history_ids_survive_normalization(self):
        from src.trakt_client import TraktClient
        movie=TraktClient._normalize_movie_history_entry({'id':99,'movie':{'ids':{'tmdb':100}},'watched_at':'2024-01-01T20:00:00Z'})
        self.assertEqual(movie['_syncmeta_event_id'],'trakt:99')

    def test_equidistant_play_does_not_cause_both_source_events_to_be_added(self):
        source=[episode('2024-01-01T20:00:00Z',history_id='a'),episode('2024-01-01T20:10:00Z',history_id='b')]
        result=plan_history(route_id='r',source_rows=source,destination_rows=[episode('2024-01-01T20:05:00Z')],
                            baseline=RouteBaseline('r','history'),target_records_plays=True)
        self.assertEqual(len(result.plan.additions),1)

    def test_event_id_match_cannot_also_satisfy_a_different_rewatch(self):
        source=[episode('2024-01-01T20:00:00Z',history_id='a'),episode('2024-01-01T20:10:00Z',history_id='b')]
        result=plan_history(route_id='r',source_rows=source,destination_rows=[source[0]],
                            baseline=RouteBaseline('r','history'),target_records_plays=True)
        self.assertEqual(len(result.plan.additions),1)
