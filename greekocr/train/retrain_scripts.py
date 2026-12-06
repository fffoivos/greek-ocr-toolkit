"""Script-first quotas and additive metadata-only membership indexes.

The source store is opened read-only. Only this separate index is written. All
membership choices refer to original row IDs, without reading or copying PNGs.
"""
import argparse
from collections import Counter
import json
import math
from pathlib import Path
import sqlite3

from .retrain_data import IndexedStore, connect, nested_groups, pool_rng, quotas
from .retrain_identity import file_sha

SCRIPT_MAP = dict(greek_poly='polytonic', greek_mono='modern', greek_latin_cs='mixed',
                  latin='latin', cyrillic='cyrillic', furniture='other')
SCRIPTS = ('polytonic', 'modern', 'mixed', 'latin', 'cyrillic', 'other')
PROFILE = dict(zip(SCRIPTS, (.445, .253, .110, .092, .050, .050)))
SOURCES = ('old_real', 'eleni', 'synthetic', 'digital')


def script_group(row, pool):
    if pool.startswith('eleni'):return 'polytonic'
    value=row.get('script_class')
    if pool.startswith('digital') and value in ('greek','mixed','foreign','no_letter'):
        detail=row.get('script_detail')
        resolved={('greek','greek'):'modern',('mixed','greek+latin'):'mixed',('mixed','latin+greek'):'mixed',
                  ('foreign','latin'):'latin',('foreign','cyrillic'):'cyrillic',('no_letter','no_letter'):'other'}
        if (value,detail) not in resolved:raise ValueError('unsupported digital script detail: '+str((value,detail)))
        return resolved[value,detail]
    if value not in SCRIPT_MAP:raise ValueError('unknown script_class: '+str(value))
    return SCRIPT_MAP[value]


def validate_script_config(c):
    shares=c['script_shares'];fill=c['script_fill']
    if set(shares)!=set(SCRIPTS) or set(fill)!=set(SCRIPTS):raise ValueError('six script groups required')
    if any(not math.isfinite(v) or v<0 for v in shares.values()) or not math.isclose(sum(shares.values()),1,abs_tol=1e-12):raise ValueError('script shares')
    for script,share in shares.items():
        entries=fill[script]
        if share and not entries:raise ValueError('positive script without sources: '+script)
        if entries and (set(entries)-set(SOURCES) or any(not math.isfinite(e['share']) or e['share']<=0 for e in entries.values()) or not math.isclose(sum(e['share'] for e in entries.values()),1,abs_tol=1e-12)):
            raise ValueError('within-script shares: '+script)
        for source,e in entries.items():
            if e.get('cap') is not None and (type(e['cap']) is not int or e['cap']<=0):raise ValueError('distinct-line target')
            if source=='eleni' and script!='polytonic':raise ValueError('Eleni only fills polytonic')
    if c.get('width_window_batches')!=100:raise ValueError('script-first requires 100-batch windows')
    if c.get('model')!=f"compact-x{c.get('width_mult',1):g}":raise ValueError('model/width identity mismatch')
    return c


def source_pool(c,source,period=None):
    if source=='old_real':return 'old_real-'+c['removal_policy']
    if source=='synthetic':return f'synthetic_fresh_{period:04d}' if period else 'synthetic_'+c['synthetic_mode']
    return source


def member_name(pool,script,cap=None,seed=20261118):
    return json.dumps([pool,script,cap,seed],separators=(',',':'))


