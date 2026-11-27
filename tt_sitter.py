#!/usr/bin/env python3
"""
tt_sitter — раз в день отправляет короткое сообщение (точку / эмодзи)
конкретному пользователю в личку TikTok, чтобы не терять «огонёк».

Работает через Chromium (Playwright) от вашего аккаунта, авторизация — по
cookies, выгруженным из обычного браузера.

Команды:
  import-cookies FILE   импортировать cookies (JSON из расширения Cookie-Editor)
  check                 проверить, что вход выполнен (делает скриншот)
  debug                 диагностика: что видно на страницах профиля и сообщений
  send [--force]        отправить сообщение (с --force — даже если сегодня уже отправляли)
"""
import argparse
import datetime as dt
import json
import os
import random
import sys
import time
import traceback
import urllib.parse
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

BASE_DIR = Path(os.environ.get("TT_BASE_DIR", Path(__file__).resolve().parent))
PROFILE_DIR = BASE_DIR / "profile"
STATE_DIR = BASE_DIR / "state"
LOG_DIR = BASE_DIR / "logs"
STATE_FILE = STATE_DIR / "last_sent.json"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


# ----------------------------------------------------------------- config ---
def load_config():
    cfg_path = BASE_DIR / "config.env"
    if cfg_path.exists():
        for line in cfg_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip().strip('"').strip("'")
            os.environ.setdefault(k.strip(), v)

    def env(name, default=""):
        return os.environ.get(name, default).strip()

    return {
        "target": env("TT_TARGET").lstrip("@"),
        "target_name": env("TT_TARGET_NAME"),
        "messages": [m for m in env("TT_MESSAGES", ".").split("|") if m.strip()] or ["."],
        "tz": env("TT_TIMEZONE", "UTC"),
        "headless": env("TT_HEADLESS", "1") != "0",
        "retries": int(env("TT_RETRIES", "3") or 3),
        "retry_delay": int(env("TT_RETRY_DELAY", "120") or 120),
        "tg_token": env("TT_TG_TOKEN"),
        "tg_chat": env("TT_TG_CHAT_ID"),
        "tg_success": env("TT_TG_NOTIFY_SUCCESS", "0") == "1",
        "proxy": env("TT_PROXY"),
    }


def log(msg):
    ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def notify(cfg, text):
    if not (cfg["tg_token"] and cfg["tg_chat"]):
        return
    try:
        data = urllib.parse.urlencode({"chat_id": cfg["tg_chat"], "text": f"tt_sitter: {text}"}).encode()
        urllib.request.urlopen(
            f"https://api.telegram.org/bot{cfg['tg_token']}/sendMessage", data=data, timeout=20
        )
    except Exception as e:  # уведомления не должны ронять скрипт
        log(f"Не удалось отправить уведомление в Telegram: {e}")


def today(cfg):
    return dt.datetime.now(ZoneInfo(cfg["tz"])).date().isoformat()


def read_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {}


def write_state(data):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2))


# ---------------------------------------------------------------- browser ---
def open_browser(pw, cfg):
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    kwargs = dict(
        user_data_dir=str(PROFILE_DIR),
        headless=cfg["headless"],
        # channel="chromium" = полноценный Chromium в новом headless-режиме,
        # его сложнее отличить от обычного браузера, чем headless-shell.
        channel="chromium",
        user_agent=USER_AGENT,
        locale="en-US",
        viewport={"width": 1366, "height": 860},
        args=[
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
            "--disable-dev-shm-usage",
        ],
    )
    if cfg["proxy"]:
        kwargs["proxy"] = {"server": cfg["proxy"]}
    ctx = pw.chromium.launch_persistent_context(**kwargs)
    ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
    ctx.set_default_timeout(30_000)
    return ctx


def screenshot(page, name):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    path = LOG_DIR / f"{dt.datetime.now():%Y%m%d-%H%M%S}-{name}.png"
    try:
        page.screenshot(path=str(path), full_page=False)
        log(f"Скриншот: {path}")
    except Exception:
        pass
    # храним только последние 30 скриншотов
    shots = sorted(LOG_DIR.glob("*.png"))
    for old in shots[:-30]:
        old.unlink(missing_ok=True)


