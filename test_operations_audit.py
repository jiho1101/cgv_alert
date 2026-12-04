from datetime import datetime,timezone
import unittest
from unittest.mock import Mock
from operations_audit import summarize, closed_slot_window, fetch_window_runs, RUNS_URL, summarize_priority_observations
class AuditTests(unittest.TestCase):
    def test_missing_duplicate_failed_and_incomplete_window_are_not_normal(self):
        runs=[{'name':'CGV Alert','event':'workflow_dispatch','created_at':at,'conclusion':outcome}
              for at,outcome in [('2026-11-06T02:30:33Z','success'),('2026-11-06T02:30:34Z','failure'),('2026-11-06T02:40:33Z','success')]]
        r=summarize(runs,datetime(2026,11,6,2,45,tzinfo=timezone.utc))
        self.assertEqual(r['missing_creation_slots'],['2026-11-06T02:35:00+00:00'])
        self.assertEqual(r['extra_runs_in_creation_slots'],1)
        self.assertEqual(r['outcomes']['failure'],1)
        self.assertFalse(r['window_has_24_hours'])
        self.assertEqual(r['verdict'],'review_pending')
    def test_24_hours_metadata_never_claims_delivery_success(self):
        r=summarize([],datetime(2026,11,7,3,tzinfo=timezone.utc))
        self.assertTrue(r['window_has_24_hours'])
        self.assertEqual(r['verdict'],'review_pending')
        self.assertFalse(r['five_minute_open_to_discord_proven'])


    def test_old_history_is_excluded_and_cancelled_slots_are_visible(self):
        def row(at,result):
            return {'name':'CGV Alert','event':'workflow_dispatch','created_at':at,'conclusion':result}
        runs=[row('2026-12-03T00:59:59Z','success'),
              row('2026-12-04T00:55:32Z','success'),
              row('2026-12-04T00:56:01Z','cancelled'),
              row('2026-12-04T01:00:32Z','cancelled'),
              row('2026-12-04T01:05:33Z','success'),
              row('2026-12-04T01:10:00Z','success')]
        result=summarize(runs,datetime(2026,12,4,1,12,tzinfo=timezone.utc))
        self.assertEqual(result['window_started_utc'],'2026-12-03T01:10:00+00:00')
        self.assertEqual(result['expected_creation_slots'],288)
        self.assertEqual(result['actual_dispatch_runs'],4)
        self.assertEqual(result['created_slots_without_successful_workflow'],['2026-12-04T01:00:00+00:00'])
        self.assertEqual(result['max_gap_between_successful_workflow_creations_seconds'],601)
        self.assertFalse(result['five_minute_open_to_discord_proven'])

    def test_scoped_page_queries_use_only_the_closed_window(self):
        start,end=closed_slot_window(datetime(2026,12,4,1,12,tzinfo=timezone.utc))
        rows=[{'id':i,'created_at':'2026-12-04T00:30:32Z'} for i in range(105)]
        session=Mock()
        def response(batch,links,total):
            r=Mock(links=links)
            r.json.return_value={'workflow_runs':batch,'total_count':total}
            return r
        a=response(rows[:100],{'next':{'url':'https://api.github.com/next'}},105)
        b=response(rows[100:],{},105)
        session.get.side_effect=[a,b]
        self.assertEqual(fetch_window_runs(session,start,end),rows)
        self.assertEqual(session.get.call_count,2)
        for page,call in enumerate(session.get.call_args_list,1):
            self.assertEqual(call.args,(RUNS_URL,))
            self.assertEqual(call.kwargs['params'],{
                'page':page,'per_page':100,'branch':'main','event':'workflow_dispatch',
                'created':'2026-12-03T01:10:00Z..2026-12-04T01:09:59Z'})

    def test_incomplete_count_cap_and_duplicate_fail_closed(self):
        start,end=closed_slot_window(datetime(2026,12,4,1,12,tzinfo=timezone.utc))
        row={'id':1,'created_at':'2026-12-04T00:30:32Z'}
        for batch,count in (([row],2),([],1000),([row,row],2)):
            with self.subTest(count=count,batch=batch):
                session=Mock()
                session.get.return_value.links={}
                session.get.return_value.json.return_value={'workflow_runs':batch,'total_count':count}
                with self.assertRaises(RuntimeError):
                    fetch_window_runs(session,start,end)

    def test_priority_evidence_distinguishes_cancelled_workflows_from_collection(self):
        now=datetime(2026,12,4,1,20,tzinfo=timezone.utc)
        runs=[{'name':'CGV Alert','event':'workflow_dispatch','created_at':at,'conclusion':outcome}
              for at,outcome in [('2026-12-04T01:00:32Z','success'),
                                 ('2026-12-04T01:05:32Z','cancelled'),
                                 ('2026-12-04T01:10:32Z','cancelled'),
                                 ('2026-12-04T01:15:33Z','success')]]
        self.assertEqual(summarize(runs,now)['max_gap_between_successful_workflow_creations_seconds'],901)
        date='20261218'
        key='0128|'+date
        priority={'priority_range':{'start':date,'end':date}}
        config={'targets':[{'theater_code':'0128','scan_strategy':priority}] * 2}
        def observation(at, **kw):
            return dict({'at':at,'date':date,'http_status':200,'observation_state':'published',
                    'validated_rows':25,'rejected_rows':0},**kw)
        history=[
            observation('2026-12-04T01:00:36Z'),
            observation('2026-12-04T10:06:06+09:00'), # Canceled, but saved its observation.
            observation('2026-12-04T01:12:00Z',http_status=502),
            observation('2026-12-04T01:13:00Z',rejected_rows=1),
            observation('2026-12-04T01:16:08Z'),
            observation('2026-12-04T01:17:08Z',date='20261219'),
            observation('2026-12-04T01:18:08Z',validated_rows=0),
            observation('2026-12-04T01:19:08'),
            observation('invalid'),
            observation('2026-12-04T01:25:00Z'),
        ]
        state={'collection_observations':{'pages':{key:{'history':history}}}}
        runtime={'emergency_fallback':{'state':{
            'last_checked_at':'2026-12-04T01:15:40Z',
            'source_pages':[{'theater_code':'0128','play_date':date,
                             'source':'public_primary','status':200,
                             'structural_valid':True,'rows':25}],
        }}}
        result=summarize_priority_observations(config,state,runtime,now)['pages']
        self.assertEqual(list(result),[key])
        ledger=result[key]['github_primary_ledger']
        self.assertEqual(ledger['validated_sample_count'],3)
        self.assertEqual(ledger['largest_interval_between_retained_validated_observations_seconds'],602)
        self.assertEqual(ledger['latest_validated_observation_utc'],'2026-12-04T01:16:08+00:00')
        self.assertEqual(result[key]['worker_latest_attempt']['recorded_utc'],'2026-12-04T01:15:40+00:00')
        self.assertEqual(result[key]['worker_latest_attempt']['source'],'public_primary')

    def test_no_ledger_or_worker_history_is_not_zero_time_gap(self):
        now=datetime(2026,12,4,1,20,tzinfo=timezone.utc)
        config={'targets':[{'theater_code':'0128','scan_strategy':{
            'priority_range':{'start':'20261218','end':'20261218'}}}]}
        row=summarize_priority_observations(config,{}, {},now)['pages']['0128|20261218']
        self.assertIsNone(row['github_primary_ledger']['largest_interval_between_retained_validated_observations_seconds'])
        self.assertIsNone(row['worker_latest_attempt'])
