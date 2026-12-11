import json
from dataclasses import replace
import pytest
from nocturne_battle.clocks import MatchClock
from nocturne_battle.model import Limit,schedule,openings
from nocturne_battle.runtime import Tournament
from nocturne_battle.app import Window


def test_integer_clock_accounting_pause_increment_and_recovery():
    c=MatchClock.create([Limit('clock',1000,100),Limit('clock',2000,500)],True)
    assert c.uci()=='go wtime 1000 btime 2000 winc 100 binc 500'
    c.start(1,now=0,wall_now=0)
    assert c.left(1,now=250_000_000)==750_000_000
    flag,elapsed=c.stop(now=250_000_000,add_increment=True)
    assert flag is None and elapsed==250_000_000
    assert c.remaining[1]==850_000_000
    c.start(-1,now=0,wall_now=0)
    frozen=c.payload()
    restored=MatchClock.restore(frozen,wall_now=300_000_000)
    assert restored.active is None and restored.remaining[-1]==1_700_000_000
    c.stop(now=300_000_000)
    assert c.remaining[-1]==1_700_000_000 # Pause earns no increment.


def test_expiration_never_awards_increment():
    c=MatchClock.create([Limit('clock',1,100)]*2,True)
    c.start(1,now=0,wall_now=0)
    flag,_=c.stop(now=1_000_000,add_increment=True)
    assert flag==1 and c.remaining[1]==0
    assert MatchClock.create([Limit('clock',1000,20),Limit('clock',3000,50)],False).uci()=='go wtime 3000 btime 1000 winc 50 binc 20'


@pytest.mark.parametrize('limit',[Limit('clock',0),Limit('clock',1,-1),Limit('clock',1.5,0),Limit('clock',2**31,0)])
def test_invalid_clock_limits(limit):
    with pytest.raises(ValueError):limit.validate()


def test_uci_clock_commands_and_paired_reset(qtbot,db,profile):
    t=Tournament(db)
    t.create([profile]*2,[Limit('clock',10000,50),Limit('clock',20000,100)],schedule(openings(None),1))
    t.state['clock_buffer_seconds']=0
    t.state['max_plies']=2
    t.resume()
    qtbot.waitUntil(lambda:t.state['index']==2,timeout=15000)
    commands=[line[2:] for line in t.search.engine.connection.log if line.startswith('> go')]
    assert commands[0]=='go wtime 10000 btime 20000 winc 50 binc 100'
    assert commands[2]=='go wtime 20000 btime 10000 winc 100 binc 50'
    assert all('nodes' not in c and 'depth' not in c and 'movetime' not in c for c in commands)
    link=t.state['games'][0]['move_searches']['1']
    assert link['elapsed_ns']>=0
    assert link['clock_after']['remaining_ns'][1] == link['clock_before']['remaining_ns'][1]-link['elapsed_ns']+50_000_000
    searches=db.export()['searches']
    assert all('wtime' in r['clock_go'] for r in searches)
    assert all(g['result']=='1/2-1/2' for g in t.state['games'])
    assert t.clock is None
    t.search.close()


def test_time_forfeit_stops_search_and_records_no_late_move(qtbot,db,profile):
    p=replace(profile,arguments=profile.arguments+['--wait'])
    t=Tournament(db);t.create([p]*2,[Limit('clock',20,1000)]*2,schedule(openings(None),1))
    t.state['clock_buffer_seconds']=0
    t.resume()
    qtbot.waitUntil(lambda:t.state['index']==2,timeout=15000)
    assert all(g['result']=='0-1' and g['moves']==[] and g['termination']=='Time forfeit' for g in t.state['games'])
    assert all(r['status']=='time-forfeit' for r in db.export()['searches'])
    t.search.close()


def test_pause_freezes_remaining_time_and_resume_starts_new_search(qtbot,db,profile):
    p=replace(profile,arguments=profile.arguments+['--wait'])
    t=Tournament(db);t.create([p]*2,[Limit('clock',1000,0)]*2,schedule(openings(None),1))
    t.resume()
    qtbot.waitUntil(lambda:t.clock.active is not None,timeout=10000)
    old=t.search.context['id'];qtbot.wait(30);t.pause()
    frozen=t.clock.remaining[1]
    qtbot.wait(100)
    assert t.clock.remaining[1]==frozen and t.clock.active is None
    assert 0<frozen<1_000_000_000
    saved=db.get('tournament')['games'][0]['clock']
    assert saved['active'] is None
    t.resume()
    assert t.search.context['id']!=old
    t.pause();t.search.close()


