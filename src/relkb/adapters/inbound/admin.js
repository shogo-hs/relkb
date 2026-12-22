// relkb の承認画面の JS（ADR 0038）。base64url の変換・fetch・navigator.credentials だけを行う。
// ボタン（data-url）を押すと、サーバーが JSON で options を返すかぎり署名か登録を続け、HTML が返ったらそれを出す。
// チェックボックス（data-url）を外すと、残すことをサーバーに送り、返った HTML（選び直したあとの画面）を出す。
// チェックを入れる（残す → 消す）ときは、ボタンと同じく署名をしてから送る。
// 送ってから返事を出すまでは、ページの入力を全部止める（返事が前後して、違う画面が残らないように）。
"use strict";

function toBytes(text) {
  const base64 = text.replace(/-/g, "+").replace(/_/g, "/");
  const padded = base64 + "=".repeat((4 - (base64.length % 4)) % 4);
  return Uint8Array.from(atob(padded), (c) => c.charCodeAt(0));
}

function fromBytes(buffer) {
  let text = "";
  for (const byte of new Uint8Array(buffer)) text += String.fromCharCode(byte);
  return btoa(text).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function described(list) {
  return (list || []).map((item) => ({ ...item, id: toBytes(item.id) }));
}

function requestOptions(options) {
  return { ...options, challenge: toBytes(options.challenge), allowCredentials: described(options.allowCredentials) };
}

function creationOptions(options) {
  return {
    ...options,
    challenge: toBytes(options.challenge),
    user: { ...options.user, id: toBytes(options.user.id) },
    excludeCredentials: described(options.excludeCredentials),
  };
}

function credentialJSON(credential) {
  const response = credential.response;
  const sent = { clientDataJSON: fromBytes(response.clientDataJSON) };
  if (response.attestationObject) {
    sent.attestationObject = fromBytes(response.attestationObject);
  } else {
    sent.authenticatorData = fromBytes(response.authenticatorData);
    sent.signature = fromBytes(response.signature);
    if (response.userHandle) sent.userHandle = fromBytes(response.userHandle);
  }
  return { id: credential.id, rawId: fromBytes(credential.rawId), type: credential.type, response: sent };
}

// 画面に出す文は、サーバーが今の言語で body の data-* に入れて渡す。{0} などは値の入る場所
function text(name, ...values) {
  return document.body.dataset[name].replace(/\{(\d)\}/g, (_, i) => values[i]);
}

function show(html, code) {
  const main = new DOMParser().parseFromString(html, "text/html").querySelector("main");
  // サーバーの 500 や逆プロキシの 502 は、この画面の形をしていない。差し替えずに、失敗として出す
  if (!main) throw new Error(text("unreadable", code));
  document.querySelector("main").replaceWith(main);
}

// 要求を 1 つ送る。JSON が返ればその中身を、HTML が返ればそれを画面に出して null を返す
async function post(url, body) {
  try {
    const response = await fetch(url, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    });
    const kind = response.headers.get("content-type") || "";
    if (kind.startsWith("application/json")) return await response.json();
    show(await response.text(), response.status);
    return null;
  } catch (error) {
    // 署名を送ったあとの失敗は、サーバーで実行が済んでいるかもしれない
    error.sent = "credential" in body;
    throw error;
  }
}

async function step(url, body) {
  const next = await post(url, body);
  if (!next) return;
  const credential = next.get
    ? await navigator.credentials.get({ publicKey: requestOptions(next.get) })
    : await navigator.credentials.create({ publicKey: creationOptions(next.create) });
  await step(next.then, { credential: credentialJSON(credential) });
}

// ページのボタンとチェックボックスを全部止め、元に戻す関数を返す（返事で画面を差し替えたら、戻さなくてよい）
function busy() {
  const stopped = [...document.querySelectorAll("main button:enabled, main input:enabled")];
  for (const control of stopped) control.disabled = true;
  return () => {
    for (const control of stopped) control.disabled = false;
  };
}

document.addEventListener("click", (event) => {
  const button = event.target.closest("button[data-url]");
  if (!button) return;
  // wait は、署名を待つあいだに出す文（何を承認・却下する署名かを、認証器の画面の横で分かるようにする）
  const { url, wait, ...body } = button.dataset;
  const status = document.getElementById("status");
  const resume = busy();
  if (status) status.textContent = wait || text("checking");
  step(url, body).catch((error) => {
    resume();
    if (status) status.textContent = text(error.sent ? "unsure" : "failed", error.name, error.message);
  });
});

document.addEventListener("change", (event) => {
  const box = event.target.closest("input[type=checkbox][data-url]");
  if (!box) return;
  const status = document.getElementById("status");
  const { url, digest } = box.dataset;
  // チェックを外せば残す（署名は要らない）。チェックを入れれば消すに戻す（url は署名の challenge を取る先）
  const body = box.checked ? { action: "drop", item: box.value, digest } : { keep: "1", item: box.value };
  const resume = busy();
  if (status) status.textContent = box.checked ? text("restoring", box.value) : "";
  step(url, body)
    .then(() => {
      // 画面を差し替えたあとも、キーボードで続けて選べるよう、同じチェックボックスに戻す
      const again = document.getElementById(box.id);
      if (again) again.focus({ preventScroll: true });
    })
    .catch((error) => {
      resume();
      box.checked = !box.checked;
      box.focus({ preventScroll: true });
      if (status) status.textContent = text(error.sent ? "unsure" : "unchanged", error.name, error.message);
    });
});
