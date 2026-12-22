"""操作の記録と手順のツールが共通で使う、入力の読み方。主張の側の checks.Reader に、id とステップを足す。"""

import re
from collections.abc import Mapping, Sequence

from relkb.application.services.checks import Reader
from relkb.domain.entities.operations import NewStep
from relkb.domain.services.ops_rules import name_problems
from relkb.domain.services.rules import MAX_ITEMS, Problem, shown
from relkb.domain.value_objects.names import normalize_name
from relkb.i18n import tr

# 実行は r、操作は o、手順は p で始まる（主張の c・対象の e と重ならない）
PREFIXES = {"r": "実行", "o": "操作", "p": "手順"}
_ID = re.compile(r"([rop])([1-9][0-9]{0,14})")


class OpReader(Reader):
    """操作の記録と手順の入力を読みながら、不備を全部ためる。"""

    def ref(self, value: str, prefix: str) -> int:
        """`r12`・`o5`・`p3` の形の id を数にする。

        Args:
            value: 受け取った id。
            prefix: 期待する頭の文字（r・o・p）。

        Returns:
            id の数。形が違えば不備をためて 0 を返す。
        """
        match = _ID.fullmatch(normalize_name(value))
        if match is None or match[1] != prefix:
            self.problems.append(
                Problem(
                    "bad_value",
                    tr(
                        t"{tr(PREFIXES[prefix])}の id は {prefix}12 の形で渡す（受け取った値: {shown(value)}）"
                    ),
                )
            )
            return 0
        return int(match[2])

    def refs(self, values: Sequence[str], prefix: str) -> tuple[int, ...]:
        """受け取った id の列を数にする。重なりは 1 つにまとめる。

        Args:
            values: 受け取った id。
            prefix: 期待する頭の文字。

        Returns:
            渡された順の id の数。形の違うものは不備をためて飛ばす。
        """
        numbers = [self.ref(value, prefix) for value in values]
        return tuple(dict.fromkeys(number for number in numbers if number))

    def pairs(self, pairs: Sequence[Mapping[str, str]]) -> list[tuple[str, str]]:
        """操作の名前と環境の組の列を読む（配る前の突き合わせに使う）。

        Args:
            pairs: 各要素は {name, env}。

        Returns:
            渡された順の（名前, 環境）の組。重なりは 1 つにまとめる。空・複数行・長すぎる名前と、
            20 件（MAX_ITEMS）を超える列は不備をためる（語彙に有るかは見ない。相手の名前でもよい）。
        """
        if len(pairs) > MAX_ITEMS:
            self.problems.append(
                Problem("too_long", tr(t"check は 1 回の呼び出しで {MAX_ITEMS} 組まで"))
            )
        found = []
        for pair in pairs:
            name, env = pair.get("name", ""), pair.get("env", "")
            self.problems += name_problems(tr("check の name"), name) + name_problems(
                tr("check の env"), env
            )
            found.append((name, env))
        return list(dict.fromkeys(found))

    def steps(self, steps: Sequence[Mapping[str, object]]) -> list[NewStep]:
        """ステップの列を読む。

        Args:
            steps: 各要素は {name, skill か body, result, ops}。result を省くと ok、ops を省くと空。

        Returns:
            読んだステップ。中身の決まり（skill と body のどちらか一方など）は ops_rules.step_problems で見る。
        """
        return [
            NewStep(
                name=str(step.get("name", "")),
                skill=str(step.get("skill", "")),
                body=str(step.get("body", "")),
                result=str(step.get("result", "ok")),
                ops=self.refs(_strings(step.get("ops")), "o"),
            )
            for step in steps
        ]


def _strings(value: object) -> list[str]:
    """ステップの ops の値を、文字列の列にする。

    Args:
        value: 受け取った値。入口（server.py）で文字列の列だと確かめてある。

    Returns:
        文字列の列。無ければ空。
    """
    return [str(item) for item in value] if isinstance(value, list | tuple) else []
