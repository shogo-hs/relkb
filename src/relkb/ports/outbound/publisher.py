"""テキストの書き出し先への出入り口。"""

from collections.abc import Mapping, Sequence
from typing import Protocol

from relkb.domain.entities.records import Snapshot


class Publisher(Protocol):
    """主張が変わるたびに中身をテキストに書き直し、まとめの文書を写して残す先（ADR 0007・0024）。"""

    def publish(self, snapshot: Snapshot, message: str) -> str | None:
        """中身を書き直し、変わっていれば履歴に残す。失敗しても例外は送出しない。

        Args:
            snapshot: 書き出す中身。
            message: 履歴に残す 1 行（例 `remember c12`）。

        Returns:
            失敗したときは、返事に添える 1 行。うまくいけば None。
        """
        ...

    def publish_docs(self, texts: Mapping[int, str], message: str) -> str | None:
        """まとめの文書のファイルを写し、変わっていれば履歴に残す。失敗しても例外は送出しない。

        Args:
            texts: 文書の番号から、ファイルの中身（1 行目の欄も含めてそのまま）への対応。
            message: 履歴に残す 1 行（例 `write_doc d12`）。

        Returns:
            失敗したときは、返事に添える 1 行。うまくいけば None。
        """
        ...

    def drop_docs(self, numbers: Sequence[int], message: str) -> str | None:
        """消したまとめの写しを消し、履歴に残す（ADR 0038）。失敗しても例外は送出しない。

        Args:
            numbers: 消した文書の番号。写しの無い番号は飛ばす。
            message: 履歴に残す 1 行。

        Returns:
            失敗したときは、返事に添える 1 行。うまくいけば None。
        """
        ...