def dismiss_popups(page):
    for label in ["Accept all", "Allow all", "Decline optional cookies", "Not now", "Got it", "Close"]:
        try:
            btn = page.get_by_role("button", name=label, exact=False)
            if btn.count() and btn.first.is_visible():
                btn.first.click(timeout=2000)
                page.wait_for_timeout(500)
        except Exception:
            pass


def is_logged_in(ctx):
    return any(c["name"] == "sessionid" and c["value"] for c in ctx.cookies("https://www.tiktok.com"))


def ensure_not_login(page):
    if "/login" in page.url:
        raise RuntimeError("Нет авторизации: TikTok перекинул на страницу входа. "
                           "Cookies протухли — выполните import-cookies заново.")
    # Профиль открыт, но в шапке есть кнопка «Log in» — значит, гость
    try:
        btn = page.locator('[data-e2e="top-login-button"]')
        if btn.count() and btn.first.is_visible():
            raise RuntimeError("Нет авторизации: сайт открыт как гость. Выполните import-cookies заново.")
    except RuntimeError:
        raise
    except Exception:
        pass


INPUT_SELECTORS = [
    '[data-e2e="message-input-area"] [contenteditable="true"]',
    '[data-e2e="message-input-area"]',
    '.public-DraftEditor-content[contenteditable="true"]',
    '[contenteditable="true"][role="textbox"]',
    'textarea[placeholder]',
    '[contenteditable="true"]',
    'textarea',
]

MESSAGE_BUTTON_NAMES = ["Message", "Send message", "Сообщение", "Написать", "Написать сообщение"]


def all_frames(page):
    try:
        return page.frames
    except Exception:
        return [page.main_frame]


def find_input(page, timeout_ms=25_000):
    """Ищет поле ввода сообщения на странице и во всех iframe."""
    deadline = time.time() + timeout_ms / 1000
    last_close = 0.0
    while time.time() < deadline:
        if time.time() - last_close > 4:
            close_modals(page)
            last_close = time.time()
        for frame in all_frames(page):
            for sel in INPUT_SELECTORS:
                try:
                    loc = frame.locator(sel)
                    n = min(loc.count(), 10)
                    # берём последнее видимое — поле чата обычно ниже поиска
                    for i in range(n - 1, -1, -1):
                        el = loc.nth(i)
                        if not el.is_visible():
                            continue
                        hint = ((el.get_attribute("placeholder") or "") + " " +
                                (el.get_attribute("aria-label") or "")).lower()
                        if "search" in hint or "поиск" in hint:
                            continue
                        return el
                except Exception:
                    pass
        page.wait_for_timeout(700)
    return None


MODAL_CLOSE_NAMES = ["Close", "Got it", "Not now", "Skip", "Cancel", "OK", "Later", "Maybe later",
                     "Dismiss", "Закрыть", "Понятно", "Не сейчас", "Пропустить", "Отмена"]


def close_modals(page):
    """Закрывает всплывающие окна TikTok (_TUXModal и т.п.), которые перекрывают чат."""
    modal_sel = '#tux-portal-container [class*="TUXModal"], [role="dialog"]'
    for _ in range(4):
        modal = page.locator(modal_sel)
        try:
            if not (modal.count() and modal.first.is_visible()):
                return
            text = page.locator('#tux-portal-container, [role="dialog"]').first.inner_text(timeout=2000).strip().replace("\n", " | ")[:300]
            log(f"Всплывающее окно: {text!r}")
        except Exception:
            pass
        page.keyboard.press("Escape")
        page.wait_for_timeout(800)
        try:
            if not modal.first.is_visible():
                return
        except Exception:
            return
        scope = page.locator("#tux-portal-container, [role='dialog']")
        clicked = click_visible(scope.locator('[aria-label="Close"], [aria-label="close"], [data-e2e*="close"]'))
        if not clicked:
            for nm in MODAL_CLOSE_NAMES:
                if click_visible(scope.get_by_role("button", name=nm, exact=True)):
                    clicked = True
                    break
        page.wait_for_timeout(1000)
    # Не закрылось — просто прячем оверлей, чтобы он не перехватывал клики
    try:
        page.evaluate("""() => document.querySelectorAll(
            '#tux-portal-container > *, [class*="TUXModal-backdrop"]').forEach(e => e.style.display = 'none')""")
        log("Оверлей скрыт через JS")
    except Exception:
        pass


