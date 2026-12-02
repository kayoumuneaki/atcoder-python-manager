import threading
import time
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import (
    QAction,
    QBrush,
    QColor,
    QFont,
    QKeySequence,
    QShortcut,
)
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from core import judge
from core.config import Config
from core.database import Database
from core.runner import PythonRunner


TIMEOUT_SECONDS = 5

# テンプレートのフォルダ（テンプレート画面と同じ）
TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates"

# 判定ごとの文字色（ダークテーマで読みやすい色）
VERDICT_COLORS = {
    judge.AC: "#4cbf4c",
    judge.WA: "#ff5c5c",
    judge.RE: "#ff9a3c",
    judge.TLE: "#e0c400",
    "STOP": "#9ca3af",
}

# ファイル名に使えない文字（Windows）
INVALID_NAME_CHARS = set('\\/:*?"<>|')


class CodeEditor(QPlainTextEdit):
    """Tab キーでタブ文字ではなく空白4つを入れるエディタ。

    Python はタブと空白が混ざると TabError になるため、空白にそろえる。
    """

    def keyPressEvent(self, event):
        if (
            event.key() == Qt.Key.Key_Tab
            and event.modifiers() == Qt.KeyboardModifier.NoModifier
        ):
            self.insertPlainText("    ")
            return
        super().keyPressEvent(event)