def test_timeout_draw_when_opponent_has_only_king(db,profile):
    fen='7k/8/6K1/8/8/8/8/R7 w - - 0 1'
    t=Tournament(db);t.create([profile]*2,[Limit('clock',1000)]*2,schedule([fen],1))
    t.forfeit(1)
    assert t.state['games'][0]['result']=='1/2-1/2'
    t.search.close()


def test_gui_clock_fields_and_opening_pair_explanation(qtbot,db,profile):
    db.put('profiles',[profile.__dict__]);w=Window(db);qtbot.addWidget(w)
    w.mode.setCurrentText('clock');w.clock_bases[0].setValue(1);w.clock_increments[0].setValue(0.5)
    assert w.limits()[0]==Limit('clock',60000,500)
    assert not w.budgets[0].isEnabled()
    w.pairs.setValue(12)
    assert '24 games' in w.pair_description.text()
    w.mode_b.setCurrentText('depth')
    w.budgets[1].setText('10')
    assert w.limits() == [Limit('clock', 60000, 500), Limit('depth', 10)]
    assert w.budgets[1].isEnabled()
    w.save_settings()
    assert db.get('workspace')['mode_b'] == 'depth'
    assert db.get('workspace')['clock_bases'][0]==1
    w.close()


def test_unclean_restart_charges_saved_running_clock(db,profile):
    import time
    t=Tournament(db);t.create([profile]*2,[Limit('clock',1000)]*2,schedule(openings(None),1))
    t.clock.start(1,now=0,wall_now=time.time_ns()-50_000_000)
    t.save()
    restored=Tournament(db)
    assert restored.clock.active is None
    assert 0<restored.clock.remaining[1]<=950_000_000
    assert restored.clock.remaining[-1]==1_000_000_000
    t.clock.stop(now=0);t.search.close();restored.search.close()


def test_asymmetric_clock_export_uses_color_specific_headers(qtbot,db,profile,tmp_path,monkeypatch):
    import io,chess.pgn
    from nocturne_battle import app
    db.put('profiles',[profile.__dict__]);w=Window(db);qtbot.addWidget(w)
    w.tournament.create([profile]*2,[Limit('clock',60000,1000),Limit('clock',120000,2000)],schedule(openings(None),1))
    path=tmp_path/'clocks.pgn'
    monkeypatch.setattr(app.QFileDialog,'getSaveFileName',lambda *a,**k:(str(path),''))
    w.export();stream=io.StringIO(path.read_text())
    first=chess.pgn.read_game(stream);second=chess.pgn.read_game(stream)
    assert first.headers['TimeControl']=='?'
    assert first.headers['WhiteTimeControl']=='60+1' and first.headers['BlackTimeControl']=='120+2'
    assert second.headers['WhiteTimeControl']=='120+2' and second.headers['BlackTimeControl']=='60+1'
    w.close()


def test_whole_suite_button_sets_two_games_per_book_entry(qtbot,db,profile,tmp_path):
    db.put('profiles',[profile.__dict__]);w=Window(db);qtbot.addWidget(w)
    book=tmp_path/'openings.pgn'
    book.write_text('[Event "One"]\n\n1. e4 *\n\n[Event "Two"]\n\n1. d4 *\n')
    w.book.setText(str(book));w.use_full_opening_suite()
    assert w.pairs.value()==2
    assert '4 games' in w.pair_description.text()
    w.close()


@pytest.mark.parametrize('clock_side', [0, 1])
@pytest.mark.parametrize('fixed_mode,budget', [('depth', 10), ('nodes', 10000)])
def test_mixed_clock_follows_engine_after_colors_swap(qtbot, db, profile, clock_side, fixed_mode, budget):
    limits = [Limit(fixed_mode, budget)] * 2
    limits[clock_side] = Limit('clock', 10000, 50)
    t = Tournament(db)
    try:
        t.create([profile] * 2, limits, schedule(openings(None), 1))
        t.state['max_plies'] = 2
        t.resume()
        qtbot.waitUntil(lambda: t.state['index'] == 2, timeout=15000)
        for game in t.state['games']:
            timed_white = (clock_side == 0) == game['a_white']
            timed, fixed = ('1', '2') if timed_white else ('2', '1')
            timed_link = game['move_searches'][timed]
            fixed_link = game['move_searches'][fixed]
            color = 1 if timed_white else -1
            assert set(timed_link['clock_after']['remaining_ns']) == {color}
            clock_run = db.search_run(timed_link['search_run_id'])
            expected = ('go wtime 10000 btime 0 winc 50 binc 0' if timed_white else
                        'go wtime 0 btime 10000 winc 0 binc 50')
            assert clock_run['clock_go'] == expected
            assert 'clock_after' not in fixed_link
            fixed_run = db.search_run(fixed_link['search_run_id'])
            assert 'clock_go' not in fixed_run
            assert fixed_run['limit']['mode'] == fixed_mode
        commands = [line for line in t.search.engine.connection.log if line.startswith('> go')]
        assert commands.count(f'> go {fixed_mode} {budget}') == 2
    finally:
        t.pause()
        t.search.close()


