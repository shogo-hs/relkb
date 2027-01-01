"""relate（組み込み型のグラフ DB）を保存先にする実装。"""

import re
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, fields
from operator import attrgetter
from pathlib import Path
from typing import Any, cast

import relate

from relkb.domain.entities.documents import DocMeta
from relkb.domain.entities.records import (
    Basis,
    Call,
    Citation,
    Claim,
    Entity,
    NewCall,
    NewCitation,
    NewClaim,
    NewEntity,
    NewProposal,
    Proposal,
    Snapshot,
    Source,
    Tombstone,
)
from relkb.domain.services.documents import clean_origin, doc_locator
from relkb.domain.services.rules import clipped, tombstone_problems
from relkb.domain.services.tokenize import index_text, stem
from relkb.domain.value_objects.names import is_url
from relkb.i18n import tr
from relkb.ports.outbound.store import NotPurgeableError, StoreLockedError

# 今入っている relate の版。保存先の Meta（最後に書き込み用に開いた版）と比べる
VERSION: str = relate.__version__

# relate 1.3 から、全文索引は語の中の漢字とひらがなを 1 字ずつに割る。relkb が区切った 2 文字の語（ADR 0006）も
# 割られ、どちらかの字があれば当たってしまう（解析器を whitespace などにしても変わらず、cjk は 1 字の語を落とす。
# 1.5.0 で実測）。英数字だけの語は割らないので、索引には、英数字だけでない語を字の符号位置の 16 進に置き換えた
# 別の欄（terms）を張る。relkb の語の並び（text_index・search_index）はそのまま持つ
_ASCII_TERM = re.compile(r"[0-9a-z]+")
# 前の版の印のままの保存先を、読み取り専用で開いたときの relate のエラー（1.5.0 で実測）
_NOT_ADOPTED = "still carries the legacy"


# 全文索引の欄（terms）の作り方の版。語の区切り方やそろえ方（tokenize の index_tokens・stem）、置き換え方を変えたら上げる
TERMS_VERSION = 3
# 1 回の文で書く量（文字の数）の目安。relate は 1 回の確定で書ける量を 256 MB までにしている（1.7.0 で実測）
_BATCH = 4_000_000
# この語数までは、当たりの割合を relate の中で数える方が、欄を取り出して数えるより速い（約 6,000 件の主張で実測）
_FEW_TERMS = 40


def relate_terms(text: str) -> str:
    """空白でつないだ語を、relate の全文索引が割らない形にする。

    Args:
        text: 空白でつないだ語（全文検索用のコピーか、問いの語）。

    Returns:
        英数字だけの語はそのまま、ほかの語は `qu` と字ごとの符号位置の 16 進 6 桁にした語（`安定` →
        `qu005b89005b9a`）を、空白でつないだもの。語の境目と同じ語どうしの一致は元のまま保たれる。
    """
    return " ".join(
        term if _ASCII_TERM.fullmatch(term) else "qu" + "".join(f"{ord(c):06x}" for c in term)
        for term in text.split()
    )


def index_terms(tokens: str) -> str:
    """全文検索用のコピーから、全文索引に張る欄（terms）を作る。

    Args:
        tokens: 空白でつないだ語（主張の text_index か、手順の search_index）。

    Returns:
        語形をそろえてから、relate の全文索引が割らない形にしたもの。
    """
    return relate_terms(" ".join(map(stem, tokens.split())))


class StoreNotAdoptedError(relate.OperationalError):
    """前の版の relate の印のままの保存先を、読み取り専用で開こうとしたときに送出する。

    relate 1.5 は、古い保存先を最初に書き込み用で開いたときに印のファイルを付け替え、それまでは読み取り専用で
    開けない。付け替えると前の版では開けなくなる（ADR 0003）。
    """


# 番号と出所の場所は重ならせない。痕跡は種類と番号の組を重ならせない（ADR 0038）。消す提案は書き出さない。
# 全文索引は、語に区切ったコピーを relate 用に置き換えた欄（terms）に張る（ADR 0006。1.4 までの索引 claim_text は消す）
_SCHEMA = (
    "CREATE CONSTRAINT claim_id IF NOT EXISTS FOR (c:Claim) REQUIRE c.id IS UNIQUE",
    "CREATE CONSTRAINT source_id IF NOT EXISTS FOR (s:Source) REQUIRE s.id IS UNIQUE",
    "CREATE CONSTRAINT source_locator IF NOT EXISTS FOR (s:Source) REQUIRE s.locator IS UNIQUE",
    "CREATE CONSTRAINT entity_id IF NOT EXISTS FOR (e:Entity) REQUIRE e.id IS UNIQUE",
    "CREATE CONSTRAINT call_id IF NOT EXISTS FOR (k:Call) REQUIRE k.id IS UNIQUE",
    "CREATE CONSTRAINT tombstone_key IF NOT EXISTS FOR (t:Tombstone) REQUIRE (t.kind, t.id) IS UNIQUE",
    "CREATE CONSTRAINT proposal_id IF NOT EXISTS FOR (x:Proposal) REQUIRE x.id IS UNIQUE",
    "DROP INDEX claim_text IF EXISTS",
    "CREATE FULLTEXT INDEX claim_terms IF NOT EXISTS FOR (c:Claim) ON EACH [c.terms]",
)

# 覚えるときも取り込むときも、同じ文で書く（行のリストを $rows で渡す）
_PAIR = "UNWIND $rows AS row MATCH (a:{a} {{id: row.a}}), (b:{b} {{id: row.b}}) "
_CREATE = {
    "Claim": "UNWIND $rows AS row CREATE (n:Claim) SET n = row",
    "Entity": "UNWIND $rows AS row CREATE (n:Entity) SET n = row",
    "Source": "UNWIND $rows AS row CREATE (n:Source) SET n = row",
    "Call": "UNWIND $rows AS row CREATE (n:Call) SET n = row",
    "Tombstone": "UNWIND $rows AS row CREATE (n:Tombstone) SET n = row",
    "Proposal": "UNWIND $rows AS row CREATE (n:Proposal) SET n = row",
    "ABOUT": _PAIR.format(a="Claim", b="Entity") + "CREATE (a)-[:ABOUT {pos: row.pos}]->(b)",
    # 同じ（主張・出所・引用・日付）の組は 1 本にまとめる
    "CITES": _PAIR.format(a="Claim", b="Source")
    + "MERGE (a)-[:CITES {quote: row.quote, at: row.at}]->(b)",
    "BASED_ON": _PAIR.format(a="Claim", b="Claim")
    + "CREATE (a)-[:BASED_ON {effect: row.effect}]->(b)",
    "SUPERSEDES": _PAIR.format(a="Claim", b="Claim") + "CREATE (a)-[:SUPERSEDES]->(b)",
    "RETURNED": _PAIR.format(a="Call", b="Claim") + "CREATE (a)-[:RETURNED]->(b)",
    "WROTE": _PAIR.format(a="Call", b="Claim") + "CREATE (a)-[:WROTE]->(b)",
}
# 主張から出る関係。書くと、その主張（行の a）の中身が変わる
_FROM_CLAIM = ("ABOUT", "CITES", "BASED_ON", "SUPERSEDES")
# 提案の欄のうち、番号のリストで持つもの
_PROPOSAL_LISTS = ("claims", "docs", "carried_docs", "kept_claims", "kept_docs")
_CLAIM_PROPERTIES = (
    "id",
    "kind",
    "text",
    "scope",
    "valid_from",
    "valid_to",
    "recorded_at",
    "closed_at",
    "close_reason",
    "recheck_days",
)


