#!/usr/bin/env python3
"""Collect and check publicly posted Telegram MTProto proxies."""

from __future__ import annotations

import html
from html.parser import HTMLParser
import json
import re
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen
from urllib.parse import parse_qs, urlsplit


ROOT = Path(__file__).resolve().parent.parent
CHANNELS_FILE = ROOT / "channels.txt"
PROXIES_FILE = ROOT / "proxies.json"
INDEX_FILE = ROOT / "index.html"
FETCH_TIMEOUT = 12
CHECK_TIMEOUT = 2.5
MAX_PROXIES = 100
MAX_HISTORY_PAGES = 2


class PostParser(HTMLParser):
    """Keep links and visible text grouped by Telegram post."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.posts: list[dict[str, list[str]]] = []
        self.message_ids: list[int] = []
        self._current: dict[str, list[str]] | None = None
        self._div_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "div":
            classes = (attributes.get("class") or "").split()
            if self._current is None and "tgme_widget_message" in classes:
                self._current = {"text": [], "links": []}
                self._div_depth = 1
                message_id = re.search(r"/(\d+)$", attributes.get("data-post") or "")
                if message_id:
                    self.message_ids.append(int(message_id.group(1)))
            elif self._current is not None:
                self._div_depth += 1
        if self._current is not None and tag == "a":
            href = attributes.get("href")
            if href:
                self._current["links"].append(href)

    def handle_endtag(self, tag: str) -> None:
        if self._current is not None and tag == "div":
            self._div_depth -= 1
            if self._div_depth == 0:
                self.posts.append(self._current)
                self._current = None

    def handle_data(self, data: str) -> None:
        if self._current is not None:
            self._current["text"].append(data)


def normalize_proxy(server: str, port: str, secret: str) -> tuple[str, int, str] | None:
    server = server.strip().strip("[]").rstrip(".").lower()
    secret = secret.strip()
    try:
        port_number = int(port.strip())
    except ValueError:
        return None
    if not server or not secret or not 1 <= port_number <= 65535:
        return None
    if re.fullmatch(r"[0-9a-fA-F]+", secret):
        secret = secret.lower()
    return server, port_number, secret


def proxy_from_link(href: str) -> tuple[str, int, str] | None:
    parsed = urlsplit(html.unescape(href.strip()))
    if (parsed.scheme.lower(), (parsed.hostname or "").lower(), parsed.path.rstrip("/")) not in {
        ("https", "t.me", "/proxy"),
        ("tg", "proxy", ""),
        ("tg", "proxy", "/proxy"),
    }:
        return None
    query = parse_qs(parsed.query, keep_blank_values=True)
    values = {key.lower(): items[0] for key, items in query.items() if items}
    if not {"server", "port", "secret"} <= values.keys():
        return None
    return normalize_proxy(values["server"], values["port"], values["secret"])


TEXT_PROXY_PATTERN = re.compile(
    r"Server\s*:\s*([^\s,;]+).*?Port\s*:\s*(\d{1,5}).*?Secret\s*:\s*([^\s,;]+)",
    re.IGNORECASE | re.DOTALL,
)


def parse_channel(channel: str) -> list[tuple[str, int, str]]:
    url = f"https://t.me/s/{channel}"
    found: list[tuple[str, int, str]] = []

    def fetch_page(page_url: str) -> PostParser | None:
        request = Request(
            page_url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; tg-proxy-status/1.0)"},
        )
        try:
            with urlopen(request, timeout=FETCH_TIMEOUT) as response:
                page = response.read(5_000_000).decode("utf-8", errors="replace")
        except (OSError, URLError, TimeoutError) as error:
            print(f"Не удалось загрузить историю канала {channel}: {error}", file=sys.stderr)
            return None

        page_parser = PostParser()
        page_parser.feed(page)
        return page_parser

    parser = fetch_page(url)
    if parser is None:
        return found

    seen: set[tuple[str, int, str]] = set()
    before_ids: set[int] = set()
    for page_number in range(MAX_HISTORY_PAGES + 1):
        for post in parser.posts:
            text = " ".join(post["text"])
            if re.search(r"неактивен|отключ", text, re.IGNORECASE):
                continue
            post_proxies = [
                proxy_from_link(href) for href in post["links"]
            ] + [
                normalize_proxy(*match.groups())
                for match in TEXT_PROXY_PATTERN.finditer(text)
            ]
            for proxy in post_proxies:
                if proxy and proxy not in seen:
                    seen.add(proxy)
                    found.append(proxy)

        if page_number == MAX_HISTORY_PAGES or len(found) >= MAX_PROXIES:
            break
        if not parser.message_ids:
            break
        before_id = min(parser.message_ids)
        if before_id in before_ids:
            break
        before_ids.add(before_id)
        parser = fetch_page(f"{url}?before={before_id}")
        if parser is None:
            break
    return found


def check_proxy(proxy: dict[str, object]) -> tuple[dict[str, object], float | None]:
    started = time.monotonic()
    try:
        with socket.create_connection(
            (str(proxy["server"]), int(proxy["port"])), timeout=CHECK_TIMEOUT
        ):
            return proxy, round((time.monotonic() - started) * 1000, 1)
    except OSError:
        return proxy, None


def read_channels() -> list[str]:
    channels = []
    for line in CHANNELS_FILE.read_text(encoding="utf-8").splitlines():
        channel = line.strip().lstrip("@")
        if channel and re.fullmatch(r"[A-Za-z0-9_]+", channel):
            channels.append(channel)
    return channels


def collect_candidates(channels: list[str]) -> list[dict[str, object]]:
    candidates: dict[tuple[str, int, str], dict[str, object]] = {}
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(channels)))) as executor:
        futures = {executor.submit(parse_channel, channel): channel for channel in channels}
        for future in as_completed(futures):
            channel = futures[future]
            for server, port, secret in future.result():
                key = (server, port, secret)
                if key not in candidates:
                    candidates[key] = {
                        "server": server,
                        "port": port,
                        "secret": secret,
                        "channels": [],
                    }
                source_channels = candidates[key]["channels"]
                if channel not in source_channels:
                    source_channels.append(channel)
    return list(candidates.values())


def check_candidates(candidates: list[dict[str, object]]) -> list[dict[str, object]]:
    alive: list[dict[str, object]] = []
    with ThreadPoolExecutor(max_workers=min(64, max(1, len(candidates)))) as executor:
        futures = [executor.submit(check_proxy, proxy) for proxy in candidates]
        for future in as_completed(futures):
            proxy, ping = future.result()
            if ping is not None:
                proxy["ping_ms"] = ping
                alive.append(proxy)
    alive.sort(key=lambda proxy: (float(proxy["ping_ms"]), str(proxy["server"]), int(proxy["port"])))
    return alive


def select_diverse(proxies: list[dict[str, object]], channels: list[str]) -> list[dict[str, object]]:
    queues = {
        channel: [proxy for proxy in proxies if channel in proxy["channels"]]
        for channel in channels
    }
    selected: list[dict[str, object]] = []
    selected_keys: set[tuple[str, int, str]] = set()
    while len(selected) < MAX_PROXIES:
        added = False
        for channel in channels:
            for proxy in queues[channel]:
                key = (str(proxy["server"]), int(proxy["port"]), str(proxy["secret"]))
                if key not in selected_keys:
                    selected.append(proxy)
                    selected_keys.add(key)
                    added = True
                    break
            if len(selected) >= MAX_PROXIES:
                break
        if not added:
            break
    return sorted(selected, key=lambda proxy: float(proxy["ping_ms"]))


PAGE_TEMPLATE = """<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="theme-color" content="#2AABEE">
  <meta name="description" content="Проверенные MTProto-прокси для подключения к Telegram.">
  <meta name="robots" content="noindex, nofollow">
  <meta http-equiv="Cache-Control" content="no-cache, no-store, must-revalidate">
  <link rel="manifest" href="./manifest.json">
  <link rel="icon" href="./icons/tg-icon-192.png" type="image/png" sizes="192x192">
  <link rel="apple-touch-icon" href="./icons/apple-touch-icon-180.png" sizes="180x180">
  <title>Доступ к Telegram — рабочие прокси</title>
  <style>
    :root {
      color-scheme: light dark;
      --bg: #f4f6fb; --surface: #fff; --text: #172033; --muted: #64708a;
      --line: #e4e9f2; --accent: #2878f0; --accent-strong: #1762d1;
      --good: #16865b; --shadow: 0 16px 48px rgba(34, 55, 92, .09);
    }
    @media (prefers-color-scheme: dark) {
      :root { --bg: #101521; --surface: #191f2e; --text: #edf2ff; --muted: #a4afc4;
        --line: #2b3447; --accent: #70a7ff; --accent-strong: #8bb6ff;
        --good: #5dd6a0; --shadow: 0 16px 48px rgba(0, 0, 0, .22); }
    }
    * { box-sizing: border-box; }
    body { margin: 0; min-height: 100vh; padding: 32px 16px; background:
      radial-gradient(ellipse at 50% -20%, rgba(40,120,240,.12), transparent 55%), var(--bg);
      color: var(--text); font: 16px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }
    main { width: min(100%, 720px); margin: 0 auto; }
    header { text-align: center; padding: 20px 8px 18px; }
    .brand { display: block; width: 52px; height: 52px; margin: 0 auto 12px;
      border-radius: 50%; box-shadow: 0 8px 20px rgba(42,171,238,.28); }
    h1 { margin: 0; font-size: clamp(30px, 8vw, 42px); letter-spacing: -.04em; line-height: 1.12; }
    .subtitle { margin: 10px 0 0; color: var(--muted); }
    .install-row { display: flex; justify-content: center; align-items: center; margin: 18px 0 0; }
    .install-button { min-height: 42px; padding: 9px 16px; border: 0; border-radius: 12px;
      background: color-mix(in srgb, var(--accent) 12%, var(--surface)); color: var(--accent-strong);
      font: inherit; font-weight: 700; cursor: pointer; }
    .updated { margin: 10px 2px 0; color: var(--muted); font-size: 13px; text-align: center; }
    .modal[hidden] { display: none; }
    .modal { position: fixed; inset: 0; z-index: 20; display: grid; place-items: center;
      padding: 20px; background: rgba(16, 21, 33, .46); }
    .modal-card { width: min(100%, 380px); padding: 20px 18px 16px; border: 1px solid var(--line);
      border-radius: 18px; background: var(--surface); color: var(--text); box-shadow: var(--shadow); }
    .modal-card p { margin: 0; }
    .toast { position: fixed; z-index: 30; left: 50%; bottom: 24px; transform: translateX(-50%);
      max-width: min(92vw, 360px); padding: 11px 16px; border-radius: 12px; background: #172033;
      color: #fff; font-size: 14px; font-weight: 650; text-align: center; box-shadow: var(--shadow); }
    .toast[hidden] { display: none; }
    .modal-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 16px; }
    .modal-actions button { min-width: 84px; min-height: 40px; padding: 8px 14px; border-radius: 11px;
      font: inherit; font-weight: 700; cursor: pointer; }
    .modal-no { border: 1px solid var(--line); background: transparent; color: var(--text); }
    .modal-yes { border: 0; background: var(--accent); color: #fff; }
    .status-card, .proxy-card, .note { border: 1px solid var(--line); border-radius: 20px;
      background: var(--surface); box-shadow: var(--shadow); }
    .status-card { display: flex; align-items: center; justify-content: space-between; gap: 12px;
      padding: 18px 20px; margin: 18px 0 12px; }
    .status { display: flex; align-items: center; gap: 9px; min-width: 0; font-weight: 650; }
    .dot { width: 10px; height: 10px; border-radius: 50%; background: var(--good);
      box-shadow: 0 0 0 4px color-mix(in srgb, var(--good) 15%, transparent); }
    .dot.empty { background: #d78a29; box-shadow: 0 0 0 4px rgba(215,138,41,.15); }
    .count { display: flex; align-items: center; justify-content: flex-end; flex: 0 0 auto;
      color: var(--text); text-align: right; }
    .count strong { color: var(--text); font-size: 18px; line-height: 1; }
    .primary { display: flex; justify-content: center; align-items: center; min-height: 60px;
      margin: 0 0 26px; padding: 14px 20px; border-radius: 16px; background: var(--accent);
      color: #fff; font-size: 17px; font-weight: 750; text-align: center; text-decoration: none;
      box-shadow: 0 10px 24px rgba(40,120,240,.23); transition: transform .15s, background .15s; }
    .primary:hover { background: var(--accent-strong); transform: translateY(-1px); }
    .primary.disabled { opacity: .55; pointer-events: none; }
    h2 { margin: 0 0 12px; font-size: 19px; letter-spacing: -.02em; }
    .proxy-list { display: grid; grid-template-columns: minmax(0, 1fr); gap: 10px; margin-bottom: 18px; }
    .proxy-card { display: flex; align-items: center; justify-content: space-between; gap: 14px;
      min-width: 0; padding: 15px 16px; box-shadow: none; }
    .proxy-info { min-width: 0; }
    .proxy-number { display: inline-grid; place-items: center; width: 28px; height: 28px; flex: 0 0 28px;
      border-radius: 9px; background: color-mix(in srgb, var(--accent) 13%, var(--surface));
      color: var(--accent-strong); font-size: 13px; font-weight: 750; }
    .proxy-details { display: flex; align-items: flex-start; gap: 10px; min-width: 0; flex: 1 1 auto; }
    .server { overflow-wrap: break-word; font-weight: 700; }
    .meta { margin-top: 3px; color: var(--muted); font-size: 13px; }
    .actions { display: flex; flex: 0 0 auto; gap: 7px; }
    .button { min-height: 38px; padding: 8px 11px; border: 1px solid var(--line);
      border-radius: 11px; background: transparent; color: var(--text); font: inherit;
      font-size: 13px; font-weight: 650; text-decoration: none; cursor: pointer; }
    .button.connect { border-color: transparent; background: color-mix(in srgb, var(--accent) 13%, var(--surface));
      color: var(--accent-strong); }
    .empty { padding: 22px; color: var(--muted); text-align: center; }
    .note { margin: 0 0 16px; padding: 14px 16px; border-width: 2px;
      border-color: color-mix(in srgb, var(--accent) 42%, var(--line));
      color: var(--text); font-size: 15px; font-weight: 750; line-height: 1.45;
      text-align: center; box-shadow: none; }
    .note p { margin: 0; text-wrap: balance; }
    @media (max-width: 480px) {
      body { padding: 16px 13px 22px; } header { padding-top: 20px; }
      .status-card { padding: 15px; } .proxy-card { align-items: flex-start; padding: 13px; }
      .actions { flex-direction: column; } .button { min-width: 87px; text-align: center; }
      .note { padding: 12px 13px; font-size: 14px; }
    }
    @media (prefers-reduced-motion: reduce) { *, *::before, *::after { scroll-behavior: auto !important; transition: none !important; } }
  </style>
</head>
<body>
  <main>
    <header>
      <img class="brand" src="./icons/tg-icon-192.png" width="52" height="52" alt="">
      <h1>Доступ к Telegram</h1>
      <p class="subtitle">Подборка проверенных MTProto-прокси</p>
      <div class="install-row">
        <button class="install-button" type="button" id="install-button">Установить ярлык на стол</button>
      </div>
      <p class="updated" id="updated"></p>
    </header>
    <section class="status-card" aria-label="Статус прокси">
      <div class="status"><span class="dot" id="status-dot"></span><span id="status-text">Проверяем серверы</span></div>
      <div class="count"><strong id="proxy-count">0</strong></div>
    </section>
    <aside class="note">
      <p>Нажмите "Подключить" → откроется Telegram → "Проверить" и если ОК "Подключить"</p>
    </aside>
    <a class="primary disabled" id="best-proxy" href="#" aria-disabled="true">Подключить лучший прокси</a>
    <section>
      <h2>Доступные серверы</h2>
      <div class="proxy-list" id="proxy-list"></div>
    </section>
  </main>
  <div class="modal" id="install-dialog" hidden>
    <div class="modal-card" role="dialog" aria-modal="true" aria-labelledby="install-dialog-text">
      <p id="install-dialog-text">Сохраните эту страницу на главный экран телефона, чтобы всегда иметь рабочие прокси под рукой.</p>
      <div class="modal-actions">
        <button class="modal-no" type="button" id="install-no">Нет</button>
        <button class="modal-yes" type="button" id="install-yes">Да</button>
      </div>
    </div>
  </div>
  <div class="toast" id="install-toast" hidden>Добавьте страницу через меню браузера</div>
  <script>
    let DATA = __DATA__;
    const list = document.getElementById("proxy-list");
    const best = document.getElementById("best-proxy");
    const count = document.getElementById("proxy-count");
    const statusText = document.getElementById("status-text");
    const statusDot = document.getElementById("status-dot");
    const updated = document.getElementById("updated");
    function query(proxy) {
      const params = new URLSearchParams({ server: proxy.server, port: String(proxy.port), secret: proxy.secret });
      return params.toString();
    }
    function connectUrl(proxy) { return `tg://proxy?${query(proxy)}`; }
    function setUpdatedLabel(data) {
      updated.textContent = data.updated_at_msk ? `Последнее обновление: ${data.updated_at_msk} МСК` : "";
    }

    const installDialog = document.getElementById("install-dialog");
    const installToast = document.getElementById("install-toast");
    let deferredPrompt = null;
    let toastTimer = 0;
    window.addEventListener("beforeinstallprompt", (event) => {
      event.preventDefault();
      deferredPrompt = event;
    });
    function openInstallDialog() {
      installDialog.hidden = false;
    }
    function closeInstallDialog() {
      installDialog.hidden = true;
    }
    function showInstallToast() {
      installToast.hidden = false;
      window.clearTimeout(toastTimer);
      toastTimer = window.setTimeout(() => {
        installToast.hidden = true;
      }, 2000);
    }
    document.getElementById("install-button").addEventListener("click", openInstallDialog);
    document.getElementById("install-no").addEventListener("click", closeInstallDialog);
    installDialog.addEventListener("click", (event) => {
      if (event.target === installDialog) closeInstallDialog();
    });
    document.getElementById("install-yes").addEventListener("click", async () => {
      if (deferredPrompt) {
        const promptEvent = deferredPrompt;
        deferredPrompt = null;
        closeInstallDialog();
        try {
          await promptEvent.prompt();
          await promptEvent.userChoice;
        } catch {
          showInstallToast();
        }
        return;
      }
      closeInstallDialog();
      showInstallToast();
    });

    function renderPage(data) {
      DATA = data && typeof data === "object" ? data : { proxies: [] };
      const proxies = Array.isArray(DATA.proxies) ? DATA.proxies : [];
      count.textContent = String(proxies.length);
      setUpdatedLabel(DATA);
      list.replaceChildren();
      if (proxies.length) {
        statusText.textContent = "Рабочих прокси доступно";
        statusDot.classList.remove("empty");
        best.href = connectUrl(proxies[0]);
        best.classList.remove("disabled");
        best.removeAttribute("aria-disabled");
        for (const [index, proxy] of proxies.entries()) {
          const card = document.createElement("article");
          card.className = "proxy-card";
          const number = document.createElement("span");
          number.className = "proxy-number";
          number.textContent = String(index + 1);
          const info = document.createElement("div");
          info.className = "proxy-info";
          const server = document.createElement("div");
          server.className = "server";
          server.replaceChildren(
            document.createTextNode(String(proxy.server)),
            document.createElement("wbr"),
            document.createTextNode(`:${proxy.port}`)
          );
          const meta = document.createElement("div");
          meta.className = "meta";
          meta.textContent = `${proxy.ping_ms} мс${proxy.channels?.length ? ` · ${proxy.channels.join(", ")}` : ""}`;
          info.append(server, meta);
          const details = document.createElement("div");
          details.className = "proxy-details";
          details.append(number, info);
          const actions = document.createElement("div");
          actions.className = "actions";
          const connect = document.createElement("a");
          connect.className = "button connect";
          connect.href = connectUrl(proxy);
          connect.textContent = "Подключить";
          actions.append(connect);
          card.append(details, actions);
          list.append(card);
        }
      } else {
        statusText.textContent = "Пока нет доступных прокси";
        statusDot.classList.add("empty");
        best.href = "#";
        best.classList.add("disabled");
        best.setAttribute("aria-disabled", "true");
        const empty = document.createElement("div");
        empty.className = "empty";
        empty.textContent = "Прокси временно недоступны. Список обновится автоматически после следующей проверки.";
        list.append(empty);
      }
    }

    function isFresherOrLarger(fresh, current) {
      const freshList = Array.isArray(fresh?.proxies) ? fresh.proxies : [];
      const currentList = Array.isArray(current?.proxies) ? current.proxies : [];
      const freshTime = Date.parse(fresh?.updated_at);
      const currentTime = Date.parse(current?.updated_at);
      if (Number.isFinite(freshTime) && (!Number.isFinite(currentTime) || freshTime > currentTime)) return true;
      return freshList.length > currentList.length;
    }

    async function refreshFromNetwork() {
      try {
        const response = await fetch(`./proxies.json?t=${Date.now()}`, { cache: "no-store" });
        if (!response.ok) return;
        const fresh = await response.json();
        if (isFresherOrLarger(fresh, DATA)) renderPage(fresh);
      } catch {
        /* keep the embedded list if the network copy is unavailable */
      }
    }

    renderPage(DATA);
    refreshFromNetwork();
    if ("serviceWorker" in navigator) {
      navigator.serviceWorker.register("./sw.js").catch(() => {});
    }
  </script>
</body>
</html>
"""


def moscow_timestamp() -> str:
    moscow = timezone(timedelta(hours=3))
    return datetime.now(moscow).strftime("%d.%m.%Y %H:%M")


def write_index(data: dict[str, object]) -> None:
    safe_json = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    page = PAGE_TEMPLATE.replace("__DATA__", safe_json)
    INDEX_FILE.write_text(page, encoding="utf-8")


def write_results(data: dict[str, object]) -> None:
    serialized = json.dumps(data, ensure_ascii=False, indent=2)
    PROXIES_FILE.write_text(serialized + "\n", encoding="utf-8")
    write_index(data)


def save_results(proxies: list[dict[str, object]]) -> None:
    data = {
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "updated_at_msk": moscow_timestamp(),
        "count": len(proxies),
        "proxies": proxies,
    }
    write_results(data)


def load_previous_results() -> dict[str, object] | None:
    try:
        previous = json.loads(PROXIES_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(previous, dict) or not isinstance(previous.get("proxies"), list):
        return None
    return previous


def render_from_saved_results() -> int:
    previous = load_previous_results()
    if not previous or not previous.get("proxies"):
        print("В proxies.json нет сохранённого списка для сборки страницы.", file=sys.stderr)
        return 1
    write_index(previous)
    print(f"Страница собрана из сохранённых прокси: {len(previous['proxies'])}")
    return 0


def main() -> int:
    if "--render-only" in sys.argv:
        return render_from_saved_results()

    channels = read_channels()
    if not channels:
        print("В channels.txt не найдено ни одного корректного канала.", file=sys.stderr)
        return 1

    candidates = collect_candidates(channels)
    print(f"Найдено уникальных прокси: {len(candidates)}")
    alive = select_diverse(check_candidates(candidates), channels)
    previous = load_previous_results()
    if not alive and previous and previous["proxies"]:
        print("Живых прокси не найдено; сохранён предыдущий рабочий список.")
        write_results(previous)
        return 0

    save_results(alive)
    print(f"Сохранено рабочих прокси: {len(alive)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
