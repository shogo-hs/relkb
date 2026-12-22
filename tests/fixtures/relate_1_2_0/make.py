"""relate-db 1.2.0 で書いた保存先（主張と操作の記録）を、テストの材料として作る。

1.2.0 が入った環境（relate-db==1.2.0 の relkb）で、このフォルダを引数にして流す:
    python make.py tests/fixtures/relate_1_2_0
同じ環境に 2 つの版を入れられないので、作った保存先をそのまま置いておき、今の版で開くテストに使う。
"""

import sys
from pathlib import Path

import relate

from relkb.adapters.outbound.relate_ops_store import RelateOpsStore
from relkb.adapters.outbound.relate_store import RelateStore

assert relate.__version__ == "1.2.0", relate.__version__
folder = Path(sys.argv[1])
RelateStore(folder / "store").close()
conn = relate.connect(str(folder / "store"))
for i, (text, index) in enumerate(
    [("安定版を出した", "安 定 版 安定 定版"), ("安い定食", "安 い 定 食 安い い定 定食")], start=1
):
    conn.execute(
        "CREATE (:Claim {id: $id, kind: 'fact', text: $text, text_index: $index, scope: 'common', "
        "valid_from: '2026-11-01', recorded_at: '2026-11-01T00:00:00Z', recheck_days: 180})",
        {"id": i, "text": text, "index": index},
    )
conn.close()
RelateOpsStore(folder / "ops").close()
conn = relate.connect(str(folder / "ops"))
for i, (task, index) in enumerate(
    [("見積書を送る", "見 積 書 見積 積書"), ("請求書を送る", "請 求 書 請求 求書")], start=1
):
    conn.execute(
        "CREATE (:Procedure {id: $id, task: $task, search_index: $index, state: 'adopted'})",
        {"id": i, "task": task, "index": index},
    )
conn.close()