def focus_input(page, inp):
    close_modals(page)
    try:
        inp.click(timeout=5000)
        return
    except Exception as e:
        log(f"Клик по полю не прошёл ({type(e).__name__}), ставлю фокус напрямую")
    try:
        inp.focus(timeout=5000)
    except Exception:
        inp.click(force=True, timeout=5000)


def click_visible(loc):
    try:
        n = min(loc.count(), 10)
        for i in range(n):
            el = loc.nth(i)
            if el.is_visible():
                el.click(timeout=5000)
                return True
    except Exception:
        pass
    return False


def latest_page(page):
    """Если клик открыл новую вкладку — переключаемся на неё."""
    pages = page.context.pages
    return pages[-1] if pages else page


def find_chat_in_list(page, names, timeout_ms=30_000):
    """Ищет в списке переписок элемент с ником/именем и кликает по нему."""
    deadline = time.time() + timeout_ms / 1000
    while time.time() < deadline:
        for frame in all_frames(page):
            for name in names:
                for loc in (
                    frame.locator('[data-e2e="chat-list-item"]').filter(has_text=name),
                    frame.locator(f'a[href*="/@{name}"]'),
                    frame.get_by_text(name, exact=True),
                    frame.get_by_text(name, exact=False),
                ):
                    if click_visible(loc):
                        log(f"Нашёл чат по «{name}»")
                        page.wait_for_timeout(3000)
                        return True
        page.wait_for_timeout(1500)
    return False


def open_chat(page, target, target_name=""):
    """Открывает переписку с target. Возвращает (page, поле_ввода) или (page, None)."""
    names = [n for n in (target_name, target, "@" + target) if n]

    log(f"Открываю профиль @{target}")
    page.goto(f"https://www.tiktok.com/@{target}?lang=en", wait_until="domcontentloaded")
    page.wait_for_timeout(5000)
    dismiss_popups(page)
    ensure_not_login(page)

    candidates = [page.locator('[data-e2e="message-button"]'), page.locator('[data-e2e="message-icon"]')]
    for nm in MESSAGE_BUTTON_NAMES:
        candidates += [page.get_by_role("button", name=nm, exact=True),
                       page.get_by_role("link", name=nm, exact=True)]
    for loc in candidates:
        if click_visible(loc):
            log("Нажал кнопку Message в профиле")
            page.wait_for_timeout(5000)
            page = latest_page(page)
            log(f"URL после клика: {page.url}")
            if "message" not in page.url:
                break  # не перешли в сообщения — не рискуем писать в чужое поле
            inp = find_input(page, 20_000)
            if inp:
                return page, inp
            # открылся список сообщений, но не конкретный чат
            if find_chat_in_list(page, names, 15_000):
                inp = find_input(page)
                if inp:
                    return page, inp
            break

    log("Ищу чат в списке сообщений")
    page.goto("https://www.tiktok.com/messages?lang=en", wait_until="domcontentloaded")
    page.wait_for_timeout(8000)
    dismiss_popups(page)
    ensure_not_login(page)
    log(f"URL сообщений: {page.url}")
    if find_chat_in_list(page, names):
        inp = find_input(page)
        if inp:
            return page, inp
    return page, None


