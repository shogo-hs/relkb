"""手順を比べる・古さを見る・探せるようにする計算。どれも保存せず、読むときに計算する（ADR 0009）。"""

from collections import Counter
from collections.abc import Iterable, Sequence
from datetime import date, timedelta, tzinfo

from relkb.domain.entities.operations import NewStep, Procedure
from relkb.domain.services.tokenize import index_text
from relkb.domain.value_objects.dates import stamp_day
from relkb.domain.value_objects.names import normalize_name

# 新しい手順のステップの列が、採用済みとこれ未満しか一致しなければ「やり方が変わった」と知らせる。
# 同じ記録から独立に 2 回書かせて 7 割が一致した実測から置いた暫定値
DIFFERENT_BELOW = 0.7
# 業務の実行で同じ名前のステップをこの回数たどったら、スキルやフックにする候補として知らせる
REPEAT_TIMES = 5


def step_overlap(left: Sequence[str], right: Sequence[str]) -> float:
    """2 本の手順のステップの列が、どれだけ一致するかを返す。

    完全一致では比べない（同じ記録から独立に書かせても、段階の境目が 3 か所ずれた）。名前が一致する
    ステップの数を、長い方の件数で割る。並びは見ない。

    Args:
        left: 片方の手順のステップの名前。
        right: もう片方の手順のステップの名前。

    Returns:
        0〜1 の割合。名前は全角半角と大文字小文字をそろえて比べ、同じ名前が何度も出るときは
        少ない方の回数まで数える。両方とも空なら 1。
    """
    longer = max(len(left), len(right))
    if longer == 0:
        return 1.0
    common = Counter(map(normalize_name, left)) & Counter(map(normalize_name, right))
    return sum(common.values()) / longer


def is_live(procedure: Procedure) -> bool:
    """手順が、読む・数える対象かを返す。

    直して採ったとき、古い手順は状態を変えずに置き換え先（replaced_by）を持って残る。どの一覧にも出さず、
    どの集計にも数えないための、1 か所の条件。

    Args:
        procedure: 手順。

    Returns:
        置き換えられていなければ真。
    """
    return procedure.replaced_by is None


def retired_since(version: Procedure, draft: Procedure) -> bool:
    """同じ業務の手順が、下書きを作ったあとで退いた版かを返す。

    退くのは、直して置き換えられたとき（下書きを直して採ったときの元も入る）と、採ってから捨てたとき。採らずに
    捨てた下書きは入れない（同じ新しいやり方の下書き 2 本の片方を捨てたとき、残りまで「前からあるやり方」と
    見てしまう）。

    Args:
        version: 同じ業務の手順。
        draft: 採否を決めていない手順。

    Returns:
        下書きを作ったあとで退いていれば真。捨てたのが同じ秒なら、前後が分からないので偽。
    """
    if version.replaced_by is not None:
        # 番号は作った順で、置き換え先は直したときに作る
        return version.replaced_by > draft.id
    # 再確認の間隔は、採るときに必ず、採るときだけ入り、捨てても消えない（DecideProcedure）
    adopted_once = version.recheck_days is not None
    return (
        version.state == "dropped" and adopted_once and (version.decided_at or "") > draft.made_at
    )


def confirmed_on(procedure: Procedure, zone: tzinfo | None) -> str:
    """手順の期限の起点の日を返す。

    Args:
        procedure: 手順。
        zone: 日時を日付にするタイムゾーン（None ならマシンのタイムゾーン）。今日と同じものを渡す。

    Returns:
        引いて通った最後の日、無ければ決めた日、無ければ作った日。
    """
    stamp = procedure.used_ok_at or procedure.decided_at or procedure.made_at
    return stamp_day(stamp, zone) or stamp[:10]


def recheck_due(procedure: Procedure, zone: tzinfo | None) -> str | None:
    """手順の再確認の期限を返す。

    Args:
        procedure: 手順。
        zone: 日時を日付にするタイムゾーン（None ならマシンのタイムゾーン）。

    Returns:
        起点の日 ＋ 再確認の間隔。間隔を持たない手順は None。
    """
    if procedure.recheck_days is None:
        return None
    start = date.fromisoformat(confirmed_on(procedure, zone))
    return (start + timedelta(days=procedure.recheck_days)).isoformat()


def is_overdue(procedure: Procedure, today: date, zone: tzinfo | None) -> bool:
    """今日が、手順の再確認の期限を過ぎているかを返す。

    Args:
        procedure: 手順。
        today: 今日。
        zone: 日時を日付にするタイムゾーン（None ならマシンのタイムゾーン）。

    Returns:
        期限の日を過ぎていれば真。期限の当日は偽。間隔を持たない手順は偽。
    """
    due = recheck_due(procedure, zone)
    return due is not None and today.isoformat() > due


def procedure_index(task: str, steps: Iterable[NewStep]) -> str:
    """手順の、全文検索用のコピーを作る。

    Args:
        task: 業務の名前。
        steps: ステップ。名前・指すスキル・やることを入れる。

    Returns:
        索引に入れる語を空白でつないだもの（主張の索引と同じ作り方。ADR 0006）。
    """
    return index_text(task, [part for step in steps for part in (step.name, step.skill, step.body)])
