"""承認画面の JS（admin.js）を、作り物の画面と通信で Node.js に流して確かめる。Node.js が無ければ飛ばす。"""

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from relkb.adapters.inbound import admin
from relkb.adapters.inbound.admin import SCRIPT_TEXTS

SCRIPT = Path(admin.__file__).with_name("admin.js")
NODE = shutil.which("node")
# 画面の <main>・状態の欄・押すもの・fetch・認証器の代わり。replies の返事を順に返し、最後の画面の様子を出す
HARNESS = """
// 古い Node.js には無い
globalThis.atob = globalThis.atob || ((text) => Buffer.from(text, "base64").toString("latin1"));
globalThis.btoa = globalThis.btoa || ((text) => Buffer.from(text, "latin1").toString("base64"));
const { texts, control, replies } = JSON.parse(process.argv[1]);
const handlers = {};
const status = { textContent: "" };
const shown = { main: "最初の画面" };
const target = { ...control, disabled: false, focus() {}, closest: (s) => (s.startsWith(control.tag) ? target : null) };
globalThis.document = {
  body: { dataset: texts },
  getElementById: (id) => (id === "status" ? status : null),
  querySelector: () => ({ replaceWith: (main) => { shown.main = main === null ? "null" : main.text; } }),
  querySelectorAll: () => [target],
  addEventListener: (kind, handler) => { handlers[kind] = handler; },
};
globalThis.DOMParser = class {
  parseFromString(html) {
    return { querySelector: () => (html.includes("<main>") ? { text: html } : null) };
  }
};
globalThis.fetch = async () => {
  const [code, type, body] = replies.shift();
  if (code === 0) throw new TypeError("Failed to fetch");
  return { status: code, headers: { get: () => type }, text: async () => body, json: async () => JSON.parse(body) };
};
const signature = { clientDataJSON: new Uint8Array(1), authenticatorData: new Uint8Array(1), signature: new Uint8Array(1) };
Object.defineProperty(globalThis, "navigator", { value: { credentials: {
  get: async () => ({ id: "a", rawId: new Uint8Array(1), type: "public-key", response: signature }),
  create: async () => { throw Object.assign(new Error("やめた"), { name: "NotAllowedError" }); },
} } });
(0, eval)(require("fs").readFileSync(process.argv[2], "utf-8"));
handlers[control.tag === "button" ? "click" : "change"]({ target });
setTimeout(() => console.log(JSON.stringify({
  main: shown.main, status: status.textContent, disabled: target.disabled, checked: target.checked,
})), 50);
"""
BUTTON = {"tag": "button", "dataset": {"url": "/p/1/options", "action": "approve"}}
BOX = {"tag": "input", "id": "pick-c1", "value": "c1", "dataset": {"url": "/x", "digest": "0"}}
ASK = [200, "application/json", json.dumps({"get": {"challenge": "YQ"}, "then": "/p/1/decide"})]
MAKE = [
    200,
    "application/json",
    json.dumps({"create": {"challenge": "YQ", "user": {"id": "YQ"}}, "then": "/passkeys/register"}),
]
PAGE = [200, "text/html; charset=utf-8", "<main>結果"]
BAD_GATEWAY = [502, "text/html", "<html><body>502 Bad Gateway</body></html>"]
CRASHED = [500, "text/plain; charset=utf-8", "Internal Server Error"]
CUT = [0, "", ""]


def run(control: dict[str, Any], *replies: list[Any]) -> dict[str, Any]:
    """押すか選び直すかを 1 回行い、返事を全部受けたあとの画面の様子を返す。"""
    given = json.dumps({"texts": SCRIPT_TEXTS, "control": control, "replies": replies})
    done = subprocess.run(  # noqa: S603
        [NODE or "node", "-e", HARNESS, given, str(SCRIPT)],
        capture_output=True,
        text=True,
        check=True,
    )
    found: dict[str, Any] = json.loads(done.stdout)
    return found


def test_every_text_the_script_asks_for_is_sent_with_the_page() -> None:
    asked = re.findall(
        r'text\((?:error\.sent \? "(\w+)" : )?"(\w+)"', SCRIPT.read_text(encoding="utf-8")
    )

    assert {name for pair in asked for name in pair if name} == set(SCRIPT_TEXTS)


@pytest.mark.skipif(NODE is None, reason="Node.js が無い")
def test_a_page_of_this_screen_replaces_the_page() -> None:
    assert run(BUTTON, ASK, PAGE)["main"] == "<main>結果"


@pytest.mark.skipif(NODE is None, reason="Node.js が無い")
@pytest.mark.parametrize(
    ("reply", "why"),
    [
        (BAD_GATEWAY, "Error: サーバーの返事が読めない（状態 502）"),
        (CRASHED, "Error: サーバーの返事が読めない（状態 500）"),
        (CUT, "TypeError: Failed to fetch"),
    ],
)
def test_a_reply_that_is_not_a_page_is_told_without_losing_the_page(
    reply: list[Any], why: str
) -> None:
    before = run(BUTTON, reply)
    after = run(BUTTON, ASK, reply)

    # 署名を送る前なら、何も起きていないので、押し直せばよい
    assert before["status"] == f"できなかった（{why}）。もう一度押すとやり直せる"
    # 送ったあとは、サーバーで実行が済んでいるかもしれない
    assert after["status"] == (
        f"送ったあとで失敗した（{why}）。画面を開き直して、もう済んでいるかを確かめる"
    )
    for screen in (before, after):
        assert (screen["main"], screen["disabled"]) == ("最初の画面", False)


@pytest.mark.skipif(NODE is None, reason="Node.js が無い")
def test_a_choice_whose_result_is_unknown_says_so() -> None:
    # チェックを入れる（消すに戻す）には署名を送る。外す（残す）には署名が無い
    back = run({**BOX, "checked": True}, ASK, BAD_GATEWAY)
    kept = run({**BOX, "checked": False}, BAD_GATEWAY)

    assert back["status"].startswith("送ったあとで失敗した（") and back["checked"] is False
    assert kept["status"].startswith("選び直せなかった（") and kept["checked"] is True


@pytest.mark.skipif(NODE is None, reason="Node.js が無い")
def test_stopping_at_the_authenticator_after_a_signature_can_be_tried_again() -> None:
    # 足す署名は済んでいるが、新しいパスキーを作るのをやめただけ。登録は送っていない
    stopped = run(BUTTON, ASK, MAKE)

    assert stopped["status"] == "できなかった（NotAllowedError: やめた）。もう一度押すとやり直せる"