def subset_group_controls(db,pool,script,cap,seed=20261118):
    """Read selected/boundary group sizes from eligible training metadata."""
    row=db.execute('SELECT body FROM receipts WHERE name=?',
        (member_name(pool,script,cap,seed),)).fetchone()
    if row is None:raise ValueError('missing whole-group subset receipt')
    entry=json.loads(row[0])
    sizes=dict(db.execute('''SELECT group_id,count(DISTINCT line_id)
        FROM classified INDEXED BY by_group WHERE pool=? AND script=? GROUP BY group_id''',(pool,script)))
    selected=entry['groups'];actual=sum(sizes[g] for g in selected)
    if actual!=entry['lines']:raise ValueError('subset receipt/group size mismatch')
    largest=max(sizes[g] for g in selected);boundary=selected[-1]
    if cap is not None and not actual-sizes[boundary]<cap<=actual:
        raise ValueError('subset is not a whole-group target prefix')
    return dict(selected_groups=len(selected),actual_lines=actual,target=cap,
        largest_selected_lines=largest,largest_selected_groups=[g for g in selected if sizes[g]==largest],
        boundary_group=boundary,boundary_lines=sizes[boundary],before_boundary_lines=actual-sizes[boundary])


def window_quotas(n,c):
    """Hamilton quotas in code-defined order, independent of JSON key order.

    Scripts/sources follow SCRIPTS/SOURCES. Named source quota groups follow
    SOURCES too; other group names follow in lexical order. Final slots always
    follow script then source, regardless of the grouping used for rounding.
    """
    outer=quotas(n,{s:c['script_shares'][s] for s in SCRIPTS})
    result={}
    for s,k in outer.items():
        fill=c['script_fill'][s];groups={}
        for p in SOURCES:
            if p in fill:
                e=fill[p];groups.setdefault(e.get('quota_group',p),{})[p]=e['share']
        group_order=sorted(groups,key=lambda g:(SOURCES.index(g) if g in SOURCES else len(SOURCES),g))
        group_shares={g:math.fsum(groups[g].values()) for g in group_order}
        for g,n in quotas(k,group_shares).items():
            result.update({(s,p):v for p,v in quotas(n,{p:w/group_shares[g] for p,w in groups[g].items()}).items()})
    return {(s,p):result[s,p] for s in SCRIPTS for p in SOURCES if (s,p) in result}


def baseline_from_counts(counts):
    """Exact factorisation of a source-first 50/50 mixture's expectation."""
    totals={p:sum(counts[p].values()) for p in ('old_real','synthetic')}
    joint={s:{p:.5*counts[p].get(s,0)/totals[p] for p in totals} for s in SCRIPTS}
    shares={s:sum(j.values()) for s,j in joint.items()}
    fill={s:{p:dict(share=v/shares[s]) for p,v in j.items() if v} if shares[s] else {} for s,j in joint.items()}
    return shares,fill


def index_requirements(configs):
    requirements=set()
    for c in configs:
        seed=c.get('subset_seed',20261118)
        for s,entries in c['script_fill'].items():
            if not c['script_shares'][s]:continue
            for p,e in entries.items():
                periods=range(1,math.ceil(c['line_draws']/c['fresh_period_line_draws'])+1) if p=='synthetic' and c['synthetic_mode']=='fresh' and c.get('fresh_period_line_draws') else [None]
                for period in periods:requirements.add((source_pool(c,p,period),s,e.get('cap'),seed))
    return sorted(requirements,key=str)


