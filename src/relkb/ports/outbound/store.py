"""保存先（知識のグラフ）への出入り口。"""

from collections.abc import Mapping, Sequence
from typing import Protocol

from relkb.domain.entities.documents import DocMeta
from relkb.domain.entities.records import (
    Claim,
    Entity,
    NewCall,
    NewCitation,
    NewClaim,
    NewProposal,
    Proposal,
    Snapshot,
    Tombstone,
)


class StoreLockedError(Exception):
    """ほかのプロセスが保存先を書き込み用に開いているときに送出する。

    保存先に書き込めるのは 1 プロセスだけなので、2 つ目は開けない（ADR 0003）。
    """


class NotPurgeableError(Exception):
    """消せない主張か文書を消そうとしたときに送出する。保存先は何も変えない（ADR 0038）。

    無い主張・閉じていない主張・既に消したもの・重ねて渡した文書と、束の外の主張（閉じた主張も含む）が
    根拠・置き換え・出所にしているもの。残る推論が根拠を失わず（ADR 0035）、書き出しが取り込みの確かめを
    通るようにする。
    """


class Store(Protocol):
    """ユースケースが保存先に求める読み書き。

    呼び出しの記録を書くときは（取り込みも含め）、エージェントの名前と query を上限で切って書く
    （rules.clipped）。断った呼び出しの長い値が、保存先に残らないようにする。
    """

    def search_text(self, terms: Sequence[str], limit: int) -> list[int]:
        """全文検索で当たった主張の id を、得点の高い順に返す。

        Args:
            terms: 問いの語。どれか 1 つが入っていれば当たる。
            limit: 取る件数の上限。

        Returns:
            主張の id。閉じた主張も含む。同点は id の小さい順。
        """
        ...

    def count_terms(self, terms: Sequence[Sequence[str]], ids: Sequence[int]) -> dict[int, int]:
        """問いの語のうち、主張（本文と対象の名前・別名）に入っているものの数を返す。

        Args:
            terms: 問いの語ごとに、その語と、代わりに書いてあってもよい語。どれかが入っていれば 1 と数える。
            ids: 主張の id。

        Returns:
            主張の id から数への対応。無い id は入らない。
        """
        ...

    def search_vector(self, vector: Sequence[float], limit: int) -> list[int]:
        """問いのベクトルに近い主張の id を、近い順に返す。

        Args:
            vector: 問いのベクトル。
            limit: 取る件数の上限。

        Returns:
            主張の id。埋め込みのある主張だけ。同点は id の小さい順。
        """
        ...

    def embedding_model(self) -> str | None:
        """保存先の埋め込みを作ったモデルの名前を返す。

        Returns:
            Meta の embed_model。埋め込みを作ったことが無ければ None。
        """
        ...

    def reset_embeddings(self, model: str) -> None:
        """埋め込みを全部消し、Meta の embed_model を書き換える。両方入るか、どちらも入らない。

        Args:
            model: これから使うモデルの名前。
        """
        ...

    def unembedded(self) -> dict[int, str]:
        """埋め込みの無い主張の本文を返す。閉じた主張も含む。

        Returns:
            主張の id から本文への対応。id の小さい順。
        """
        ...

    def set_embeddings(self, vectors: Mapping[int, Sequence[float]]) -> None:
        """主張に埋め込みを入れる。

        Args:
            vectors: 主張の id からベクトルへの対応。
        """
        ...

    def claims(self, ids: Sequence[int]) -> list[Claim]:
        """主張を id で読む。

        Args:
            ids: 読みたい主張の id。

        Returns:
            渡した順の主張。無い id は飛ばす。
        """
        ...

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
        ...

    def open_texts(self, scope: str) -> dict[int, str]:
        """ある範囲の、有効な主張の本文を全部返す。

        Args:
            scope: 範囲。

        Returns:
            主張の id から本文への対応。
        """
        ...

    def texts(self) -> list[str]:
        """主張の本文を全部返す。閉じた主張も含む。

        Returns:
            本文。並びは決まっていない。
        """
        ...

    def citing(self, locator: str) -> list[int]:
        """ある出所を引いている主張の id を返す。

        Args:
            locator: そろえた形の、出所の場所。

        Returns:
            主張の id。新しい順。
        """
        ...

    def current_version(self, claim_id: int) -> int | None:
        """閉じた主張の、置き換えをたどった先にある有効な主張を返す。

        Args:
            claim_id: 主張の id。

        Returns:
            今の有効な主張の id。置き換え先が無い（やめた）なら None。
        """
        ...

    def dependents(self, claim_id: int) -> list[int]:
        """ある主張を根拠にしている、有効な主張の id を返す。

        Args:
            claim_id: 根拠の側の主張の id。

        Returns:
            主張の id。小さい順。
        """
        ...

    def closed_since(
        self, since: str, after_id: int | None, before: str, limit: int
    ) -> list[tuple[str, int]]:
        """指定した日時以降（その時刻を含む）に閉じた主張を、閉じた日時と id の順に返す（MCP Events、#15）。

        Args:
            since: `to_stamp` の形の日時。
            after_id: None でなければ、since の秒の中はこの id より大きいものだけを返す。
            before: この日時より前に閉じたものだけを返す（含まない）。
            limit: 返す件数の上限。

        Returns:
            閉じた日時と id の組。古い順。
        """
        ...

    def rechecked_at(self) -> dict[int, str]:
        """再確認（recheck）した主張と、最後に再確認した日時を返す。呼び出しの記録から読む。

        Returns:
            主張の id から日時（`to_stamp` の形）への対応。再確認していない主張は入らない。
        """
        ...

    def lineage(self, claim_id: int) -> list[int]:
        """ある主張の置き換えの経緯を返す。

        Args:
            claim_id: 主張の id。

        Returns:
            新しい順の主張の id。渡した主張を含み、新しい方と古い方へ 10 件ずつまで。
        """
        ...

    def claims_about(self, entity_id: int, limit: int | None = None) -> list[int]:
        """ある対象についての主張の id を返す。

        Args:
            entity_id: 対象の id。
            limit: 取る件数の上限。None なら全部。

        Returns:
            主張の id。閉じた主張も含む。知った日時の新しい順（同じ日時なら id の大きい順）。
        """
        ...

    def entities(self) -> list[Entity]:
        """対象を全部返す。

        Returns:
            対象。id の小さい順。
        """
        ...

    def locators(self, source_ids: Sequence[int]) -> dict[int, str]:
        """出所の id から場所を引く。

        Args:
            source_ids: 出所の id。

        Returns:
            id から場所への対応。
        """
        ...

    def remember(self, claim: NewClaim, call: NewCall) -> int:
        """主張を覚える。関係・置き換え・別名・呼び出しの記録まで、全部入るか、どれも入らない。

        Args:
            claim: 検査を通った主張。
            call: この呼び出しの記録。

        Returns:
            覚えた主張の id。
        """
        ...

    def add_citation(self, claim_id: int, citation: NewCitation, call: NewCall) -> None:
        """主張に出所を足す（再確認）。出所と呼び出しの記録が、両方入るか、どちらも入らない。

        Args:
            claim_id: 確かめた主張の id。
            citation: 確かめるのに使った出所。同じ（出所・引用・日付）の組が既にあれば増やさない。
            call: この呼び出しの記録。
        """
        ...

    def retire(self, claim_id: int, *, at: str, reason: str, valid_to: str, call: NewCall) -> None:
        """置き換え先なしで主張を閉じる。閉じることと呼び出しの記録が、両方入るか、どちらも入らない。

        Args:
            claim_id: 閉じる主張の id。
            at: 閉じた日時。
            reason: 閉じた理由。
            valid_to: 正しくなくなった日。
            call: この呼び出しの記録。
        """
        ...

    def tombstones(self) -> list[Tombstone]:
        """消した主張と文書の痕跡を全部返す。

        Returns:
            痕跡。種類と番号の順。
        """
        ...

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
        ...

    def add_proposal(self, proposal: NewProposal, call: NewCall | None) -> int:
        """消す提案を作る。提案と呼び出しの記録が、両方入るか、どちらも入らない（ADR 0038）。

        Args:
            proposal: 検査を通った提案。carried_docs は、初めから「残す」にする。
            call: この呼び出しの記録。ツールの呼び出しでない（承認画面が出す）なら None。

        Returns:
            作った提案の番号。消した痕跡が指す提案の番号も使い回さない。
        """
        ...

    def proposals(self, ids: Sequence[int] | None = None) -> list[Proposal]:
        """消す提案を番号で読む。

        Args:
            ids: 読みたい提案の番号。None なら全部。

        Returns:
            番号の小さい順の提案。無い番号は飛ばす。
        """
        ...

    def keep_in_proposal(
        self, proposal_id: int, *, claims: Sequence[int], docs: Sequence[int]
    ) -> None:
        """消す提案のうち、人が「残す」にした主張と文書を書き換える（知識は何も変えない）。

        Args:
            proposal_id: 提案の番号。
            claims: 残す主張の id の全部。
            docs: 残す文書の番号の全部。
        """
        ...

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
        ...

    def recent_queries(self, tools: Sequence[str], since: str) -> list[str]:
        """ある日時より後のツールの呼び出しの問いを返す（使っている最中の原文を掃除しないため。ADR 0038）。

        Args:
            tools: ツールの名前。
            since: この日時（含む）より後の呼び出しだけ。

        Returns:
            問い（断った呼び出しも含む）。問いの無い呼び出しは入らない。
        """
        ...

    def log_call(self, call: NewCall, returned: Sequence[int]) -> None:
        """何も書かなかった呼び出し（探す・履歴を見る・拒否・スキルの読み出し）を記録する。

        Args:
            call: 呼び出しの記録。
            returned: 返した主張の id。
        """
        ...

    def snapshot(self, *, with_calls: bool) -> Snapshot:
        """中身の全部を読む。

        Args:
            with_calls: 真なら呼び出しの記録も読む。

        Returns:
            id の小さい順に並んだ中身。
        """
        ...

    def close(self) -> None:
        """保存先を閉じる。"""
        ...

    def load(self, snapshot: Snapshot, text_index: Mapping[int, str]) -> None:
        """空の保存先に、中身をまとめて入れる。id は渡された値をそのまま使う。

        呼び出しの記録のエージェントの名前と query は、上限で切って入れる。何回かに分けて確定するので、途中で
        落ちると一部だけが残る。呼び出し側は、入れ終わるまで本来の場所に置かない。

        Args:
            snapshot: 入れる中身。
            text_index: 主張の id から、全文検索用のコピーへの対応。
        """
        ...
