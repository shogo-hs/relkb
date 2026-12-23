"""返事・画面・コマンドの文を、選んだ言語で出す（ADR 0041）。

コードには日本語の文を書き、それをそのまま英訳の表（`messages_en.py`）を引く鍵にする。値の入る文は
t-string で書き、鍵の中では埋め込みを順番の番号（`{0}`・`{1}`）で表す。英語では語順が変わるので、英訳の側は
番号を好きな順に置ける。
"""

import re
from string.templatelib import Interpolation, Template, convert

from relkb.messages_en import MESSAGES

LANGUAGES = ("en", "ja")
_SLOT = re.compile(r"\{(\d+)\}")
# 1 つのプロセスは 1 つの言語で動く。relkb の入口（cli）が環境変数 RELKB_LANG を読んで決める
_current = "ja"


def set_language(value: str) -> None:
    """このプロセスが出す文の言語を決める。

    Args:
        value: `en` か `ja`。

    Raises:
        ValueError: ほかの値のとき。
    """
    global _current
    if value not in LANGUAGES:
        raise ValueError(f"RELKB_LANG must be one of: {', '.join(LANGUAGES)}")
    _current = value


def language() -> str:
    """今の言語を返す。

    Returns:
        `en` か `ja`。
    """
    return _current


def tr(*parts: str | Template) -> str:
    """日本語の文を、今の言語の文にする。

    Args:
        *parts: 日本語の文。値の入る部分は t-string で渡す。長い文は、いくつかに分けて並べて渡すと、つないだ
            1 つの文として扱う（t-string を隣に並べてつなぐ書き方は、変異テストの libcst が読めない）。

    Returns:
        今の言語の文。英訳が表に無ければ日本語のまま返す（抜けはテストが見つける）。
    """
    key, values = "", list[str]()
    for part in parts:
        for piece in [part] if isinstance(part, str) else part:
            if isinstance(piece, Interpolation):
                key += f"{{{len(values)}}}"
                values.append(format(convert(piece.value, piece.conversion), piece.format_spec))
            else:
                key += piece
    pattern = key if _current == "ja" else MESSAGES.get(key, key)
    # 値に `{0}` の形の字が入っていても、もう一度は置き換えない
    return _SLOT.sub(lambda found: values[int(found[1])], pattern) if values else pattern