def build_index(store_path,index_path,configs):
    """One processor-only addition. Never changes source store or existing index."""
    index_path=Path(index_path)
    if index_path.exists():raise ValueError('script index exists')
    candidate=index_path.with_suffix(index_path.suffix+'.building')
    if candidate.exists():raise ValueError('unfinished script index exists')
    src=connect(store_path);db=sqlite3.connect(candidate)
    db.executescript('''PRAGMA cache_size=-4096;
        CREATE TABLE classified(pool TEXT,script TEXT,ordinal INTEGER,rowid INTEGER,line_id TEXT,group_id TEXT,stratum TEXT,
          PRIMARY KEY(pool,script,ordinal)) WITHOUT ROWID;
        CREATE INDEX by_group ON classified(pool,script,group_id);
        CREATE TABLE members(pool TEXT,ordinal INTEGER,rowid INTEGER,PRIMARY KEY(pool,ordinal)) WITHOUT ROWID;
        CREATE TABLE receipts(name TEXT PRIMARY KEY,body TEXT) WITHOUT ROWID;
        CREATE TABLE identity(key TEXT PRIMARY KEY,value TEXT) WITHOUT ROWID;''')
    try:
        required={r[0] for r in index_requirements(configs)}
        # Census all available source instances, including fixed synthetic,
        # without touching any held-out membership.
        available={r[0] for r in src.execute("SELECT DISTINCT pool FROM members")
                   if r[0] in ('old_real-parliament-replaced','old_real-overlap','eleni','digital','synthetic_fixed','synthetic_fresh')
                   or (r[0].startswith('synthetic_fresh_') and r[0][16:].isdigit())}
        pools=sorted(required|available)
        census={}
        for pool in pools:
            counts=Counter()
            # metadata and membership only: no SELECT on png, no image decoder.
            for rowid,meta in src.execute('SELECT l.id,l.metadata FROM members m JOIN lines l ON l.id=m.rowid WHERE m.pool=? ORDER BY m.ordinal',(pool,)):
                row=json.loads(meta)
                if row.get('split')!='train':raise ValueError('nontrain script membership')
                script=script_group(row,pool)
                group=row.get('group_id')
                if not group:raise ValueError('missing document/sitting group')
                stratum=str(row.get('year','unknown')) if pool=='eleni' else str(row.get('route') or row.get('source_dataset') or 'unknown')
                db.execute('INSERT INTO classified VALUES(?,?,?,?,?,?,?)',(pool,script,counts[script],rowid,row['line_id'],group,stratum));counts[script]+=1
            census[pool]={s:counts[s] for s in SCRIPTS}
        for pool,s,cap,seed in index_requirements(configs):
            name=member_name(pool,s,cap,seed)
            cohort=[pool]
            if cap is not None and pool.startswith('synthetic_fresh_'):
                # A source cap bounds the unique-line universe across periods,
                # rather than silently multiplying it by the number of redraws.
                cohort=[p for p in pools if p.startswith('synthetic_fresh_') and p[16:].isdigit()]
            marks=','.join('?' for _ in cohort)
            if len(cohort)>1 and db.execute(f'SELECT line_id FROM classified WHERE pool IN ({marks}) AND script=? GROUP BY line_id HAVING count(DISTINCT group_id)>1 LIMIT 1',[*cohort,s]).fetchone():
                raise ValueError('fresh line changes document identity; cannot cap distinct lines')
            groups=list(db.execute(f'SELECT group_id,min(stratum),count(DISTINCT line_id) FROM classified WHERE pool IN ({marks}) AND script=? GROUP BY group_id',[*cohort,s]))
            total=sum(g[2] for g in groups)
            if cap is not None and total<cap:raise ValueError(f'insufficient distinct lines: {pool}/{s}: {total} < {cap}')
            spec=nested_groups(groups,targets=(() if cap is None else (cap,)),seed=seed)['all' if cap is None else str(cap)]
            db.execute('CREATE TEMP TABLE chosen(g TEXT PRIMARY KEY)')
            db.executemany('INSERT INTO chosen VALUES(?)',[(g,) for g in spec['groups']])
            db.execute('''INSERT INTO members SELECT ?,row_number() OVER(ORDER BY c.ordinal)-1,c.rowid
                FROM classified c JOIN chosen g ON c.group_id=g.g WHERE c.pool=? AND c.script=?''',(name,pool,s))
            db.execute('DROP TABLE chosen')
            actual=db.execute('SELECT count(*) FROM members WHERE pool=?',(name,)).fetchone()[0]
            if not actual:raise ValueError('empty capped source period: '+name)
            spec['global_distinct_lines']=spec['lines'];spec['lines']=actual
            db.execute('INSERT INTO receipts VALUES(?,?)',(name,json.dumps(spec)))
        # Full digest is deliberately a processor-job operation, never per run.
        db.execute('INSERT INTO identity VALUES(?,?)',('source_sha256',file_sha(store_path)))
        db.execute('INSERT INTO identity VALUES(?,?)',('census',json.dumps(census)))
        db.commit();db.close();src.close();candidate.replace(index_path)
        return census
    except BaseException:
        db.close();src.close();raise


