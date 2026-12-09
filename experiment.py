#!/usr/bin/env python3
"""Cron-friendly, resumable DNS experiment. See README.md for setup contract."""
import argparse
import contextlib
import fcntl
import hashlib
import itertools
import json
import random
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path


def now():
    return datetime.now(timezone.utc).isoformat()


class Experiment:
    def __init__(self, path):
        self.db = sqlite3.connect(path)

        # Enforce relationship between foreign keys
        self.db.execute('PRAGMA foreign_keys=ON')

        # use write-ahead log for transactions and recover
        # possibly more robust, not likely a necessary change though
        self.db.execute('PRAGMA journal_mode=WAL')
        # Make all commits syncronous for better durability when commiting changes 
        # to persistent storage
        self.db.execute('PRAGMA synchronous=FULL')

        # Setup initial table with all foundational experimental data
        # 4 tables, metadata, blocks, measurements and attempts
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT OR IGNORE INTO metadata VALUES ('schema_version', '2');
        CREATE TABLE IF NOT EXISTS blocks(
          id INTEGER PRIMARY KEY, cycle INTEGER NOT NULL, ordinal INTEGER NOT NULL,
          condition TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
          started_utc TEXT, finished_utc TEXT, error TEXT,
          UNIQUE(cycle, ordinal));
        CREATE TABLE IF NOT EXISTS measurements(
          block_id INTEGER NOT NULL REFERENCES blocks(id), domain TEXT NOT NULL,
          trial INTEGER NOT NULL, kind TEXT NOT NULL, recorded_utc TEXT NOT NULL,
          result TEXT NOT NULL, PRIMARY KEY(block_id, domain, trial, kind));
        CREATE TABLE IF NOT EXISTS attempts(
          id INTEGER PRIMARY KEY, block_id INTEGER NOT NULL REFERENCES blocks(id),
          started_utc TEXT NOT NULL, finished_utc TEXT, error TEXT);
        ''')

        # only succeed if the schema version is 2
        version = self.db.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()[0]
        if version != '2':
            raise ValueError('Unsupported database schema: ' + version)

    def initialize(self, config, domains):
        # check that the provided config matches the config saved in the sql database
        encoded = json.dumps(dict(config=config, domains=domains), sort_keys=True)
        prior = self.db.execute("SELECT value FROM metadata WHERE key='definition'").fetchone()
        if prior:
            if prior[0] != encoded:
                raise ValueError('Config/domain list changed; use a new database')
            return
        with self.db:
            # add test metadata to sql database if not there
            self.db.execute("INSERT INTO metadata VALUES ('definition', ?)", (encoded,))
            for cycle in range(config['cycles']):
                # for every cycle/iteration insert one test condition for each test dimension
                conditions = [dict(protocol=p, shape=s, dnssec_enabled=d, dns_resolver=r,
                                   vantage=config['vantage'])
                              for p, s, d, r in itertools.product(config['protocols'], config['shapes'], config['dnssec'], config['dns_resolvers'])]
                # within a cycle/iteration, shuffle the order they are tested                
                random.Random(config['seed'] + cycle).shuffle(conditions)
                # set their ordinal/index within a cycle by the index in shuffled conditions array
                # add each iteration of every experiment as a block in sql database
                self.db.executemany('INSERT INTO blocks(cycle,ordinal,condition) VALUES (?,?,?)',
                                    [(cycle, i, json.dumps(c, sort_keys=True)) for i, c in enumerate(conditions)])

    def add(self, block, domain, trial, kind, result):
        # Each completed measurement and its identity commit together.
        with self.db:
            self.db.execute('INSERT INTO measurements VALUES (?,?,?,?,?,?)',
                            (block, domain, trial, kind, now(), json.dumps(result, allow_nan=False)))

    def close(self):
        self.db.close()


def validate(config):
    """
    validates a configuration file. Ensures all values are valid and expected values
    """
    for key in ('cycles', 'repeats'):
        if type(config[key]) is not int or config[key] < 1:
            raise ValueError(key + ' must be a positive integer')
    for key, allowed in [('protocols', {'do53', 'dot', 'doh'}),
                         ('shapes', {'default', '5g', '4g'})]:
        if not config[key] or len(set(config[key])) != len(config[key]) or not set(config[key]) <= allowed:
            raise ValueError('Invalid or duplicate ' + key)
    if not config['dnssec'] or any(type(x) is not bool for x in config['dnssec']) or len(set(config['dnssec'])) != len(config['dnssec']):
        raise ValueError('dnssec must contain unique JSON booleans')
    if not config['vantage'] or not config['modes'] or not set(config['modes']) <= {'dns', 'page'} or len(set(config['modes'])) != len(config['modes']):
        raise ValueError('Invalid vantage/modes')
    if config['timeout'] <= 0 or config['cooldown_seconds'] < 0:
        raise ValueError('Invalid timeout/cooldown')
    if config['qtype'] not in ('A', 'AAAA', 'HTTPS'):
        raise ValueError('Invalid qtype')
    if any(s != 'default' for s in config['shapes']) and not config.get('prepare_command'):
        raise ValueError('Shaped trials require prepare_command')
    for key in ('prepare_command', 'cleanup_command'):
        if config.get(key) and (not isinstance(config[key], list) or any(not isinstance(x, str) for x in config[key])):
            raise ValueError(key + ' must be an argv array')


def hook(config, key, condition):
    if config.get(key):
        # JSON is a single argv argument, never interpolated into a shell.
        subprocess.run(config[key] + [json.dumps(condition)], check=True,
                       timeout=config.get('hook_timeout', 60))


def run_one(store, config, domains, backend):
    """
    Executes up to one block's worth of testing assuming no errors occur.
    One block is one set of testing parameters for one iteration/cycle
    """
    from dns_web_benchmark import LocalDNSStub
    # fetch the test block with the lowest cycle, and ordinal that isn't complete
    row = store.db.execute("SELECT id,condition FROM blocks WHERE status != 'complete' ORDER BY cycle,ordinal LIMIT 1").fetchone()
    if row is None:
        print('All scheduled blocks complete')
        return
    # figure out when the last block ran, if we are on cooldown period, don't run a test
    latest = store.db.execute('SELECT MAX(finished_utc) FROM blocks WHERE status = ?', ('complete',)).fetchone()[0]
    if latest and (datetime.now(timezone.utc) - datetime.fromisoformat(latest)).total_seconds() < config['cooldown_seconds']:
        print('Cooldown active; no block started')
        return

    # block_id + everything else
    block, encoded = row
    condition = json.loads(encoded)
    with store.db:
        # set the start time of the test block being run
        store.db.execute("UPDATE blocks SET status='running',started_utc=COALESCE(started_utc,?),error=NULL WHERE id=?", (now(), block))
        # make a new attempt row for the current run of this block
        attempt = store.db.execute('INSERT INTO attempts(block_id,started_utc) VALUES (?,?)', (block, now())).lastrowid
    error = None
    stub = None
    try:
        # run any kind of preprocessing steps that may be needed. I.e. for setting network shape
        hook(config, 'prepare_command', condition)

        if stub is None:
            stub = LocalDNSStub(condition["protocol"], config["timeout"], port=config.get("dns_stub_port", 10533))
            stub.start()

        # within one cycle (counted by a block) check which domains have been completed
        completed = set(store.db.execute('SELECT domain,trial,kind FROM measurements WHERE block_id=?', (block,)))
        seed = int(hashlib.sha256((str(config['seed']) + ':' + str(block)).encode()).hexdigest(), 16)
        rng = random.Random(seed)
        
        for trial in range(1, config['repeats'] + 1):
            order = domains[:]
            # shuffle the domains order of access
            rng.shuffle(order)
            for domain in order:
                # do both dns and page testing
                for kind in config['modes']:
                    if (domain, trial, kind) in completed:
                        continue
                    if kind == 'dns':
                        result = backend.dns_trial(domain, condition['protocol'], trial, config['timeout'], config['qtype'], condition['dnssec_enabled'], condition['dns_resolver'])
                    else:
                        result = backend.page_trial(domain, condition['protocol'], trial, config['timeout'], True)
                    # store results of test in new measurements row
                    store.add(block, domain, trial, kind, result)
                    print(block, domain, trial, kind, result.get('error', ''), flush=True)
    except BaseException as exc:
        error = f'{type(exc).__name__}: {exc}'
        raise
    finally:
        try:
            try: 
                if stub is not None:
                    stub.close()
            finally:
                hook(config, 'cleanup_command', condition)
        except BaseException as exc:
            error = (error or '') + f' cleanup: {type(exc).__name__}: {exc}'
            raise
        finally:
            with store.db:
                # store an attempt and any errors that occurred
                store.db.execute('UPDATE attempts SET finished_utc=?,error=? WHERE id=?', (now(), error, attempt))
                store.db.execute('UPDATE blocks SET status=?,finished_utc=?,error=? WHERE id=?',
                                 ('failed' if error else 'complete', now(), error, block))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config', type=Path, required=True)
    p.add_argument('--db', type=Path, required=True)
    p.add_argument('--status', action='store_true')
    a = p.parse_args()
    a.db.parent.mkdir(parents=True, exist_ok=True)
    # Lock covers setup, measurement and cleanup. Cron overlaps exit harmlessly.
    with open(str(a.db) + '.lock', 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('Another invocation is running')
            return
        config = json.loads(a.config.read_text())
        validate(config)
        path = a.config.parent / config['domains_file']
        domains = list(dict.fromkeys(line.partition('#')[0].strip().rstrip('.') for line in path.read_text().splitlines() if line.partition('#')[0].strip()))
        # make sure domains are just the domain name, for example google.com, not https://google.com nor google.com/home
        if not domains or any('://' in d or '/' in d or any(x.isspace() for x in d) for d in domains):
            raise ValueError('Expected nonempty hostname list')
        with contextlib.closing(Experiment(a.db)) as store:
            # initialized experiment db if not already in existence
            store.initialize(config, domains)
            if a.status:
                print(store.db.execute('SELECT status,COUNT(*) FROM blocks GROUP BY status').fetchall())
                return
            import dns_web_benchmark as backend
            run_one(store, config, domains, backend)


if __name__ == '__main__':
    main()
