"""配る手順のファイルを、データの置き場の下のフォルダに書き、渡されたパスから読む実装。"""

from pathlib import Path

from relkb.i18n import tr
from relkb.ports.outbound.shared_files import SharedFileError


class SharedFolder:
    """書き出し用のフォルダ 1 つ。テキストの書き出し（kb/）とは別の場所にする（ADR 0007 を当てない）。"""

    def __init__(self, folder: Path) -> None:
        """フォルダを受け取る。無ければ、書くときに作る。

        Args:
            folder: 書き出し用のフォルダ。
        """
        self._folder = folder

    def write(self, name: str, text: str) -> str:
        """書き出し用のフォルダにファイルを書く。一時の名前に書き終えてから名前を変える。

        コマンドの全文が入るので、フォルダもファイルも本人だけが読める権限にする。

        Args:
            name: ファイルの名前。
            text: 中身。

        Returns:
            書いたファイルのパス。

        Raises:
            SharedFileError: 書けないとき。
        """
        target = self._folder / name
        temporary = target.with_name(name + ".tmp")
        try:
            self._folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            # 既にあるフォルダ（前の版が作ったもの）と、書きかけで残ったファイルには mode が効かない
            self._folder.chmod(0o700)
            temporary.unlink(missing_ok=True)
            temporary.touch(mode=0o600)
            temporary.write_text(text, encoding="utf-8")
            temporary.replace(target)
        except OSError as error:
            raise SharedFileError(tr(t"{target} に書けない（{error.strerror}）")) from None
        return str(target)

    def read(self, path: str, limit: int) -> bytes:
        """渡されたパスのファイルを、上限の大きさまで読む。

        Args:
            path: ファイルのパス。
            limit: 上限（バイト）。

        Returns:
            中身。

        Raises:
            SharedFileError: ファイルが無い・普通のファイルでない・上限より大きい・読めないとき。
        """
        source = Path(path).expanduser()
        try:
            if not source.is_file():
                raise SharedFileError(tr(t"{path} というファイルは無い"))
            with source.open("rb") as file:
                data = file.read(limit + 1)
        except OSError as error:
            raise SharedFileError(tr(t"{path} を読めない（{error.strerror}）")) from None
        if len(data) > limit:
            raise SharedFileError(tr(t"{path} は {limit} バイトより大きい"))
        return data
