import subprocess
import sys
from pathlib import Path

import pytest
import relate

from relkb.adapters.home import KnowledgeBase
from relkb.adapters.outbound.relate_store import RelateStore
from relkb.ports.outbound.store import StoreLockedError

from .conftest import CALLER, fact


def test_new_store_gets_schema_and_meta(tmp_path: Path) -> None:
    RelateStore(tmp_path / "store").close()

    conn = relate.connect(str(tmp_path / "store"), read_only=True)
    constraints = {row["name"] for row in conn.execute("SHOW CONSTRAINTS").data()}
    meta = conn.execute("MATCH (m:Meta) RETURN m.relate_version AS version").data()
    indexes = {row["name"] for row in conn.execute("SHOW INDEXES").data()}
    conn.close()
    assert constraints == {
        "claim_id",
        "source_id",
        "source_locator",
        "entity_id",
        "call_id",
        "tombstone_key",
        "proposal_id",
    }
    assert "claim_terms" in indexes
    assert "claim_text" not in indexes
    assert meta == [{"version": relate.__version__}]


def test_reopening_keeps_a_single_meta(tmp_path: Path) -> None:
    RelateStore(tmp_path / "store").close()
    RelateStore(tmp_path / "store").close()

    conn = relate.connect(str(tmp_path / "store"), read_only=True)
    assert conn.execute("MATCH (m:Meta) RETURN count(m) AS n").data() == [{"n": 1}]
    conn.close()


def test_second_writer_is_refused_and_reader_is_allowed(tmp_path: Path) -> None:
    path = tmp_path / "store"
    script = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from relkb.adapters.outbound.relate_store import RelateStore\n"
        "store = RelateStore(Path(sys.argv[1]))\n"
        "print('opened', flush=True)\n"
        "time.sleep(30)\n"
    )
    # 書き込み用に開いたままのプロセスを別に立てる。変数に入れないと、すぐ閉じられてロックが外れる
    writer = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", script, str(path)], stdout=subprocess.PIPE, text=True
    )
    try:
        assert writer.stdout is not None
        assert writer.stdout.readline().strip() == "opened"
        with pytest.raises(StoreLockedError, match="書き込めるのは 1 プロセスだけ"):
            RelateStore(path)
        reader = RelateStore(path, read_only=True)
        assert reader.snapshot(with_calls=False).claims == ()
        reader.close()
    finally:
        writer.kill()
        writer.wait()


def test_narrow_keeps_the_given_order_and_only_what_fits(kb: KnowledgeBase) -> None:
    kb.remember(CALLER, fact("北口の花屋は水曜に休む", scope="町"))
    kb.remember(CALLER, fact("市民プールの更衣室は 2 階にある", scope="町"))
    kb.remember(CALLER, fact("望遠鏡の貸し出しは予約制", scope="星"))
    kb.retire(CALLER, "c2", "なくなった")

    def narrow(scope: str | None, kind: str | None, *, closed: bool = False) -> list[int]:
        return kb.store.narrow([3, 9, 2, 1], scope=scope, kind=kind, include_closed=closed)

    assert narrow(None, None) == [3, 1]
    assert narrow(None, None, closed=True) == [3, 2, 1]
    assert narrow("町", None) == [1]
    assert narrow("町", "decision") == []