class RunnerWidget(QWidget):
    """「実行」画面：コードの編集・保存と、標準入力つきの実行。"""

    # 別スレッドの実行結果を画面スレッドへ渡すためのシグナル
    run_finished = Signal(object)
    # 全テスト実行：1ケース終わるごと (ケース番号, 結果)、全部終わったら all_finished
    case_finished = Signal(int, object)
    all_finished = Signal(bool)

    def __init__(self):
        super().__init__()

        self.run_finished.connect(self.on_run_finished)
        self.case_finished.connect(self.on_case_finished)
        self.all_finished.connect(self.on_all_finished)

        self._thread = None
        self._active_runner = None
        self._cancel_all = False
        QApplication.instance().aboutToQuit.connect(self.stop_running)

        self.config = Config()
        self.db = Database()
        self.runner = PythonRunner()

        # 今の問題のテストケース [(id, input, expected)] と判定結果 {index: dict}
        self.cases = []
        self.case_results = {}

        # 今エディタに表示しているコードの保存先（未保存の新規なら None）
        self.current_path = None

        self.create_ui()
        self.create_shortcuts()
        self.load_settings()
        self.update_save_state()
        self.reload_test_cases()

    # ------------------------------------------------------------
    # 画面
    # ------------------------------------------------------------
    def create_ui(self):
        title_label = QLabel("Python 実行")
        title_label.setStyleSheet(
            "font-size: 24px; font-weight: bold;"
        )

        # 上部：問題名・開く・保存 ｜ 実行・停止
        self.problem_input = QLineEdit()
        self.problem_input.setPlaceholderText("abc400_a")
        self.problem_input.setFixedWidth(180)
        self.problem_input.returnPressed.connect(self.open_problem)
        # 問題名を変えたら、その問題のテストケースを読み直す
        self.problem_input.editingFinished.connect(
            self.reload_test_cases
        )

        self.open_button = QPushButton("開く")
        self.open_button.setToolTip("作業フォルダから問題名.py を開く（Enter）")
        self.open_button.clicked.connect(self.open_problem)

        self.save_button = QPushButton("保存")
        self.save_button.setToolTip("作業フォルダに問題名.py で保存（Ctrl+S）")
        self.save_button.clicked.connect(self.save_code)

        self.save_state_label = QLabel("")

        self.run_button = QPushButton("実行")
        self.run_button.setToolTip("Ctrl+Enter")
        self.run_button.setMinimumWidth(90)
        self.run_button.clicked.connect(self.run_code)

        self.stop_button = QPushButton("停止")
        self.stop_button.setEnabled(False)
        self.stop_button.clicked.connect(self.stop_by_user)

        toolbar = QHBoxLayout()
        toolbar.addWidget(QLabel("問題名"))
        toolbar.addWidget(self.problem_input)
        toolbar.addWidget(self.open_button)
        toolbar.addWidget(self.save_button)
        toolbar.addWidget(self.save_state_label)
        toolbar.addStretch(1)

        # テンプレート・辞書をカーソル位置に挿入する（押すたびにメニューを作る）
        self.insert_button = QPushButton("挿入")
        self.insert_button.setToolTip(
            "テンプレートや辞書のコードをカーソル位置に入れます"
        )
        self.insert_button.clicked.connect(self.show_insert_menu)
        toolbar.addWidget(self.insert_button)

        toolbar.addWidget(self.run_button)
        toolbar.addWidget(self.stop_button)

        # 中央：コードエディタ
        self.code_editor = CodeEditor()
        self.code_editor.setFont(QFont("Consolas", 11))
        self.code_editor.setPlaceholderText(
            "ここに Python コードを書きます。"
        )
        self.code_editor.setLineWrapMode(
            QPlainTextEdit.LineWrapMode.NoWrap
        )
        self.code_editor.modificationChanged.connect(
            self.update_save_state
        )

        # 下部：標準入力・出力・エラーのタブ
        self.stdin_editor = QPlainTextEdit()
        self.stdin_editor.setFont(QFont("Consolas", 11))
        self.stdin_editor.setPlaceholderText(
            "ここに標準入力を書きます（空欄なら入力なしで実行）。"
        )

        self.stdout_view = QPlainTextEdit()
        self.stdout_view.setReadOnly(True)
        self.stdout_view.setFont(QFont("Consolas", 11))

        self.stderr_view = QPlainTextEdit()
        self.stderr_view.setReadOnly(True)
        self.stderr_view.setFont(QFont("Consolas", 10))

        # テストケースの判定結果の詳細（入力・期待出力・実際の出力）
        self.judge_view = QPlainTextEdit()
        self.judge_view.setReadOnly(True)
        self.judge_view.setFont(QFont("Consolas", 10))
        self.judge_view.setPlaceholderText(
            "右のテストケースを選ぶと、詳細がここに表示されます。"
        )

        self.io_tabs = QTabWidget()
        self.io_tabs.addTab(self.stdin_editor, "標準入力")
        self.io_tabs.addTab(self.stdout_view, "出力")
        self.io_tabs.addTab(self.stderr_view, "エラー")
        self.io_tabs.addTab(self.judge_view, "判定")

        left_splitter = QSplitter(Qt.Orientation.Vertical)
        left_splitter.addWidget(self.code_editor)
        left_splitter.addWidget(self.io_tabs)
        left_splitter.setStretchFactor(0, 3)
        left_splitter.setStretchFactor(1, 2)

        # 右：この問題のテストケース一覧と全テスト実行
        self.cases_title_label = QLabel("テストケース")
        self.cases_title_label.setStyleSheet("font-weight: bold;")

        self.cases_summary_label = QLabel("")
        self.cases_summary_label.setStyleSheet(
            "color: #9ca3af; font-size: 12px;"
        )

        self.case_list = QListWidget()
        self.case_list.setToolTip("ダブルクリックで、そのケースの入力を標準入力に入れます")
        self.case_list.currentRowChanged.connect(self.on_case_selected)
        self.case_list.itemDoubleClicked.connect(
            self.on_case_double_clicked
        )

        self.test_all_button = QPushButton("全テスト実行")
        self.test_all_button.setToolTip("F5")
        self.test_all_button.clicked.connect(self.run_all_tests)

        cases_panel = QWidget()
        cases_layout = QVBoxLayout(cases_panel)
        cases_layout.setContentsMargins(0, 0, 0, 0)
        cases_layout.addWidget(self.cases_title_label)
        cases_layout.addWidget(self.cases_summary_label)
        cases_layout.addWidget(self.case_list, 1)
        cases_layout.addWidget(self.test_all_button)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(left_splitter)
        splitter.addWidget(cases_panel)
        splitter.setStretchFactor(0, 4)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([760, 220])

        # 最下部：ステータス
        self.status_label = QLabel("")
        self.status_label.setStyleSheet(
            "color: #9ca3af; font-size: 12px;"
        )

        layout = QVBoxLayout(self)
        layout.addWidget(title_label)
        layout.addLayout(toolbar)
        layout.addWidget(splitter, 1)
        layout.addWidget(self.status_label)

    def create_shortcuts(self):
        """この画面を表示中のみ有効なショートカット。"""
        bindings = [
            ("Ctrl+Return", self.run_code),
            ("Ctrl+Enter", self.run_code),  # テンキーの Enter
            ("Ctrl+S", self.save_code),
            ("F5", self.run_all_tests),
        ]

        for key, slot in bindings:
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.setContext(
                Qt.ShortcutContext.WidgetWithChildrenShortcut
            )
            shortcut.activated.connect(slot)

    def load_settings(self):
        settings = self.config.load()
        python_path = settings.get("python_path", "python")

        if not isinstance(python_path, str) or not python_path.strip():
            python_path = "python"

        self.runner = PythonRunner(
            python_path=python_path,
            timeout=TIMEOUT_SECONDS,
        )
        self.set_status()

    def set_status(self, extra=""):
        text = (
            f"Python: {self.runner.python_path}　｜　"
            f"制限 {TIMEOUT_SECONDS} 秒"
        )
        if extra:
            text += f"　｜　{extra}"
        self.status_label.setText(text)

    # ------------------------------------------------------------
    # 保存・読み込み
    # ------------------------------------------------------------
    def is_modified(self):
        return (
            self.code_editor.document().isModified()
            and bool(self.code_editor.toPlainText().strip())
        )

    def update_save_state(self, *args):
        if self.is_modified():
            self.save_state_label.setText("未保存")
            self.save_state_label.setStyleSheet("color: #e0c400;")
        elif self.current_path is not None:
            self.save_state_label.setText(
                f"{self.current_path.name} 保存済み"
            )
            self.save_state_label.setStyleSheet("color: #9ca3af;")
        else:
            self.save_state_label.setText("")

    def get_problem_name(self):
        """入力された問題名を確認して返す。使えない場合は警告して None。"""
        name = self.problem_input.text().strip()

        if name.lower().endswith(".py"):
            name = name[:-3]

        if not name:
            QMessageBox.warning(
                self,
                "入力エラー",
                "問題名を入力してください（例：abc400_a）。",
            )
            self.problem_input.setFocus()
            return None

        if any(
            char in INVALID_NAME_CHARS or ord(char) < 32
            for char in name
        ):
            QMessageBox.warning(
                self,
                "使えない名前",
                '問題名に \\ / : * ? " < > | は使えません。',
            )
            self.problem_input.setFocus()
            return None

        return name

    def get_working_folder(self):
        """設定の作業フォルダを返す。未設定・存在しない場合は警告して None。"""
        folder = str(self.config.load().get("working_folder", "")).strip()

        if not folder:
            QMessageBox.warning(
                self,
                "作業フォルダ未設定",
                "設定画面で作業フォルダを指定してください。",
            )
            return None

        path = Path(folder)
        if not path.is_dir():
            QMessageBox.warning(
                self,
                "作業フォルダが見つかりません",
                f"作業フォルダが見つかりません：\n{path}\n"
                "設定画面で指定し直してください。",
            )
            return None

        return path

    def open_problem(self):
        name = self.get_problem_name()
        if name is None:
            return

        folder = self.get_working_folder()
        if folder is None:
            return

        path = folder / f"{name}.py"

        if not path.exists():
            # 新しい問題：今のコードはそのまま残し、保存時に新規作成する
            self.current_path = None
            self.update_save_state()
            QMessageBox.information(
                self,
                "新しい問題",
                f"{path.name} はまだありません。\n"
                "コードを書いて保存すると作成されます。",
            )
            self.code_editor.setFocus()
            return

        if path == self.current_path and not self.is_modified():
            self.code_editor.setFocus()
            return

        if not self.maybe_save():
            return

        try:
            code = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            QMessageBox.critical(
                self,
                "読み込みエラー",
                f"{path.name} を読み込めませんでした：\n{error}",
            )
            return

        self.code_editor.setPlainText(code)
        self.code_editor.document().setModified(False)
        self.current_path = path
        self.update_save_state()
        self.code_editor.setFocus()

    def save_code(self):
        """作業フォルダに 問題名.py で保存する。保存できたら True。"""
        name = self.get_problem_name()
        if name is None:
            return False

        folder = self.get_working_folder()
        if folder is None:
            return False

        path = folder / f"{name}.py"

        # 開いていない既存ファイルを上書きする場合は確認する
        if path.exists() and path != self.current_path:
            answer = QMessageBox.question(
                self,
                "上書きの確認",
                f"{path.name} は既にあります。上書きしますか？",
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return False

        try:
            path.write_text(
                self.code_editor.toPlainText(),
                encoding="utf-8",
            )
        except OSError as error:
            QMessageBox.critical(
                self,
                "保存エラー",
                f"{path.name} を保存できませんでした：\n{error}",
            )
            return False

        self.current_path = path
        self.code_editor.document().setModified(False)
        self.update_save_state()
        return True

    def maybe_save(self):
        """未保存の変更があれば保存するか確認する。

        続けてよければ True、キャンセルされたら False。
        """
        if not self.is_modified():
            return True

        answer = QMessageBox.question(
            self,
            "未保存の変更",
            "保存していない変更があります。保存しますか？",
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Save,
        )

        if answer == QMessageBox.StandardButton.Save:
            return self.save_code()

        return answer == QMessageBox.StandardButton.Discard

    # ------------------------------------------------------------
    # テンプレート・辞書の挿入
    # ------------------------------------------------------------
    def show_insert_menu(self):
        """ボタンの下にメニューを出す。押すたびに作るので、追加・編集がすぐ反映される。"""
        menu = self.create_insert_menu()
        position = self.insert_button.mapToGlobal(
            self.insert_button.rect().bottomLeft()
        )
        menu.exec(position)
        # 閉じたら片付ける（押すたびに作るので、残すと溜まっていく）
        menu.deleteLater()

    @staticmethod
    def add_menu_item(parent_menu, text, slot=None):
        """メニュー項目を追加する。親を明示して Qt 側の持ち物にする
        （親を指定しないと、Python 側で参照が切れた時点で項目が消えることがある）。
        """
        action = QAction(text, parent_menu)

        if slot is None:
            action.setEnabled(False)
        else:
            action.triggered.connect(lambda checked=False: slot())

        parent_menu.addAction(action)
        return action

    @staticmethod
    def add_submenu(parent_menu, title):
        submenu = QMenu(title, parent_menu)
        parent_menu.addMenu(submenu)
        return submenu

    def create_insert_menu(self):
        """テンプレートと辞書の一覧メニューを新しく作って返す。"""
        menu = QMenu(self)

        # テンプレート：templates フォルダの .py ファイル
        template_menu = self.add_submenu(menu, "テンプレート")
        try:
            files = sorted(
                TEMPLATE_DIR.glob("*.py"),
                key=lambda path: path.name.lower(),
            )
        except OSError:
            files = []

        for path in files:
            self.add_menu_item(
                template_menu,
                path.name,
                lambda p=path: self.insert_template(p),
            )
        if not files:
            self.add_menu_item(template_menu, "（なし）")

        # 辞書：カテゴリごとのサブメニュー
        dictionary_menu = self.add_submenu(menu, "辞書")
        try:
            snippets = self.db.get_snippets()
        except Exception:
            snippets = []

        categories = {}
        for _snippet_id, title, category, code in snippets:
            categories.setdefault(category or "Other", []).append(
                (title, code)
            )

        for category in sorted(categories, key=str.lower):
            category_menu = self.add_submenu(dictionary_menu, category)
            for title, code in categories[category]:
                self.add_menu_item(
                    category_menu,
                    title,
                    lambda c=code: self.insert_code(c),
                )
        if not categories:
            self.add_menu_item(dictionary_menu, "（なし）")

        return menu

    def insert_template(self, path):
        try:
            code = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            QMessageBox.critical(
                self,
                "読み込みエラー",
                f"{path.name} を読み込めませんでした：\n{error}",
            )
            return

        self.insert_code(code)

    def insert_code(self, code):
        """コードをカーソル位置に挿入する。

        行の先頭に入れるときは、後ろのコードと続かないよう末尾に改行を足す。
        """
        if not code:
            return

        cursor = self.code_editor.textCursor()

        if cursor.atBlockStart() and not code.endswith("\n"):
            code += "\n"

        cursor.insertText(code)
        self.code_editor.setTextCursor(cursor)
        self.code_editor.setFocus()

    # ------------------------------------------------------------
    # 実行（1回）
    # ------------------------------------------------------------
    def is_busy(self):
        return self._thread is not None and self._thread.is_alive()

    def set_running(self, running):
        """実行中は各ボタンを止め、停止ボタンだけ使えるようにする。"""
        self.run_button.setEnabled(not running)
        self.run_button.setText("実行中..." if running else "実行")
        self.test_all_button.setEnabled(not running)
        self.insert_button.setEnabled(not running)
        self.stop_button.setEnabled(running)

    def run_code(self):
        # 実行中は二重に実行しない（Ctrl+Enter 連打対策）
        if self.is_busy():
            return

        code = self.code_editor.toPlainText()
        stdin = self.stdin_editor.toPlainText()

        if not code.strip():
            QMessageBox.warning(
                self,
                "入力エラー",
                "Python コードを入力してください。",
            )
            return

        self.set_running(True)
        self.set_status("実行中...")

        # 実行は別スレッドで行い、実行中も画面を操作できるようにする
        self._active_runner = self.runner
        self._thread = threading.Thread(
            target=self._run_in_background,
            args=(self.runner, code, stdin),
            daemon=True,
        )
        self._thread.start()

    def stop_by_user(self):
        """停止ボタン：実行中のコードを強制終了する。全テスト実行中は残りも中止する。"""
        if self.is_busy():
            self.stop_button.setEnabled(False)
            self._cancel_all = True
            self._active_runner.stop()

    def stop_running(self):
        """アプリ終了時に、実行中のコードを止めて後片付けを待つ。"""
        if self.is_busy():
            self._cancel_all = True
            self._active_runner.stop()
            self._thread.join(timeout=3)

    def _run_in_background(self, runner, code, stdin):
        """別スレッドで実行。結果はシグナルで画面側に渡す。"""
        start = time.perf_counter()
        try:
            result = runner.run(code, stdin)
        except Exception as error:
            result = {"error": str(error)}
        result["elapsed"] = time.perf_counter() - start

        try:
            self.run_finished.emit(result)
        except RuntimeError:
            # 実行中にウィンドウが閉じられた場合は何もしない
            pass

    def on_run_finished(self, result):
        self.set_running(False)

        if "error" in result:
            self.set_status("実行エラー")
            QMessageBox.critical(
                self,
                "実行エラー",
                result["error"],
            )
            return

        self.stdout_view.setPlainText(result["stdout"])

        stderr = result["stderr"]
        failed = True

        if result.get("stopped"):
            stderr = "停止しました。\n" + stderr
            summary = "停止"
        elif result["timed_out"]:
            stderr = (
                f"時間切れで停止しました（制限 {TIMEOUT_SECONDS} 秒）。\n"
                + stderr
            )
            summary = "時間切れ"
        elif result["returncode"] != 0:
            if not stderr:
                stderr = (
                    f"Python が終了コード "
                    f"{result['returncode']} で終了しました。"
                )
            summary = f"終了コード {result['returncode']}"
        else:
            failed = False
            summary = f"実行時間 {result['elapsed']:.2f} 秒"

        self.stderr_view.setPlainText(stderr)

        # 失敗したらエラータブ、正常終了なら出力タブを表示。
        # 正常終了でも標準エラー出力（デバッグ表示など）があればタブに (!) を付ける
        self.io_tabs.setTabText(2, "エラー (!)" if stderr else "エラー")
        self.io_tabs.setCurrentIndex(2 if failed else 1)

        self.set_status(summary)

    # ------------------------------------------------------------
    # テストケース（一覧・全テスト実行・判定）
    # ------------------------------------------------------------
    def current_problem_name(self):
        """問題名欄の内容（.py は除く）。使えない名前や空欄なら空文字。警告は出さない。"""
        name = self.problem_input.text().strip()

        if name.lower().endswith(".py"):
            name = name[:-3]

        if any(
            char in INVALID_NAME_CHARS or ord(char) < 32
            for char in name
        ):
            return ""

        return name

    def reload_test_cases(self):
        """今の問題名のテストケースを読み直す（実行中は触らない）。"""
        if self.is_busy():
            return

        name = self.current_problem_name()
        self.cases = []
        self.case_results = {}
        self.case_list.clear()
        self.judge_view.clear()

        if name:
            try:
                rows = self.db.get_test_cases_by_problem(name)
            except Exception as error:
                self.cases_summary_label.setText(
                    f"読み込めませんでした：{error}"
                )
                return

            # 追加した順（id の小さい順）に並べる
            for test_id, _problem, input_data, expected in sorted(
                rows, key=lambda row: row[0]
            ):
                self.cases.append(
                    (test_id, input_data or "", expected or "")
                )

        for number in range(1, len(self.cases) + 1):
            self.case_list.addItem(f"ケース {number}")

        if not name:
            self.cases_summary_label.setText("問題名を入力してください")
        elif not self.cases:
            self.cases_summary_label.setText(
                "テストケースがありません\n（テストケース画面で追加）"
            )
        else:
            self.cases_summary_label.setText(
                f"{len(self.cases)} 件（未実行）"
            )

    def run_all_tests(self):
        if self.is_busy():
            return

        code = self.code_editor.toPlainText()

        if not code.strip():
            QMessageBox.warning(
                self,
                "入力エラー",
                "Python コードを入力してください。",
            )
            return

        # 実行直前に読み直す（テストケース画面での追加・編集を反映）
        self.reload_test_cases()

        if not self.current_problem_name():
            QMessageBox.warning(
                self,
                "入力エラー",
                "問題名を入力してください（例：abc400_a）。",
            )
            self.problem_input.setFocus()
            return

        if not self.cases:
            QMessageBox.information(
                self,
                "テストケースなし",
                "この問題のテストケースがありません。\n"
                "テストケース画面で、同じ問題名で追加してください。",
            )
            return

        self._cancel_all = False
        self.set_running(True)
        self.set_status("全テスト実行中...")
        self.cases_summary_label.setText("実行中...")

        self._active_runner = self.runner
        self._thread = threading.Thread(
            target=self._run_all_in_background,
            args=(self.runner, code, list(self.cases)),
            daemon=True,
        )
        self._thread.start()

    def _run_all_in_background(self, runner, code, cases):
        """別スレッドでケースを順に実行。1件ごとにシグナルで結果を渡す。"""
        cancelled = False

        for index, (_test_id, input_data, expected) in enumerate(cases):
            if self._cancel_all:
                cancelled = True
                break

            start = time.perf_counter()
            try:
                result = runner.run(code, input_data)
            except Exception as error:
                result = {
                    "stdout": "",
                    "stderr": str(error),
                    "returncode": None,
                    "timed_out": False,
                }
            result["elapsed"] = time.perf_counter() - start

            if result.get("stopped"):
                result["verdict"] = "STOP"
                cancelled = True
            else:
                result["verdict"] = judge.judge(expected, result)

            try:
                self.case_finished.emit(index, result)
            except RuntimeError:
                return

            if cancelled:
                break

        try:
            self.all_finished.emit(cancelled)
        except RuntimeError:
            pass

    def verdict_text(self, verdict):
        return "中断" if verdict == "STOP" else verdict

    def on_case_finished(self, index, result):
        self.case_results[index] = result

        item = self.case_list.item(index)
        if item is not None:
            verdict = result["verdict"]
            item.setText(
                f"ケース {index + 1}　{self.verdict_text(verdict)}"
            )
            item.setForeground(
                QBrush(QColor(VERDICT_COLORS.get(verdict, "#e5e7eb")))
            )

        self.update_cases_summary(running=True)

    def update_cases_summary(self, running=False, cancelled=False):
        total = len(self.cases)
        done = len(self.case_results)
        accepted = sum(
            1
            for result in self.case_results.values()
            if result["verdict"] == judge.AC
        )

        text = f"{accepted} / {total} AC"
        if running:
            text += f"（{done} 件実行済み）"
        elif cancelled:
            text += f"（中断：{done} 件実行）"

        self.cases_summary_label.setText(text)
        return accepted, total

    def on_all_finished(self, cancelled):
        self.set_running(False)
        accepted, total = self.update_cases_summary(cancelled=cancelled)

        if cancelled:
            self.set_status(f"中断（{accepted} / {total} AC）")
        elif accepted == total:
            self.set_status(f"全ケース AC（{accepted} / {total}）")
        else:
            self.set_status(f"{accepted} / {total} AC")

        # 最初の AC でないケースを選んで詳細を見せる（全部 AC なら先頭）
        target = 0
        for index in range(total):
            result = self.case_results.get(index)
            if result is not None and result["verdict"] != judge.AC:
                target = index
                break

        if total:
            self.case_list.setCurrentRow(target)
            self.io_tabs.setCurrentIndex(3)

    def on_case_selected(self, row):
        if row < 0 or row >= len(self.cases):
            self.judge_view.clear()
            return

        self.show_case_detail(row)

    def show_case_detail(self, index):
        _test_id, input_data, expected = self.cases[index]
        result = self.case_results.get(index)

        lines = [f"ケース {index + 1}"]

        if result is None:
            lines.append("（未実行）")
        else:
            verdict = result["verdict"]
            lines[0] += (
                f"　{self.verdict_text(verdict)}"
                f"　{result['elapsed']:.2f} 秒"
            )

            if verdict == judge.WA:
                diff = judge.find_first_difference(
                    expected, result["stdout"]
                )
                if diff is not None:
                    line_no, expected_line, actual_line = diff
                    lines.append(
                        f"最初の違い：{line_no} 行目　"
                        f"期待 {self.show_line(expected_line)}　"
                        f"出力 {self.show_line(actual_line)}"
                    )
            elif verdict == judge.TLE:
                lines.append(f"制限 {TIMEOUT_SECONDS} 秒を超えました。")
            elif verdict == judge.RE:
                lines.append(
                    f"終了コード {result['returncode']}"
                    if result["returncode"] is not None
                    else "Python を実行できませんでした。"
                )

        lines += ["", "--- 入力 ---", input_data.rstrip("\n")]
        lines += ["", "--- 期待出力 ---", expected.rstrip("\n")]

        if result is not None:
            lines += ["", "--- 実際の出力 ---", result["stdout"].rstrip("\n")]
            if result["stderr"].strip():
                lines += ["", "--- 標準エラー ---", result["stderr"].rstrip("\n")]

        self.judge_view.setPlainText("\n".join(lines))

    @staticmethod
    def show_line(line):
        return "（行なし）" if line is None else f"「{line}」"

    def on_case_double_clicked(self, item):
        """ダブルクリックで、そのケースの入力を標準入力タブに入れる。"""
        row = self.case_list.row(item)
        if row < 0 or row >= len(self.cases):
            return

        self.stdin_editor.setPlainText(self.cases[row][1])
        self.io_tabs.setCurrentIndex(0)
