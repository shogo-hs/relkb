"""埋め込みモデル（本文をベクトルにするもの）への出入り口。"""

from collections.abc import Sequence
from typing import Protocol


class Embedder(Protocol):
    """本文を、意味の近さで比べられるベクトルにする。設定したときだけ使う（ADR 0013）。"""

    # モデルの名前。保存先の Meta の embed_model と比べ、違えば埋め込みを作り直す
    name: str

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """文をベクトルにする。

        Args:
            texts: ベクトルにする文。

        Returns:
            渡した順のベクトル。長さ（次元）はモデルで決まる。
        """
        ...
