"""Durable profiles, exact-position analysis and resumable paired schedules."""
from dataclasses import dataclass, asdict, field
from hashlib import sha256
from functools import lru_cache
import json
import math
from pathlib import Path
import random
import sqlite3
import time
from uuid import uuid4

import chess
import chess.pgn


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _file_signature(path):
    stat = Path(path).stat()
    return (stat.st_dev,stat.st_ino,stat.st_size,stat.st_mtime_ns,stat.st_ctime_ns)


@lru_cache(maxsize=32)
def _hash_unchanged_file(path, signature):
    digest = sha256()
    with open(path,'rb') as stream:
        while chunk := stream.read(1024*1024): digest.update(chunk)
    if _file_signature(path) != signature:
        raise ValueError('Engine or network file changed while it was being checked; retry validation')
    return digest.hexdigest()


def executable_hash(path):
    resolved = str(Path(path).resolve(strict=True))
    return _hash_unchanged_file(resolved,_file_signature(resolved))


def position_identity(game):
    # Keep counters and repetition path as well as literal EP: conservative cache reuse.
    fen = game.board.native.fen(en_passant='fen')
    return digest([fen, game.initial_fen, [m.uci() for m in game.moves[:game.cursor]]])


@dataclass
class Profile:
    name: str
    path: str
    options: dict = field(default_factory=lambda: {'Threads': 2, 'Hash': 1024})
    arguments: list = field(default_factory=list)
    identity: str = ''
    engine_name: str = ''
    id: str = field(default_factory=lambda: str(uuid4()))
    networks: dict = field(default_factory=dict)

    def network_files(self):
        files = {}
        for name, value in self.options.items():
            if name.lower() in ('evalfile', 'evalfilesmall', 'weightsfile') and value:
                path = Path(value)
                if not path.is_absolute():
                    path = Path(self.path).parent / path
                files[str(path.resolve())] = executable_hash(path)
        return files

    def fingerprint(self):
        return digest([self.identity, self.engine_name, self.options, self.arguments, self.networks])


@dataclass
class Limit:
    mode: str = 'nodes'
    value: int | float = 1_000_000
    increment_ms: int = 0

    def validate(self):
        if self.mode == 'clock':
            if type(self.value) is not int or not 1 <= self.value <= 2**31-1 or type(self.increment_ms) is not int or not 0 <= self.increment_ms <= 2**31-1:
                raise ValueError('Clock base must be positive integer milliseconds; increment must be nonnegative milliseconds, both ≤2^31−1')
        elif self.mode in ('nodes', 'depth'):
            if type(self.value) is not int or not 1 <= self.value <= (2**63-1 if self.mode == 'nodes' else 128):
                raise ValueError('Nodes require integers from 1 to 2^63−1; depth from 1 to 128')
        elif self.mode != 'movetime' or not math.isfinite(self.value) or self.value <= 0:
            raise ValueError('Choose a positive finite time per move')


class Opening(str):
    def __new__(cls, fen, initial=None, moves=None, name=''):
        obj = super().__new__(cls, fen)
        obj.initial = initial or fen; obj.moves = moves or []; obj.name = name
        return obj


def openings(path):
    if not path:
        return [chess.STARTING_FEN]
    result = []
    with open(path, encoding='utf-8-sig') as stream:
        if Path(path).suffix.lower() == '.pgn':
            while (game := chess.pgn.read_game(stream)) is not None:
                if game.errors:
                    raise ValueError(f'Invalid PGN: {game.errors[0]}')
                board = game.end().board()
                result.append(Opening(board.fen(en_passant='fen'), game.board().fen(en_passant='fen'), [m.uci() for m in game.mainline_moves()], game.headers.get('Opening', game.headers.get('Event',''))))
        elif Path(path).suffix.lower() == '.epd':
            for line in stream:
                if line.strip() and not line.lstrip().startswith('#'):
                    board = chess.Board()
                    fields=line.strip().split()
                    if len(fields)==6 and fields[4].isdigit() and fields[5].isdigit():
                        board.set_fen(line.strip())
                    else:board.set_epd(line.strip())
                    result.append(board.fen(en_passant='fen'))
        else:
            raise ValueError('Select a PGN or EPD opening suite')
    if not result:
        raise ValueError('Opening suite is empty')
    if any(not chess.Board(f).is_valid() or chess.Board(f).is_game_over() for f in result):
        raise ValueError('Opening suite contains invalid or terminal positions')
    return result


