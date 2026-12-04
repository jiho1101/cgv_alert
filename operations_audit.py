"""Read-only hourly evidence. Workflow success is not collection success."""
import json, os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import requests

BASE='https://api.github.com/repos/jiho1101/cgv_alert'
ANCHOR=datetime(2026,11,6,2,30,tzinfo=timezone.utc)
RUNS_URL=BASE+'/actions/workflows/cgv-alert.yml/runs'
MAX_RUNS=1000  # GitHub's filtered workflow-runs search ceiling.
SLOTS_PER_DAY=24*60//5


def closed_slot_window(now):
    end=int(now.timestamp()//300)
    start=max(int(ANCHOR.timestamp()//300),end-SLOTS_PER_DAY)
    return tuple(datetime.fromtimestamp(slot*300,timezone.utc) for slot in (start,end))


def fetch_window_runs(session, start, end):
    # Filter on the server: repository-wide history no longer fits the API
    # and a search from the November baseline cannot prove today's coverage.
    if end<=start:
        return []
    created=f"{start:%Y-%m-%dT%H:%M:%SZ}..{end-timedelta(seconds=1):%Y-%m-%dT%H:%M:%SZ}"
    params={'per_page':100,'branch':'main','event':'workflow_dispatch','created':created}
    runs=[]; ids=set(); total=None
    for page in range(1,MAX_RUNS//100+1):
        response=session.get(RUNS_URL,params={**params,'page':page},timeout=15)
        response.raise_for_status()
        payload=response.json()
        count=payload['total_count']
        batch=payload['workflow_runs']
        if type(count) is not int or count<0 or count>=MAX_RUNS or (total is not None and count!=total):
            raise RuntimeError('Audit result count exceeded the API ceiling or changed across pages')
        total=count
        for run in batch:
            run_at=datetime.fromisoformat(run['created_at'].replace('Z','+00:00'))
            if run['id'] in ids or not start<=run_at<end:
                raise RuntimeError('Audit pagination returned a duplicate or an out-of-window run')
            ids.add(run['id'])
        runs.extend(batch)
        if len(runs)==total and not response.links.get('next'):
            return runs
        if len(runs)>=total or not batch or not response.links.get('next'):
            break
    raise RuntimeError('Audit pagination incomplete; no completeness claim')

def summarize(runs, now):
    start_at,end_at=closed_slot_window(now)
    start=int(start_at.timestamp()//300)
    end=int(end_at.timestamp()//300)-1  # Exclude the open slot and its queued run.
    slots={}; outcomes={}; success_slots=set()
    selected=[]; successful=[]
    for r in runs:
        if r.get('name')!='CGV Alert' or r.get('event')!='workflow_dispatch':continue
        at=datetime.fromisoformat(r['created_at'].replace('Z','+00:00'))
        slot=int(at.timestamp()//300)
        if not start<=slot<=end:continue
        slots[slot]=slots.get(slot,0)+1;selected.append(at.timestamp())
        result=r.get('conclusion') or r.get('status');outcomes[result]=outcomes.get(result,0)+1
        if result=='success':
            success_slots.add(slot);successful.append(at.timestamp())
    selected.sort();successful.sort()
    return {'baseline_utc':ANCHOR.isoformat(),'window_started_utc':start_at.isoformat(),'observed_until_utc':end_at.isoformat(),
        'window_has_24_hours':(end-start+1)>=288,'verdict':'review_pending',
        'expected_creation_slots':max(0,end-start+1),'actual_dispatch_runs':len(selected),
        'missing_creation_slots':[datetime.fromtimestamp(s*300,timezone.utc).isoformat() for s in range(start,end+1) if s not in slots],
        'extra_runs_in_creation_slots':sum(max(0,n-1) for n in slots.values()),
        'max_creation_gap_seconds':max([b-a for a,b in zip(selected,selected[1:])],default=None),
        'created_slots_without_successful_workflow':[datetime.fromtimestamp(s*300,timezone.utc).isoformat() for s in sorted(slots.keys()-success_slots)],
        'max_gap_between_successful_workflow_creations_seconds':max([b-a for a,b in zip(successful,successful[1:])],default=None),
        'outcomes':outcomes,'five_minute_open_to_discord_proven':False,
        'limitations':['Creation slots are not exact Cron slots; delayed/manual runs need trace review.',
                      '24-hour window alone does not prove collection, delivery or post-fix stability.']}

def _observed_at(value):
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    return at.astimezone(timezone.utc) if at.tzinfo is not None else None


def summarize_priority_observations(config, state, runtime, now):
    """Read existing evidence only; runner outcomes do not qualify samples."""
    pages = (state.get('collection_observations') or {}).get('pages') or {}
    worker = (runtime.get('emergency_fallback') or {}).get('state') or {}
    latest_worker_at = _observed_at(worker.get('last_checked_at'))
    keys = set()
    for target in config.get('targets', []):
        if target.get('enabled', True) is False:
            continue
        priority = (target.get('scan_strategy') or {}).get('priority_range') or {}
        site, lo, hi = target.get('theater_code'), priority.get('start'), priority.get('end')
        if site and isinstance(lo, str) and isinstance(hi, str):
            keys.update(key for key, page in pages.items()
                        if str(page.get('theater_code')) == str(site)
                        and lo <= str(page.get('date') or '') <= hi)
            # Include a single configured priority day even before observations exist.
            if lo == hi:
                keys.add(f'{site}|{lo}')

    result = {}
    for key in sorted(keys):
        site, date = key.split('|', 1)
        history = pages.get(key, {}).get('history') or []
        samples = {}
        for row in history:
            at = _observed_at(row.get('at'))
            if (at is not None and at <= now and row.get('date') == date
                    and row.get('http_status') == 200
                    and row.get('observation_state') == 'published'
                    and type(row.get('validated_rows')) is int and row['validated_rows'] > 0
                    and row.get('rejected_rows') == 0):
                samples[at] = row['validated_rows']
        times = sorted(samples)
        worker_page = next((row for row in worker.get('source_pages') or []
                            if str(row.get('theater_code')) == site
                            and str(row.get('play_date')) == date), None)
        result[key] = {
            'github_primary_ledger': {
                'retained_sample_count': len(history),
                'validated_sample_count': len(times),
                'first_validated_observation_utc': times[0].isoformat() if times else None,
                'latest_validated_observation_utc': times[-1].isoformat() if times else None,
                'latest_validated_rows': samples[times[-1]] if times else None,
                'largest_interval_between_retained_validated_observations_seconds': max(
                    ((b-a).total_seconds() for a,b in zip(times,times[1:])), default=None),
            },
            'worker_latest_attempt': {
                'recorded_utc': latest_worker_at.isoformat(),
                'source': worker_page.get('source'),
                'http_status': worker_page.get('status'),
                'structural_valid': worker_page.get('structural_valid'),
                'rows': worker_page.get('rows'),
            } if worker_page is not None and latest_worker_at and latest_worker_at <= now else None,
        }
    return {'pages': result, 'limitations': [
        'GitHub evidence is a bounded primary-feed page ledger, not a 24-hour history or exact fetch-completion timestamp.',
        'Worker evidence is only the last stored attempt, not a backup tick history.',
        'Validated timetable rows do not prove completeness, sale-open status, or Discord delivery.',
    ]}


def main():
    now=datetime.now(timezone.utc)
    session=requests.Session();session.headers['Authorization']='Bearer '+os.environ['GITHUB_TOKEN']
    runs=fetch_window_runs(session,*closed_slot_window(now))
    report=summarize(runs,now)
    latest=next((r for r in runs if r.get('name')=='CGV Alert' and r.get('event')=='workflow_dispatch' and r.get('status')=='completed'),None)
    if latest:
        jobs=session.get(latest['jobs_url'],timeout=20);jobs.raise_for_status()
        report['latest_completed_run']={'id':latest['id'],'created_utc':latest['created_at'],'jobs':[
            {'started_utc':j['started_at'],'finished_utc':j['completed_at'],'conclusion':j['conclusion'],
             'collection_steps':[s for s in j['steps'] if s['name']=='Check configured alerts']}
            for j in jobs.json()['jobs']]}

    state=json.loads(Path('state.json').read_text())
    report['state_counts']={k:sum(len(v) for v in state.get(k,{}).values()) for k in ['seen','fallback_seen']}
    runtime=json.loads(Path('worker_runtime_latest.json').read_text())
    config=json.loads(Path('config.json').read_text())
    report['priority_observations']=summarize_priority_observations(config,state,runtime,now)
    report['worker_version']=runtime.get('version');report['emergency_config']=runtime.get('emergency_config')
    report['emergency_fallback']=runtime.get('emergency_fallback')
    Path('operations_audit.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print('OPERATIONS_AUDIT '+json.dumps(report,ensure_ascii=False))

if __name__=='__main__':main()
