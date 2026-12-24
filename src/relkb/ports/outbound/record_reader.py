"""記録のファイル（エージェントのセッションの記録）を読む出入り口。"""

from typing import Protocol

from relkb.domain.entities.operations import RawCall


class RecordError(Exception):
    """記録のファイルが無い・読めないときに送出する。文は、そのまま利用者に返せる 1 行。"""


class RecordReader(Protocol):
    """記録のファイルから、ツールの呼び出しを順に読む。"""

    def read(self, source: str) -> list[RawCall]:
        """記録のファイルを読む。

        Args:
            source: 記録のファイルのパス。

        Returns:
            ツールの呼び出し。記録に出てきた順で、順番は 1 から振る。結果の無い呼び出しは、いちばん最後の
            応答のものなら結果を待っている（waiting）、それより前なら途中で止めた（ダメだった）ものにする。

        Raises:
            RecordError: ファイルが無い・読めないとき。
        """
        ...
