"""全部のテストに効く準備。

返事の文は、コードに書いた日本語で確かめる。英語の文は `test_english.py` が確かめる。環境変数は、別のプロセスで
動かすコマンドのテストのために入れる。
"""

import os

from relkb.i18n import set_language

os.environ["RELKB_LANG"] = "ja"
set_language("ja")