def test_mixed_match_setup_preset_and_mode_specific_budgets(qtbot, db, profile):
    from nocturne_battle.model import Database

    w = Window(db)
    qtbot.addWidget(w)
    assert w.mode.currentText() == 'clock'
    w.mode_b.setCurrentText('nodes')
    preset = w.clock_preset.findText('20 sec + 0.2 sec')
    assert preset >= 0
    w.clock_preset.activated.emit(preset)
    assert w.limits() == [Limit('clock', 20000, 200), Limit('nodes', 100000)]
    assert w.limit_form.isRowVisible(w.clock_fields[0])
    assert not w.limit_form.isRowVisible(w.clock_fields[1])
    w.budgets[1].setText('125K')
    w.mode_b.setCurrentText('depth')
    assert w.limits()[1] == Limit('depth', 16)
    assert 'search depth' in w.limit_form.labelForField(w.budgets[1]).text()
    path = db.path
    w.close()
    restored = Window(Database(path))
    qtbot.addWidget(restored)
    try:
        assert restored.limits() == [Limit('clock', 20000, 200), Limit('depth', 16)]
        restored.mode_b.setCurrentText('nodes')
        assert restored.limits()[1] == Limit('nodes', 125000)
        restored.budgets[1].setText('invalid')
        with pytest.raises(ValueError, match='Engine B'):
            restored.limits()
    finally:
        restored.close()


def test_starting_time_odds_follow_engine_after_color_swap(qtbot, db, profile):
    from dataclasses import asdict

    other = replace(profile, name='Development build', id='development')
    db.put('profiles', [asdict(profile), asdict(other)])
    w = Window(db)
    qtbot.addWidget(w)
    w.engines[1].setCurrentIndex(1)
    try:
        w.pairs.setValue(1)
        w.clock_preset.activated.emit(w.clock_preset.findText('20 sec + 0.2 sec'))
        odds = w.clock_odds.findText('Engine A gets 2× B’s starting time')
        assert odds >= 0
        w.clock_odds.activated.emit(odds)
        w.clock_odds.activated.emit(odds)
        assert w.limits() == [Limit('clock', 40000, 200), Limit('clock', 20000, 200)]
        state = w.prepared_match()
        state['max_plies'] = 2
        w.tournament.load_new(state)
        w.tournament.resume()
        qtbot.waitUntil(lambda: w.tournament.state['index'] == 2, timeout=15000)
        commands = [line for line in w.tournament.search.engine.connection.log if line.startswith('> go ')]
        assert commands[0] == '> go wtime 40000 btime 20000 winc 200 binc 200'
        assert commands[2] == '> go wtime 20000 btime 40000 winc 200 binc 200'
    finally:
        w.close()


def test_bestmove_after_deadline_retains_analysis_and_is_recorded_as_forfeit(db, profile):
    from nocturne_battle.model import position_identity

    match = Tournament(db)
    limit = Limit('clock', 1000)
    match.create([profile] * 2, [limit] * 2, schedule(openings(None), 1))
    match.state['clock_buffer_seconds'] = 0.2
    context = db.begin(match.game, profile, limit, 1, 'live-playing', match.state['id'])
    sid = context['id']
    final = {'move': 'e2e4', 'lines': {'1': {'score_type': 'cp', 'score_value': 20}}}
    db.finish(sid, 'completed', final)
    match.search.last_completed = dict(context, status='completed')
    assert context['position'] == position_identity(match.game)
    match.clock.start(1, now=0)
    match.active = True
    match.result(dict(final, search_run_id=sid, received_ns=1_200_000_001))

    assert match.state['games'][0]['result'] == '0-1'
    assert not match.state['games'][0]['moves']
    saved = db.search_run(sid)
    assert saved['status'] == 'time-forfeit'
    assert saved['final_result'] == final
    match.active = False
    match.search.close()
