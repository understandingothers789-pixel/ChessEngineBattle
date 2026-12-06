"""Persistent sequential node-scaling conditions with identical paired schedules."""
from copy import deepcopy
from itertools import combinations
from dataclasses import asdict
from uuid import uuid4
from PySide6.QtCore import QObject, QTimer, Signal
from .model import Limit, schedule


def build_experiment(profile, base, ratios, fens, pairs, seed=0, multipv=1, checkpoint=1_000_000):
    Limit('nodes',base).validate()
    if not ratios or len(set(ratios)) != len(ratios) or not 1 <= multipv <= 5:
        raise ValueError('Choose distinct positive integer ratios and MultiPV 1–5')
    eid = str(uuid4())
    template = schedule(fens,pairs,seed,True)
    conditions = []
    for ratio in ratios:
        if type(ratio) is not int or ratio < 1: raise ValueError('Ratios must be positive integers')
        Limit('nodes',base*ratio).validate()
        conditions.append(dict(id=str(uuid4()),experiment=eid,ratio=ratio,
            profiles=[asdict(profile),asdict(profile)],limits=[dict(mode='nodes',value=base),dict(mode='nodes',value=base*ratio)],
            games=deepcopy(template),index=0,multipv=multipv,checkpoint=checkpoint,maximum=None,seed=seed))
    return dict(id=eid,conditions=conditions,index=0,seed=seed,base=base,
                statistics_method='opening-cluster percentile bootstrap; exploratory, not sequential testing',label='Exploratory node-budget scaling; not a wall-clock benchmark')


def build_round_robin(profiles, template, nodes=1_000_000):
    if len(profiles) < 2 or len({p.id for p in profiles}) != len(profiles):
        raise ValueError('Select at least two distinct engine profiles.')
    Limit('nodes', nodes).validate()
    from .review_tools import replay_openings
    from .sequential import start_test
    experiment_id = str(uuid4())
    conditions = []
    defaults = {key: value for key, value in template.items()
                if key not in ('games', 'profiles', 'limits')}
    for first, second in combinations(profiles, 2):
        match = deepcopy(defaults)
        match.update(id=str(uuid4()), experiment=experiment_id,
                     profiles=[asdict(first), asdict(second)],
                     limits=[asdict(Limit('nodes', nodes))] * 2,
                     games=replay_openings(template['games']), index=0,
                     multipv=1, multipv_by_side=[1, 1],
                     name=f'{first.name} vs {second.name}')
        if test := template.get('sprt'):
            match['sprt'] = start_test(**{key: test[key] for key in ('h0', 'h1', 'alpha', 'beta')})
        conditions.append(match)
    return dict(id=experiment_id, kind='round_robin', label=f'Round robin · {nodes:,} nodes per move',
                index=0, conditions=conditions, participants=[asdict(p) for p in profiles])


def round_robin_standings(state):
    rows = {p['id']: dict(name=p['name'], games=0, wins=0, draws=0, losses=0, points=0)
            for p in state['participants']}
    for match in state['conditions']:
        for game in match['games']:
            if game['result'] == '*':
                continue
            a = rows[match['profiles'][0]['id']]
            b = rows[match['profiles'][1]['id']]
            a_score = .5 if game['result'] == '1/2-1/2' else float((game['result'] == '1-0') == game['a_white'])
            for entry, score in ((a, a_score), (b, 1-a_score)):
                entry['games'] += 1
                entry['points'] += score
                entry['wins' if score == 1 else 'draws' if score == .5 else 'losses'] += 1
    return sorted(rows.values(), key=lambda row: (-row['points'], -row['wins'], row['name'].casefold()))


