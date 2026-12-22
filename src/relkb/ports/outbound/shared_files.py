"""配る手順のファイルの置き場への出入り口。"""

from typing import Protocol


class SharedFileError(Exception):
    """配る手順のファイルを読めない・書けないときに送出する。文は理由。"""


class SharedFiles(Protocol):
    """手順を書き出す先と、相手がくれたファイルを読む口。"""

    def write(self, name: str, text: str) -> str:
        """書き出し用のフォルダにファイルを書く。同じ名前があれば置き換える。

        Args:
            name: ファイルの名前（フォルダは含めない）。
            text: 中身。

        Returns:
            書いたファイルのパス。

        Raises:
            SharedFileError: 書けないとき。
        """
        ...

    def read(self, path: str, limit: int) -> bytes:
        """渡されたパスのファイルを読む。

        Args:
            path: ファイルのパス（`~` を展開する）。
            limit: 読んでよい大きさの上限（バイト）。

        Returns:
            中身。

        Raises:
            SharedFileError: ファイルが無い・普通のファイルでない・上限より大きい・読めないとき。
        """
        ...