class ScriptDrawPlan:
    def __init__(self,store,cfg):
        validate_script_config(cfg);self.store=store;self.cfg=cfg
        self.path=str((Path(store.path).parent/cfg['script_index']).resolve())
        self.connection=None;self.pid=None;self.names={};self.counts={}
        for pool,s,cap,seed in index_requirements([cfg]):
            name=member_name(pool,s,cap,seed)
            n=self.member_db(name).execute('SELECT count(*) FROM members WHERE pool=?',(name,)).fetchone()[0]
            if not n:raise ValueError('empty source x script membership: '+name)
            self.names[(pool,s,cap,seed)]=name;self.counts[name]=n
        self.close()
        self.full_q=window_quotas(cfg['batch_size']*100,cfg)
        tail=cfg['line_draws']%(cfg['batch_size']*100)
        self.tail_q=window_quotas(tail,cfg) if tail else self.full_q
    def db(self):
        import os
        if self.connection is None or self.pid!=os.getpid():
            self.close();self.connection=connect(self.path);self.pid=os.getpid()
        return self.connection
    def close(self):
        if self.connection:self.connection.close()
        self.connection=None;self.pid=None
    def __getstate__(self):
        d=dict(vars(self));d.update(connection=None,pid=None);return d
    def member_db(self,name):
        return self.db()
    def member_row(self,name,index):
        found=self.db().execute('SELECT rowid FROM members WHERE pool=? AND ordinal=?',(name,index)).fetchone()
        if found is None:raise IndexError((name,index))
        rowid=found[0]
        row=json.loads(self.store.db().execute('SELECT metadata FROM lines WHERE id=?',(rowid,)).fetchone()[0])
        return dict(row,_rowid=rowid)
    def draw_row(self,absolute):
        c=self.cfg;unit=c['batch_size']*c['width_window_batches'];step,slot=divmod(absolute,unit)
        n=min(unit,c['line_draws']-step*unit);q=self.full_q if n==unit else self.tail_q
        for (s,p),k in q.items():
            if slot<k:break
            slot-=k
        else:raise IndexError(absolute)
        cursor=step*self.full_q[s,p]+slot
        stream=p+'|'+s;r=pool_rng(c['data_seed'],stream,cursor)
        period=None
        if p=='synthetic' and c['synthetic_mode']=='fresh' and c.get('fresh_period_line_draws'):
            # Advance at the stream-local equivalent of global draw progress.
            # An unchanged stream switches at the same cursor in every arm.
            from fractions import Fraction
            progress=Fraction(cursor*unit,self.full_q[s,p])
            period=int(progress//c['fresh_period_line_draws'])+1
        name=member_name(source_pool(c,p,period),s,c['script_fill'][s][p].get('cap'),c.get('subset_seed',20261118))
        count=self.counts[name];row=self.member_row(name,r.randrange(count))
        row.update(script_group=s,draw_stream=stream)
        return row,p,cursor,name,count,r


def validate_index_source(path,source_sha256):
    with connect(path) as db:
        actual=db.execute("SELECT value FROM identity WHERE key='source_sha256'").fetchone()
    if actual is None or actual[0]!=source_sha256:raise ValueError('script index/source store mismatch')


def main():
    p=argparse.ArgumentParser();p.add_argument('--store',required=True);p.add_argument('--index',required=True);p.add_argument('--configs',nargs='+',required=True)
    a=p.parse_args();print(json.dumps(build_index(a.store,a.index,[json.loads(Path(f).read_text()) for f in a.configs]),indent=2))

if __name__=='__main__':main()
