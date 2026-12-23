"""文書（まとめと原文）の置き場への出入り口（ADR 0024）。"""

from collections.abc import Sequence
from typing import Protocol

from relkb.domain.entities.documents import DocMeta


class DocReader(Protocol):
    """文書を、番号と取得元で読む口。印と引用の照合が使う（ADR 0025）。"""

    def meta(self, number: int) -> DocMeta | None:
        """番号の文書の欄を返す。

        Args:
            number: 文書の番号。

        Returns:
            欄。その番号の文書が無い（ファイルが無い・1 行目が読めない）ときは None。
        """
        ...

    def by_origin(self, origin: str) -> list[int]:
        """取得元がちょうどこの値の文書の番号を返す。

        Args:
            origin: 取得元（URL はそろえた形）。

        Returns:
            番号。新しい順（番号の大きい順）。無ければ空。
        """
        ...

    def body(self, number: int) -> str | None:
        """番号の文書の本文（2 行目から）を返す。

        Args:
            number: 文書の番号。

        Returns:
            本文。文書が無いか、ファイルを開けない・1 行目が読めないときは None（本文が無い）。
        """
        ...


class DocStore(DocReader, Protocol):
    """文書を、番号で読み書きする口。番号は置き場が振る。"""

    def has_file(self, number: int) -> bool:
        """番号の文書のファイルがあるかを返す。1 行目が読めず meta が None の文書を、無い番号と分けるため。

        Args:
            number: 文書の番号。

        Returns:
            ファイルがあれば真（1 行目が読めなくても真）。
        """
        ...

    def notes(self) -> list[int]:
        """まとめの番号を全部返す。

        Returns:
            番号の小さい順。
        """
        ...

    def originals(self) -> list[int]:
        """原文の番号を全部返す（引かれていない原文を探すため。ADR 0038）。

        Returns:
            番号の小さい順。
        """
        ...

    def unreadable(self) -> list[int]:
        """1 行目が読めない文書の番号を返す（ファイルはあるのに欄が無い。まとめかもしれない。ADR 0038）。

        Returns:
            番号の小さい順。
        """
        ...

    def size(self, number: int) -> int | None:
        """番号の文書のファイルの大きさを返す。

        Args:
            number: 文書の番号。

        Returns:
            バイト数。ファイルが無い・開けないときは None。
        """
        ...

    def delete(self, numbers: Sequence[int]) -> None:
        """文書を表から外し、ファイルを消す（人が承認して消すとき。ADR 0038）。保存先を開いたスレッドで呼ぶ。

        ファイルを消せなくても、渡した番号は全部表から外す（保存先では消したことが決まっているので、読ませない）。

        Args:
            numbers: 消す文書の番号。ファイルが無い番号は飛ばす。

        Raises:
            OSError: 消せないファイルがあったとき（表からは全部外したあと。残ったファイルは次の起動で消す）。
        """
        ...

    def file_text(self, number: int) -> str | None:
        """番号の文書のファイルの中身を、1 行目も含めてそのまま返す（書き出しに写すため）。

        Args:
            number: 文書の番号。

        Returns:
            中身。読めないときは None。
        """
        ...

    def read(self, number: int) -> tuple[DocMeta, str] | None:
        """番号の文書のファイルを読み直して、今の欄と本文を返す（meta は、起動時か最後に書いたときの欄）。

        Args:
            number: 文書の番号。

        Returns:
            欄と本文。文書が無いか、ファイルを開けない・1 行目が読めないときは None。
        """
        ...

    def create(
        self, *, kind: str, title: str, origin: str, via: str, at: str, body: str
    ) -> DocMeta:
        """新しい番号で文書を作る。既にあるファイルは上書きしない。

        Args:
            kind: 種類（note か source）。
            title: 題。
            origin: 取得元。まとめは空。
            via: 原文の入り方。まとめは空。
            at: 作った日時（作った日時と最後に書き換えた日時の両方に入れる）。
            body: 本文。

        Returns:
            作った文書の欄。

        Raises:
            OSError: 書けないとき。
        """
        ...

    def replace(self, meta: DocMeta, body: str) -> None:
        """既にある文書のファイルを、欄と本文で丸ごと差し替える。

        Args:
            meta: 差し替えたあとの欄（番号は既にある文書のもの）。
            body: 差し替えたあとの本文。

        Raises:
            OSError: 書けないとき。
        """
        ...
