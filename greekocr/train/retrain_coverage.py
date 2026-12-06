"""Exact, disk-backed draw coverage, rolled back to the resumed checkpoint."""
import copy
import sqlite3


class Coverage:
    def __init__(self,path,step,counts):
        self.db=sqlite3.connect(path)
        self.db.execute('PRAGMA cache_size=-2048');self.db.execute('PRAGMA mmap_size=0')
        for table,key in [('seen_lines','line_id'),('seen_groups','group_id')]:
            self.db.execute(f'CREATE TABLE IF NOT EXISTS {table}(pool TEXT,{key} TEXT,first_step INTEGER,PRIMARY KEY(pool,{key})) WITHOUT ROWID')
            self.db.execute(f'DELETE FROM {table} WHERE first_step>?',(step,))
        self.counts=copy.deepcopy(counts);self.db.commit()
    def add(self,records,step):
        expanded=(dict(r,pool=p) for r in records for p in ([r['pool'],r['draw_stream']] if r.get('draw_stream') else [r['pool']]))
        for r in expanded:
            c=self.counts.setdefault(r['pool'],dict(lines=0,distinct_lines=0,distinct_groups=0,missing_group_lines=0))
            c['lines']+=1
            c['missing_group_lines']+=int(not r['group_id'])
            for table,key,field in [('seen_lines','line_id','distinct_lines'),('seen_groups','group_id','distinct_groups')]:
                if not r[key]:continue
                c[field]+=self.db.execute(f'INSERT OR IGNORE INTO {table} VALUES(?,?,?)',(r['pool'],r[key],step)).rowcount
    def snapshot(self):return copy.deepcopy(self.counts)
    def commit(self):self.db.commit()
    def close(self):self.db.close()