def send_once(cfg, force=False):
    from playwright.sync_api import sync_playwright

    message = random.choice(cfg["messages"])
    with sync_playwright() as pw:
        ctx = open_browser(pw, cfg)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            if not is_logged_in(ctx):
                raise RuntimeError("Нет авторизации (cookie sessionid). Выполните import-cookies.")
            page, inp = open_chat(page, cfg["target"], cfg["target_name"])
            if not inp:
                screenshot(page, "no-chat")
                try:
                    dump = dump_page(page, "НЕ НАЙДЕН ЧАТ", cfg["target"])
                    LOG_DIR.mkdir(parents=True, exist_ok=True)
                    (LOG_DIR / "debug-fail.txt").write_text(dump, encoding="utf-8")
                    print(dump, flush=True)
                except Exception as e:
                    log(f"Не удалось сохранить диагностику: {e}")
                raise RuntimeError(
                    "Не удалось открыть чат. Проверьте ник, что вы взаимно подписаны/переписывались, "
                    "и что cookies не протухли (команда check)."
                )
            focus_input(page, inp)
            page.wait_for_timeout(500)
            page.keyboard.type(message, delay=random.randint(60, 140))
            page.wait_for_timeout(700)
            page.keyboard.press("Enter")
            page.wait_for_timeout(3500)

            # Проверка: поле ввода должно очиститься после отправки
            try:
                left = inp.inner_text().strip()
            except Exception:
                left = ""
            if left and left == message.strip():
                # Иногда Enter не срабатывает — пробуем кнопку отправки
                btn = page.locator('[data-e2e="message-send"], [data-e2e="send-button"]')
                if btn.count():
                    btn.first.click()
                    page.wait_for_timeout(3000)
                    left = inp.inner_text().strip()
                if left == message.strip():
                    screenshot(page, "not-sent")
                    raise RuntimeError("Сообщение набрано, но не отправилось.")
            screenshot(page, "sent")
            log(f"Отправлено @{cfg['target']}: {message!r}")
            return message
        except Exception:
            screenshot(page, "error")
            raise
        finally:
            ctx.close()


# --------------------------------------------------------------- commands ---
def cmd_send(cfg, force):
    if not cfg["target"] or cfg["target"] == "username_here":
        log("TT_TARGET не задан в config.env")
        return 2
    day = today(cfg)
    state = read_state()
    if not force and state.get("date") == day:
        log(f"Сегодня ({day}) уже отправляли — пропускаю.")
        return 0

    last_err = None
    for attempt in range(1, cfg["retries"] + 1):
        try:
            log(f"Попытка {attempt}/{cfg['retries']}")
            msg = send_once(cfg, force)
            write_state({"date": day, "message": msg, "target": cfg["target"],
                         "at": dt.datetime.now().isoformat(timespec="seconds")})
            if cfg["tg_success"]:
                notify(cfg, f"✅ отправлено @{cfg['target']}: {msg}")
            return 0
        except Exception as e:
            last_err = e
            log(f"Ошибка: {e}")
            traceback.print_exc()
            if "авторизации" in str(e):
                break
            if attempt < cfg["retries"]:
                time.sleep(cfg["retry_delay"])
    notify(cfg, f"❌ не удалось отправить @{cfg['target']}: {last_err}")
    return 1


def convert_cookie(c):
    same = str(c.get("sameSite", "Lax")).lower()
    same = {"no_restriction": "None", "none": "None", "strict": "Strict"}.get(same, "Lax")
    out = {
        "name": c["name"],
        "value": c["value"],
        "domain": c.get("domain") or ".tiktok.com",
        "path": c.get("path") or "/",
        "httpOnly": bool(c.get("httpOnly", False)),
        "secure": bool(c.get("secure", True)),
        "sameSite": same,
    }
    if same == "None":
        out["secure"] = True
    exp = c.get("expirationDate", c.get("expires"))
    if exp and float(exp) > 0:
        out["expires"] = float(exp)
    return out


def cmd_import(cfg, path):
    from playwright.sync_api import sync_playwright

    raw = Path(path).read_text(encoding="utf-8").strip()
    if raw.startswith("[") or raw.startswith("{"):
        data = json.loads(raw)
        if isinstance(data, dict):
            data = data.get("cookies", [])
        cookies = [convert_cookie(c) for c in data if "tiktok" in (c.get("domain") or "tiktok")]
    else:
        # Просто значение sessionid одной строкой
        cookies = [convert_cookie({"name": "sessionid", "value": raw, "domain": ".tiktok.com",
                                   "httpOnly": True, "secure": True})]
    if not any(c["name"] == "sessionid" for c in cookies):
        log("В файле нет cookie sessionid — вы точно выгружали cookies залогиненного tiktok.com?")
        return 2
    with sync_playwright() as pw:
        ctx = open_browser(pw, cfg)
        ctx.add_cookies(cookies)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://www.tiktok.com/?lang=en", wait_until="domcontentloaded")
        page.wait_for_timeout(5000)
        screenshot(page, "import")
        ctx.close()
    log(f"Импортировано cookies: {len(cookies)}. Теперь выполните: check")
    return 0


