"""埋め込みをそろえる・計算する。設定（RELKB_EMBED_MODEL）を入れたときだけ使う（ADR 0013）。"""

import sys
from collections.abc import Callable

from relkb.i18n import tr
from relkb.ports.outbound.embedder import Embedder
from relkb.ports.outbound.store import Store

# 起動時に 1 回で計算する件数。大きいとメモリの最大が上がる（480 字の本文を 64 件ずつで 960 MB 近く）。
# 止める合図と進み具合は、この区切りごとに見る
BATCH = 8


def align_embeddings(
    store: Store,
    embedder: Embedder,
    report: Callable[[str], None],
    stopping: Callable[[], bool] = lambda: False,
) -> None:
    """起動時に、保存先の埋め込みを今のモデルにそろえる。

    保存先の Meta の embed_model がモデルの名前と違えば（無いときも）、埋め込みを全部消す。そのあと、
    埋め込みの無い主張（取り込みのあとや、設定を外していたあいだに覚えた主張）の分だけ計算して入れる。
    区切りごとに書くので、途中で止めても落ちても、次の起動で残りから計算する。

    Args:
        store: 書き込み用に開いた保存先。
        embedder: 設定で選んだ埋め込みモデル。
        report: 件数と進み具合を 1 行ずつ渡す先。
        stopping: 止める合図を受けていれば真を返す関数。真なら、区切りで計算をやめる。
    """
    if store.embedding_model() != embedder.name:
        store.reset_embeddings(embedder.name)
        report(tr(t"埋め込みモデルを {embedder.name} にした"))
    texts = store.unembedded()
    ids = list(texts)
    for start in range(0, len(ids), BATCH):
        if stopping():
            report(tr(t"止める合図を受けたので、埋め込みの計算をやめた（{start}/{len(ids)} 件）"))
            return
        batch = ids[start : start + BATCH]
        vectors = embedder.embed([texts[claim_id] for claim_id in batch])
        store.set_embeddings(dict(zip(batch, vectors, strict=True)))
        report(tr(t"埋め込みを計算した（{start + len(batch)}/{len(ids)} 件）"))


def embed_one(embedder: Embedder, text: str) -> list[float] | None:
    """文を 1 つベクトルにする。失敗しても例外を送出しない。

    Args:
        embedder: 埋め込みモデル。
        text: ベクトルにする文。

    Returns:
        ベクトル。計算に失敗したら None（任意の機能の失敗で、覚える・探すを止めないため）。
        失敗したことは標準エラーに 1 行出す（モデルが壊れたままでも気づけるように）。
    """
    try:
        return embedder.embed([text])[0]
    except Exception as error:
        reason = str(error).split("\n")[0]
        print(
            tr(
                t"埋め込みを計算できなかった（{reason}）。覚えるときは埋め込み無しで覚え、",
                "探すときは全文検索だけで探した",
            ),
            file=sys.stderr,
        )
        return None
