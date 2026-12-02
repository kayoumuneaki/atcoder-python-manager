"""テストケースの判定ロジック（画面に依存しない）。

判定の種類:
    AC  正解（出力が期待出力と一致）
    WA  不正解（実行は正常終了したが出力が違う）
    RE  実行時エラー（終了コードが 0 以外）
    TLE 時間切れ
"""

AC = "AC"
WA = "WA"
RE = "RE"
TLE = "TLE"


def normalize_output(text):
    """比較用に出力を整える。

    - 改行コードを \\n にそろえる
    - 各行の末尾の空白を無視する
    - 末尾の空行を無視する
    """
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    lines = [line.rstrip() for line in lines]

    while lines and lines[-1] == "":
        lines.pop()

    return lines


def find_first_difference(expected, actual):
    """最初に違う行を探す。

    違いがなければ None。あれば (行番号(1始まり), 期待の行, 実際の行)。
    片方に行がない場合は、その行を None にして返す。
    """
    expected_lines = normalize_output(expected)
    actual_lines = normalize_output(actual)

    for index in range(max(len(expected_lines), len(actual_lines))):
        expected_line = (
            expected_lines[index] if index < len(expected_lines) else None
        )
        actual_line = (
            actual_lines[index] if index < len(actual_lines) else None
        )

        if expected_line != actual_line:
            return index + 1, expected_line, actual_line

    return None


def judge(expected, result):
    """実行結果（PythonRunner.run の戻り値）を判定して AC/WA/RE/TLE を返す。"""
    if result.get("timed_out"):
        return TLE

    # returncode が None なのは Python を起動できなかった場合など
    if result.get("returncode") != 0:
        return RE

    if find_first_difference(expected, result.get("stdout", "")) is None:
        return AC

    return WA
