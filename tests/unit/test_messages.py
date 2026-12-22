"""英訳の表（ADR 0041）に、抜け・余り・値の場所のずれが無いことを確かめる。"""

import ast
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

import relkb
from relkb.i18n import language, set_language, tr
from relkb.messages_en import MESSAGES

SRC = Path(relkb.__file__).parent
# 日本語の文字と、全角の記号
JAPANESE = re.compile(r"[　-ヿ一-鿿＀-￯]")
# 文ではなく、本文の「万」と日付を読み取るための字（domain/services/documents.py）
PARSING = re.compile(r"\\d|\(\?:|^ ?\??万\|?$")
# ツールの説明文の部品。つないだ形で訳すので、`test_english.py` が、実際に配られる説明文で確かめる
DESCRIPTIONS = {"Field", "_SOURCE", "_steps"}
SLOT = re.compile(r"\{\d+\}")


@pytest.fixture
def english() -> Iterator[None]:
    before = language()
    set_language("en")
    yield
    set_language(before)


def _described(tree: ast.Module) -> set[int]:
    """文として出さない字（説明として置いた文字列と、ツールの引数の説明文）を集める。"""
    found: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            found.add(id(node.value))
        elif isinstance(node, ast.Call | ast.Assign):
            name = node.func if isinstance(node, ast.Call) else node.targets[0]
            if isinstance(name, ast.Name) and name.id in DESCRIPTIONS:
                found |= {id(inner) for inner in ast.walk(node)}
    return found


def _key(call: ast.Call) -> str:
    """`tr(…)` の引数から、表を引く鍵を作る（`tr` と同じ番号の付け方）。"""
    key, slots = "", 0
    for arg in call.args:
        for part in arg.values if isinstance(arg, ast.TemplateStr) else [arg]:
            if isinstance(part, ast.Constant):
                key += str(part.value)
            else:
                key += f"{{{slots}}}"
                slots += 1
    return key


def _literal(call: ast.Call) -> bool:
    """引数がその場に書いた文だけか（定数の名前や表から引いた値を渡していないか）。"""
    return all(isinstance(arg, ast.Constant | ast.TemplateStr) for arg in call.args)


def messages() -> dict[str, str]:
    """日本語の文の鍵から、書いてある場所を引く表を作る（src の全部のファイル）。"""
    found: dict[str, str] = {}
    for path in sorted(SRC.rglob("*.py")):
        name = path.relative_to(SRC).as_posix()
        if name == "messages_en.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        done = _described(tree)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "tr"
                and _literal(node)
            ):
                found[_key(node)] = f"{name}:{node.lineno}"
                for arg in node.args:
                    parts = arg.values if isinstance(arg, ast.TemplateStr) else [arg]
                    done |= {id(part) for part in parts if isinstance(part, ast.Constant)}
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in done
                and JAPANESE.search(node.value)
                and not PARSING.search(node.value)
            ):
                found[node.value] = f"{name}:{node.lineno}"
    return found


def test_every_message_has_an_english_text() -> None:
    missing = {where: key for key, where in messages().items() if key not in MESSAGES}

    assert missing == {}


def test_english_texts_are_used_and_keep_their_values() -> None:
    known = messages()

    # ツールの説明文（docstring と引数の説明）は test_english.py が、実際に配られる形で確かめる
    assert [key for key, text in MESSAGES.items() if JAPANESE.search(text)] == []
    assert [
        key for key, text in MESSAGES.items() if {*SLOT.findall(key)} != {*SLOT.findall(text)}
    ] == []
    assert len(known) > 500


def test_messages_with_values_are_written_as_t_strings() -> None:
    # f-string のまま残すと、値が入ったあとの文になり、表を引けない
    left = [
        f"{path.relative_to(SRC)}:{node.lineno}"
        for path in sorted(SRC.rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.JoinedStr)
        and any(isinstance(v, ast.Constant) and JAPANESE.search(str(v.value)) for v in node.values)
        and not any(
            isinstance(v, ast.Constant) and PARSING.search(str(v.value)) for v in node.values
        )
    ]

    assert left == []


def test_tr_fills_values_in_the_order_of_the_english_text(
    english: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(MESSAGES, "{0} を {1} にした", "Set {1} to {0}")
    name, value = "{1}", "日本語の値"

    # 値の中の `{1}` は、もう一度は置き換えない。値は訳さない
    assert tr(t"{name} を {value} にした") == "Set 日本語の値 to {1}"


def test_tr_joins_its_parts_into_one_message(
    english: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(MESSAGES, "{0:03} ではなく {0} 件。続き", "")
    monkeypatch.setitem(MESSAGES, "全部で {0} 件、残り {1} 件", "{1} left of {0}")
    total, rest = 12, 0.256

    assert tr(t"全部で {total:,} 件、", t"残り {rest:.1%} 件") == "25.6% left of 12"


def test_tr_returns_the_written_text_in_japanese() -> None:
    count = 2

    assert tr(t"主張 {count!r} 件（", "残りは無い）") == "主張 2 件（残りは無い）"
    # 値の無い文の `{0}` は、そのまま出す（承認画面の JS が値を入れる）
    assert tr("{0} を待っている") == "{0} を待っている"


def test_an_unknown_language_is_refused() -> None:
    with pytest.raises(ValueError, match="RELKB_LANG must be one of: en, ja"):
        set_language("fr")

    assert language() == "ja"