class ExperimentRunner(QObject):
    changed = Signal()

    def __init__(self, db, tournament):
        super().__init__(tournament)
        self.db, self.tournament = db,tournament
        self.state = db.get('scaling_experiment')
        self.active = False
        self._visible_progress = None
        if self.state and self.state.get('started') and self.owns_current_condition():
            # The current match is committed before the queue's notification.
            # Recover moves and clocks saved since the last queue checkpoint.
            self.state['conditions'][self.state['index']] = tournament.state
        tournament.changed.connect(self.observe)
        tournament.failed.connect(lambda _: self.pause())

    def save(self):
        if self.state:
            self.db.put('scaling_experiment',self.state)
            self.db.put('experiment:'+self.state['id'],self.state)
        self.changed.emit()

    def create(self, experiment):
        if self.active or self.tournament.active:
            raise ValueError('Pause the current match first')
        self.active = False
        self.state = experiment
        self._visible_progress = None
        for condition in experiment['conditions']:
            self.db.put('tournament:'+condition['id'],condition)
        self.save()

    def can_append(self):
        return bool(self.state and self.state.get('kind') == 'mixed' and
                    not self.state.get('started') and not self.tournament.active)

    def enqueue(self, condition, *, replace=False):
        if self.active or self.tournament.active:
            raise ValueError('Pause the current match before editing the experiment queue.')
        if not replace and self.state and not self.can_append():
            raise ValueError('Start a new queue to add different match conditions.')
        if replace or not self.state:
            self.create(dict(id=str(uuid4()), kind='mixed', label='Mixed match experiment',
                             index=0, conditions=[]))
        condition['experiment'] = self.state['id']
        condition['name'] = f"Condition {len(self.state['conditions']) + 1} · {condition['name']}"
        self.state['conditions'].append(condition)
        self.db.put('tournament:' + condition['id'], condition)
        self.save()

    def owns_current_condition(self):
        if not self.state or not self.tournament.state:
            return False
        index = self.state['index']
        conditions = self.state['conditions']
        return index < len(conditions) and conditions[index]['id'] == self.tournament.state['id']

    def resume(self):
        if self.active or not self.state or not self.state['conditions']:
            return
        if self.tournament.active:
            raise ValueError('Another tournament is running')
        self.active = True
        self.state['started'] = True
        self.save()
        self.next()

    def next(self):
        if not self.active or self.tournament.active:
            return
        conditions = self.state['conditions']
        while self.state['index'] < len(conditions):
            index = self.state['index']
            condition = conditions[index]
            # The tournament archive can be newer if the app closed between
            # committing a move and saving the queue's progress.
            archived = self.db.get('tournament:' + condition['id'])
            if archived:
                if archived['index'] > condition['index']:
                    condition = conditions[index] = archived
                elif archived['index'] == condition['index'] < len(archived['games']):
                    current = condition['games'][condition['index']]
                    saved = archived['games'][archived['index']]
                    if (len(saved['moves']) > len(current['moves']) or
                            (saved['result'] != '*' and current['result'] == '*')):
                        condition = conditions[index] = archived
            if condition['index'] < len(condition['games']):
                self.tournament.load_new(deepcopy(condition))
                self.tournament.resume()
                return
            self.state['index'] += 1
        self.active = False
        self.save()

    def observe(self):
        if not self.state or not self.tournament.state:
            return
        match = self.tournament.state
        for index, condition in enumerate(self.state['conditions']):
            if condition['id'] != match['id']:
                continue
            # Tournament.save has already stored the match. Keep its live
            # state for exports and save the queue at progress boundaries.
            self.state['conditions'][index] = match
            game_index = match['index']
            result = match['games'][game_index]['result'] if game_index < len(match['games']) else None
            progress = (match['id'], game_index, result, self.tournament.active)
            if (self.active and index == self.state['index'] and not self.tournament.active
                    and match['index'] >= len(match['games'])):
                self.state['index'] += 1
                QTimer.singleShot(0, self.next)
                self._visible_progress = progress
                self.save()
            elif progress != self._visible_progress:
                self._visible_progress = progress
                if self.tournament.active:
                    self.changed.emit()
                else:
                    self.save()
            return
        if self.active:
            self.active = False
            self.save()

    def pause(self):
        owned = self.owns_current_condition()
        self.active = False
        if owned and self.tournament.active:
            self.tournament.pause()
        self.save()