class QueryError(Exception):
    """利用者の書いた文を relate が断ったとき（文の誤り・書き込もうとした文）に送出する。文は relate のエラーの文。"""


class RelateConnection:
    """relate の保存先 1 つへの接続。開く・閉じる・版の印・文を流す、の共通部分。

    開いたスレッドでだけ使う（relate の接続の決まり）。中身の読み書きは、主張の保存先（RelateStore）と
    操作の記録の保存先（RelateOpsStore）がそれぞれ持つ。
    """

    # 書き込み用に開くときに流す制約と索引の文。保存先ごとに自分のものを持つ
    SCHEMA: tuple[str, ...] = ()
    # 全文索引を張るノードのラベルと、relkb の語の並びを持つ欄。書き込み用に開いたとき、terms の無いノードに足す
    FULLTEXT: tuple[str, str]

    def __init__(self, path: Path, *, read_only: bool = False) -> None:
        """保存先を開く。書き込み用なら、制約・索引・保存先の印（Meta）をそろえる。

        Args:
            path: 保存先のフォルダ。無ければ作られる。
            read_only: 真なら読み取り専用で開く。書き込むプロセスが動いている横でも開ける。

        Raises:
            StoreLockedError: ほかのプロセスが書き込み用に開いているとき。
            StoreNotAdoptedError: 前の版の印のままの保存先を、読み取り専用で開こうとしたとき。
        """
        try:
            self._conn = relate.connect(str(path), read_only=read_only)
        except relate.OperationalError as error:
            if _NOT_ADOPTED in str(error):
                raise StoreNotAdoptedError(
                    tr(
                        t"保存先 {path} は前の版の relate で書いたままで、読み取り専用では開けない",
                        "（relkb serve を一度起動すると、控えを取ってから開けるようにする）",
                    )
                ) from error
            if "storage locked" in str(error):
                raise StoreLockedError(
                    tr(
                        t"保存先 {path} は、ほかのプロセスが書き込み用に開いている",
                        "（書き込めるのは 1 プロセスだけ）",
                    )
                ) from error
            raise
        if not read_only:
            for statement in self.SCHEMA:
                self._conn.execute(statement)
            self._conn.execute(
                "MERGE (m:Meta) SET m.relate_version = $version",
                {"version": VERSION},
            )
            self._fill_terms()

    @staticmethod
    def adopt(path: Path) -> None:
        """前の版の印のままの保存先を書き込み用に開いて閉じ、今の版の印に付け替える。中身には書き込まない。

        Args:
            path: 保存先のフォルダ。
        """
        relate.connect(str(path)).close()

    def close(self) -> None:
        """保存先を閉じる。"""
        self._conn.close()

    def written_by(self) -> str | None:
        """保存先を最後に書き込み用に開いた relate の版を返す。

        Returns:
            Meta の relate_version。Meta が無ければ None。
        """
        rows = self._rows("MATCH (m:Meta) RETURN m.relate_version AS version")
        return rows[0]["version"] if rows else None

    def query(self, cypher: str) -> list[dict[str, Any]]:
        """利用者の書いた Cypher を 1 本流して、結果の行を加工せずに返す。

        書き込みを断るのは relate に任せる（読み取り専用で開いた保存先は、書き込みを実行しようとした時点で断る）。

        Args:
            cypher: Cypher の文。

        Returns:
            結果の行。relate の `to_dict` の形（ノード・関係・経路は id・labels・type・properties などを
            持つ辞書）。日付など JSON に無い値は、Python の値のまま。

        Raises:
            QueryError: 文の誤りと、読み取り専用の保存先に書き込もうとしたとき。
        """
        try:
            # 行の型注釈は dict だが、実体は to_dict（欠けの無い JSON 向けの形）を持つ relate の Record
            return [row.to_dict() for row in self._conn.execute(cypher, {})]  # type: ignore[attr-defined]
        except relate.Error as error:
            raise QueryError(str(error)) from None

    def _rows(self, query: str, **params: object) -> list[dict[str, Any]]:
        """文を 1 本流して、行を辞書のリストで返す。

        Args:
            query: Cypher の文。値は必ず `$名前` で渡す。
            **params: 文に渡す値。

        Returns:
            結果の行。
        """
        return [dict(row) for row in self._conn.execute(query, params).data()]

    def _write(self, query: str, rows: Sequence[Mapping[str, object]]) -> None:
        """行のリストを、1 回に書く量（_BATCH）ごとに分けて書く。行が無ければ何もしない。

        トランザクションの外で呼ぶと、分けたひとまとまりごとに確定する（全部を一度に確定すると、件数の多い
        保存先で relate の上限を超える）。

        Args:
            query: `UNWIND $rows AS row` で始まる Cypher の文。
            rows: 渡す行。
        """
        batch: list[Mapping[str, object]] = []
        size = 0
        for row in rows:
            batch.append(row)
            # ノードや関係そのものの分は、1 行 100 字とみなす
            size += 100 + sum(len(str(value)) for value in row.values())
            if size >= _BATCH:
                self._rows(query, rows=batch)
                batch, size = [], 0
        if batch:
            self._rows(query, rows=batch)

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        """中の書き込みを、全部入るか、どれも入らないかにする。

        Yields:
            何も渡さない。中か確定（commit）で例外が出たら、書き込みを全部戻して送出し直す。
        """
        # relate-db 1.2.0 は BEGIN の文を受け付けないので、接続の autocommit を切って束ねる
        self._conn.autocommit = False
        try:
            yield
            self._conn.commit()
        except BaseException:
            self._conn.rollback()
            raise
        finally:
            self._conn.autocommit = True

    def _fill_terms(self) -> None:
        """全文索引の欄（terms）を、語の並びから作って足す。

        作り方の版（TERMS_VERSION）が保存先の印と違えば、全部を作り直す（relkb 0.5.3 までの保存先）。同じなら、
        欄の無いノードにだけ足す（手で足したノードなど）。
        """
        label, source = self.FULLTEXT
        (meta,) = self._rows("MATCH (m:Meta) RETURN m.terms_version AS version")
        missing = "AND n.terms IS NULL " if meta["version"] == TERMS_VERSION else ""
        if not missing:
            self._resplit()
        rows = self._rows(
            f"MATCH (n:{label}) WHERE n.{source} IS NOT NULL {missing}"
            f"RETURN n.id AS id, n.{source} AS text"
        )
        self._write(
            f"UNWIND $rows AS row MATCH (n:{label} {{id: row.id}}) SET n.terms = row.terms",
            [{"id": row["id"], "terms": index_terms(row["text"])} for row in rows],
        )
        if not missing:
            self._rows("MATCH (m:Meta) SET m.terms_version = $version", version=TERMS_VERSION)

    def _resplit(self) -> None:
        """語の並び（FULLTEXT の欄）を、もとの文から今の区切り方で作り直す。"""
        raise NotImplementedError

    def _next_id(self, label: str) -> int:
        """次に振る連番を返す。

        Args:
            label: ノードのラベル。

        Returns:
            今の最大の id ＋ 1。1 件も無ければ 1。
        """
        # max() は全部のノードを読む。id の範囲で絞って大きい順にすると、番号の索引の端の 1 件だけで済む
        rows = self._rows(
            f"MATCH (n:{label}) WHERE n.id > 0 RETURN n.id AS id ORDER BY n.id DESC LIMIT 1"
        )
        return int(rows[0]["id"]) + 1 if rows else 1


