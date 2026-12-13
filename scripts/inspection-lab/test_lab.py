import sqlite3, tempfile, unittest, hashlib, multiprocessing as mp, os
from contextlib import closing
from pathlib import Path

def run(path, slot='slot1', content='changed', fault='', durable=True):
    db=sqlite3.connect(path, timeout=15, isolation_level=None)
    db.executescript('CREATE TABLE IF NOT EXISTS steps(k TEXT PRIMARY KEY); CREATE TABLE IF NOT EXISTS calls(k TEXT); CREATE TABLE IF NOT EXISTS pending(k TEXT PRIMARY KEY); CREATE TABLE IF NOT EXISTS alerts(k TEXT PRIMARY KEY);')
    key=hashlib.sha256(('target1|model1|prompt1|'+content).encode()).hexdigest()
    try:
        db.execute('BEGIN IMMEDIATE')
        if durable and db.execute('SELECT 1 FROM steps WHERE k=?',(slot,)).fetchone(): return 'duplicate'
        if content!='unchanged':
            if durable and db.execute('SELECT 1 FROM pending WHERE k=?',(key,)).fetchone(): return 'unknown'
            if not durable or not db.execute('SELECT 1 FROM steps WHERE k=?',(key,)).fetchone():
                db.execute('INSERT INTO calls VALUES (?)',(key,))
                if fault=='ambiguous':
                    db.execute('INSERT OR IGNORE INTO pending VALUES (?)',(key,)); db.commit(); return 'unknown'
                db.execute('INSERT OR IGNORE INTO steps VALUES (?)',(key,)); db.commit()
                if fault=='crash': os._exit(17)
                if fault=='after_ai': return 'failed'
                db.execute('BEGIN IMMEDIATE')
        db.execute('INSERT OR IGNORE INTO alerts VALUES (?)',(slot,)) if content!='unchanged' else None
        db.execute('INSERT OR IGNORE INTO steps VALUES (?)',(slot,)); db.commit(); return 'done'
    finally: db.close()

def count(path,table):
    with closing(sqlite3.connect(path)) as db: return db.execute('SELECT count(*) FROM '+table).fetchone()[0]

class Lab(unittest.TestCase):
    def setUp(self): self.tmp=tempfile.TemporaryDirectory(); self.p=str(Path(self.tmp.name)/'state.db')
    def tearDown(self): self.tmp.cleanup()
    def test_restart(self):
        p=mp.Process(target=run,args=(self.p,),kwargs={'fault':'crash'}); p.start(); p.join(); self.assertEqual(p.exitcode,17)
        self.assertEqual(run(self.p),'done'); self.assertEqual(count(self.p,'calls'),1)
    def test_duplicate(self):
        run(self.p); self.assertEqual(run(self.p),'duplicate'); self.assertEqual(count(self.p,'calls'),1); self.assertEqual(count(self.p,'alerts'),1)
    def test_concurrent(self):
        run(self.p,content='unchanged',slot='init'); ps=[mp.Process(target=run,args=(self.p,)) for _ in range(8)]
        for p in ps:p.start()
        for p in ps:p.join(); self.assertEqual(p.exitcode,0)
        self.assertEqual(count(self.p,'calls'),1); self.assertEqual(count(self.p,'alerts'),1)
    def test_unchanged(self):
        run(self.p,content='unchanged'); self.assertEqual(count(self.p,'calls'),0)
    def test_cache_across_slots(self):
        run(self.p); run(self.p,slot='slot2'); self.assertEqual(count(self.p,'calls'),1)
    def test_ambiguous(self):
        self.assertEqual(run(self.p,fault='ambiguous'),'unknown'); self.assertEqual(run(self.p),'unknown'); self.assertEqual(count(self.p,'calls'),1); self.assertEqual(count(self.p,'alerts'),0)
    def test_full_replay_baseline(self):
        run(self.p,fault='after_ai',durable=False); run(self.p,durable=False); self.assertEqual(count(self.p,'calls'),2)
    def test_saved_step_replay(self):
        run(self.p,fault='after_ai'); run(self.p); self.assertEqual(count(self.p,'calls'),1)

if __name__=='__main__':
    mp.set_start_method('spawn')
    unittest.main(verbosity=2)