def schedule(fens, pairs, seed=0, randomized=False):
    if pairs < 1 or not fens:
        raise ValueError('At least one opening and pair are required')
    choices = list(fens)
    if randomized:
        random.Random(seed).shuffle(choices)
    return [dict(fen=getattr(choices[i % len(choices)], 'initial', choices[i % len(choices)]), pair=i, a_white=a_white,
                 moves=list(getattr(choices[i % len(choices)], 'moves', [])), opening_plies=len(getattr(choices[i % len(choices)], 'moves', [])), opening_name=getattr(choices[i % len(choices)], 'name', ''), result='*') for i in range(pairs) for a_white in (True, False)]


class Database:
    def __init__(self, path, max_bytes=2_000_000_000):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.max_bytes = max_bytes
        self.db = sqlite3.connect(self.path)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.executescript('''
          CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, payload TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS searches(id TEXT PRIMARY KEY, position TEXT NOT NULL,
            profile TEXT NOT NULL, provenance TEXT NOT NULL, status TEXT NOT NULL, payload TEXT NOT NULL);
          CREATE INDEX IF NOT EXISTS search_lookup ON searches(position,profile,provenance);
          CREATE TABLE IF NOT EXISTS snapshots(search TEXT NOT NULL, checkpoint TEXT NOT NULL,
            payload TEXT NOT NULL, PRIMARY KEY(search,checkpoint));
        ''')
        self.migrate_payloads()

    def migrate_payloads(self):
        """No row rewrites: back up old databases before enabling additive v3 data."""
        version = self.get('payload_schema', 0)
        if version > 3:
            raise ValueError('This library requires a newer application')
        if version < 3:
            backup = self.path.with_suffix(self.path.suffix+'.pre-v3.bak')
            if not backup.exists():
                with sqlite3.connect(backup) as destination:
                    self.db.backup(destination)
            self.put('payload_schema', 3)

    def save_tournament(self, state):
        payload = json.dumps(state)
        with self.db:
            self.db.executemany('INSERT OR REPLACE INTO settings VALUES (?,?)',
                [('tournament',payload), ('tournament:'+state['id'],payload)])

    def search_run(self, sid):
        row = self.db.execute('SELECT payload,status FROM searches WHERE id=?', (sid,)).fetchone()
        return json.loads(row[0]) | {'status':row[1]} if row else None

    def put(self, key, value):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (key, json.dumps(value)))

    def get(self, key, default=None):
        row = self.db.execute('SELECT payload FROM settings WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def begin(self, game, profile, limit, multipv, provenance, tournament=None):
        sid = str(uuid4())
        context = dict(id=sid, position=position_identity(game), fen=game.board.native.fen(en_passant='fen'),
                       initial_fen=game.initial_fen, moves=[m.uci() for m in game.moves[:game.cursor]],
                       game=game.id, tournament=tournament, profile=asdict(profile),
                       fingerprint=profile.fingerprint(), limit=asdict(limit), multipv=multipv,
                       provenance=provenance, kind='continuous', timestamp=time.time())
        with self.db:
            self.db.execute('INSERT INTO searches VALUES (?,?,?,?,?,?)',
                            (sid, context['position'], profile.fingerprint(), provenance, 'running', json.dumps(context)))
        return context

    def capture(self, context, snapshot):
        used = sum(p.stat().st_size for p in self.path.parent.glob(self.path.name+'*') if p.is_file())
        if used >= self.max_bytes:
            raise ValueError('Analysis storage limit reached; export and explicitly remove history first')
        record = context | snapshot
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO snapshots VALUES (?,?,?)',
                            (context['id'], str(record['requested']), json.dumps(record)))

    def finish(self, sid, status, result=None):
        with self.db:
            if result is not None:
                row = self.db.execute('SELECT payload FROM searches WHERE id=?', (sid,)).fetchone()
                payload = json.loads(row[0]); payload['final_result'] = result
                self.db.execute('UPDATE searches SET payload=? WHERE id=?', (json.dumps(payload), sid))
            self.db.execute('UPDATE searches SET status=? WHERE id=?', (status, sid))

    def recover(self):
        with self.db:
            self.db.execute("UPDATE searches SET status='interrupted' WHERE status='running'")

    def records(self, game, profile, multipv=None):
        rows = self.db.execute('''SELECT snapshots.payload, searches.status FROM snapshots
          JOIN searches ON searches.id=snapshots.search WHERE searches.position=? AND searches.profile=?
          ORDER BY searches.rowid, snapshots.rowid''', (position_identity(game), profile.fingerprint()))
        records = [json.loads(payload) | {'status': status} for payload, status in rows]
        return [r for r in records if multipv is None or r['multipv'] == multipv]

    def runs(self, game, profile):
        return [json.loads(p) | {'status': status} for p, status in self.db.execute(
            'SELECT payload,status FROM searches WHERE position=? AND profile=? ORDER BY rowid DESC',
            (position_identity(game), profile.fingerprint()))]

    def search_snapshots(self, sid):
        rows = self.db.execute("""
            SELECT snapshots.payload, searches.status FROM searches
            JOIN snapshots ON snapshots.search = searches.id
            WHERE searches.id = ? ORDER BY snapshots.rowid
        """, (sid,))
        return [json.loads(payload) | {'status': status} for payload, status in rows]

    def archives(self):
        return [json.loads(p) for (p,) in self.db.execute(
            "SELECT payload FROM settings WHERE key LIKE 'tournament:%' ORDER BY rowid DESC")]

    def match_analysis(self, tournament_ids, game_ids=()):
        """Read only the searches and snapshots belonging to the exported games."""
        rows = self.db.execute("""
            SELECT payload, status FROM searches
            WHERE json_extract(payload, '$.tournament') IN (SELECT value FROM json_each(?))
               OR json_extract(payload, '$.game') IN (SELECT value FROM json_each(?))
            ORDER BY rowid
        """, (json.dumps(list(tournament_ids)), json.dumps(list(game_ids))))
        searches = [json.loads(payload) | {'status': status} for payload, status in rows]
        search_ids = json.dumps([run['id'] for run in searches])
        snapshots = [json.loads(payload) for (payload,) in self.db.execute("""
            SELECT snapshots.payload FROM json_each(?) AS selected
            CROSS JOIN snapshots ON snapshots.search = selected.value
            ORDER BY snapshots.rowid
        """, (search_ids,))]
        return dict(searches=searches, snapshots=snapshots)

    def export(self):
        return dict(settings={k: json.loads(v) for k, v in self.db.execute('SELECT * FROM settings')},
                    searches=[json.loads(p) | {'status': s} for s, p in self.db.execute('SELECT status,payload FROM searches')],
                    snapshots=[json.loads(p) for (p,) in self.db.execute('SELECT payload FROM snapshots')])

    def close(self):
        self.db.close()


def parse_budget(text):
    from decimal import Decimal
    text = text.strip().upper().replace(',', '')
    multiplier = {'K':1000, 'M':1000000, 'B':1000000000}.get(text[-1:] ,1)
    value = Decimal(text[:-1] if multiplier != 1 else text)*multiplier
    if not value.is_finite() or value < 1 or value != int(value):
        raise ValueError('Enter a positive integer, e.g. 100M or 1B')
    return int(value)