class RelateStore(RelateConnection):
    """主張の保存先。"""

    SCHEMA = _SCHEMA
    FULLTEXT = ("Claim", "text_index")

    def __init__(self, path: Path, *, read_only: bool = False) -> None:
        """保存先を開く。

        Args:
            path: 保存先のフォルダ。無ければ作られる。
            read_only: 真なら読み取り専用で開く。

        Raises:
            StoreLockedError: ほかのプロセスが書き込み用に開いているとき。
            StoreNotAdoptedError: 前の版の印のままの保存先を、読み取り専用で開こうとしたとき。
        """
        super().__init__(path, read_only=read_only)
        # 前の snapshot で読んだ主張。書き込みのたびに全件を読み直さないために持つ。書き込むのはこの接続だけなので
        # （ADR 0003）、書き換えた主張だけを外せば（_create・_close）、残りは保存先と同じ。読み取り専用なら、横で
        # ほかのプロセスが書き換えるので持たない
        self._kept: dict[int, Claim] | None = None if read_only else {}

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        """書き込みを束ね、この中で書く呼び出しの記録（_write_call。1 つまで）の番号を最初に決める。

        トランザクションの中で何かを書いたあとは、relate が番号の索引を使わずに記録を全部たどる（1.7.0 で実測。
        約 37,000 件で 70 ms）。

        Yields:
            何も渡さない。
        """
        with super()._transaction():
            self._call_id = self._next_id("Call")
            yield

    def _resplit(self) -> None:
        """主張の語の並びを、本文と対象の名前から作り直す。"""
        rows = self._rows(
            "MATCH (c:Claim) OPTIONAL MATCH (c)-[:ABOUT]->(e:Entity) "
            "RETURN c.id AS id, c.text AS text, collect(e.name) AS names, collect(e.aliases) AS aliases"
        )
        self._write(
            "UNWIND $rows AS row MATCH (c:Claim {id: row.id}) SET c.text_index = row.text",
            [
                {
                    "id": row["id"],
                    "text": index_text(
                        row["text"], [*row["names"], *(name for a in row["aliases"] for name in a)]
                    ),
                }
                for row in rows
            ],
        )

    def _next_id(self, label: str) -> int:
        """次に振る連番を返す。主張と提案の番号は、痕跡が指す番号も使い回さない（ADR 0038）。

        提案は書き出さないので、取り込み直した保存先では痕跡だけが、消したときの提案の番号を覚えている。

        Args:
            label: ノードのラベル。

        Returns:
            今の最大の id ＋ 1。主張なら痕跡の主張の最大の id ＋ 1、提案なら痕跡の提案の番号の最大 ＋ 1 より
            小さくしない。
        """
        after = super()._next_id(label)
        gone = {
            "Claim": "MATCH (t:Tombstone {kind: 'claim'}) RETURN coalesce(max(t.id), 0) + 1 AS next",
            "Proposal": "MATCH (t:Tombstone) RETURN coalesce(max(t.proposal), 0) + 1 AS next",
        }.get(label)
        if gone is None:
            return after
        return max(after, int(self._rows(gone)[0]["next"]))

    def counts(self) -> tuple[int, int, int, int]:
        """減ることの無い 4 つの数を返す（保存先が書き出しより古くないかを比べるのに使う）。

        Returns:
            主張の数・閉じた主張の数・出所の引用（CITES）の数に、それぞれ消した主張の痕跡の分（件数・件数・
            消したときの引用の数）を足したものと、痕跡の件数。消すのは閉じた主張だけで、消すと同じ数だけ
            痕跡が増えるので、どれも減らない。
        """
        row = self._rows("MATCH (c:Claim) RETURN count(c) AS claims, count(c.closed_at) AS closed")[
            0
        ]
        cites = self._rows("MATCH (:Claim)-[r:CITES]->(:Source) RETURN count(r) AS n")[0]["n"]
        tombstones = self.tombstones()
        gone = [t for t in tombstones if t.kind == "claim"]
        return (
            int(row["claims"]) + len(gone),
            int(row["closed"]) + len(gone),
            int(cites) + sum(t.cites or 0 for t in gone),
            len(tombstones),
        )

    def tombstones(self) -> list[Tombstone]:
        """消した主張と文書の痕跡を全部返す。

        Returns:
            痕跡。種類と番号の順。
        """
        rows = self._rows("MATCH (t:Tombstone) RETURN properties(t) AS p")
        found = [
            Tombstone(**{f.name: row["p"].get(f.name) for f in fields(Tombstone)}) for row in rows
        ]
        return sorted(found, key=lambda t: (t.kind, t.id))

    def search_text(self, terms: Sequence[str], limit: int) -> list[int]:
        """全文検索で当たった主張の id を、得点の高い順に返す。

        Args:
            terms: 問いの語。どれか 1 つが入っていれば当たる。
            limit: 取る件数の上限。

        Returns:
            主張の id。閉じた主張も含む。同点は id の小さい順（relate は同点の並びを決めていない）。
        """
        rows = self._rows(
            "MATCH (c:Claim) SEARCH c IN (FULLTEXT INDEX claim_terms FOR $terms LIMIT $limit) "
            "SCORE AS score RETURN c.id AS id, score",
            terms=relate_terms(" ".join(terms)),
            limit=limit,
        )
        return [int(row["id"]) for row in sorted(rows, key=lambda r: (-r["score"], r["id"]))]

    def count_terms(self, terms: Sequence[Sequence[str]], ids: Sequence[int]) -> dict[int, int]:
        """問いの語のうち、主張に入っているものの数を返す。

        語形をそろえ終えた欄（terms）を、ふつうの長さの問いでは relate の中で数える。語の数に比例して遅くなるので、
        長い問い（_FEW_TERMS 語より多い）では、欄を取り出して Python で数える。

        Args:
            terms: 問いの語ごとに、その語と、代わりに書いてあってもよい語。どれかが入っていれば 1 と数える。
            ids: 主張の id。

        Returns:
            主張の id から数への対応。無い id は入らない。
        """
        groups = [relate_terms(" ".join(group)).split() for group in terms]
        if sum(map(len, groups)) > _FEW_TERMS:
            rows = self._rows(
                "MATCH (c:Claim) WHERE c.id IN $ids RETURN c.id AS id, c.terms AS terms",
                ids=list(ids),
            )
            held = {int(row["id"]): set(row["terms"].split()) for row in rows}
            return {
                i: sum(not own.isdisjoint(group) for group in groups) for i, own in held.items()
            }
        rows = self._rows(
            "MATCH (c:Claim) WHERE c.id IN $ids WITH c.id AS id, ' ' + c.terms + ' ' AS words "
            "RETURN id, size([group IN $groups WHERE any(word IN group WHERE words CONTAINS word)]) "
            "AS count",
            ids=list(ids),
            # 語の途中に当たらないように、両側の空白まで含めて比べる
            groups=[[f" {word} " for word in group] for group in groups],
        )
        return {int(row["id"]): int(row["count"]) for row in rows}

    def search_vector(self, vector: Sequence[float], limit: int) -> list[int]:
        """問いのベクトルに近い主張の id を、近い順に返す。

        Args:
            vector: 問いのベクトル。
            limit: 取る件数の上限。

        Returns:
            主張の id。埋め込みのある主張だけ。同点は id の小さい順。
        """
        # relate のベクトル索引は ANN を作らず総当たりで探すので、索引を張らずに同じことを文で書く（ADR 0013）
        rows = self._rows(
            "MATCH (c:Claim) WHERE c.embedding IS NOT NULL "
            "RETURN c.id AS id, vector.similarity.cosine(c.embedding, $vector) AS score "
            "ORDER BY score DESC, id LIMIT $limit",
            vector=list(vector),
            limit=limit,
        )
        return [int(row["id"]) for row in rows]

    def embedding_model(self) -> str | None:
        """保存先の埋め込みを作ったモデルの名前を返す。

        Returns:
            Meta の embed_model。埋め込みを作ったことが無ければ None。
        """
        rows = self._rows("MATCH (m:Meta) RETURN m.embed_model AS model")
        return rows[0]["model"] if rows else None

    def reset_embeddings(self, model: str) -> None:
        """埋め込みを全部消し、Meta の embed_model を書き換える。両方入るか、どちらも入らない。

        Args:
            model: これから使うモデルの名前。
        """
        with self._transaction():
            self._rows("MATCH (c:Claim) REMOVE c.embedding")
            self._rows("MERGE (m:Meta) SET m.embed_model = $model", model=model)

    def unembedded(self) -> dict[int, str]:
        """埋め込みの無い主張の本文を返す。閉じた主張も含む。

        Returns:
            主張の id から本文への対応。id の小さい順。
        """
        rows = self._rows(
            "MATCH (c:Claim) WHERE c.embedding IS NULL RETURN c.id AS id, c.text AS text ORDER BY id"
        )
        return {int(row["id"]): str(row["text"]) for row in rows}

    def set_embeddings(self, vectors: Mapping[int, Sequence[float]]) -> None:
        """主張に埋め込みを入れる。

        Args:
            vectors: 主張の id からベクトルへの対応。
        """
        self._rows(
            "UNWIND $rows AS row MATCH (c:Claim {id: row.id}) SET c.embedding = row.vector",
            rows=[{"id": claim_id, "vector": list(vector)} for claim_id, vector in vectors.items()],
        )

    def claims(self, ids: Sequence[int]) -> list[Claim]:
        """主張を id で読む。

        Args:
            ids: 読みたい主張の id。

        Returns:
            渡した順の主張。無い id は飛ばす。
        """
        found = {claim.id: claim for claim in self._claims(ids)}
        return [found[claim_id] for claim_id in ids if claim_id in found]

    def narrow(
        self, ids: Sequence[int], *, scope: str | None, kind: str | None, include_closed: bool
    ) -> list[int]:
        """主張の id を、範囲・種類・閉じたかで絞る。主張の中身は読まない。

        Args:
            ids: 主張の id。
            scope: 残す範囲。None なら絞らない。
            kind: 残す種類。None なら絞らない。
            include_closed: 真なら閉じた主張も残す。

        Returns:
            残った id。渡した順。無い id は飛ばす。
        """
        rows = self._rows(
            "MATCH (c:Claim) WHERE c.id IN $ids AND ($scope IS NULL OR c.scope = $scope) "
            "AND ($kind IS NULL OR c.kind = $kind) AND ($closed OR c.closed_at IS NULL) "
            "RETURN c.id AS id",
            ids=list(ids),
            scope=scope,
            kind=kind,
            closed=include_closed,
        )
        kept = {row["id"] for row in rows}
        return [claim_id for claim_id in ids if claim_id in kept]

    def open_texts(self, scope: str) -> dict[int, str]:
        """ある範囲の、有効な主張の本文を全部返す。

        Args:
            scope: 範囲。

        Returns:
            主張の id から本文への対応。
        """
        rows = self._rows(
            "MATCH (c:Claim) WHERE c.scope = $scope AND c.closed_at IS NULL "
            "RETURN c.id AS id, c.text AS text",
            scope=scope,
        )
        return {int(row["id"]): str(row["text"]) for row in rows}

    def texts(self) -> list[str]:
        """主張の本文を全部返す。閉じた主張も含む。

        Returns:
            本文。並びは決まっていない。
        """
        return [str(row["text"]) for row in self._rows("MATCH (c:Claim) RETURN c.text AS text")]

    def citing(self, locator: str) -> list[int]:
        """ある出所を引いている主張の id を返す。

        Args:
            locator: そろえた形の、出所の場所。

        Returns:
            主張の id。新しい順。
        """
        rows = self._rows(
            "MATCH (c:Claim)-[:CITES]->(:Source {locator: $locator}) RETURN DISTINCT c.id AS id",
            locator=locator,
        )
        return sorted((int(row["id"]) for row in rows), reverse=True)

    def current_version(self, claim_id: int) -> int | None:
        """閉じた主張の、置き換えをたどった先にある有効な主張を返す。

        Args:
            claim_id: 主張の id。

        Returns:
            今の有効な主張の id。置き換え先が無い（やめた）なら None。
        """
        rows = self._rows(
            "MATCH (n:Claim)-[:SUPERSEDES*1..]->(:Claim {id: $id}) "
            "WHERE n.closed_at IS NULL RETURN n.id AS id",
            id=claim_id,
        )
        return int(rows[0]["id"]) if rows else None

    def dependents(self, claim_id: int) -> list[int]:
        """ある主張を根拠にしている、有効な主張の id を返す。

        Args:
            claim_id: 根拠の側の主張の id。

        Returns:
            主張の id。小さい順。
        """
        rows = self._rows(
            "MATCH (d:Claim)-[:BASED_ON]->(:Claim {id: $id}) "
            "WHERE d.closed_at IS NULL RETURN DISTINCT d.id AS id",
            id=claim_id,
        )
        return sorted(int(row["id"]) for row in rows)

    def closed_since(
        self, since: str, after_id: int | None, before: str, limit: int
    ) -> list[tuple[str, int]]:
        """指定した日時以降（その時刻を含む）に閉じた主張を、閉じた日時と id の順に返す。

        Args:
            since: `to_stamp` の形の日時。
            after_id: None でなければ、since の秒の中はこの id より大きいものだけを返す。
            before: この日時より前に閉じたものだけを返す（含まない）。
            limit: 返す件数の上限。

        Returns:
            閉じた日時と id の組。古い順。
        """
        after = (
            "c.closed_at >= $since"
            if after_id is None
            else "(c.closed_at > $since OR (c.closed_at = $since AND c.id > $id))"
        )
        rows = self._rows(
            f"MATCH (c:Claim) WHERE c.closed_at IS NOT NULL AND {after} AND c.closed_at < $before "
            "RETURN c.closed_at AS at, c.id AS id ORDER BY at, id LIMIT $limit",
            since=since,
            id=after_id or 0,
            before=before,
            limit=limit,
        )
        return [(str(row["at"]), int(row["id"])) for row in rows]

    def rechecked_at(self) -> dict[int, str]:
        """再確認（recheck）した主張と、最後に再確認した日時を返す。呼び出しの記録から読む。

        Returns:
            主張の id から日時（`to_stamp` の形）への対応。再確認していない主張は入らない。
        """
        rows = self._rows(
            "MATCH (k:Call {tool: 'recheck'})-[:WROTE]->(c:Claim) RETURN c.id AS id, max(k.at) AS at"
        )
        return {int(row["id"]): str(row["at"]) for row in rows}

    def lineage(self, claim_id: int) -> list[int]:
        """ある主張の置き換えの経緯を返す。

        Args:
            claim_id: 主張の id。

        Returns:
            新しい順の主張の id。渡した主張を含み、新しい方と古い方へ 10 件ずつまで。
        """
        newer = self._rows(
            "MATCH p = (n:Claim)-[:SUPERSEDES*0..10]->(:Claim {id: $id}) "
            "RETURN n.id AS id, length(p) AS hops",
            id=claim_id,
        )
        older = self._rows(
            "MATCH p = (:Claim {id: $id})-[:SUPERSEDES*1..10]->(o:Claim) "
            "RETURN o.id AS id, -length(p) AS hops",
            id=claim_id,
        )
        ranked = sorted([*newer, *older], key=lambda row: -row["hops"])
        return [int(row["id"]) for row in ranked]

    def claims_about(self, entity_id: int, limit: int | None = None) -> list[int]:
        """ある対象についての主張の id を返す。

        Args:
            entity_id: 対象の id。
            limit: 取る件数の上限。None なら全部。

        Returns:
            主張の id。閉じた主張も含む。知った日時の新しい順（同じ日時なら id の大きい順）。
        """
        rows = self._rows(
            "MATCH (c:Claim)-[:ABOUT]->(:Entity {id: $id}) "
            "RETURN c.id AS id ORDER BY c.recorded_at DESC, c.id DESC"
            + ("" if limit is None else " LIMIT $limit"),
            id=entity_id,
            limit=limit,
        )
        return [int(row["id"]) for row in rows]

    def entities(self) -> list[Entity]:
        """対象を全部返す。

        Returns:
            対象。id の小さい順。
        """
        rows = self._rows("MATCH (e:Entity) RETURN properties(e) AS p")
        found = [
            Entity(
                id=row["p"]["id"],
                name=row["p"]["name"],
                aliases=tuple(row["p"].get("aliases") or ()),
                definition=row["p"]["definition"],
            )
            for row in rows
        ]
        return sorted(found, key=lambda entity: entity.id)

    def locators(self, source_ids: Sequence[int]) -> dict[int, str]:
        """出所の id から場所を引く。

        Args:
            source_ids: 出所の id。

        Returns:
            id から場所への対応。
        """
        rows = self._rows(
            "MATCH (s:Source) WHERE s.id IN $ids RETURN s.id AS id, s.locator AS locator",
            ids=list(source_ids),
        )
        return {int(row["id"]): str(row["locator"]) for row in rows}

    def remember(self, claim: NewClaim, call: NewCall) -> int:
        """主張を覚える。関係・置き換え・別名・呼び出しの記録まで、全部入るか、どれも入らない。

        Args:
            claim: 検査を通った主張。
            call: この呼び出しの記録。

        Returns:
            覚えた主張の id。
        """
        with self._transaction():
            # 連番は、書き込みと同じトランザクションの中で今の最大値 ＋ 1 を取る
            claim_id = self._next_id("Claim")
            properties = {name: getattr(claim, name, None) for name in _CLAIM_PROPERTIES}
            self._create(
                "Claim",
                [
                    {
                        **properties,
                        "id": claim_id,
                        "text_index": claim.text_index,
                        "terms": index_terms(claim.text_index),
                        # 埋め込みが無ければ None で、書かない（_create）
                        "embedding": list(claim.embedding) if claim.embedding else None,
                    }
                ],
            )
            self._rows(
                "UNWIND $rows AS row MATCH (e:Entity {id: row.id}) "
                "SET e.aliases = coalesce(e.aliases, []) + [row.name]",
                rows=[{"id": alias.entity, "name": alias.name} for alias in claim.aliases],
            )
            self._rows(
                "UNWIND $rows AS row MATCH (c:Claim {id: row.id}) "
                "SET c.text_index = row.text_index, c.terms = row.terms",
                rows=[
                    {"id": i, "text_index": text, "terms": index_terms(text)}
                    for i, text in claim.reindexed
                ],
            )
            about = self._entity_ids(claim.about)
            self._create(
                "ABOUT", [{"a": claim_id, "b": entity, "pos": i} for i, entity in enumerate(about)]
            )
            self._create(
                "CITES",
                [
                    {"a": claim_id, "b": self._source_id(c.locator), "quote": c.quote, "at": c.at}
                    for c in claim.cites
                ],
            )
            self._create(
                "BASED_ON",
                [{"a": claim_id, "b": b.claim, "effect": b.effect} for b in claim.based_on],
            )
            if claim.replaces is not None:
                self._create("SUPERSEDES", [{"a": claim_id, "b": claim.replaces}])
                self._close(
                    claim.replaces,
                    at=claim.recorded_at,
                    reason=claim.replace_reason,
                    valid_to=claim.replaced_valid_to,
                )
            self._write_call(call, wrote=[claim_id])
        return claim_id

    def add_citation(self, claim_id: int, citation: NewCitation, call: NewCall) -> None:
        """主張に出所を足す（再確認）。出所と呼び出しの記録が、両方入るか、どちらも入らない。

        Args:
            claim_id: 確かめた主張の id。
            citation: 確かめるのに使った出所。同じ（出所・引用・日付）の組が既にあれば増やさない。
            call: この呼び出しの記録。
        """
        with self._transaction():
            self._create(
                "CITES",
                [
                    {
                        "a": claim_id,
                        "b": self._source_id(citation.locator),
                        "quote": citation.quote,
                        "at": citation.at,
                    }
                ],
            )
            self._write_call(call, wrote=[claim_id])

    def retire(self, claim_id: int, *, at: str, reason: str, valid_to: str, call: NewCall) -> None:
        """置き換え先なしで主張を閉じる。閉じることと呼び出しの記録が、両方入るか、どちらも入らない。

        Args:
            claim_id: 閉じる主張の id。
            at: 閉じた日時。
            reason: 閉じた理由。
            valid_to: 正しくなくなった日。
            call: この呼び出しの記録。
        """
        with self._transaction():
            self._close(claim_id, at=at, reason=reason, valid_to=valid_to)
            self._write_call(call, wrote=[claim_id])

    def purge(
        self,
        claims: Sequence[int],
        docs: Sequence[DocMeta],
        *,
        at: str,
        proposal: int | None,
        reason: str,
        by: str | None = None,
        call: NewCall | None = None,
    ) -> list[Tombstone]:
        """閉じた主張を関係ごと消し、消した主張と文書の痕跡を残す。全部入るか、どれも入らない（ADR 0038）。

        提案を通して消すときは、同じトランザクションでその提案を実行済みにする。文書のファイルは消さない
        （文書の置き場が消す）。出所のノードは、引く主張が無くなっても残す。

        Args:
            claims: 消す主張の id。
            docs: 消す文書の欄。痕跡に取得元と入り方を残す。
            at: 消した日時。
            proposal: 承認した提案の番号。
            reason: 消した理由。
            by: 承認した人の識別。提案に、決めた人として書く。
            call: この呼び出しの記録（承認画面からの実行）。同じトランザクションで書く。None なら書かない。

        Returns:
            作った痕跡。種類と番号の順。

        Raises:
            NotPurgeableError: 作る痕跡が取り込みの確かめ（日時・提案・理由・文書の取得元と入り方）に外れるとき
                （書き出しを取り込めなくなる）と、無い主張・閉じていない主張・既に消した主張か文書・重ねて渡した
                文書があるときと、束の外の主張（閉じた主張も含む）が、消す主張を根拠か置き換えにしているか、
                消す文書を出所にしているとき（何も変えない）。
        """
        with self._transaction():
            found = {claim.id: claim for claim in self._claims(claims)}
            # 閉じていない主張は痕跡にせず、_unpurgeable で断る
            made = [
                Tombstone(
                    "claim", c.id, at, proposal, reason, c.closed_at, len(c.cites), None, None
                )
                for c in found.values()
                if c.closed_at is not None
            ] + [
                Tombstone(
                    "doc", d.id, at, proposal, reason, None, None, clean_origin(d.origin), d.via
                )
                for d in docs
            ]
            # 痕跡の形を先に見る（読めない URL の取得元のまま、参照を探しに行かない）
            problems = tombstone_problems(made) or self._unpurgeable(claims, found, docs)
            if problems:
                raise NotPurgeableError(tr("。").join(problems))
            self._rows("MATCH (c:Claim) WHERE c.id IN $ids DETACH DELETE c", ids=list(found))
            self._create("Tombstone", [asdict(t) for t in made])
            self._decide(proposal, "executed", at=at, by=by)
            if call is not None:
                self._write_call(call)
        return sorted(made, key=lambda t: (t.kind, t.id))

    def _unpurgeable(
        self, claims: Sequence[int], found: Mapping[int, Claim], docs: Sequence[DocMeta]
    ) -> list[str]:
        """消せない理由を挙げる。トランザクションの中で呼ぶ。

        Args:
            claims: 消す主張の id。
            found: 消す主張のうち、ある主張。
            docs: 消す文書の欄。

        Returns:
            消せない理由の文。消せるなら空。
        """
        gone = {(t.kind, t.id) for t in self.tombstones()}
        numbers = [doc.id for doc in docs]
        checks = {
            tr("既に消したものは消さない"): [f"c{i}" for i in claims if ("claim", i) in gone]
            + [f"d{n}" for n in numbers if ("doc", n) in gone],
            tr("無いか閉じていない主張は消さない"): [
                f"c{i}"
                for i in claims
                if ("claim", i) not in gone and (i not in found or found[i].closed_at is None)
            ],
            tr("同じ文書を重ねて渡さない"): [f"d{n}" for n, k in Counter(numbers).items() if k > 1],
            tr("束の外の主張から指されているものは消さない"): self._pointing(list(found), docs),
        }
        return [
            tr(t"{what}（{tr('、').join(dict.fromkeys(items))}）")
            for what, items in checks.items()
            if items
        ]

    def _pointing(self, ids: list[int], docs: Sequence[DocMeta]) -> list[str]:
        """束の外の主張（閉じた主張も含む）から、消す主張と文書への参照を挙げる。トランザクションの中で呼ぶ。

        消すと、残る推論が根拠を失い（ADR 0035）、書き出しが取り込みの確かめ（参照の先・消した文書の出所）を
        通らなくなる。文書は `doc:d<番号>` で引く主張と、URL の原文なら取得元の URL で引く主張を見る（前の版
        では URL の原文を番号でも引けた）。出所の場所も文書の取得元も clean_origin でそろえて照らす（取り込みの
        出所の検査は normalize_locator だけなので、取り込んだ旧データの出所はゼロ幅の空白などで表記が違いうる）。

        Args:
            ids: 消す主張の id。
            docs: 消す文書の欄。

        Returns:
            `c2 が c1 を根拠か置き換えにしている`・`c3 が d4 を出所にしている` の形の文。
        """
        held = self._rows(
            "MATCH (o:Claim)-[:BASED_ON|SUPERSEDES]->(c:Claim) "
            "WHERE c.id IN $ids AND NOT o.id IN $ids "
            "RETURN DISTINCT o.id AS o, c.id AS c ORDER BY c, o",
            ids=ids,
        )
        locators: dict[str, list[int]] = {}
        for doc in docs:
            origin = clean_origin(doc.origin)
            for locator in (doc_locator(doc.id), *([origin] if is_url(origin) else [])):
                locators.setdefault(locator, []).append(doc.id)
        # ponytail: 出所を全部読んでそろえる。消すのは人の承認のときだけなので、出所の数に比例してよい
        sources = {
            row["id"]: numbers
            for row in self._rows("MATCH (s:Source) RETURN s.id AS id, s.locator AS locator")
            if (numbers := locators.get(clean_origin(row["locator"])))
        }
        cited = self._rows(
            "MATCH (o:Claim)-[:CITES]->(s:Source) "
            "WHERE s.id IN $sources AND NOT o.id IN $ids "
            "RETURN DISTINCT o.id AS o, s.id AS s ORDER BY o, s",
            sources=list(sources),
            ids=ids,
        )
        return [tr(t"c{row['o']} が c{row['c']} を根拠か置き換えにしている") for row in held] + [
            tr(t"c{row['o']} が d{n} を出所にしている") for row in cited for n in sources[row["s"]]
        ]

    def add_proposal(self, proposal: NewProposal, call: NewCall | None) -> int:
        """消す提案を作る。提案と呼び出しの記録が、両方入るか、どちらも入らない（ADR 0038）。

        Args:
            proposal: 検査を通った提案。carried_docs は、初めから「残す」にする。
            call: この呼び出しの記録。ツールの呼び出しでない（承認画面が出す）なら None。

        Returns:
            作った提案の番号。
        """
        with self._transaction():
            proposal_id = self._next_id("Proposal")
            row = {
                **asdict(proposal),
                "claims": list(proposal.claims),
                "docs": list(proposal.docs),
                "carried_docs": list(proposal.carried_docs),
                "kept_docs": list(proposal.carried_docs),
            }
            self._create("Proposal", [{**row, "id": proposal_id, "state": "pending"}])
            if call is not None:
                self._write_call(call)
        return proposal_id

    def proposals(self, ids: Sequence[int] | None = None) -> list[Proposal]:
        """消す提案を番号で読む。

        Args:
            ids: 読みたい提案の番号。None なら全部。

        Returns:
            番号の小さい順の提案。無い番号は飛ばす。
        """
        where = "" if ids is None else "WHERE x.id IN $ids "
        rows = self._rows(
            f"MATCH (x:Proposal) {where}RETURN properties(x) AS p ORDER BY x.id",
            ids=list(ids or []),
        )
        return [
            Proposal(
                **{
                    f.name: row["p"].get(f.name)
                    for f in fields(Proposal)
                    if f.name not in _PROPOSAL_LISTS
                },
                claims=tuple(row["p"].get("claims") or ()),
                docs=tuple(row["p"].get("docs") or ()),
                # 前の版で作った提案には、残すものの欄が無い（何も残さない）
                carried_docs=tuple(row["p"].get("carried_docs") or ()),
                kept_claims=tuple(row["p"].get("kept_claims") or ()),
                kept_docs=tuple(row["p"].get("kept_docs") or ()),
            )
            for row in rows
        ]

    def keep_in_proposal(
        self, proposal_id: int, *, claims: Sequence[int], docs: Sequence[int]
    ) -> None:
        """消す提案のうち、人が「残す」にした主張と文書を書き換える（知識は何も変えない）。

        Args:
            proposal_id: 提案の番号。
            claims: 残す主張の id の全部。
            docs: 残す文書の番号の全部。
        """
        with self._transaction():
            self._rows(
                "MATCH (x:Proposal {id: $id}) SET x.kept_claims = $claims, x.kept_docs = $docs",
                id=proposal_id,
                claims=list(claims),
                docs=list(docs),
            )

    def reject_proposal(
        self, proposal_id: int, *, at: str, by: str, call: NewCall | None = None
    ) -> None:
        """消す提案を、実行せずに却下済みにする。

        Args:
            proposal_id: 提案の番号。
            at: 却下した日時。
            by: 却下した人の識別。
            call: この呼び出しの記録。却下と両方入るか、どちらも入らない。None なら書かない。
        """
        with self._transaction():
            self._decide(proposal_id, "rejected", at=at, by=by)
            if call is not None:
                self._write_call(call)

    def _decide(self, proposal_id: int | None, state: str, *, at: str, by: str | None) -> None:
        """提案の状態と、決めた日時と人を書く。

        Args:
            proposal_id: 提案の番号。None なら何もしない（提案を通さずに消した）。
            state: 決めたあとの状態。
            at: 決めた日時。
            by: 決めた人の識別。
        """
        if proposal_id is None:
            return
        self._rows(
            "MATCH (x:Proposal {id: $id}) SET x.state = $state, x.decided_at = $at, x.decided_by = $by",
            id=proposal_id,
            state=state,
            at=at,
            by=by,
        )

    def recent_queries(self, tools: Sequence[str], since: str) -> list[str]:
        """ある日時より後のツールの呼び出しの問いを返す。

        Args:
            tools: ツールの名前。
            since: この日時（含む）より後の呼び出しだけ。

        Returns:
            問い（断った呼び出しも含む）。問いの無い呼び出しは入らない。
        """
        rows = self._rows(
            "MATCH (k:Call) WHERE k.tool IN $tools AND k.at >= $since AND k.query IS NOT NULL "
            "RETURN k.query AS query",
            tools=list(tools),
            since=since,
        )
        return [str(row["query"]) for row in rows]

    def log_call(self, call: NewCall, returned: Sequence[int]) -> None:
        """何も書かなかった呼び出し（探す・履歴を見る・拒否・スキルの読み出し）を記録する。

        Args:
            call: 呼び出しの記録。
            returned: 返した主張の id。
        """
        with self._transaction():
            self._write_call(call, returned=returned)

    def snapshot(self, *, with_calls: bool) -> Snapshot:
        """中身の全部を読む。

        Args:
            with_calls: 真なら呼び出しの記録も読む。

        Returns:
            id の小さい順に並んだ中身。
        """
        sources = [
            Source(id=row["id"], locator=row["locator"])
            for row in self._rows("MATCH (s:Source) RETURN s.id AS id, s.locator AS locator")
        ]
        return Snapshot(
            claims=tuple(self._all_claims()),
            entities=tuple(self.entities()),
            sources=tuple(sorted(sources, key=lambda source: source.id)),
            calls=tuple(self._calls()) if with_calls else (),
            tombstones=tuple(self.tombstones()),
        )

    def _all_claims(self) -> list[Claim]:
        """主張を全部返す。前に読んでから書き換えていない主張は、読み直さない。

        Returns:
            id の小さい順の主張。
        """
        if not self._kept:
            claims = self._claims()
        else:
            # どの主張があるかは毎回保存先に聞く。足した分・消した分・取り消した書き込みの分が、覚え違いにならない
            ids = [int(row["id"]) for row in self._rows("MATCH (c:Claim) RETURN c.id AS id")]
            changed = {c.id: c for c in self._claims([i for i in ids if i not in self._kept])}
            claims = [changed.get(i) or self._kept[i] for i in sorted(ids)]
        if self._kept is not None:
            self._kept = {claim.id: claim for claim in claims}
        return claims

    def _forget(self, claim_id: object) -> None:
        """書き換える主張を、次の snapshot で読み直すようにする。書き出しに載る欄か関係を書き換える所で必ず呼ぶ。

        Args:
            claim_id: 書き換える主張の id。
        """
        if self._kept:
            self._kept.pop(cast("int", claim_id), None)

    def load(self, snapshot: Snapshot, text_index: Mapping[int, str]) -> None:
        """空の保存先に、中身をまとめて入れる。id は渡された値をそのまま使う。

        呼び出しの記録のエージェントの名前と query は、上限で切って入れる。何回かに分けて確定するので、途中で
        落ちると一部だけが残る。

        Args:
            snapshot: 入れる中身。
            text_index: 主張の id から、全文検索用のコピーへの対応。
        """
        claims = snapshot.claims
        self._create(
            "Claim",
            [
                {
                    **{name: getattr(claim, name) for name in _CLAIM_PROPERTIES},
                    "text_index": text_index[claim.id],
                    "terms": index_terms(text_index[claim.id]),
                }
                for claim in claims
            ],
        )
        self._create("Entity", [asdict(entity) for entity in snapshot.entities])
        self._create("Source", [asdict(source) for source in snapshot.sources])
        self._create(
            "ABOUT",
            [
                {"a": c.id, "b": entity, "pos": i}
                for c in claims
                for i, entity in enumerate(c.about)
            ],
        )
        self._create(
            "CITES",
            [
                {"a": c.id, "b": cite.source, "quote": cite.quote, "at": cite.at}
                for c in claims
                for cite in c.cites
            ],
        )
        self._create(
            "BASED_ON",
            [{"a": c.id, "b": b.claim, "effect": b.effect} for c in claims for b in c.based_on],
        )
        self._create(
            "SUPERSEDES",
            [{"a": c.id, "b": c.supersedes} for c in claims if c.supersedes is not None],
        )
        # 手で書いた calls.jsonl の長い値も、ツールの呼び出しと同じく切って入れる
        calls = [clipped(call) for call in snapshot.calls]
        links = ("returned", "wrote")
        self._create(
            "Call", [{k: v for k, v in asdict(c).items() if k not in links} for c in calls]
        )
        self._create("RETURNED", [{"a": c.id, "b": claim} for c in calls for claim in c.returned])
        self._create("WROTE", [{"a": c.id, "b": claim} for c in calls for claim in c.wrote])
        self._create("Tombstone", [asdict(t) for t in snapshot.tombstones])

    def _create(self, what: str, rows: Sequence[Mapping[str, object]]) -> None:
        """ノードか関係を、行の数だけ作る。

        Args:
            what: ノードのラベルか、関係の種類。
            rows: 作るものの値。値が None の欄は書かない（relate では「無い」と同じ）。
        """
        if what in _FROM_CLAIM:
            for row in rows:
                self._forget(row["a"])
        self._write(
            _CREATE[what],
            [{k: v for k, v in row.items() if v is not None} for row in rows],
        )

    def _close(self, claim_id: int, *, at: str, reason: str | None, valid_to: str | None) -> None:
        """主張を閉じる。トランザクションの中で呼ぶ。

        Args:
            claim_id: 閉じる主張の id。
            at: 閉じた日時。
            reason: 閉じた理由。
            valid_to: 正しくなくなった日。
        """
        self._forget(claim_id)
        self._rows(
            "MATCH (o:Claim {id: $id}) "
            "SET o.closed_at = $at, o.close_reason = $reason, o.valid_to = $valid_to",
            id=claim_id,
            at=at,
            reason=reason,
            valid_to=valid_to,
        )

    def _entity_ids(self, about: Sequence[int | NewEntity]) -> list[int]:
        """主張の対象を id にそろえる。新しい対象はここで作る。

        Args:
            about: 既にある対象の id か、これから作る対象。

        Returns:
            渡された順の、対象の id。
        """
        next_id = self._next_id("Entity")
        ids = []
        for item in about:
            if isinstance(item, NewEntity):
                self._create("Entity", [{"id": next_id, "aliases": [], **asdict(item)}])
                item, next_id = next_id, next_id + 1
            ids.append(item)
        return ids

    def _source_id(self, locator: str) -> int:
        """出所の id を返す。初めての場所なら出所を作る。

        Args:
            locator: そろえた形の、出所の場所。

        Returns:
            出所の id。
        """
        rows = self._rows("MATCH (s:Source {locator: $locator}) RETURN s.id AS id", locator=locator)
        if rows:
            return int(rows[0]["id"])
        source_id = self._next_id("Source")
        self._create("Source", [{"id": source_id, "locator": locator}])
        return source_id

    def _write_call(
        self, call: NewCall, *, returned: Sequence[int] = (), wrote: Sequence[int] = ()
    ) -> None:
        """呼び出しの記録を書く。トランザクションの中で呼ぶ。

        Args:
            call: 呼び出しの記録。
            returned: 返した主張の id。
            wrote: 書いた主張の id。
        """
        call_id = self._call_id
        self._create("Call", [{"id": call_id, **asdict(clipped(call))}])
        self._create("RETURNED", [{"a": call_id, "b": claim} for claim in returned])
        self._create("WROTE", [{"a": call_id, "b": claim} for claim in wrote])

    def _claims(self, ids: Sequence[int] | None = None) -> list[Claim]:
        """主張を、そこから出る関係と一緒に読む。

        Args:
            ids: 読みたい主張の id。None なら全部。

        Returns:
            id の小さい順の主張。
        """
        # `WHERE c.id IN $ids` は、数件でも主張を全部たどることがある。1 件ずつ番号の索引で引く
        start = "MATCH (c:Claim)" if ids is None else "UNWIND $ids AS i MATCH (c:Claim {id: i})"
        params = {} if ids is None else {"ids": list(dict.fromkeys(ids))}

        def read(pattern: str, returns: str) -> list[dict[str, Any]]:
            return self._rows(f"{start}{pattern} RETURN c.id AS c, {returns}", **params)

        about: defaultdict[int, list[tuple[int, int]]] = defaultdict(list)
        cites: defaultdict[int, list[Citation]] = defaultdict(list)
        based: defaultdict[int, list[Basis]] = defaultdict(list)
        for row in read("-[r:ABOUT]->(e:Entity)", "e.id AS e, r.pos AS pos"):
            about[row["c"]].append((row["pos"], row["e"]))
        for row in read("-[r:CITES]->(s:Source)", "s.id AS s, r.quote AS quote, r.at AS at"):
            cites[row["c"]].append(Citation(row["s"], row["quote"], row["at"]))
        for row in read("-[r:BASED_ON]->(b:Claim)", "b.id AS b, r.effect AS effect"):
            based[row["c"]].append(Basis(row["b"], row["effect"]))
        older = {row["c"]: row["o"] for row in read("-[:SUPERSEDES]->(o:Claim)", "o.id AS o")}
        claims = [
            Claim(
                **{name: row[name] for name in _CLAIM_PROPERTIES},
                about=tuple(entity for _, entity in sorted(about[row["c"]])),
                cites=tuple(sorted(cites[row["c"]], key=attrgetter("source", "quote", "at"))),
                based_on=tuple(sorted(based[row["c"]], key=attrgetter("claim", "effect"))),
                supersedes=older.get(row["c"]),
            )
            for row in read("", ", ".join(f"c.{name} AS {name}" for name in _CLAIM_PROPERTIES))
        ]
        return sorted(claims, key=lambda claim: claim.id)

    def _calls(self) -> list[Call]:
        """呼び出しの記録を、返した主張・書いた主張と一緒に読む。

        Returns:
            id の小さい順の記録。
        """
        linked: dict[str, defaultdict[int, list[int]]] = {}
        for kind in ("RETURNED", "WROTE"):
            linked[kind] = defaultdict(list)
            for row in self._rows(
                f"MATCH (k:Call)-[:{kind}]->(c:Claim) RETURN k.id AS k, c.id AS c"
            ):
                linked[kind][row["k"]].append(row["c"])
        calls = [
            Call(
                id=p["id"],
                client=p["client"],
                tool=p["tool"],
                at=p["at"],
                query=p.get("query"),
                outcome=p["outcome"],
                returned=tuple(sorted(linked["RETURNED"][p["id"]])),
                wrote=tuple(sorted(linked["WROTE"][p["id"]])),
            )
            for p in (row["p"] for row in self._rows("MATCH (k:Call) RETURN properties(k) AS p"))
        ]
        return sorted(calls, key=lambda call: call.id)
