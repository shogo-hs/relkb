"""サーバーが持つ文書（まとめと原文）の形（ADR 0024）。

文書は主張の保存先（グラフ）には入れず、データの置き場のファイルとして持つ。主張からは出所の
`doc:d12` でたどる。
"""

from dataclasses import dataclass

# 文書の種類。まとめは書き換えられ、原文は本文を書き換えない
DOC_KINDS = {"note": "まとめ", "source": "原文"}
# 原文の入り方。direct と reader はサーバーが取った、given はエージェントが本文を渡した（ADR 0026）。まとめは空。
# failed は痕跡だけの値で、消した原文が、変換サービスの返したエラーページなどで取れていなかった（ADR 0038）
DOC_VIAS = ("direct", "reader", "given", "failed")


@dataclass(frozen=True)
class DocMeta:
    """文書 1 つの、本文のほかの欄（ファイルの 1 行目に持つ）。"""

    # 番号（表示と出所の `doc:d12` の数字）
    id: int
    kind: str
    title: str
    # 原文の取得元（URL はそろえた形）。まとめは空
    origin: str
    # 原文の入り方（given はエージェントが本文を渡した）。まとめは空
    via: str
    created_at: str
    # まとめは最後に書き換えた日時。原文はサーバーが最後に中身を確かめた日時
    updated_at: str
    # 版の番号（ADR 0025）。作ったとき 1、本文を書き換えるたびに 1 進む。原文の確かめた日時だけの差し替えでは進めない
    rev: int = 1
