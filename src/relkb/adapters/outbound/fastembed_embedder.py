"""fastembed（ONNX で動く埋め込みのライブラリ）で、本文をベクトルにする実装（ADR 0013）。"""

from collections.abc import Sequence
from pathlib import Path

from relkb.domain.services.rules import shown
from relkb.i18n import tr


class EmbedderError(Exception):
    """埋め込みの設定があるのに、ライブラリが無いか、モデルを読み込めないときに送出する。"""


class FastEmbedder:
    """fastembed のモデル 1 つ。設定（RELKB_EMBED_MODEL）があるときだけ作る。"""

    def __init__(self, name: str, cache: Path) -> None:
        """ライブラリを読み込み、モデルを読み込む（手元に無ければ取ってくる）。

        Args:
            name: fastembed が扱うモデルの名前。
            cache: 取ってきたモデルを置くフォルダ。

        Raises:
            EmbedderError: ライブラリが入っていないときと、モデルを読み込めないとき（知らない名前・取ってこられない）。
        """
        # 設定が無いときは読み込まない（起動の時間とメモリを変えない。入れていない環境でも、このファイルは読み込める）
        try:
            import fastembed
        except ImportError:
            raise EmbedderError(
                tr(
                    "RELKB_EMBED_MODEL を使うには、埋め込みのライブラリ（fastembed）を入れる",
                    "（入れ方は docs/operations.ja.md の「埋め込みを使う」）。使わないなら設定を外す",
                )
            ) from None
        try:
            # 計算用のメモリの溜め置き（arena）を切ると、常駐のメモリが 1 割ほど減る（64 件ずつ計算して 720 MB → 632 MB）
            self._model = fastembed.TextEmbedding(
                name, cache_dir=str(cache), enable_cpu_mem_arena=False
            )
        except Exception as error:
            reason = str(error).split("\n")[0]
            raise EmbedderError(
                tr(
                    t"埋め込みモデル {shown(name)} を読み込めない（{reason}）。",
                    "RELKB_EMBED_MODEL の名前（fastembed が扱うもの）と、ネットワークを確かめる",
                )
            ) from None
        self.name = name

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """文をベクトルにする。

        Args:
            texts: ベクトルにする文。

        Returns:
            渡した順のベクトル。
        """
        return [vector.tolist() for vector in self._model.embed(list(texts))]
