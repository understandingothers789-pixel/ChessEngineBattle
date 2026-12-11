"""Standalone native match and exact-position search inspection workspace."""
from dataclasses import asdict
import csv
import json
import math
import sqlite3
from pathlib import Path
import sys

from PySide6.QtCore import Qt, QStandardPaths, Signal, QTimer, QPoint, QSize
from PySide6.QtGui import QColor, QPainter, QPen, QIcon, QKeySequence, QShortcut, QCursor
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QFormLayout, QInputDialog, QLabel, QPushButton, QComboBox, QLineEdit, QSpinBox, QDoubleSpinBox, QCheckBox,
    QSplitter, QScrollArea, QFileDialog, QMessageBox, QDialog, QDialogButtonBox,
    QGroupBox, QFrame, QButtonGroup, QSizePolicy, QTabWidget, QTableWidget, QTableWidgetItem, QPlainTextEdit, QTextBrowser, QListWidget,QListWidgetItem)
from nocturne.core.game import Game
from nocturne.core.board import Board
from nocturne.engine.uci_types import score_label
from nocturne.gui.board import BoardWidget
from nocturne.gui.candidates import CandidatePanel
from nocturne.gui.moves import MoveText
from .theme import stylesheet
from .match_panel import MatchCandidates
from .match_files import write_match, read_match
from nocturne.gui.uci_connection import UciConnection
from nocturne.gui.widgets import EvaluationBar
from nocturne.snapshots import node_label

from .history import compare, select_checkpoint
from .model import Database, Profile, Limit, executable_hash, openings, schedule
from .runtime import Search, Tournament, new_match_state, playing_multipv
from .time_editor import MinutesSeconds
from .game_browser import GameBrowser
from .studio import EngineScoreboard, ResultCards
from .eval_graph import MoveEvaluationGraph
from .draw_evaluation import strongest_agreement
from .experiments import ExperimentRunner
from .experiment_ui import ScalingPanel
from .comparison_ui import CandidateViews
from .model import parse_budget


def button(text, callback, layout):
    control = QPushButton(text)
    control.clicked.connect(callback)
    layout.addWidget(control)
    return control


from .widgets import ProfileDialog, AnalysisPanel, Evolution