def cmd_check(cfg):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        ctx = open_browser(pw, cfg)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://www.tiktok.com/messages?lang=en", wait_until="domcontentloaded")
        page.wait_for_timeout(7000)
        dismiss_popups(page)
        screenshot(page, "check")
        url = page.url
        ok = is_logged_in(ctx) and "login" not in url
        has_list = sum(f.locator('[data-e2e="chat-list-item"]').count() for f in all_frames(page))
        ctx.close()
    if ok:
        log(f"OK: вход выполнен. Чатов на странице: {has_list}. URL: {url}")
        return 0
    log(f"НЕТ входа (URL: {url}). Повторите import-cookies со свежими cookies.")
    return 1


def dump_page(page, title, target):
    lines = [f"===== {title}", f"URL: {page.url}", f"frames: {len(all_frames(page))}"]
    for fi, frame in enumerate(all_frames(page)):
        try:
            info = frame.evaluate("""(target) => {
                const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
                const e2e = [...new Set([...document.querySelectorAll('[data-e2e]')].filter(vis)
                              .map(e => e.getAttribute('data-e2e')))].slice(0, 80);
                const edits = [...document.querySelectorAll('[contenteditable="true"], textarea, input[type="text"]')]
                              .filter(vis).map(e => `${e.tagName} ph=${e.getAttribute('placeholder')||''} `
                              + `aria=${e.getAttribute('aria-label')||''} cls=${(e.className||'').toString().slice(0,60)}`);
                const btns = [...document.querySelectorAll('button, [role=button], a')].filter(vis)
                              .map(e => (e.innerText||e.getAttribute('aria-label')||'').trim().slice(0,30))
                              .filter(Boolean);
                const body = document.body ? document.body.innerText : '';
                return {e2e, edits, btns: [...new Set(btns)].slice(0, 60),
                        targetFound: body.toLowerCase().includes(target.toLowerCase())};
            }""", target)
        except Exception as e:
            lines.append(f"  frame{fi} {frame.url[:80]}: ошибка {e}")
            continue
        lines.append(f"  frame{fi} {frame.url[:100]}")
        lines.append(f"    ник найден в тексте: {info['targetFound']}")
        lines.append(f"    data-e2e: {info['e2e']}")
        lines.append(f"    поля ввода: {info['edits']}")
        lines.append(f"    кнопки/ссылки: {info['btns']}")
    return "\n".join(lines)


def cmd_debug(cfg):
    from playwright.sync_api import sync_playwright

    out = []
    with sync_playwright() as pw:
        ctx = open_browser(pw, cfg)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(f"https://www.tiktok.com/@{cfg['target']}?lang=en", wait_until="domcontentloaded")
        page.wait_for_timeout(7000)
        dismiss_popups(page)
        screenshot(page, "debug-profile")
        out.append(dump_page(page, "ПРОФИЛЬ", cfg["target"]))
        page.goto("https://www.tiktok.com/messages?lang=en", wait_until="domcontentloaded")
        page.wait_for_timeout(12000)
        dismiss_popups(page)
        screenshot(page, "debug-messages")
        out.append(dump_page(page, "СООБЩЕНИЯ", cfg["target"]))
        ctx.close()
    text = "\n\n".join(out)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    (LOG_DIR / "debug.txt").write_text(text, encoding="utf-8")
    print(text)
    log(f"Сохранено в {LOG_DIR / 'debug.txt'}")
    return 0


def main():
    ap = argparse.ArgumentParser(description="TikTok daily streak keeper")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_imp = sub.add_parser("import-cookies")
    p_imp.add_argument("file")
    sub.add_parser("check")
    sub.add_parser("debug")
    p_send = sub.add_parser("send")
    p_send.add_argument("--force", action="store_true")
    args = ap.parse_args()

    cfg = load_config()
    if args.cmd == "import-cookies":
        sys.exit(cmd_import(cfg, args.file))
    if args.cmd == "check":
        sys.exit(cmd_check(cfg))
    if args.cmd == "debug":
        sys.exit(cmd_debug(cfg))
    if args.cmd == "send":
        sys.exit(cmd_send(cfg, args.force))


if __name__ == "__main__":
    main()
