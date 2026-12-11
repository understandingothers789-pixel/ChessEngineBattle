from nocturne_battle.eval_graph import MoveEvaluationGraph, scale_for


def test_scale_includes_extremes_and_resolves_small_values():
    limit, step = scale_for([0.04, -0.12, 0.23])
    assert 0.25 <= limit <= 0.5
    assert 0 < step <= limit
    assert scale_for([8.3, -1])[0] >= 8.3


def test_graph_uses_search_position_and_preserves_gaps(qtbot):
    class DB:
        def search_run(self, key):
            if key == 'missing': return None
            return {'fen': '8/8/8/8/8/8/8/8 b - - 0 19', 'final_result': {'lines': {'1': {'score_type': 'cp', 'score_value': 70}}}}
    graph = MoveEvaluationGraph(); qtbot.addWidget(graph)
    graph.load({'moves': ['x'] * 4, 'a_white': True, 'move_searches': {'3': {'search_run_id': 'b'}, '4': {'search_run_id': 'missing'}}}, DB(), 3)
    assert graph.points[1] == [(3, -0.7, 19, -1)]
    graph.resize(800, 350); graph.show(); qtbot.waitExposed(graph)
    assert graph.grab().width() == 800


def test_appending_a_move_reads_only_the_new_search(qtbot):
    class DB:
        def __init__(self):
            self.reads = []

        def search_run(self, key):
            self.reads.append(key)
            return {'fen': '8/8/8/8/8/8/8/8 w - - 0 1',
                    'final_result': {'lines': {'1': {'score_type': 'cp', 'score_value': 50}}}}

    db = DB()
    graph = MoveEvaluationGraph()
    qtbot.addWidget(graph)
    game = {'moves': ['x'], 'a_white': True, 'move_searches': {'1': {'search_run_id': 'first'}}}
    graph.load(game, db, 1)
    game['moves'].append('y')
    game['move_searches']['2'] = {'search_run_id': 'second'}
    graph.load(game, db, 2)
    assert db.reads == ['first', 'second']
    assert [point[0] for point in graph.points[0]] == [1, 2]