class Window(QMainWindow):
    def __init__(self, db):
        super().__init__()
        self.db = db
        self.setup_source = None
        self.saved_opening_inputs = None
        self._closed = False
        db.recover()
        self.setWindowTitle('Chess Engine Battle 0.5.38 · Engine Match & Analysis Studio')
        self.resize(1800, 1000)
        self.profiles = [Profile(**p) for p in db.get('profiles', [])]
        self.tournament = Tournament(db, self)
        self.tournament.changed.connect(self.match_changed)
        self.tournament.failed.connect(self.error)
        self.tournament.clock_changed.connect(self.update_clocks)
        self.tournament.search.updated.connect(self.live_info)
        self.tournament.search.started.connect(self.live_started)
        self.analysis = Search(db, self)
        self.analysis.completed.connect(self.analysis_complete)
        self.analysis.failed.connect(self.analysis_error)
        self.queue = []
        self.view_game = Game()
        self.follow_live = True
        self.syncing = False
        self.preview_owner = None
        root = QWidget()
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        title = QLabel('CHESS ENGINE BATTLE')
        title.setObjectName('studioTitle')
        brand = QHBoxLayout()
        emblem = QLabel()
        emblem.setPixmap(QIcon(str(Path(__file__).parent / 'assets' / 'app.png')).pixmap(
            QSize(28, 28), self.devicePixelRatioF()
        ))
        brand.addWidget(emblem)
        brand.addWidget(title)
        brand.addStretch()
        brand.addWidget(QLabel('0.5.38'))
        outer.addLayout(brand)
        outer.setContentsMargins(18,14,18,12);outer.setSpacing(12)
        quick = QHBoxLayout();brand.addLayout(quick)
        self.load_a_button = button('Load engine A…', lambda:self.load_engine(0), quick)
        self.load_b_button = button('Load engine B…', lambda:self.load_engine(1), quick)
        for control in (self.load_a_button,self.load_b_button):
            control.setToolTip('Choose a local UCI engine executable, such as Stockfish. Test it and save its settings to use it in matches.')
        self.setup_button=button('New match…', self.open_setup, quick)
        self.setup_button.setObjectName('primaryAction')
        self.save_match_button = button('Save copy…', self.save_match_file, quick)
        self.save_match_button.setObjectName('saveMatch')
        self.save_match_button.setToolTip('Save a portable copy of this tournament, including every recorded move, engine variation, depth and checkpoint. Play pauses while saving.')
        self.library_button=button('Match library', self.open_library, quick)
        self.pause_button = button('Pause', self.toggle_pause, quick)
        self.pause_status = QLabel(''); self.pause_status.setStyleSheet('color: #ffd278; font-weight: bold; padding: 0 8px;')
        quick.addWidget(self.pause_status)
        self.pause_button.setToolTip('Pause engine searches and freeze both clocks. Click Resume to continue the current match.')
        self.adjudicate_button = button('Adjudicate game…', self.adjudicate_game, quick)
        quick.removeWidget(self.load_a_button);quick.removeWidget(self.load_b_button)
        self.workspace = QComboBox()
        self.workspace.addItems(['Match Setup', 'Live Match', 'Analysis Comparison', 'Results & History', 'Node Scaling Experiment'])
        view_actions=QHBoxLayout();outer.addLayout(view_actions)
        self.workspace.hide()
        self.nav_buttons={};self.nav_group=QButtonGroup(self)
        for text,index in [('Live board',1),('Results and history',3),('Advanced analysis',2),('Experiments',4)]:
            control=button(text,lambda checked=False,i=index:self.workspace.setCurrentIndex(i),view_actions)
            control.setCheckable(True);control.setObjectName('navTab');self.nav_group.addButton(control);self.nav_buttons[index]=control
        view_actions.addStretch(1)
        button('Reset view',self.reset_view,view_actions)
        button('Tablebases for both engines…',self.shared_tablebases,view_actions)

        self.splitter = QSplitter()
        self.splitter.setHandleWidth(10); self.splitter.setChildrenCollapsible(False)
        outer.addWidget(self.splitter)
        board_area = QWidget()
        board_layout = QVBoxLayout(board_area)
        self.match_banner = QLabel('Ready · load two engines, then open Match setup')
        self.match_banner.setObjectName('matchBanner'); self.match_banner.setWordWrap(True)
        board_layout.addWidget(self.match_banner)
        self.score_label = QLabel('A 0 — 0 B')
        self.score_label.setObjectName('matchScore'); self.score_label.setWordWrap(True)
        self.score_label.hide()
        self.scoreboard=EngineScoreboard([self.load_a_button,self.load_b_button]);board_layout.insertWidget(0,self.scoreboard)
        self.position_label = QLabel('Game position')
        board_layout.addWidget(self.position_label)
        self.clock_label=QLabel('')
        self.clock_label.setToolTip('Live game clocks. Preparation is excluded; each accepted move earns its increment. Pausing freezes the remaining time.')
        self.clock_label.setStyleSheet('font-size: 14px; padding: 2px; color: #a6bad0;')
        board_layout.addWidget(self.clock_label)
        board_row = QHBoxLayout();board_row.setContentsMargins(0,0,0,0)
        self.board = BoardWidget()
        self.board.interactive = False
        self.board.setMinimumSize(224,224)
        self.board.theme = 'Forest'
        self.board.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.evalbar = EvaluationBar()
        self.evalbar.board_view = self.board
        board_row.addWidget(self.board, 1)
        board_row.addWidget(self.evalbar)
        board_surface=QWidget();board_surface.setLayout(board_row)
        self.board_splitter=QSplitter(Qt.Orientation.Vertical)
        self.board_splitter.setHandleWidth(10);self.board_splitter.setChildrenCollapsible(False)
        self.board_splitter.addWidget(board_surface)
        board_layout.addWidget(self.board_splitter,1)
        details=QWidget();details_layout=QVBoxLayout(details);details_layout.setContentsMargins(0,0,0,0)
        nav = QHBoxLayout()
        self.move_nav = []
        for caption, name, action in [
            ('⏮', 'First position', lambda: self.navigate(0)),
            ('←', 'Previous move', lambda: self.navigate(self.view_game.cursor - 1)),
            ('→', 'Next move', lambda: self.navigate(self.view_game.cursor + 1)),
            ('⏭', 'Last move', lambda: self.navigate(len(self.view_game.moves))),
        ]:
            control = button(caption, action, nav)
            control.setAccessibleName(name)
            control.setToolTip(name)
            self.move_nav.append(control)
        button('Flip', self.flip, nav).setToolTip('Flip the board without changing the position.')
        self.return_live_button = button('Return to Live', self.return_live, nav)
        self.return_live_button.setToolTip('Return to the current game and follow new moves (F9).')
        for i in range(nav.count()):
            if nav.itemAt(i).widget():nav.itemAt(i).widget().setObjectName('boardNav')
        details_layout.addLayout(nav)
        self.game_selector = QComboBox()
        self.game_selector.currentIndexChanged.connect(self.select_game)
        picker=QHBoxLayout()
        self.previous_game_button=button('Previous game',lambda:self.select_game(max(0,self.game_selector.currentIndex()-1)),picker)
        picker.addWidget(self.game_selector,1)
        self.next_game_button=button('Next game',lambda:self.select_game(min(self.game_selector.count()-1,self.game_selector.currentIndex()+1)),picker)
        board_layout.insertLayout(2,picker)
        self.game_selector.setToolTip('Every game in the current tournament, including completed games. Selecting a game does not pause the match; Follow live game returns to current play.')
        self.game_filter = QLineEdit()
        self.game_filter.setPlaceholderText('Filter games by engine, pair, result or status')
        self.game_filter.textChanged.connect(self.filter_games)

        self.games_table = GameBrowser()
        self.games_table.setMinimumHeight(65)
        self.games_table.clicked.connect(lambda index:self.table_game(index.row(),index.column()))

        self.moves = QTextBrowser()
        self.moves.setOpenLinks(False)
        self.moves.anchorClicked.connect(lambda url: self.inspect_move(int(url.toString())))
        self.moves.setReadOnly(True)
        self.moves.setMinimumHeight(45)
        self.moves.setMaximumHeight(90)
        self.moves.setToolTip('Click any played move to see its saved engine variations on the right. Arrow keys review earlier or later moves. Opening-book moves have no engine search.')
        review_actions=QHBoxLayout()
        review_actions.addWidget(QLabel('MOVES'),1)
        self.jump_move_button=button('Go to move…',self.go_to_move,review_actions)
        self.jump_move_button.setToolTip('Choose a recorded move by number and notation, including moves in earlier games.')
        self.export_stats_button=button('Export move statistics…',self.export_move_stats,review_actions)
        self.export_stats_button.setToolTip('Export final recorded searches for the selected game as CSV. Book moves have no engine statistics; unavailable values stay blank.')
        for control in (self.jump_move_button, self.export_stats_button):
            control.setObjectName('reviewAction')
        details_layout.addLayout(review_actions)
        details_layout.addWidget(self.moves)
        self.move_eval_graph = MoveEvaluationGraph()
        self.move_eval_graph.selected.connect(self.inspect_move)
        games_group = QGroupBox('Games in this match'); games_group.setCheckable(True); games_group.setChecked(False)
        games_group.setObjectName('gamesDisclosure')
        games_layout = QVBoxLayout(games_group);games_layout.setContentsMargins(6,3,6,3)
        self.games_body = QWidget(); games_body = QVBoxLayout(self.games_body)
        games_body.addWidget(self.game_filter)
        fit=button('Fit columns',self.games_table.fit_columns,games_body)
        fit.setToolTip('Fit all table columns to their content. Drag header dividers to resize, or double-click one divider to fit that column. Hover shortened text to read it in full.')
        games_body.addWidget(self.games_table)
        games_layout.addWidget(self.games_body); self.games_body.hide()
        games_group.toggled.connect(self.games_body.setVisible)
        games_group.setMaximumHeight(34)
        games_group.toggled.connect(lambda expanded:games_group.setMaximumHeight(16777215 if expanded else 34))
        details_layout.addWidget(games_group)
        self.board_splitter.addWidget(details)
        self.board_splitter.setSizes([600,230])
        self.splitter.addWidget(board_area)
        work = QWidget()
        work_layout = QVBoxLayout(work)
        row = QHBoxLayout()
        self.link = QComboBox()
        self.link.addItems(['Independent checkpoints', 'Synchronize checkpoints', 'Lock node ratio'])
        self.ratio = QComboBox()
        self.ratio.setEditable(True)
        self.ratio.addItems(['1', '2', '5', '10', '25', '50', '100'])
        self.perspective = QComboBox()
        self.perspective.addItems(["White perspective", "Side to move perspective"])
        self.perspective.currentIndexChanged.connect(self.refresh_analysis)
        row.addWidget(self.perspective)
        self.dual = QCheckBox('Dual boards')
        self.dual.toggled.connect(self.dual_mode)
        row.addWidget(self.link)
        row.addWidget(self.ratio)
        row.addWidget(self.dual)
        compact=QCheckBox('Compact')
        compact.toggled.connect(lambda enabled:[p.details.setVisible(not enabled) for p in self.panels])
        row.addWidget(compact)
        self.analysis_controls = [self.perspective, self.dual, self.link, self.ratio, compact]
        self.link.currentIndexChanged.connect(self.update_analysis_controls)
        work_layout.addLayout(row)
        self.tabs = QTabWidget()
        self.panels = [AnalysisPanel('ENGINE A'), AnalysisPanel('ENGINE B')]
        panels_widget = QSplitter()
        for side, panel in enumerate(self.panels):
            panels_widget.addWidget(panel)
            panel.selected.connect(lambda s=side: self.selection_changed(s))
            panel.preview.connect(lambda rank, ply, s=side: self.preview(s, rank, ply))
            panel.preview_end.connect(lambda s=side: self.end_preview(s))
        self.comparison_tab = self.tabs.addTab(panels_widget, 'Compare searches')
        evolution_area = QWidget()
        evo_layout = QVBoxLayout(evolution_area)
        self.graph = Evolution()
        metric=QComboBox();metric.addItems(['Evaluation','Depth'])
        metric.currentIndexChanged.connect(lambda index:(setattr(self.graph,'metric_name','depth' if index else 'evaluation'),self.graph.update()))
        evo_layout.addWidget(metric)
        self.graph.point_selected.connect(self.graph_select)
        evo_layout.addWidget(self.graph)
        series_row = QHBoxLayout()
        for side in range(2):
            toggle = QCheckBox(f'Engine {"AB"[side]}')
            toggle.setChecked(True)
            toggle.toggled.connect(lambda checked, s=side: self.toggle_series(s, checked))
            series_row.addWidget(toggle)
        evo_layout.addLayout(series_row)
        self.history = QTableWidget(0, 5)
        self.history.setHorizontalHeaderLabels(['Engine', 'Target → actual', 'Best move', 'Evaluation (White)', 'Provenance'])
        self.history.cellClicked.connect(self.history_select)
        evo_layout.addWidget(self.history)
        self.discovery = QListWidget();self.discovery.setMaximumHeight(130)
        self.discovery.itemActivated.connect(self.milestone_clicked)
        evo_layout.addWidget(self.discovery)
        self.evolution_tab = self.tabs.addTab(evolution_area, 'Search history')
        self.eval_tab = self.tabs.addTab(self.move_eval_graph, 'Evaluation by move')
        self.stats = QPlainTextEdit()
        self.stats.setReadOnly(True)
        library = QWidget()
        library_layout = QVBoxLayout(library)
        self.archive_selector = QComboBox(self)
        self.archive_selector.hide()
        heading = QHBoxLayout()
        heading.addStretch()
        button('Match library…', self.open_library, heading)
        library_layout.addLayout(heading)
        self.history_result_cards=ResultCards();library_layout.addWidget(self.history_result_cards)
        self.confidence_stats=QPlainTextEdit();self.confidence_stats.setReadOnly(True)
        self.confidence_stats.setMinimumHeight(180)
        library_layout.addWidget(self.confidence_stats)
        button('Engine health and tablebases…',self.open_diagnostics,library_layout)
        library_layout.addWidget(self.stats)
        self.results_tab = self.tabs.addTab(library, 'Match results')
        live = QWidget()
        live_layout = QVBoxLayout(live)
        self.analysis_heading = QLabel('Engine analysis')
        self.analysis_heading.setWordWrap(True)
        self.analysis_heading.setObjectName('sectionTitle')
        live_layout.addWidget(self.analysis_heading)
        hint = QLabel('Click a played move to review. Hover a variation to preview.');hint.setObjectName('muted')
        hint.setWordWrap(True); live_layout.addWidget(hint)
        self.live_hint = hint
        self.live_actions = QWidget()
        hint.setToolTip(f'Games and engine analysis are saved automatically in {self.db.path}. Close the app before backing up this file. Select a played move to view its saved variations here.')
        analysis_actions = QHBoxLayout()
        self.follow_button = button('Following live', self.return_live, analysis_actions)
        self.follow_button.setObjectName('followLive')
        self.follow_button.setToolTip('Return to the current game and follow new moves (F9).')
        self.full_variations = QCheckBox('Full variations')
        self.full_variations.setToolTip('By default show the first 6 half-moves (3 full moves). Enable to display the entire variation. Complete lines are always saved.')
        self.full_variations.toggled.connect(lambda full:[p.set_full(full) for p in self.live_panels])
        analysis_actions.addWidget(self.full_variations)
        analysis_actions.setContentsMargins(0, 0, 0, 0)
        self.live_actions.setLayout(analysis_actions)
        live_layout.addWidget(self.live_actions)
        self.onboarding=QFrame();self.onboarding.setObjectName('analysisCard')
        guide=QVBoxLayout(self.onboarding);guide.setContentsMargins(22,24,22,24);guide.setSpacing(16)
        welcome=QLabel('Your first engine match');welcome.setObjectName('sectionTitle');guide.addWidget(welcome)
        for heading,body in [('Choose your engines','Click Load engine on each scorecard. Use two engines, or the same engine with different settings.'),('Set the playing conditions','Choose clocks or a search budget, an opening suite, and how many games to play.'),('Review your games','Follow live variations, pause whenever you need, and click played moves to inspect saved thinking.')]:
            h=QLabel(heading);h.setObjectName('engineName');guide.addWidget(h)
            b=QLabel(body);b.setWordWrap(True);b.setObjectName('muted');guide.addWidget(b)
        begin=button('Set up a match',self.open_setup,guide);begin.setObjectName('primaryAction')
        live_layout.addWidget(self.onboarding)
        self.saved_selectors = []
        self.saved_records = [[], []]
        self.live_analysis_cards=[]
        self.live_panels = []
        self.live_labels = []
        self.live_positions = [None,None]
        self.live_games = [None, None]
        self.live_search_ids = [None, None]
        for side in range(2):
            panel = MatchCandidates(MoveText(auto_fit=True))
            panel.set_maia(enabled=False)
            panel.show_line_depth = True
            panel.show_seldepth = True
            panel.preview.connect(lambda rank, ply, s=side: self.live_preview(s, rank, ply))
            panel.preview_end.connect(self.clear_live_preview)
            label = QLabel('Live engine '+ 'AB'[side]); label.setWordWrap(True)
            card=QFrame();card.setObjectName('analysisCard');card.setProperty('side','AB'[side])
            card_layout=QVBoxLayout(card);card_layout.setContentsMargins(12,10,12,10);card_layout.setSpacing(8)
            self.live_labels.append(label);label.setObjectName('analysisMetadata');card_layout.addWidget(label)
            live_layout.addWidget(card);self.live_analysis_cards.append(card)
            selector = QComboBox(); selector.hide()
            selector.setToolTip('Review the final variations or an earlier saved depth/checkpoint for this exact playing search.')
            selector.currentIndexChanged.connect(lambda index, s=side:self.choose_saved(s,index))
            self.saved_selectors.append(selector); card_layout.addWidget(selector)
            scroll = QScrollArea(); scroll.setWidgetResizable(True); scroll.setWidget(panel)
            scroll.setMinimumHeight(80); scroll.setMaximumHeight(215)
            panel.changed.connect(lambda p=panel,s=scroll:s.setFixedHeight(min(250,max(90,p.multipv*38+14))))
            card_layout.addWidget(scroll)
            self.live_panels.append(panel)
        self.preview_popup = QDialog(self, Qt.WindowType.ToolTip)
        self.preview_popup.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        popup_layout = QVBoxLayout(self.preview_popup); popup_layout.setContentsMargins(4,4,4,4)
        self.live_preview_board = BoardWidget(); self.live_preview_board.interactive = False
        self.live_preview_board.setFixedSize(270, 270); self.live_preview_board.hide()
        popup_layout.addWidget(self.live_preview_board)
        self.results_summary=QLabel('Match results appear here after a match starts.')
        self.results_summary.setWordWrap(True)
        self.results_summary.setStyleSheet('padding: 10px; font-size: 14px;')
        self.results_summary.hide()
        self.result_cards=ResultCards();live_layout.addWidget(self.result_cards)
        live_layout.addStretch(1)
        self.live_area = live
        self.live_scroller=QScrollArea();self.live_scroller.setObjectName('studioScroll');self.live_scroller.setWidgetResizable(True);self.live_scroller.setWidget(live)
        work_layout.insertWidget(0,self.live_scroller,1)
        self.candidate_views = CandidateViews()
        self.candidate_views.inspect.connect(self.inspect_candidate)
        self.candidates_tab = self.tabs.addTab(self.candidate_views, 'Candidate rankings')
        self.experiment = ExperimentRunner(db,self.tournament)
        self.scaling = ScalingPanel(self,self.experiment)
        self.experiment_tab = self.tabs.addTab(self.scaling, 'Node Scaling Experiment')
        self.tabs.currentChanged.connect(self.update_analysis_controls)


        work_layout.addWidget(self.tabs, 1)
        self.comparison = QLabel('Compare This Position to retrieve exact-position history.')
        self.comparison.setWordWrap(True)
        work_layout.addWidget(self.comparison)
        self.splitter.addWidget(work)
        config_area = QWidget()
        config = QVBoxLayout(config_area)
        setup_title=QLabel('Set up an engine match');setup_title.setObjectName('sectionTitle');config.addWidget(setup_title)
        setup_hint=QLabel('Choose your engines, set the playing conditions, then review and start.');setup_hint.setWordWrap(True);setup_hint.setObjectName('muted');config.addWidget(setup_hint)
        self.setup_source_label = QLabel()
        self.setup_source_label.setWordWrap(True)
        self.setup_source_label.hide()
        config.addWidget(self.setup_source_label)
        players_group = QGroupBox('Match engines')
        players = QFormLayout(players_group)
        players.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        config.addWidget(players_group)
        self.engines = [QComboBox(), QComboBox()]
        for side, engine_choice in enumerate(self.engines):
            engine = f'Engine {"AB"[side]}'
            engine_choice.setAccessibleName(f'{engine} saved profile')
            engine_choice.setPlaceholderText('Choose a saved profile')
            engine_choice.currentIndexChanged.connect(self.refresh_engine_names)
            engine_choice.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            engine_choice.setMinimumContentsLength(16)
            field = QWidget()
            row = QHBoxLayout(field)
            row.setContentsMargins(0, 0, 0, 0)
            row.addWidget(engine_choice, 1)
            load = button(f'Load {engine}…',
                          lambda checked=False, i=side: self.load_engine(i, from_setup=True), row)
            load.setToolTip(f'Choose a new executable and assign its profile to {engine}.')
            settings = button('Settings…', lambda checked=False, i=side: self.edit_engine_settings(i), row)
            settings.setAccessibleName(f'{engine} settings')
            settings.setToolTip(f'Edit UCI options for {engine}.')
            players.addRow(engine, field)
        round_robin = QPushButton('Set up round-robin tournament…')
        round_robin.clicked.connect(self.open_round_robin_setup)
        players.addRow(round_robin)

        engine_group = QGroupBox('Search limits')
        form = QFormLayout(engine_group)
        config.addWidget(engine_group)
        self.limit_form = form
        management=QGroupBox('Manage saved engines (optional)')
        management.setCheckable(True);management.setChecked(False)
        management_layout=QVBoxLayout(management);management_body=QWidget()
        management_buttons=QVBoxLayout(management_body)
        button('Duplicate selected engine settings…',self.add_profile,management_buttons)
        button('Edit selected A profile…',self.edit_profile,management_buttons)
        button('Remove selected A profile',self.remove_profile,management_buttons)
        button('Unload Engine A',lambda:self.unload_engine(0),management_buttons)
        button('Unload Engine B',lambda:self.unload_engine(1),management_buttons)
        management_layout.addWidget(management_body);management_body.hide()
        management.toggled.connect(management_body.setVisible);config.addWidget(management)
        self.welcome = QLabel('Load a UCI engine for each side, or select the same engine twice. Then choose a search mode for each engine.')
        self.welcome.setWordWrap(True); self.welcome.setVisible(not self.profiles)
        config.insertWidget(1,self.welcome)

        self.mode = QComboBox()
        self.mode.addItems(['nodes', 'depth', 'movetime', 'clock'])
        self.mode.setCurrentText('clock')
        self.mode.setToolTip('Choose how Engine A searches. Clock uses base time and increment; movetime gives a fixed number of seconds per move; depth and nodes use fixed search limits.')
        self.mode.setItemData(3,'Base time plus an increment added after each accepted move.',Qt.ItemDataRole.ToolTipRole)
        self.budgets = [QLineEdit(), QLineEdit()]
        self.budget_by_mode = [
            {'nodes': '100K', 'depth': '16', 'movetime': '1'} for _ in self.budgets
        ]
        self.budget_modes = [None, None]
        self.mode_b = QComboBox()
        self.mode_b.addItems(['Same as A', 'nodes', 'depth', 'movetime', 'clock'])
        self.mode_b.setToolTip('Choose how Engine B searches. Same as A follows Engine A’s mode. Select clock, depth, nodes or movetime to use a different mode.')
        self.play_pv, self.play_pv_b = QSpinBox(), QSpinBox()
        self.clock_bases, self.clock_increments, self.clock_fields = [], [], []
        for side, (mode, pv) in enumerate(zip((self.mode, self.mode_b), (self.play_pv, self.play_pv_b))):
            engine = f'Engine {"AB"[side]}'
            form.addRow(f'{engine} search mode', mode)
            form.addRow(f'{engine} search budget', self.budgets[side])

            base = MinutesSeconds()
            base.minutes.setAccessibleName(f'{engine} clock minutes')
            base.seconds.setAccessibleName(f'{engine} clock seconds')
            increment = QDoubleSpinBox()
            increment.setRange(0, 3600)
            increment.setDecimals(3)
            increment.setValue(0.1)
            increment.setSuffix(' sec')
            increment.setAccessibleName(f'{engine} increment in seconds')
            increment.setToolTip('Seconds added after each accepted move.')
            clock = QWidget()
            row = QHBoxLayout(clock)
            row.setContentsMargins(0, 0, 0, 0)
            row.addWidget(base, 2)
            row.addWidget(QLabel('+'))
            row.addWidget(increment, 1)
            self.clock_bases.append(base)
            self.clock_increments.append(increment)
            self.clock_fields.append(clock)
            form.addRow(f'{engine} clock', clock)

            pv.setRange(1, 5)
            pv.setValue(3)
            pv.setToolTip('Number of candidate lines this engine searches per move. The engine still plays its best move.')
            form.addRow(f'{engine} playing MultiPV', pv)

        self.clock_preset = QComboBox()
        self.clock_preset.addItem('Apply a clock preset…', None)
        for seconds, increment in [(10, 0.1), (20, 0.2), (30, 0.1), (60, 0), (180, 2), (300, 3), (600, 5)]:
            start = f'{seconds} sec' if seconds < 60 else f'{seconds // 60} min'
            self.clock_preset.addItem(f'{start} + {increment:g} sec', (seconds / 60, increment))
        self.clock_preset.setToolTip('Set base time and increment on each engine that uses clock mode.')
        self.clock_preset.activated.connect(self.apply_clock_preset)
        form.addRow('Clock preset', self.clock_preset)
        self.clock_odds = QComboBox()
        self.clock_odds.addItem('Give one engine more starting time…', None)
        for side in (0, 1):
            for factor in (1.5, 2, 3, 4):
                self.clock_odds.addItem(f'Engine {"AB"[side]} gets {factor:g}× {"BA"[side]}’s starting time',
                                        (side, factor))
        self.clock_odds.setToolTip(
            'Copy the other engine’s starting time at the selected ratio. Each engine keeps its increment per move.'
        )
        self.clock_odds.activated.connect(self.apply_clock_odds)
        form.addRow('Starting time odds', self.clock_odds)
        self.clock_buffer = QDoubleSpinBox()
        self.clock_buffer.setRange(0, 10)
        self.clock_buffer.setDecimals(2)
        self.clock_buffer.setValue(0.2)
        self.clock_buffer.setSuffix(' sec')
        self.clock_buffer.setToolTip('Grace allowance deducted from measured move time to absorb small engine and communication delays. Default: 0.20 seconds per move.')
        self.mode.currentTextChanged.connect(self.search_mode_changed)
        self.mode_b.currentTextChanged.connect(self.search_mode_changed)

        self.ratio_button=button('Apply B:A node ratio', self.apply_ratio, config)
        self.swap_budget_button=button('Exchange A / B budgets', self.swap_budgets, config)
        opening_group=QGroupBox('Openings and match rules');form=QFormLayout(opening_group);config.addWidget(opening_group)
        self.book = QLineEdit()
        self.book.setPlaceholderText('Starting position')
        form.addRow('Opening suite', self.book)
        tb=QPushButton('Endgame tablebases for both engines…');tb.clicked.connect(self.shared_tablebases);form.addRow(tb)
        self.tb_status=QLabel();self.tb_status.setWordWrap(True);form.addRow(self.tb_status)
        self.recent_books = QComboBox(); self.recent_books.addItem('Recent opening suites…')
        self.recent_books.addItems(db.get('recent_books',[]))
        self.recent_books.textActivated.connect(lambda text: self.book.setText(text) if text != 'Recent opening suites…' else None)
        form.addRow('Recent books', self.recent_books)
        book_note = QLabel('Leave the opening suite blank to play from the starting position, or choose a PGN or EPD file.')
        book_note.setWordWrap(True); form.addRow(book_note)
        book_browse=QPushButton('Browse opening suite…');book_browse.clicked.connect(self.choose_book)
        form.addRow('',book_browse)
        use_book=QPushButton('Play every book opening twice');use_book.clicked.connect(self.use_full_opening_suite)
        use_book.setToolTip('Set the pair count to the number of opening entries in this book: one game per color for every entry. You can change the pair count afterward.')
        form.addRow('',use_book)
        self.pairs = QSpinBox()
        self.pairs.setRange(1, 100000)
        self.pairs.setValue(100)
        self.pairs.setToolTip('Each pair plays the same opening twice with reversed colors. 100 pairs means 200 games. The suite cycles if the number of pairs exceeds the number of book entries.')
        form.addRow('Opening pairs (2 games each)', self.pairs)
        self.pair_description=QLabel();self.pair_description.setWordWrap(True)
        self.pair_description.setToolTip('Each opening is played exactly twice with colors reversed. Total games = opening pairs × 2.')
        self.pairs.valueChanged.connect(self.update_pair_description)
        form.addRow(self.pair_description)
        self.update_pair_description()

        self.keep_best_changes=QCheckBox('Save previous best lines when the top move changes')
        self.keep_best_changes.setChecked(True)
        self.keep_best_changes.setToolTip('Works even with MultiPV 1. Save the last reported old best line, depth, score and nodes before each top-move change. Repeated changes back to a prior move are kept as separate events. View these in recorded move analysis. Applies to new matches.')
        form.addRow(self.keep_best_changes)
        self.auto_draw = QCheckBox('Automatic draw by evaluation agreement')
        self.auto_draw.setChecked(True)
        self.auto_draw.setToolTip('Starting at the selected move, draw when both engines stay within ±0.30 pawns for 10 consecutive plies (5 full moves). Uses exact rank-1 scores from consecutive completed playing searches. Missing or non-exact scores reset the streak.')
        form.addRow(self.auto_draw)
        self.draw_start = QSpinBox(); self.draw_start.setRange(1, 9999); self.draw_start.setValue(30)
        self.draw_start.setToolTip('Start counting qualifying completed plies at this full move number. Applies to new matches.')
        form.addRow('Start draw rule at move', self.draw_start)
        rule_note = QLabel('Both within ±0.30 pawns · 10 consecutive plies')
        rule_note.setWordWrap(True); form.addRow(rule_note)
        self.checkpoint = QLineEdit('1000000')
        form.addRow('First checkpoint', self.checkpoint)
        self.sprt_enabled=QCheckBox('Enable normalized Elo SPRT monitor for the next match');self.sprt_enabled.setChecked(True)
        form.addRow(self.sprt_enabled)
        self.sprt_h0=QDoubleSpinBox();self.sprt_h0.setRange(-20,20);self.sprt_h0.setValue(0)
        self.sprt_h1=QDoubleSpinBox();self.sprt_h1.setRange(-20,20);self.sprt_h1.setValue(5)
        form.addRow('SPRT H0 (normalized Elo)',self.sprt_h0);form.addRow('SPRT H1 (normalized Elo)',self.sprt_h1)
        self.sprt_alpha=QDoubleSpinBox();self.sprt_beta=QDoubleSpinBox()
        for field in (self.sprt_alpha,self.sprt_beta):field.setDecimals(3);field.setRange(.001,.2);field.setValue(.05)
        form.addRow('SPRT alpha (false positive)',self.sprt_alpha);form.addRow('SPRT beta (false negative)',self.sprt_beta)
        advanced = QGroupBox('Advanced settings')
        advanced.setCheckable(True)
        advanced.setChecked(False)
        adv_layout = QVBoxLayout(advanced)
        adv_body = QWidget()
        adv_form = QFormLayout(adv_body)
        self.seed = QSpinBox()
        self.seed.setRange(0, 2147483647)
        self.randomized = QCheckBox('Randomize openings')
        self.maximum = QLineEdit('')
        self.silence_timeout = QSpinBox();self.silence_timeout.setRange(0,3600);self.silence_timeout.setValue(120)
        adv_form.addRow('Clock move buffer', self.clock_buffer)
        adv_form.addRow('Search silence timeout (seconds; 0 disables)',self.silence_timeout)
        adv_form.addRow('Seed', self.seed)
        adv_form.addRow(self.randomized)
        adv_form.addRow('Maximum checkpoint (blank: unlimited)', self.maximum)
        adv_layout.addWidget(adv_body)
        adv_body.hide()
        advanced.toggled.connect(adv_body.setVisible)
        config.addWidget(advanced)
        analysis_box=QGroupBox('Advanced position analysis');analysis_box.setCheckable(True);analysis_box.setChecked(False)
        box_layout=QVBoxLayout(analysis_box);analysis_body=QWidget();analysis_config=QVBoxLayout(analysis_body)
        box_layout.addWidget(analysis_body);analysis_body.hide();analysis_box.toggled.connect(analysis_body.setVisible)
        config.addWidget(analysis_box)
        button('Compare this position', self.refresh_analysis, analysis_config)
        self.supp_pv = QSpinBox()
        self.supp_pv.setRange(1, 5)
        self.supp_pv.setValue(5)
        analysis_config.addWidget(QLabel('Supplementary MultiPV (separate searches)'))
        analysis_config.addWidget(self.supp_pv)
        self.analysis_kind = QComboBox()
        self.analysis_kind.addItems(['Continuous history', 'Independent checkpoint searches'])
        analysis_config.addWidget(self.analysis_kind)
        button('Queue A + B supplementary searches', self.queue_analysis, analysis_config)

        button('Cancel analysis queue', self.cancel_analysis, analysis_config)
        queue_note = QLabel('Supplementary jobs run only while match is paused. Limits above apply; no expensive searches start automatically.')
        queue_note.setWordWrap(True)
        analysis_config.addWidget(queue_note)
        button('Export JSON / CSV / PGN…', self.export, config)
        config.addStretch()
        self.status = QLabel('Ready · add your UCI engines. No engines bundled.')
        self.status.setWordWrap(True)
        self.statusBar().addPermanentWidget(self.status,1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(config_area)
        scroll.setMinimumWidth(290)
        self.setup_dialog = QDialog(self); self.setup_dialog.setWindowTitle('Match setup')
        self.setup_dialog.resize(680, 800)
        setup_layout = QVBoxLayout(self.setup_dialog)
        setup_layout.addWidget(scroll, 1)
        footer = QHBoxLayout()
        button('Match presets…', self.open_match_presets, footer)
        footer.addStretch()
        button('Close', self.setup_dialog.hide, footer)
        start_button = button('Review && start match', self.start_match, footer)
        start_button.setObjectName('primaryAction')
        start_button.setToolTip('Review the engine settings and opening suite. Pause the current match before starting another.')
        self.start_match_button = start_button
        setup_layout.addLayout(footer)
        self.splitter.setSizes([1000, 500])
        self.config_scroll = scroll
        for signal in (self.book.textChanged, self.seed.valueChanged,
                       self.pairs.valueChanged, self.randomized.toggled):
            signal.connect(self.update_setup_source_label)
        self.workspace.currentIndexChanged.connect(self.change_workspace)
        self.populate_profiles()
        self.restore_settings()
        self.search_mode_changed(None)
        self.workspace.setCurrentIndex(1)
        self.change_workspace(1)
        self.board.wheel_navigated.connect(lambda delta: self.navigate(self.view_game.cursor+delta))
        for key, callback in [('Left', lambda: self.navigate(self.view_game.cursor-1)),
                              ('Right', lambda: self.navigate(self.view_game.cursor+1))]:
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.activated.connect(callback)
        self.refresh_archives()
        self.match_changed()
        self.refresh_engine_names()
        for sequence,action in [('Ctrl+N',self.open_setup),('Ctrl+O',self.open_library),('Ctrl+Shift+S',self.save_match_file),('F9',self.return_live)]:
            shortcut=QShortcut(QKeySequence(sequence),self);shortcut.activated.connect(action)
        if self.tournament.state:self.restore_live_analysis()
        from .help import install_tooltips
        install_tooltips(self)

    def error(self, text):
        self.status.setText(text)
        QMessageBox.warning(self, 'Chess Engine Battle', text)

    def populate_profiles(self):
        if hasattr(self,'welcome'):self.welcome.setVisible(not self.profiles)
        for control in self.engines:
            index = control.currentIndex()
            initial = control.count() == 0
            control.blockSignals(True)
            control.clear()
            for profile in self.profiles:
                control.addItem(profile.name)
                control.setItemData(control.count() - 1, profile.path, Qt.ItemDataRole.ToolTipRole)
            control.setCurrentIndex(0 if initial and self.profiles else index if -1 <= index < len(self.profiles) else -1)
            control.blockSignals(False)
        self.refresh_engine_names()

    def refresh_engine_names(self):
        if hasattr(self,'tb_status'):self.refresh_setup_status()
        for side, control in enumerate(self.engines):
            index = control.currentIndex()
            profile = self.profiles[index] if 0 <= index < len(self.profiles) else None
            control.setToolTip(profile.path if profile else 'Choose a saved profile or load an executable.')
            if not self.tournament.state:
                name = profile.name if profile else 'Choose a UCI engine'
                self.scoreboard.names[side].setText(name)
                self.scoreboard.names[side].setToolTip(name)

    def add_engine_profile(self, parent):
        path, _ = QFileDialog.getOpenFileName(parent, 'Choose chess engine executable',
            self.db.get('engine_directory', ''), 'Windows engine (*.exe);;All files (*)' if sys.platform == 'win32' else 'All files (*)')
        if not path:
            return None
        dialog = ProfileDialog(parent, selected_path=path)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        profile = dialog.profile
        self.profiles.append(profile)
        self.db.put('profiles', [asdict(p) for p in self.profiles])
        self.db.put('engine_directory', str(Path(profile.path).parent))
        self.populate_profiles()
        return profile

    def load_engine(self, side, *, from_setup=False):
        parent = self.setup_dialog if from_setup else self
        profile = self.add_engine_profile(parent)
        if profile is None:
            return
        self.engines[side].setCurrentIndex(len(self.profiles) - 1)
        if len(self.profiles) == 1:
            self.engines[1 - side].setCurrentIndex(0)
        self.status.setText('Engine ready: ' + profile.name + '. Both sides can use the same engine with different search budgets.')
        if not from_setup:
            self.workspace.setCurrentIndex(0)
        self.save_settings()

    def unload_engine(self, side):
        if self.tournament.active:
            self.error('Pause the match before unloading an engine.');return
        self.cancel_analysis()
        self.analysis.engine.connection.close()
        self.tournament.search.engine.connection.close()
        self.engines[side].setCurrentIndex(-1)
        self.status.setText('Engine '+'AB'[side]+' unloaded. Its saved settings and game history are retained. Choose a saved engine or open another file.')
        self.refresh_analysis()
        self.save_settings()

    def add_profile(self):
        if not self.profiles or self.engines[0].currentIndex()<0:
            self.status.setText('Select a saved Engine A first, or use Load Engine A.');return
        source = self.profiles[self.engines[0].currentIndex()] if self.profiles else None
        dialog = ProfileDialog(self, source)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.profiles.append(dialog.profile)
            self.db.put('profiles', [asdict(p) for p in self.profiles])
            self.populate_profiles()
            self.engines[1].setCurrentIndex(len(self.profiles)-1)

    def edit_profile(self):
        if not self.profiles or self.engines[0].currentIndex()<0: return
        index = self.engines[0].currentIndex()
        dialog = ProfileDialog(self, self.profiles[index])
        if dialog.exec() == QDialog.DialogCode.Accepted:
            dialog.profile.id = self.profiles[index].id
            self.profiles[index] = dialog.profile
            self.db.put('profiles', [asdict(p) for p in self.profiles])
            self.populate_profiles()

    def remove_profile(self):
        if not self.profiles or self.engines[0].currentIndex()<0: return
        if QMessageBox.question(self, 'Remove profile', 'Remove this profile? Historical searches are retained.') != QMessageBox.StandardButton.Yes: return
        removed = self.engines[0].currentIndex()
        selections = [c.currentIndex() for c in self.engines]
        self.profiles.pop(removed)
        self.db.put('profiles', [asdict(p) for p in self.profiles]); self.populate_profiles()
        for control, index in zip(self.engines, selections):
            control.setCurrentIndex(-1 if index == removed else index - 1 if index > removed else index)
        self.save_settings()

    def swap_budgets(self):
        a,b = [c.text() for c in self.budgets]
        self.budgets[0].setText(b); self.budgets[1].setText(a)

    def refresh_setup_status(self):
        rows=[]
        for side,control in enumerate(self.engines):
            index=control.currentIndex()
            if 0<=index<len(self.profiles):
                p=self.profiles[index];path=next((v for k,v in p.options.items() if k.lower()=='syzygypath' and v),'Not configured')
                rows.append(f"Engine {'AB'[side]} · Hash {p.options.get('Hash','engine default')} MB · Threads {p.options.get('Threads','engine default')} · Syzygy: {path}")
        self.tb_status.setText('\n'.join(rows) or 'Select engines to configure their tablebases and settings. Changes apply to the next new match.')

    def edit_engine_settings(self,side):
        index=self.engines[side].currentIndex()
        if index<0:self.error('Load an engine first.');return
        original=self.profiles[index]
        dialog=ProfileDialog(self.setup_dialog, existing=original)
        for group in dialog.findChildren(QGroupBox):
            if group.title().startswith('Engine options'):group.setChecked(True)
        QTimer.singleShot(0,dialog.validate)
        if dialog.exec()==QDialog.DialogCode.Accepted:
            different_engine = Path(dialog.profile.path).resolve() != Path(original.path).resolve()
            if different_engine or self.engines[1-side].currentIndex()==index:
                if not different_engine:
                    dialog.profile.name=dialog.profile.name+' · '+ 'AB'[side]
                self.profiles.append(dialog.profile);self.populate_profiles();self.engines[side].setCurrentIndex(len(self.profiles)-1)
            else:
                dialog.profile.id=original.id;self.profiles[index]=dialog.profile
                self.populate_profiles()
            self.db.put('profiles',[asdict(p) for p in self.profiles])
            self.save_settings()
        self.refresh_setup_status()

    def open_setup(self):
        self.refresh_setup_status()
        self.setup_dialog.show(); self.setup_dialog.raise_(); self.setup_dialog.activateWindow()

    def open_round_robin_setup(self):
        if self.tournament.active or self.experiment.active:
            QMessageBox.information(self.setup_dialog, 'Round-robin tournament',
                                    'Pause the current match before setting up a tournament.')
            return
        self.setup_dialog.hide()
        self.workspace.setCurrentIndex(4)
        self.scaling.round_robin_button.click()

    def reset_view(self):
        self.setup_dialog.hide();self.clear_live_preview()
        self.workspace.setCurrentIndex(1)
        self.splitter.setSizes([1000,500]);self.board_splitter.setSizes([600,230])
        self.games_body.parentWidget().setChecked(False)
        self.full_variations.setChecked(False);self.game_filter.clear()
        self.games_table._restore_widths=None;self.games_table.fit_columns()
        self.dual.setChecked(False)
        if self.tournament.state:self.return_live()
        self.save_settings()

    def shared_tablebases(self):
        from .tablebases import TablebaseDialog
        try:profiles=self.selected_profiles()
        except ValueError as exc:self.error(str(exc));return
        was_active=self.tournament.active
        if was_active:self.tournament.pause()
        try:
            dialog=TablebaseDialog(profiles,self)
            if dialog.exec()!=QDialog.DialogCode.Accepted:return
            for configured in dialog.profiles:
                for i,profile in enumerate(self.profiles):
                    if profile.id==configured.id:self.profiles[i]=configured
            self.db.put('profiles',[asdict(p) for p in self.profiles])
            self.status.setText('For the next new match: '+'; '.join(dialog.messages))
            self.refresh_setup_status()
            if any('unsupported' in message for message in dialog.messages):
                QMessageBox.information(self,'Tablebase support','For the next new match:\n'+'\n'.join(dialog.messages))
        finally:
            if was_active:self.tournament.resume()

    def open_diagnostics(self):
        from .diagnostics import show_diagnostics
        show_diagnostics(self)

    def open_match_presets(self):
        from .review_tools import conditions_dialog
        conditions_dialog(self)

    def go_to_move(self):
        if not self.view_game.moves: return
        initial=Game(self.view_game.initial_fen).board.native
        labels=['Starting position']
        for i,san in enumerate(self.view_game.sans):
            half=i+(0 if initial.turn else 1)
            labels.append(f"{initial.fullmove_number+half//2}{'.' if half%2==0 else '…'} {san}")
        selected,ok=QInputDialog.getItem(self,'Go to recorded move','Move:',labels,self.view_game.cursor,False)
        if ok:self.navigate(labels.index(selected))

    def export_move_stats(self):
        state=self.tournament.state
        if not state:return
        index=self.game_selector.currentIndex()
        if not 0<=index<len(state['games']):return
        path,_=QFileDialog.getSaveFileName(self,'Export selected game statistics',f'Game {index+1} statistics.csv','CSV (*.csv)')
        if not path:return
        if not Path(path).suffix:path+='.csv'
        try:
            from .review_tools import export_move_statistics
            export_move_statistics(state['games'][index],self.db,path)
            self.status.setText('Exported move statistics to '+path)
        except (OSError,ValueError) as exc:self.error(str(exc))

    def toggle_pause(self):
        if self.experiment.active:
            self.experiment.pause()
        elif self.tournament.active:
            self.tournament.pause()
        else:
            self.resume()

    def change_workspace(self, index):
        if index in self.nav_buttons:self.nav_buttons[index].setChecked(True)
        if index == 0:
            self.open_setup()
            self.workspace.setCurrentIndex(1)
            return
        self.live_area.setVisible(index == 1)
        self.live_scroller.setVisible(index == 1)
        self.tabs.setVisible(index != 1)
        primary = {2: self.comparison_tab, 3: self.results_tab, 4: self.experiment_tab}
        allowed = {
            2: {self.comparison_tab, self.evolution_tab, self.eval_tab, self.candidates_tab},
            3: {self.results_tab},
            4: {self.experiment_tab},
        }.get(index, set())
        if allowed:
            for tab in allowed:
                self.tabs.setTabVisible(tab, True)
            self.tabs.setCurrentIndex(primary[index])
            for tab in range(self.tabs.count()):
                self.tabs.setTabVisible(tab, tab in allowed)
        self.tabs.tabBar().setVisible(index == 2)
        self.update_analysis_controls()

    def update_analysis_controls(self):
        comparison = self.workspace.currentIndex() == 2 and self.tabs.currentIndex() == self.comparison_tab
        self.comparison.setVisible(comparison)
        for control in self.analysis_controls:
            control.setVisible(comparison)
        self.ratio.setVisible(comparison and self.link.currentIndex() == 2)

    def open_archive(self):
        sid = self.archive_selector.currentData()
        if not sid:
            return
        state = self.db.get('tournament:' + sid)
        if state is None:
            self.status.setText('This match is no longer in the library.')
            return
        if self.experiment.active or self.tournament.active:
            if self.experiment.active:
                self.experiment.pause()
            else:
                self.tournament.pause()
            if self.tournament.state['id'] == sid:
                state = self.tournament.state
        self.cancel_analysis()
        self.tournament.state = state
        self.tournament.restore_game()
        self.follow_live = True
        self.tournament.save()
        if not self.tournament.state.get('review_only'):
            profiles = [Profile(**p) for p in self.tournament.state['profiles']]
            for side, profile in enumerate(profiles):
                index = next((i for i,p in enumerate(self.profiles) if p.fingerprint() == profile.fingerprint()), -1)
                if index < 0:
                    self.profiles.append(profile); self.populate_profiles(); index = len(self.profiles)-1
                self.engines[side].setCurrentIndex(index)
            self.db.put('profiles',[asdict(p) for p in self.profiles])
        self._live_game_id = None
        for panel in self.live_panels:panel.clear()
        self.workspace.setCurrentIndex(1)
        self.match_changed(refresh_view=True)
        self.restore_live_analysis()
        self.games_body.parentWidget().setChecked(True)

    @staticmethod
    def archive_description(state):
        from .statistics import dashboard
        from datetime import datetime

        def condition(side):
            profile = state['profiles'][side]['name']
            limit = state.get('limits', [{}, {}])[side]
            mode, value = limit.get('mode'), limit.get('value')
            if mode == 'nodes' and value is not None:
                budget = f"{value:,} nodes"
            elif mode == 'depth':
                budget = f"depth {value}"
            elif mode == 'movetime' and value is not None:
                budget = f"{value:g} sec/move"
            elif mode == 'clock' and value is not None:
                budget = f"{value / 60000:g} min + {limit.get('increment_ms', 0) / 1000:g} sec"
            else:
                budget = 'limit unavailable'
            pv = state.get('multipv_by_side', [state.get('multipv', 1)] * 2)[side]
            return f"{profile} ({budget}, MultiPV {pv})"

        summary = dashboard(state)
        estimate = summary['elo']
        if estimate is None:
            elo_text = 'Elo unavailable'
        elif not math.isfinite(estimate):
            elo_text = 'Elo unbounded (one-sided results)'
        else:
            elo_text = f"A − B {estimate:+.0f} Elo (estimate)"
        date = datetime.fromtimestamp(state['created_at']).strftime('%b %d, %Y %H:%M') if state.get('created_at') else 'Earlier match'
        book = state.get('opening_book')
        book_text = Path(book).name if book else ('Starting position' if book == '' else 'Opening book not recorded')
        default_title = ' vs '.join(p['name'] for p in state['profiles'])
        title = state.get('name')
        matchup = f"A {condition(0)} vs B {condition(1)}"
        if title and title != default_title:
            matchup = f"{title}\n{matchup}"
        completed = summary['wins'] + summary['losses'] + summary['draws']
        return (f"{matchup}\n{elo_text} · {completed}/{len(state['games'])} games · "
                f"{book_text} · {date}")

    def refresh_archives(self):
        self.archive_selector.clear()
        self.archive_selector.addItem('Select a saved tournament…',None)
        matches = sorted(self.db.archives(), key=lambda state: state.get('created_at') or 0, reverse=True)
        for state in matches:
            self.archive_selector.addItem(self.archive_description(state), state['id'])

    def save_match_file(self):
        if not self.tournament.state:return
        was_active = self.tournament.active
        self.tournament.pause()
        try:
            from datetime import datetime
            suggestion = 'Engine match '+datetime.now().strftime('%Y-%m-%d %H%M')+'.cebattle'
            path,_ = QFileDialog.getSaveFileName(self,'Save tournament with all analysis',suggestion,'Chess Engine Battle match (*.cebattle)')
            if not path:return
            if not Path(path).suffix:path += '.cebattle'
            snapshot = json.loads(json.dumps(self.tournament.state))
            snapshot['name'] = Path(path).stem
            write_match(self.db,snapshot,path)
            self.tournament.state['name'] = snapshot['name']; self.tournament.save()
            self.refresh_archives()
            self.status.setText(f'Saved match and recorded engine analysis to {path}')
        except (ValueError,OSError) as exc:self.error(str(exc))
        finally:
            if was_active:self.tournament.resume()

    def opening_inputs(self):
        return self.book.text(), self.pairs.value(), self.seed.value(), self.randomized.isChecked()

    def set_setup_source(self, state):
        self.setup_source = state
        self.saved_opening_inputs = self.opening_inputs() if state else None
        self.update_setup_source_label()

    def update_setup_source_label(self):
        state = self.setup_source
        if state and self.opening_inputs() == self.saved_opening_inputs:
            self.setup_source_label.setText(
                f"Using the saved schedule of {len(state['games'])} games. "
                "Change the opening suite, pairs, seed or randomization to build a new schedule."
            )
            self.setup_source_label.show()
        else:
            self.setup_source_label.hide()

    def use_match_setup(self, state):
        from .review_tools import apply_conditions, local_profile_for_match, recorded_conditions

        try:
            conditions = recorded_conditions(state)
            choices = [local_profile_for_match(self.profiles, profile) for profile in state['profiles']]
        except (KeyError, TypeError, ValueError) as exc:
            self.error(f'Could not restore match setup: {exc}')
            return False

        apply_conditions(self, conditions)
        for combo, choice in zip(self.engines, choices):
            combo.setCurrentIndex(choice)
        self.set_setup_source(state)
        self.save_settings()
        self.open_setup()
        missing = [f'Engine {"AB"[side]} ({state["profiles"][side]["name"]})'
                   for side, choice in enumerate(choices) if choice < 0]
        if missing:
            QMessageBox.information(self.setup_dialog, 'Choose local engines',
                                    'Load or select a matching local profile for ' + ' and '.join(missing) +
                                    '. The recorded executable or network files could not be verified.')
        return True

    def open_library(self):
        dialog = QDialog(self)
        dialog.setWindowTitle('Saved matches')
        dialog.resize(850, 540)
        layout = QVBoxLayout(dialog)
        search = QLineEdit()
        search.setPlaceholderText('Find by engine, depth, nodes, MultiPV or opening book')
        search.setAccessibleName('Filter saved matches')
        search.setToolTip('Search engine names, settings and opening books. Every typed word must match.')
        search.setClearButtonEnabled(True)
        layout.addWidget(search)
        count = QLabel()
        count.setObjectName('muted')
        layout.addWidget(count)
        matches = QListWidget()
        matches.setObjectName('matchLibrary')
        matches.setWordWrap(True)
        matches.setResizeMode(QListWidget.ResizeMode.Adjust)
        matches.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        layout.addWidget(matches, 1)

        def filter_matches():
            import re
            query = search.text().casefold().replace(',', '')
            terms = re.findall(r'(?:depth|multipv)\s+\d+|\S+', query)
            first = None
            visible = 0
            for i in range(matches.count()):
                row = matches.item(i)
                contents = row.text().casefold().replace(',', '')
                show = all(term in contents for term in terms)
                row.setHidden(not show)
                if show:
                    visible += 1
                    if first is None:
                        first = row
            current = matches.currentItem()
            if current is None or current.isHidden():
                matches.setCurrentItem(first)
            if visible:
                count.setText(f'{visible} of {matches.count()} saved matches · Newest first')
            else:
                count.setText('No matches fit your search.' if matches.count() else 'No saved matches yet.')
            open_button.setEnabled(visible > 0)
            setup_button.setEnabled(visible > 0)

        def refresh():
            self.refresh_archives()
            matches.clear()
            for i in range(1, self.archive_selector.count()):
                row = QListWidgetItem(self.archive_selector.itemText(i))
                row.setToolTip(row.text())
                row.setData(Qt.ItemDataRole.UserRole, self.archive_selector.itemData(i))
                matches.addItem(row)
            filter_matches()

        def open_selected():
            row = matches.currentItem()
            if not row or row.isHidden():return
            self.archive_selector.setCurrentIndex(self.archive_selector.findData(row.data(Qt.ItemDataRole.UserRole)))
            self.open_archive(); dialog.accept()
        def use_setup():
            row = matches.currentItem()
            if row is None or row.isHidden():
                return
            state = self.db.get('tournament:' + row.data(Qt.ItemDataRole.UserRole))
            if state and self.use_match_setup(state):
                dialog.accept()
                self.setup_dialog.raise_()
                self.setup_dialog.activateWindow()

        def import_file():
            path,_ = QFileDialog.getOpenFileName(dialog,'Open saved match file',filter='Chess Engine Battle match (*.cebattle);;All files (*)')
            if not path:return
            try:
                sid = read_match(self.db,path)
                search.clear()
                refresh()
                for i in range(matches.count()):
                    if matches.item(i).data(Qt.ItemDataRole.UserRole) == sid:matches.setCurrentRow(i);break
                open_selected()
            except (ValueError,OSError,KeyError,TypeError,AttributeError,sqlite3.Error) as exc:self.error(f'Could not open match file: {exc}')
        controls = QHBoxLayout(); layout.addLayout(controls)
        open_button = button('Open selected match', open_selected, controls)
        open_button.setObjectName('primaryAction')
        setup_button = button('Use this setup', use_setup, controls)
        setup_button.setToolTip('Fill Match Setup from this match so you can start a new comparison.')
        button('Open match file…',import_file,controls)
        button('Close',dialog.reject,controls)
        matches.itemActivated.connect(lambda _: open_selected())
        search.textChanged.connect(filter_matches)
        open_button.setDefault(True)
        refresh()
        search.setFocus()
        dialog.exec()

    def filter_games(self):
        self.games_table.proxy.setFilterFixedString(self.game_filter.text())

    def table_game(self, row, col):
        self.select_game(self.games_table.source_row(row))

    def inspect_candidate(self, side, record, rank):
        self.graph_select(side,record)
        self.panels[side].pv_rank.setValue(rank)

    def selected_profiles(self):
        if not self.profiles or any(c.currentIndex()<0 for c in self.engines):
            raise ValueError('Choose an engine for both A and B. Use the Load Engine buttons or select saved profiles.')
        return [self.profiles[c.currentIndex()] for c in self.engines]

    def update_pair_description(self):
        self.pair_description.setText(f'{self.pairs.value()} opening pairs = {self.pairs.value()*2} games. Each selected opening gets two games with colors swapped. Extra pairs repeat the suite.')

    def search_modes(self):
        a, b = self.mode.currentText(), self.mode_b.currentText()
        return a, a if b == 'Same as A' else b

    def apply_clock_preset(self, index):
        preset = self.clock_preset.itemData(index)
        if preset is None:
            return
        for side, mode in enumerate(self.search_modes()):
            if mode == 'clock':
                self.clock_bases[side].setValue(preset[0])
                self.clock_increments[side].setValue(preset[1])
        self.clock_preset.setCurrentIndex(0)

    def apply_clock_odds(self, index):
        odds = self.clock_odds.itemData(index)
        self.clock_odds.setCurrentIndex(0)
        if odds is None or self.search_modes() != ('clock', 'clock'):
            return
        side, factor = odds
        reference_ms = round(self.clock_bases[1 - side].value() * 60000)
        base_ms = round(reference_ms * factor)
        if not 1 <= base_ms <= 2**31 - 1:
            self.error('Choose a positive starting time that fits the clock limit after applying these odds.')
            return
        self.clock_bases[side].setValue(base_ms / 60000)

    def search_mode_changed(self, _mode):
        modes = self.search_modes()
        self.limit_form.setRowVisible(self.clock_preset, 'clock' in modes)
        self.limit_form.setRowVisible(self.clock_odds, modes == ('clock', 'clock'))
        for side, (field, mode) in enumerate(zip(self.budgets, modes)):
            timed = mode == 'clock'
            previous = self.budget_modes[side]
            if previous != mode:
                if previous in self.budget_by_mode[side]:
                    self.budget_by_mode[side][previous] = field.text()
                if not timed:
                    field.setText(self.budget_by_mode[side][mode])
                self.budget_modes[side] = mode
            field.setEnabled(not timed)
            self.limit_form.setRowVisible(field, not timed)
            self.limit_form.setRowVisible(self.clock_fields[side], timed)
            label = self.limit_form.labelForField(field)
            guidance = {
                'depth': ('search depth', 'Enter the search depth in plies. For depth 12, enter 12.'),
                'nodes': ('node limit', 'Enter nodes per move. 100K means 100,000 nodes.'),
                'movetime': ('seconds per move', 'Enter seconds per move, such as 0.5 or 10.'),
                'clock': ('budget', 'Set the base time and increment in this engine’s clock row.'),
            }
            unit, tip = guidance[mode]
            label.setText(f'Engine {"AB"[side]} {unit}')
            label.setToolTip(tip)
            field.setToolTip(tip)
        self.ratio_button.setVisible(modes == ('nodes', 'nodes'))
        self.swap_budget_button.setVisible(modes[0] == modes[1] and modes[0] != 'clock')

    def update_clocks(self):
        state=self.tournament.state
        selected=self.game_selector.currentIndex() if hasattr(self,'game_selector') else -1
        live_index=state.get('index',-1) if state else -1
        reviewing=bool(state and selected >= 0 and (not self.follow_live or selected != live_index or self.view_game.cursor < len(self.view_game.moves)))
        if reviewing:
            game_item=state['games'][selected]
            cursor=self.view_game.cursor
            remaining_by_side={}
            links=game_item.get('move_searches',{})
            for ply in sorted((int(key) for key in links if int(key) <= cursor), reverse=True):
                payload=links[str(ply)].get('clock_after',{}).get('remaining_ns',{})
                if payload:
                    remaining_by_side=payload
                    break
            if not remaining_by_side and cursor == 0:
                first=next((links[key] for key in sorted(links,key=int) if links[key].get('clock_before')),None)
                if first: remaining_by_side=first['clock_before'].get('remaining_ns',{})
            def historical(side):
                color=1 if (side == 0) == game_item['a_white'] else -1
                value=remaining_by_side.get(str(color),remaining_by_side.get(color))
                if value is None: return '—'
                ms=max(0,int(value))//1_000_000
                return f'{ms//60000:02d}:{ms//1000%60:02d}.{ms%1000//100}'
            self.scoreboard.set_clocks(historical(0),historical(1))
            for clock_label in self.scoreboard.clocks:
                clock_label.setToolTip('Recorded clock after the selected move, including increment. A dash means no clock was recorded.')
            self.clock_label.setText('Reviewed clocks · after selected move' if remaining_by_side else 'Clock history unavailable for this game')
            return
        clock=self.tournament.clock
        if not clock:self.clock_label.clear();self.scoreboard.set_clocks('','');return
        def label(color):
            if color not in clock.remaining:
                return "—"
            milliseconds=clock.left(color)//1_000_000
            return f'{milliseconds//60000:02d}:{milliseconds//1000%60:02d}.{milliseconds%1000//100}'
        item=self.tournament.state['games'][self.tournament.state['index']]
        for clock_label in self.scoreboard.clocks:
            clock_label.setToolTip('Live remaining game time. Review a move to show recorded clocks; Follow live game restores these live clocks.')
        self.scoreboard.set_clocks(label(1 if item['a_white'] else -1),label(-1 if item['a_white'] else 1))
        self.clock_label.setText(f'Live clocks · White {label(1)}   |   Black {label(-1)}')

    def limits(self):
        result = []
        for side, mode in enumerate(self.search_modes()):
            try:
                if mode == 'clock':
                    limit = Limit(mode, round(self.clock_bases[side].value() * 60000),
                                  round(self.clock_increments[side].value() * 1000))
                else:
                    budget = self.budgets[side].text()
                    limit = Limit(mode, float(budget) if mode == 'movetime' else parse_budget(budget))
                limit.validate()
            except (ValueError, ArithmeticError) as exc:
                raise ValueError(f'Engine {"AB"[side]}: enter a valid {mode} limit. '
                                 f'{self.budgets[side].toolTip()}') from exc
            result.append(limit)
        return result

    def bounds(self):
        from .history import Checkpoints
        start = parse_budget(self.checkpoint.text())
        maximum = int(self.maximum.text()) if self.maximum.text().strip() else None
        Checkpoints(start, maximum)
        return start, maximum

    def apply_ratio(self):
        try:
            if self.search_modes() != ('nodes', 'nodes'):
                raise ValueError('Node ratios require fixed nodes mode')
            from decimal import Decimal
            value = Decimal(parse_budget(self.budgets[0].text())) * Decimal(self.ratio.currentText())
            if value <= 0 or value != int(value):
                raise ValueError('Ratio must produce a positive integer node budget')
            self.budgets[1].setText(str(int(value)))
        except Exception as exc:
            self.error(str(exc))

    def use_full_opening_suite(self):
        try:
            count=len(openings(self.book.text()))
            self.pairs.setValue(count)
            self.status.setText(f'{count} opening entries selected: {count*2} games with colors reversed.')
        except (ValueError,OSError) as exc:self.error(str(exc))

    def choose_book(self):
        path, _ = QFileDialog.getOpenFileName(self, 'Choose opening suite', filter='Opening suites (*.pgn *.epd)')
        if path:
            try:
                fens = openings(path)
                self.book.setText(path)
                self.status.setText(f'Validated {len(fens)} opening positions. First: {fens[0]}')
                self.board.show_preview(Board(str(fens[0])), caption='Opening preview')
                recent = self.db.get('recent_books', [])
                self.db.put('recent_books', ([path]+[p for p in recent if p != path])[:10])
            except (ValueError, OSError) as exc:
                self.error(str(exc))

    def prepared_match(self, shared=None, *, matchup=None, opening_setup=None):
        from .adjudication import DEFAULT_RULE
        from .review_tools import replay_openings
        from .sequential import start_test

        profiles, limits = matchup if matchup is not None else (self.selected_profiles(), self.limits())
        source = self.setup_source
        if shared is None:
            checkpoint, maximum = self.bounds()
            seed = self.seed.value()
            if opening_setup is not None:
                book, pairs = opening_setup
                games = schedule(openings(book), pairs, seed, self.randomized.isChecked())
            elif source and self.opening_inputs() == self.saved_opening_inputs:
                games = replay_openings(source['games'])
                book = source.get('opening_book')
            else:
                book = self.book.text().strip()
                games = schedule(openings(book), self.pairs.value(), seed, self.randomized.isChecked())
            draw_rule = dict(source.get('draw_rule', DEFAULT_RULE) if source else DEFAULT_RULE)
            draw_rule.update(enabled=self.auto_draw.isChecked(), after_move=self.draw_start.value())
            sprt = start_test(self.sprt_h0.value(), self.sprt_h1.value(),
                              self.sprt_alpha.value(), self.sprt_beta.value()) if self.sprt_enabled.isChecked() else None
        else:
            checkpoint, maximum = shared['checkpoint'], shared.get('maximum')
            seed, book = shared.get('seed', 0), shared.get('opening_book')
            games = replay_openings(shared['games'])
            draw_rule = dict(shared.get('draw_rule', DEFAULT_RULE))
            previous = shared.get('sprt')
            sprt = start_test(**{key: previous[key] for key in ('h0', 'h1', 'alpha', 'beta')}) if previous else None

        multipv_a, multipv_b = (1, 1) if matchup is not None else (self.play_pv.value(), self.play_pv_b.value())
        state = new_match_state(profiles, limits, games, multipv_a, checkpoint,
                                maximum, seed, multipv_b=multipv_b)
        state.update(
            opening_book=book,
            randomized_openings=self.randomized.isChecked() if shared is None else shared.get('randomized_openings', False),
            silence_timeout_ms=self.silence_timeout.value() * 1000 if shared is None else shared.get('silence_timeout_ms', 120000),
            clock_buffer_seconds=self.clock_buffer.value() if shared is None else shared.get('clock_buffer_seconds', 0.2),
            save_best_changes=self.keep_best_changes.isChecked() if shared is None else shared.get('save_best_changes', True),
            draw_rule=draw_rule,
        )
        rules_source = shared if shared is not None else source
        if rules_source and 'max_plies' in rules_source:
            state['max_plies'] = rules_source['max_plies']
        if sprt:
            state['sprt'] = sprt
        return state

    def start_match(self):
        from .studio import describe_limit

        try:
            state = self.prepared_match()
            description = '\n'.join(
                f"Engine {'AB'[side]} · {profile['name']} · {describe_limit(state['limits'][side])}"
                f" · MultiPV {playing_multipv(state, side)}"
                f"\nThreads {profile['options'].get('Threads', 'default')} · Hash {profile['options'].get('Hash', 'default')}"
                f" · Tablebases {next((v for k, v in profile['options'].items() if k.lower() == 'syzygypath' and v), 'not configured')}"
                for side, profile in enumerate(state['profiles'])
            )
            book = state['opening_book']
            opening_text = Path(book).name if book else ('Saved opening schedule' if book is None else 'Starting position')
            description += f"\n\n{len(state['games'])} games · {opening_text} · Checkpoints from {state['checkpoint']:,} nodes"
            if any(limit['mode'] == 'clock' for limit in state['limits']):
                description += f"\nMove buffer {state['clock_buffer_seconds']:.2f} seconds"
            rule = state['draw_rule']
            if rule['enabled']:
                description += (f"\nAutomatic draw · from move {rule['after_move']}, within ±{rule['draw_cp']/100:g}"
                                f" for {rule['consecutive_plies']} consecutive plies")
            else:
                description += '\nAutomatic evaluation draw off'
            if sprt := state.get('sprt'):
                description += (f"\nSPRT monitor · H0 {sprt['h0']:+g}, H1 {sprt['h1']:+g} nElo"
                                f" · alpha {sprt['alpha']:.1%}, beta {sprt['beta']:.1%}. Schedule continues after a decision.")
            if QMessageBox.question(self, 'Match configuration', description+'\n\nStart this match?') != QMessageBox.StandardButton.Yes:
                return
            self.cancel_analysis()
            self.tournament.load_new(state)
            self.follow_live = True
            self.save_settings()
            self.setup_dialog.hide()
            self.workspace.setCurrentIndex(1)
            self.tournament.resume()
        except (ValueError, OSError, ArithmeticError) as exc:
            self.error(str(exc))

    def resume(self):
        self.cancel_analysis()
        self.workspace.setCurrentIndex(1)
        if self.experiment.owns_current_condition():
            self.experiment.resume()
        else:
            self.tournament.resume()

    def adjudicate_game(self):
        if self.tournament.state and self.tournament.state.get('review_only'):
            self.error('Imported match copies open for review only.')
            return
        if not self.tournament.game or self.tournament.game.outcome:
            self.error('There is no unfinished current game to adjudicate.'); return
        was_active = self.tournament.active
        self.tournament.pause()
        dialog = QDialog(self); dialog.setWindowTitle('Adjudicate current game')
        layout = QVBoxLayout(dialog); form = QFormLayout(); layout.addLayout(form)
        choice = QComboBox(); choice.addItems(['Use both engines’ evaluations', 'Draw', 'White wins', 'Black wins'])
        form.addRow('Result', choice)
        draw = QDoubleSpinBox(); draw.setRange(0, 10); draw.setValue(0.5); draw.setSuffix(' pawns')
        win = QDoubleSpinBox(); win.setRange(0.01, 100); win.setValue(2.0); win.setSuffix(' pawns')
        form.addRow('Draw: both within ±', draw); form.addRow('Win: both favor same side by at least', win)
        note = QLabel('The match is paused while you choose. Uses each engine’s latest completed playing search from the last two plies, normalized to White’s perspective. If scores are missing or disagree, the game continues. Explicit results override the evaluations. Applies to the current game; the match then continues.')
        note.setWordWrap(True); layout.addWidget(note)
        controls = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        controls.button(QDialogButtonBox.StandardButton.Ok).setText('Adjudicate game')
        controls.accepted.connect(dialog.accept); controls.rejected.connect(dialog.reject); layout.addWidget(controls)
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:return
            if draw.value() >= win.value() and choice.currentIndex() == 0:
                raise ValueError('The win threshold must be greater than the draw threshold.')
            self.tournament.adjudicate([None, '1/2-1/2', '1-0', '0-1'][choice.currentIndex()],
                draw_cp=round(draw.value()*100), win_cp=round(win.value()*100))
        except ValueError as exc:self.error(str(exc))
        finally:
            if was_active:self.tournament.resume()

    def match_changed(self, *, refresh_view=False):
        state = self.tournament.state
        self.jump_move_button.setEnabled(bool(state))
        self.export_stats_button.setEnabled(bool(state))
        self.onboarding.setVisible(not bool(state))
        self.analysis_heading.setVisible(bool(state))
        self.live_hint.setVisible(bool(state))
        self.live_actions.setVisible(bool(state))
        self.start_match_button.setEnabled(not self.tournament.active)
        self.result_cards.setVisible(bool(state))
        for card in self.live_analysis_cards:card.setVisible(bool(state))
        for control in (self.game_selector,self.previous_game_button,self.next_game_button):control.setVisible(bool(state))
        self.setup_button.setText('New match…' if state else 'Set up match…')
        self.pause_button.setText('Pause' if self.tournament.active else 'Resume')
        is_paused = bool(state and not state.get('review_only') and state.get('index', 0) < len(state.get('games', [])) and not self.tournament.active)
        self.pause_status.setText('PAUSED' if is_paused else '')
        self.pause_status.setVisible(is_paused)
        self.save_match_button.setEnabled(bool(state))
        if state:
            from .statistics import dashboard
            statistics_key = (state['id'], tuple(game['result'] for game in state['games']))
            results_changed = getattr(self, '_statistics_key', None) != statistics_key
            if results_changed:
                self._dashboard = dashboard(state)
            summary = self._dashboard
            a_wins, b_wins, draws = summary['wins'], summary['losses'], summary['draws']
            complete = a_wins + b_wins + draws
            mode = 'REVIEW ONLY' if state.get('review_only') else 'RUNNING' if self.tournament.active else ('COMPLETED' if complete == len(state['games']) else 'PAUSED')
            self.score_label.setText(f"A {a_wins+draws/2:g}  —  {b_wins+draws/2:g} B   ·   A wins {a_wins} / draws {draws} / B wins {b_wins}")
            self.score_label.setToolTip(f"Engine A: {state['profiles'][0]['name']}\nEngine B: {state['profiles'][1]['name']}\nWins earn one point; draws earn half a point each. Scores follow engine A/B when colors swap.")
            self.match_banner.setText(f"{mode}   •   {complete} of {len(state['games'])} games completed   •   Changes are saved automatically")
            self.scoreboard.update_match(state,summary);self.result_cards.update_match(summary);self.history_result_cards.update_match(summary)
            e=summary['elo']
            estimate='not enough games' if e is None else (f'{e:+.0f} Elo' if math.isfinite(e) else ('unbounded positive' if e>0 else 'unbounded negative'))
            self.score_label.setToolTip(self.score_label.toolTip()+'\nW/L/D = wins/losses/draws. Pair tallies use completed color-reversed two-game pairs only. Rough Elo uses all completed game points (A minus B), is unstable for small samples, and is not a formal rating. All wins or all losses have no finite estimate.')
            self.results_summary.setToolTip(self.score_label.toolTip())
            self.result_cards.setToolTip(self.score_label.toolTip());self.history_result_cards.setToolTip(self.score_label.toolTip())
            self.results_summary.setText(f"Match results · W/L/D = wins/losses/draws\nGames W/L/D: A {summary['wins']}/{summary['losses']}/{summary['draws']} · B {summary['losses']}/{summary['wins']}/{summary['draws']}\nCompleted pairs W/L/D: A {summary['pair_wins']}/{summary['pair_losses']}/{summary['pair_draws']} · B {summary['pair_losses']}/{summary['pair_wins']}/{summary['pair_draws']} · Rough A−B: {estimate}")
        self.pause_button.setEnabled(bool(state and state['index'] < len(state['games'])))
        if state and state.get('review_only'):
            self.pause_button.setText('Review only'); self.pause_button.setEnabled(False)
            self.pause_button.setToolTip('This portable copy is open for review. To play a new match, select your local engines in Match setup.')
        else:
            self.pause_button.setToolTip('Pause engine searches and freeze both clocks. Resume continues the current local match.')
        self.clock_label.hide()
        self.adjudicate_button.setEnabled(bool(state and not state.get('review_only')
                                               and self.tournament.game and not self.tournament.game.outcome))
        if not state:
            self.games_table.hide();self.game_filter.hide()
            self.show_game()
            return
        self.games_table.show();self.game_filter.show()
        self.game_selector.blockSignals(True)
        current = self.game_selector.currentIndex()
        if self.game_selector.count() != len(state['games']):
            self.game_selector.clear()
            self.game_selector.addItems([str(i+1) for i in range(len(state['games']))])
        index = min(state['index'], len(state['games'])-1) if self.follow_live else max(0, current)
        self.game_selector.setCurrentIndex(index)
        picker_changed=getattr(self,'_picker_tournament_id',None)!=state['id']
        rows=range(len(state['games'])) if picker_changed else {state['index'],state['index']-1,current,getattr(self,'_browser_index',0)}
        self._picker_tournament_id=state['id']
        if picker_changed: self._draw_eval_cache = {}
        for row in rows:
            if not 0<=row<len(state['games']):continue
            item=state['games'][row]
            status={'1-0':'White won','0-1':'Black won','1/2-1/2':'Draw'}.get(item['result'],'Playing' if row==state['index'] and self.tournament.active else ('Paused' if row==state['index'] else 'Pending'))
            if item['result'] != '*':
                status += ' · ' + (item.get('termination') or 'Reason unavailable')
            if item['result'] == '1/2-1/2':
                cache_key = (row, len(item.get('move_searches', {})))
                if cache_key not in self._draw_eval_cache:
                    self._draw_eval_cache[cache_key] = strongest_agreement(item, self.db)
                peak = self._draw_eval_cache[cache_key]
                if peak is not None:
                    value, move, a, b = peak
                    status += f' · peak agreement {value/100:+.2f} (move {move}; A {a/100:+.2f}, B {b/100:+.2f})'
                else:
                    status += ' · agreement unavailable'
            self.game_selector.setItemText(row,f"Game {row+1} · Pair {item['pair']+1} · {status}")
            self.game_selector.setItemData(row, status, Qt.ItemDataRole.ToolTipRole)
        self.game_selector.blockSignals(False)
        if self.follow_live:
            self.load_game(index, refresh=refresh_view)
            if not self.tournament.active and not any(p.lines for p in self.live_panels):self.restore_live_analysis()
        else:
            self.update_board_navigation()
        self.games_table.games.update_state(state,self.tournament.active,{state['index'],getattr(self,'_browser_index',state['index'])})
        self._browser_index=state['index']
        if results_changed:
            from .statistics import summarize
            self.stats.setPlainText(summarize(state))
            self._statistics_key = statistics_key
        test = state.get('sprt') or {}
        sprt_key = (tuple(test.get('counts', [])), test.get('llr'), test.get('decision'), test.get('error'))
        if results_changed or getattr(self, '_sprt_key', None) != sprt_key:
            self._sprt_key = sprt_key
            from .statistics import confidence_report
            from .sequential import report
            self.confidence_stats.setPlainText(report(state)+'\n\n'+confidence_report(state))
        self.update_clocks()
        self.status.setText(f"{mode.title()} · game {index+1}/{len(state['games'])}")

    def clear_live_preview(self):
        self.live_preview_board.clear_preview(); self.preview_popup.hide()

    def choose_saved(self, side, index):
        if not 0 <= index < len(self.saved_records[side]):return
        record = self.saved_records[side][index]
        panel = self.live_panels[side]; panel.clear()
        lines = record.get('lines', {})
        panel.set_multipv(max([int(k) for k in lines] or [1]))
        line = lines.get('1', lines.get(1, {}))
        hits = line.get('tbhits')
        base = self.live_labels[side].text().split(' · nodes:')[0].split(' · TB hits')[0]
        nodes = line.get('nodes')
        node_text = f'{nodes:,}' if isinstance(nodes, int) and not isinstance(nodes, bool) else 'not reported'
        self.live_labels[side].setText(base + f' · nodes: {node_text}' + (f' · TB hits {hits:,}' if isinstance(hits, int) else ' · TB hits not reported'))
        for line in lines.values():panel.update_line(line, self.live_games[side].board.turn)
        if not getattr(self,'_loading_saved',False): self.mark_main_divergence()

    def load_saved_analysis(self, item, ply):
        self._loading_saved=True
        self.move_eval_graph.load(item, self.db, ply)
        runs = {}
        for key, link in sorted(item.get('move_searches', {}).items(), key=lambda x:int(x[0]), reverse=True):
            if int(key) > ply:continue
            run = self.db.search_run(link['search_run_id'])
            if not run:continue
            side = 0 if (run['fen'].split()[1] == 'w') == item['a_white'] else 1
            if side not in runs:runs[side] = (int(key),run)
            if len(runs) == 2:break
        self.clear_live_preview()
        for side in range(2):
            selector = self.saved_selectors[side]
            selector.blockSignals(True); selector.clear()
            self.live_panels[side].divergence_index = None
            self.live_panels[side].clear(); self.live_games[side] = None
            self.saved_records[side] = []
            if side in runs:
                move_ply, run = runs[side]
                game = Game(run['initial_fen'])
                for uci in run['moves']:game.play(game.board.parse_uci(uci))
                game.id = run['game']; self.live_games[side] = game
                final = run.get('final_result', {})
                rows = [('Final variations', final)] if final.get('lines') else []
                for r in final.get('best_changes',[]):
                    line=r['lines']['1']
                    rows.append((f"Best change {r['change_number']} · {line.get('san',[line['pv'][0]])[0]} · depth {line.get('depth','?')} · {line.get('nodes',0):,} nodes",r))
                rows += [(f"Depth {r['depth']} · saved variations", r) for r in final.get('depth_history', [])]
                rows += [(f"Checkpoint {r['actual']:,} nodes", r) for r in self.db.search_snapshots(run['id'])]
                self.saved_records[side] = [r for _,r in rows]
                for label,_ in rows:selector.addItem(label)
                color = 'White' if run['fen'].split()[1] == 'w' else 'Black'
                self.live_labels[side].setText(f"ENGINE {'AB'[side]} · {color} · move {game.board.native.fullmove_number} · recorded search")
                link = item.get('move_searches', {}).get(str(move_ply), {})
                elapsed = link.get('elapsed_ns')
                timing = f' · move time {elapsed/1e9:.2f}s' if elapsed is not None else ''
                if elapsed is None and final.get('lines'):
                    first = final['lines'].get('1', final['lines'].get(1, {}))
                    if first.get('time') is not None: timing = f" · engine search {first['time']/1000:.2f}s"
                turn = 1 if color == 'White' else -1
                remaining = link.get('clock_after', {}).get('remaining_ns', {})
                left = remaining.get(str(turn), remaining.get(turn))
                if left is not None: timing += f' · clock after move {left/1e9:.2f}s (includes increment)'
                if not timing: timing = ' · timing not recorded'
                self.live_labels[side].setText(self.live_labels[side].text()+timing)
                if not rows:self.live_labels[side].setText(self.live_labels[side].text()+' · no variations reported')
            else:
                self.live_labels[side].setText(f"Engine {'AB'[side]} · no recorded search yet (opening-book moves have no engine analysis)")
            selector.setVisible(bool(self.saved_records[side]))
            selector.setCurrentIndex(0); selector.blockSignals(False)
            self.choose_saved(side,0)
        self._loading_saved=False
        self.mark_main_divergence()

    def mark_main_divergence(self):
        for panel in self.live_panels:
            panel.divergence_index=None
            panel.set_full(self.full_variations.isChecked())
        lines = [panel.lines.get(1, {}) for panel in self.live_panels]
        if not all(self.live_games) or not all(line.get('pv') for line in lines): return
        starts = [len(game.moves) for game in self.live_games]
        earlier = 0 if starts[0] <= starts[1] else 1
        later = 1-earlier
        gap = starts[later]-starts[earlier]
        played = [move.uci() for move in self.live_games[later].moves[starts[earlier]:starts[later]]]
        if lines[earlier]['pv'][:gap] != played: return
        paths = [dict(enumerate(line['pv'], start)) for line,start in zip(lines,starts)]
        shared = sorted(set(paths[0]) & set(paths[1]))
        for index in shared:
            if paths[0][index] != paths[1][index]:
                for side,panel in enumerate(self.live_panels):
                    panel.divergence_index = index-starts[side]
                    panel.set_full(self.full_variations.isChecked())
                break

    def review_move(self, ply):
        state = self.tournament.state
        if not state:return
        self.follow_live = False
        self.workspace.setCurrentIndex(1)
        index = self.game_selector.currentIndex()
        if index < 0:return
        self.analysis_heading.setText('Recorded analysis · select a depth below')
        self.load_saved_analysis(state['games'][index],ply)
        self.update_clocks()

    def restore_live_analysis(self):
        state = self.tournament.state
        if not state:return
        item = state['games'][min(state['index'],len(state['games'])-1)]
        self.load_saved_analysis(item,len(item['moves']))
        self.analysis_heading.setText('Live analysis · latest searches')
        if self.tournament.game:
            self._live_game_id = self.tournament.game.id
        self.live_search_ids = [None, None]
        if self.tournament.search.context:self.live_started(self.tournament.search.context, force=True)

    def live_preview(self, side, rank, ply):
        game = self.live_games[side]
        info = self.live_panels[side].lines.get(rank)
        if not game or not info:return
        board = game.board.copy(); last = None
        try:
            for uci in info['pv'][:ply]:
                last = board.parse_uci(uci); board.push(last)
        except ValueError:return
        self.live_preview_board.show()
        self.live_preview_board.show_preview(board, last, f'Engine {"AB"[side]} · PV{rank} · ply {ply}')
        point = QCursor.pos()+QPoint(20,20)
        screen = QApplication.screenAt(point) or QApplication.primaryScreen()
        area = screen.availableGeometry()
        self.preview_popup.move(min(point.x(),area.right()-280),min(point.y(),area.bottom()-280))
        self.preview_popup.show()

    def live_started(self, context, force=False):
        # Clear even when a restarted search uses the same FEN as a previous run.
        game = self.tournament.game
        if not game or not self.follow_live:return
        item = self.tournament.state['games'][self.tournament.state['index']]
        if getattr(self, '_live_game_id', None) != game.id:
            for panel in self.live_panels:panel.clear()
            for side in range(2):self.live_labels[side].setText(f'Engine {"AB"[side]} · waiting for its first search')
            self.live_games = [None, None]; self.live_search_ids = [None, None]
            self._live_game_id = game.id
        side = 0 if (game.board.turn == 1) == item['a_white'] else 1
        if self.live_search_ids[side] == context['id'] and not force:return
        self.analysis_heading.setText('Live analysis · latest searches')
        for selector in self.saved_selectors:selector.hide()
        self.live_panels[side].clear()
        self.live_games[side] = Game(game.board.fen())
        self.live_search_ids[side] = context['id']
        self.live_panels[side].divergence_index=None
        self.live_positions[side] = game.board.fen()
        name = self.tournament.state['profiles'][side]['name']
        self.live_labels[side].setText(f'ENGINE {"AB"[side]} · {"White" if game.board.turn == 1 else "Black"} · move {game.board.native.fullmove_number} · preparing search')

    def live_info(self, info):
        game = self.tournament.game
        if not game or not self.tournament.active or not self.follow_live:
            return
        item = self.tournament.state['games'][self.tournament.state['index']]
        side = 0 if ((game.board.turn == 1) == item['a_white']) else 1
        position = game.board.fen()
        context = self.tournament.search.context
        if context and self.live_search_ids[side] != context['id']:self.live_started(context)
        name = self.tournament.state['profiles'][side]['name']
        remaining = self.tournament.clock.left(game.board.turn)/1e9 if self.tournament.clock and game.board.turn in self.tournament.clock.remaining else None
        clock_text = f' · clock {remaining:.1f}s' if remaining is not None else ''
        tb = f"TB hits {info['tbhits']:,}" if isinstance(info.get('tbhits'), int) else 'TB hits not reported'
        self.live_labels[side].setText(f"ENGINE {'AB'[side]} · {'White' if game.board.turn == 1 else 'Black'} · move {game.board.native.fullmove_number} · depth {info.get('depth',0)} · {info.get('nodes',0):,} nodes · {tb}{clock_text}")
        if True:
            self.live_panels[side].set_multipv(playing_multipv(self.tournament.state, side))
            self.live_panels[side].update_line(info, game.board.turn)
        if self.follow_live:self.evalbar.set_score(info.get('score',0)*game.board.turn)
        self.status.setText(f"Playing · Engine {'AB'[side]} · {info.get('nodes', 0):,} reported nodes")

    def load_game(self, index, *, refresh=True):
        state = self.tournament.state
        item = state['games'][index]
        moves=item['moves']
        existing=self.view_game
        prefix=[move.uci() for move in existing.moves]
        reusable=(item.get('id') == existing.id and existing.initial_fen == item['fen']
                  and existing.cursor == len(prefix) and prefix == moves[:len(prefix)])
        if not refresh and reusable and len(prefix) == len(moves):
            self.update_board_navigation()
            return
        if not reusable:
            self.view_game = Game(item['fen'])
            self.view_game.id = item.get('id',self.view_game.id)
            prefix=[]
        for uci in moves[len(prefix):]:
            self.view_game.play(self.view_game.board.parse_uci(uci))
        self.show_game()

    def select_game(self, index):
        if self.tournament.state and index >= 0:
            self.game_selector.blockSignals(True)
            self.game_selector.setCurrentIndex(index)
            self.game_selector.blockSignals(False)
            self.follow_live = False
            self.load_game(index)
            self.review_move(self.view_game.cursor)

    def navigate(self, cursor):
        self.follow_live = False
        self.view_game.navigate(max(0, min(len(self.view_game.moves), cursor)))
        self.show_game()
        self.review_move(self.view_game.cursor)

    def inspect_move(self, ply):
        self.navigate(ply)

    def original_thinking(self):
        ply = self.view_game.cursor
        if not ply:return
        state = self.tournament.state
        item = state['games'][self.game_selector.currentIndex()] if state else {}
        link = item.get('move_searches',{}).get(str(ply))
        self.navigate(ply-1)
        if link:
            run = self.db.search_run(link['search_run_id'])
            from .model import position_identity
            if not run or run['position'] != position_identity(self.view_game) or run['game'] != self.view_game.id:
                self.status.setText('Recorded search attribution is missing or incompatible.');return
            self.syncing=True
            self.panels[0].load(self.db.search_snapshots(run['id']),self.view_game.board.turn,[run])
            if self.panels[0].final_record:
                self.panels[0].checkpoint.setCurrentIndex(len(self.panels[0].records))
            self.panels[1].load([],self.view_game.board.turn,[])
            self.syncing=False
            self.selection_changed(0)
            self.panels[0].title.setText('PLAYING ENGINE · exact move source')
            self.panels[1].title.setText('No second playing search for this move')
            self.status.setText('Exact played-move source: '+run['id'])
        else:
            profiles = [Profile(**p) for p in state['profiles']] if state else [
                self.profiles[index] if (index := choice.currentIndex()) >= 0 else None
                for choice in self.engines]
            for panel, profile in zip(self.panels, profiles):
                if profile is None:
                    continue
                runs = self.db.runs(self.view_game, profile)
                candidates = [r for r in runs if r['provenance']=='live-playing' and r['game']==self.view_game.id]
                if len(candidates)==1:panel.run.setCurrentIndex(panel.run.findData(candidates[0]['id']))
            self.status.setText('Legacy move: source search not recorded. Compatible history is uncertain attribution.')
        self.workspace.setCurrentIndex(2)

    def return_live(self):
        self.follow_live = True
        self.workspace.setCurrentIndex(1)
        for selector in self.saved_selectors:selector.hide()
        self._live_game_id = None
        self.match_changed(refresh_view=True)
        self.restore_live_analysis()

    def update_board_navigation(self):
        game = self.view_game
        reviewing = not self.follow_live
        board_mode = ('Reviewing · live match still running' if reviewing and self.tournament.active
                      else 'Reviewing' if reviewing else 'Live board')
        self.position_label.setText(f"{board_mode} · move {game.board.native.fullmove_number} · "
                                    f"{'White' if game.board.turn == 1 else 'Black'} to move")
        self.follow_button.setText('Return to live game' if reviewing else 'Following live')
        can_return = reviewing and bool(self.tournament.state)
        self.follow_button.setEnabled(can_return)
        self.return_live_button.setEnabled(can_return)
        for control, available in zip(self.move_nav, [game.cursor > 0] * 2 + [game.cursor < len(game.moves)] * 2):
            control.setEnabled(available)
        index = self.game_selector.currentIndex()
        self.previous_game_button.setEnabled(index > 0)
        self.next_game_button.setEnabled(0 <= index < self.game_selector.count() - 1)

    def show_game(self):
        game = self.view_game
        last = game.moves[game.cursor-1] if game.cursor else None
        self.board.set_position(game.board.copy(), last)
        self.update_board_navigation()
        initial = Game(game.initial_fen).board.native
        offset = 0 if initial.turn else 1
        cells = []
        for i,text in enumerate(game.sans):
            number = initial.fullmove_number + (i+offset)//2
            prefix = f'{number}.' if (i+offset)%2 == 0 else (f'{number}…' if i == 0 else '')
            color = '#8ed5c5' if i+1 == game.cursor else '#c4d3e1'
            anchor = ' id="selected"' if i+1 == game.cursor else ''
            cells.append(f'<a{anchor} href="{i+1}" style="color:{color}; text-decoration:none;">{prefix} {text}</a>')
        self.moves.setHtml('<div style="font-size:15px; line-height:180%">'+' &nbsp; '.join(cells)+'</div>')
        self.moves.scrollToAnchor('selected')
        for panel in self.panels:
            panel.pin_control.setChecked(False)
            panel.pinned = False
            panel.board.set_position(game.board.copy(), last)
        self.refresh_analysis()

    def flip(self):
        self.board.flip()
        self.evalbar.flipped = self.board.flipped
        self.evalbar.update()
        for panel in self.panels:
            panel.board.flip()

    def refresh_analysis(self):
        if not self.profiles:
            return
        self.syncing = True
        for side,panel in enumerate(self.panels):
            index=self.engines[side].currentIndex()
            profile=self.profiles[index] if index>=0 else None
            panel.title.setText('ENGINE '+'AB'[side])
            panel.load(self.db.records(self.view_game,profile) if profile else [], self.view_game.board.turn if self.perspective.currentIndex() == 0 else 1, self.db.runs(self.view_game,profile) if profile else [])
        self.syncing = False
        self.selection_changed(0)

    def update_history(self):
        self.candidate_views.refresh(self.panels)
        self.graph.series = [panel.records for panel in self.panels]
        self.graph.update()
        from .history import milestones
        events = [f"{'AB'[side]} · {node_label(nodes)}: {text}" for side,panel in enumerate(self.panels) for nodes,text in milestones(panel.records)]
        self.discovery.clear()
        for side,panel in enumerate(self.panels):
            for nodes,text in milestones(panel.records):
                item=QListWidgetItem(f"{'AB'[side]} · {node_label(nodes)}: {text}")
                item.setData(Qt.ItemDataRole.UserRole,(side,nodes));self.discovery.addItem(item)
        self.history_rows = [(side, record) for side, panel in enumerate(self.panels) for record in panel.records]
        self.history.setRowCount(len(self.history_rows))
        for row, (side, record) in enumerate(self.history_rows):
            line = record['lines'].get('1', {})
            perspective = 1 if record['fen'].split()[1] == 'w' else -1
            values = ['AB'[side], f"{node_label(record['requested'])} → {node_label(record['actual'])}",
                      ' '.join(line.get('san', [])[:1]), score_label(line, perspective) if line else 'Missing', record['provenance']]
            for col, value in enumerate(values):
                self.history.setItem(row, col, QTableWidgetItem(value))

    def selection_changed(self, side):
        if self.syncing:
            return
        self.syncing = True
        label = ''
        source, target = self.panels[side], self.panels[1-side]
        try:
            if self.link.currentIndex() and source.record:
                ratio = float(self.ratio.currentText()) if self.link.currentIndex() == 2 else 1
                if not math.isfinite(ratio) or ratio <= 0:
                    raise ValueError('Choose a finite positive ratio')
                requested = source.record['requested'] * (ratio if side == 0 else 1/ratio)
                record, accuracy = select_checkpoint(target.records, requested)
                label = f'Linked target {requested:g} nodes: {accuracy}. '
                if record and source.record['requested']:
                    label += f"Selected target ratio {record['requested']/source.record['requested']:.3g}×; reported-node ratio {record['actual']/max(1,source.record['actual']):.3g}×. "
                if record:
                    target.checkpoint.setCurrentIndex(target.records.index(record))
            a, b = [p.record for p in self.panels]
            result = compare(a, b, self.panels[0].pv_rank.value(), self.panels[1].pv_rank.value())
            self.comparison.setText(label + result['status'] +
                (f" · overlap (move, A rank, B rank): {result.get('overlap')}\n"
                 f"Unique A: {result.get('only_a')} · Unique B: {result.get('only_b')} · "
                 f"Shared PV prefix: {result.get('shared_prefix')} plies · divergence: {result.get('divergence')}"
                 if 'overlap' in result else ''))
            self.highlight_comparison(a,b,result)
            line = a['lines'].get('1', {}) if a else {}
            self.evalbar.set_score(line.get('score', 0)*self.view_game.board.turn if line else None)
        except ValueError as exc:
            self.comparison.setText(str(exc))
        finally:
            self.syncing = False
        self.update_history()

    def milestone_clicked(self,item):
        side,nodes=item.data(Qt.ItemDataRole.UserRole)
        record=next((r for r in self.panels[side].records if r['requested']==nodes),None)
        if record:self.graph_select(side,record)

    def highlight_comparison(self, a, b, result):
        from PySide6.QtWidgets import QTextEdit
        from PySide6.QtGui import QTextCursor
        common = {m for m,_,_ in result.get('overlap', [])}
        for side, panel in enumerate(self.panels):
            for rank, (_, header, moves) in panel.panel.rows.items():
                line = panel.panel.lines.get(rank, {})
                pv = line.get('pv', [])
                header.setText(('Shared candidate' if pv and pv[0] in common else 'Unique / unavailable candidate')+f' · rank {rank}')
                header.show()
                selections = []
                divergence = result.get('divergence')
                if rank == panel.pv_rank.value() and divergence:
                    cursor = QTextCursor(moves.document())
                    while not cursor.atEnd():
                        cursor.movePosition(QTextCursor.MoveOperation.NextCharacter, QTextCursor.MoveMode.KeepAnchor)
                        if cursor.charFormat().anchorHref() == f'move:{divergence}':
                            extra = QTextEdit.ExtraSelection(); extra.cursor = QTextCursor(cursor)
                            extra.format.setBackground(QColor('#68532f')); selections.append(extra)
                        cursor.clearSelection()
                moves.setExtraSelections(selections)

    def preview(self, side, rank, ply):
        panel = self.panels[side]
        if panel.pinned:
            return
        info = panel.panel.lines.get(rank)
        if not info:
            return
        board = self.view_game.board.copy()
        last = None
        for uci in info['pv'][:ply]:
            last = board.parse_uci(uci)
            board.push(last)
        target = panel.board if self.dual.isChecked() else self.board
        if target is self.board and any(p.pinned for p in self.panels):
            return
        self.preview_owner = side
        target.show_preview(board, last, f'Engine {"AB"[side]} · PV{rank} · ply {ply}')

    def end_preview(self, side):
        if self.panels[side].pinned:
            return
        self.panels[side].board.clear_preview()
        if self.preview_owner == side:
            self.board.clear_preview()
            self.preview_owner = None

    def dual_mode(self, enabled):
        self.board.clear_preview()
        for panel in self.panels:
            panel.board.setVisible(enabled)

    def queue_analysis(self):
        try:
            if self.tournament.active:
                raise ValueError('Pause the match before allocating engines to supplementary work')
            if self.analysis.context:
                raise ValueError('Wait for the current queue or cancel it')
            from .sequential import start_test
            sprt_config=start_test(self.sprt_h0.value(),self.sprt_h1.value(),self.sprt_alpha.value(),self.sprt_beta.value()) if self.sprt_enabled.isChecked() else None
            profiles, limits = self.selected_profiles(), self.limits()
            if any(limit.mode == 'clock' for limit in limits):raise ValueError('Game clocks are for match play. Choose nodes, depth or fixed time for supplementary analysis.')
            start, maximum = self.bounds()
            game = Game.from_dict(self.view_game.to_dict())
            state = self.tournament.state
            index = self.game_selector.currentIndex()
            provenance = ('supplementary-during-match' if state and index >= 0 and
                          state['games'][index]['result'] == '*' else 'post-game')
            kind = 'independent' if self.analysis_kind.currentIndex() else 'continuous'
            for profile, limit in zip(profiles, limits):
                budgets = [limit]
                if kind == 'independent':
                    if limit.mode != 'nodes': raise ValueError('Independent checkpoints require node mode')
                    budgets = []; target = start
                    while target <= limit.value and (maximum is None or target <= maximum):
                        budgets.append(Limit('nodes',target)); target *= 2
                    if not budgets: raise ValueError('Budget is below the first checkpoint')
                self.queue.extend((game, profile, budget, self.supp_pv.value(), start, maximum, provenance,kind) for budget in budgets)

            self.run_next()
        except (ValueError, OSError) as exc:
            self.error(str(exc))

    def run_next(self):
        if self.queue:
            game, profile, limit, pv, start, maximum, provenance, kind = self.queue.pop(0)
            try:
                self.status.setText('Supplementary analysis: ' + profile.name)
                self.analysis.start(game, profile, limit, pv, provenance, start, maximum, kind=kind,silence_timeout_ms=self.silence_timeout.value()*1000)
            except (ValueError, OSError) as exc:
                self.analysis_error(str(exc))
        else:
            self.status.setText('Analysis queue complete · history persisted')

    def analysis_complete(self, data):
        self.refresh_analysis()
        self.run_next()

    def analysis_error(self, text):
        self.cancel_analysis()
        self.error(text)

    def cancel_analysis(self):
        self.queue.clear()
        self.analysis.cancel()

    def graph_select(self, side, record):
        self.panels[side].checkpoint.setCurrentIndex(self.panels[side].records.index(record))
        self.tabs.setCurrentIndex(0)

    def history_select(self, row, col):
        self.graph_select(*self.history_rows[row])

    def toggle_series(self, side, checked):
        self.graph.enabled[side] = checked
        self.graph.update()

    def export(self):
        path, _ = QFileDialog.getSaveFileName(self, 'Export match and analysis', filter='JSON (*.json);;CSV (*.csv);;PGN (*.pgn)')
        if not path:
            return
        try:
            suffix = Path(path).suffix.lower()
            if suffix == '.json':
                Path(path).write_text(json.dumps(self.db.export(), indent=2), encoding='utf-8')
            elif suffix == '.csv':
                with open(path, 'w', newline='', encoding='utf-8') as stream:
                    writer = csv.writer(stream)
                    writer.writerow(['search', 'position', 'engine', 'provenance', 'target', 'actual', 'rank', 'line_json'])
                    for record in self.db.export()['snapshots']:
                        for rank, line in record['lines'].items():
                            writer.writerow([record['id'], record['position'], record['profile']['name'],
                                record['provenance'], record['requested'], record['actual'], rank, json.dumps(line)])
            elif suffix == '.pgn':
                texts = []
                if self.tournament.state:
                    state = self.tournament.state
                    for item in state['games']:
                        game = Game(item['fen'])
                        for uci in item['moves']:
                            game.play(game.board.parse_uci(uci))
                        white = 0 if item['a_white'] else 1
                        game.headers.update(White=state['profiles'][white]['name'], Black=state['profiles'][1-white]['name'],
                                            Result=item['result'], Event='Chess Engine Battle', Seed=str(state['seed']),
                                            BattleConfig=json.dumps({k:v for k,v in state.items() if k != 'games'}))
                        if item.get('termination'):game.headers['Termination']=item['termination']
                        if all(limit['mode']=='clock' for limit in state['limits']):
                            controls=[f"{limit['value']/1000:g}+{limit.get('increment_ms',0)/1000:g}" for limit in state['limits']]
                            game.headers['TimeControl']=controls[0] if controls[0]==controls[1] else '?'
                            game.headers['WhiteTimeControl']=controls[white]
                            game.headers['BlackTimeControl']=controls[1-white]
                        game._main_result = item['result']
                        texts.append(game.pgn())
                Path(path).write_text('\n\n'.join(texts), encoding='utf-8')
            else:
                raise ValueError('Choose .json, .csv or .pgn')
            self.status.setText('Exported ' + path)
        except (ValueError, OSError) as exc:
            self.error(str(exc))

    def save_settings(self):
        self.db.put('workspace', dict(sprt_enabled=self.sprt_enabled.isChecked(),sprt_h0=self.sprt_h0.value(),sprt_h1=self.sprt_h1.value(),sprt_alpha=self.sprt_alpha.value(),sprt_beta=self.sprt_beta.value(),clock_bases=[c.value() for c in self.clock_bases],clock_increments=[c.value() for c in self.clock_increments], clock_buffer=self.clock_buffer.value(),silence_timeout=self.silence_timeout.value(), geometry=bytes(self.saveGeometry().toHex()).decode(), workspace=self.workspace.currentIndex(), splitter=self.splitter.sizes(), board_splitter=self.board_splitter.sizes(), table_widths=[self.games_table.columnWidth(i) for i in range(8)], mode=self.mode.currentText(), mode_b=self.mode_b.currentText(),
            setup_source_id=(self.setup_source['id'] if self.setup_source and
                             self.opening_inputs() == self.saved_opening_inputs else None),
            budgets=[x.text() for x in self.budgets],
            budget_by_mode=[
                recent | ({mode: field.text()} if mode in recent else {})
                for recent, mode, field in zip(self.budget_by_mode, self.budget_modes, self.budgets)
            ], engines=[x.currentIndex() for x in self.engines],
            keep_best_changes=self.keep_best_changes.isChecked(), ui_layout=2, full_variations=self.full_variations.isChecked(), book=self.book.text(), pairs=self.pairs.value(), play_pv=self.play_pv.value(), play_pv_b=self.play_pv_b.value(), auto_draw=self.auto_draw.isChecked(), draw_start=self.draw_start.value(),
            checkpoint=self.checkpoint.text(), maximum=self.maximum.text(), seed=self.seed.value(),
            randomized=self.randomized.isChecked(), ratio=self.ratio.currentText(), dual=self.dual.isChecked()))

    def restore_settings(self):
        state = self.db.get('workspace')
        if not state:
            return
        if state.get('geometry'): self.restoreGeometry(bytes.fromhex(state['geometry']))
        self.workspace.setCurrentIndex(state.get('workspace',0))
        self.sprt_enabled.setChecked(state.get('sprt_enabled',True))
        for name,default in [('sprt_h0',0),('sprt_h1',5),('sprt_alpha',.05),('sprt_beta',.05)]:getattr(self,name).setValue(state.get(name,default))
        self.silence_timeout.setValue(state.get('silence_timeout',120))
        self.clock_buffer.setValue(state.get('clock_buffer',0.2))
        self.splitter.setSizes(state['splitter'] if state.get('ui_layout') == 2 else [1000,500])
        self.board_splitter.setSizes(state.get('board_splitter',[600,230]))
        self.games_table._restore_widths=state.get('table_widths')
        self.mode.setCurrentText(state['mode'])
        self.mode_b.setCurrentText(state.get('mode_b', 'Same as A'))
        for control,value in zip(self.clock_bases,state.get('clock_bases',[10/60,10/60])):control.setValue(value)
        for control,value in zip(self.clock_increments,state.get('clock_increments',[0.1,0.1])):control.setValue(value)
        for control, value in zip(self.budgets, state['budgets']):
            control.setText(value)
        for recent, saved in zip(self.budget_by_mode, state.get('budget_by_mode', [])):
            for mode in recent.keys() & saved.keys():
                recent[mode] = saved[mode]
        for control, index in zip(self.engines, state['engines']):
            control.setCurrentIndex(min(index, len(self.profiles)-1))
        self.book.setText(state['book'])
        self.pairs.setValue(state['pairs'])
        self.play_pv.setValue(state['play_pv'])
        self.play_pv_b.setValue(state.get('play_pv_b', state['play_pv']))
        self.keep_best_changes.setChecked(state.get('keep_best_changes',True))
        self.full_variations.setChecked(state.get('full_variations',False))
        self.auto_draw.setChecked(state.get('auto_draw',True))
        self.draw_start.setValue(state.get('draw_start',30))
        self.checkpoint.setText(state['checkpoint'])
        self.maximum.setText(state['maximum'])
        self.seed.setValue(state['seed'])
        self.randomized.setChecked(state['randomized'])
        self.ratio.setCurrentText(state['ratio'])
        self.dual.setChecked(state['dual'])
        if source_id := state.get('setup_source_id'):
            self.set_setup_source(self.db.get('tournament:' + source_id))

    def closeEvent(self, event):
        if self._closed:
            event.accept()
            return
        self._closed = True
        self.setup_dialog.close()
        self.preview_popup.close()
        self.save_settings()
        if self.experiment.active:
            self.experiment.pause()
        elif self.tournament.state:
            self.tournament.pause()
        self.tournament.search.close()
        self.analysis.close()
        self.db.close()
        event.accept()


def main():
    if sys.platform == 'win32':
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID('ChessEngineBattle.Desktop')
    app = QApplication(sys.argv)
    app.setWindowIcon(QIcon(str(Path(__file__).parent/'assets'/'app.ico')))
    app.setApplicationName('NocturneBattle')
    app.setOrganizationName('Nocturne')
    # Keep the established library location through the product rename.
    directory = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation))
    app.setApplicationName('ChessEngineBattle')
    app.setApplicationDisplayName('Chess Engine Battle')
    app.setOrganizationName('Chess Engine Battle')
    app.setStyleSheet(stylesheet())
    from PySide6.QtCore import QLockFile
    directory.mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(directory / 'battle.lock'))
    if not lock.tryLock(0):
        print('Chess Engine Battle is already using this library.', file=sys.stderr)
        return 1
    window = Window(Database(directory / 'battle.sqlite'))
    window.show()
    if '--smoke-test' in sys.argv:
        from .sequential import log_likelihood
        if abs(log_likelihood([10, 20, 100, 25, 15], 0, 5) - 0.2954390532101659) > 1e-9:
            window.close()
            return 1
        def smoke():
            success = not window.grab().isNull() and window.board.isVisible() and not window.windowIcon().isNull()
            window.close()
            app.exit(0 if success else 1)
        QTimer.singleShot(250, smoke)
    return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
