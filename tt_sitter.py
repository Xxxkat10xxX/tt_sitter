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
import re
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
def real_user_agent(pw):
    """UA с настоящей версией браузера и платформой Linux: несоответствие версии/ОС
    (UA говорит одно, браузер — другое) TikTok может счесть подозрительным."""
    import subprocess
    try:
        out = subprocess.run([pw.chromium.executable_path, "--version"], capture_output=True,
                             text=True, timeout=20).stdout
        ver = re.search(r"(\d+)\.\d+\.\d+\.\d+", out).group(1)
        return (f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
                f"Chrome/{ver}.0.0.0 Safari/537.36")
    except Exception:
        return USER_AGENT


def open_browser(pw, cfg):
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    kwargs = dict(
        user_data_dir=str(PROFILE_DIR),
        headless=cfg["headless"],
        # channel="chromium" = полноценный Chromium в новом headless-режиме,
        # его сложнее отличить от обычного браузера, чем headless-shell.
        channel="chromium",
        user_agent=real_user_agent(pw),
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


MODAL_CLOSE_WORDS = ["close", "not now", "skip", "later", "maybe later", "cancel", "dismiss",
                     "no thanks", "got it", "ok", "закрыть", "не сейчас", "пропустить", "позже",
                     "отмена", "понятно"]

# JS: найти видимые модальные окна (TUX-портал TikTok и role=dialog)
JS_VISIBLE_MODALS = """() => {
  const vis = e => { const r = e.getBoundingClientRect(); const st = getComputedStyle(e);
                     return r.width > 0 && r.height > 0 && st.visibility !== 'hidden' && st.display !== 'none'; };
  const roots = [...document.querySelectorAll('#tux-portal-container > *, [role="dialog"], [aria-modal="true"]')];
  return roots.filter(vis).map(e => (e.innerText || '').trim().replace(/\\s*\\n\\s*/g, ' | ').slice(0, 300));
}"""

# JS: нажать кнопку закрытия внутри модалки. Сначала по тексту/aria-label,
# затем — кнопку-иконку без текста (крестик). Кнопки вроде «Get started» не трогаем.
JS_CLICK_CLOSE = """(words) => {
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const roots = [...document.querySelectorAll('#tux-portal-container > *, [role="dialog"], [aria-modal="true"]')].filter(vis);
  for (const root of roots) {
    const btns = [...root.querySelectorAll('button, [role="button"], [class*="lose"]')].filter(vis);
    const label = b => ((b.getAttribute('aria-label') || '') + ' ' + (b.innerText || '')).trim().toLowerCase();
    let hit = btns.find(b => words.includes(label(b)) || words.some(w => (b.getAttribute('aria-label')||'').toLowerCase() === w));
    if (!hit) hit = btns.find(b => /close/i.test((b.className || '').toString() + ' ' + (b.getAttribute('data-e2e') || '')));
    if (!hit) hit = btns.find(b => !(b.innerText || '').trim() && b.querySelector('svg'));
    if (hit) { hit.click(); return label(hit) || (hit.className || '').toString().slice(0, 60) || 'icon'; }
  }
  return null;
}"""


def handle_screen_time(page, text):
    """«Ready to close TikTok? … enter the passcode 1234 to return to TikTok» — это ваш
    собственный дневной лимит экранного времени. Вводим показанный код и возвращаемся."""
    m = re.search(r"passcode\s*(\d{4,6})", text, re.I) or re.search(r"код\D{0,20}(\d{4,6})", text, re.I)
    if not m:
        return False
    code = m.group(1)
    scope = page.locator("#tux-portal-container, [role='dialog']")
    try:
        field = scope.locator("input").first
        field.click(timeout=5000)
        field.fill("")
        page.keyboard.type(code, delay=120)
        page.wait_for_timeout(600)
        for nm in ["Return to TikTok", "Вернуться в TikTok", "Return", "Continue"]:
            if click_visible(scope.get_by_role("button", name=nm, exact=False)):
                break
        page.wait_for_timeout(2000)
        log("Окно лимита экранного времени: ввёл показанный код")
        return True
    except Exception as e:
        log(f"Не удалось пройти окно лимита экранного времени: {e}")
        return False


def close_modals(page):
    """Закрывает всплывающие окна TikTok (например «Level up your account»),
    которые перекрывают чат и перехватывают фокус. Возвращает True, если окон не осталось."""
    logged = set()
    for _ in range(5):
        try:
            modals = page.evaluate(JS_VISIBLE_MODALS)
        except Exception:
            return True
        modals = [m for m in modals if m] or modals
        if not modals:
            return True
        for m in modals:
            if m not in logged:
                log(f"Всплывающее окно: {m!r}")
                logged.add(m)
        if any(handle_screen_time(page, m) for m in modals):
            continue
        page.keyboard.press("Escape")
        page.wait_for_timeout(700)
        try:
            what = page.evaluate(JS_CLICK_CLOSE, MODAL_CLOSE_WORDS)
            if what:
                log(f"Нажал в окне: {what!r}")
        except Exception:
            pass
        page.wait_for_timeout(1200)
    # Не закрылось — удаляем оверлей из DOM, чтобы он не перехватывал клики и фокус
    try:
        page.evaluate("""() => document.querySelectorAll(
            '#tux-portal-container > *, [class*="TUXModal"], [aria-modal="true"]').forEach(e => e.remove())""")
        log("Окно не закрылось кнопками — удалил оверлей через JS")
    except Exception:
        pass
    return False


def input_has_focus(inp):
    try:
        return inp.evaluate("e => e === document.activeElement || e.contains(document.activeElement)")
    except Exception:
        return False


def focus_input(page, inp):
    """Ставит курсор в поле ввода. Бросает ошибку, если не удалось."""
    for attempt in range(3):
        close_modals(page)
        try:
            inp.click(timeout=5000)
        except Exception as e:
            log(f"Клик по полю не прошёл ({type(e).__name__}), ставлю фокус напрямую")
            try:
                inp.evaluate("e => e.focus()")
            except Exception:
                pass
        page.wait_for_timeout(500)
        if input_has_focus(inp):
            return
        log("Фокус не в поле ввода, пробую ещё раз")
    raise RuntimeError("Не удалось поставить курсор в поле ввода (мешает всплывающее окно).")


def input_text(inp):
    try:
        return (inp.inner_text() or "").replace("\u200b", "").strip()
    except Exception:
        return ""


JS_COUNT_BUBBLES = """(msg) => [...document.querySelectorAll('body *')].filter(e =>
    !e.closest('[contenteditable="true"]') && e.children.length === 0 &&
    (e.innerText || '').trim() === msg).length"""


def count_bubbles(page, msg):
    try:
        return page.evaluate(JS_COUNT_BUBBLES, msg)
    except Exception:
        return -1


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
            msg = message.strip()
            before = count_bubbles(page, msg)
            focus_input(page, inp)
            page.keyboard.type(message, delay=random.randint(60, 140))
            page.wait_for_timeout(700)

            # 1) текст действительно попал в поле чата
            typed = input_text(inp)
            if typed != msg:
                screenshot(page, "not-typed")
                raise RuntimeError(f"Текст не попал в поле ввода (в поле: {typed!r}).")

            # 2) отправляем; успех = в переписке появилось новое сообщение
            #    или поле ввода очистилось (поле ищем заново — старая ссылка могла устареть)
            def delivered():
                after = count_bubbles(page, msg)
                if before >= 0 and after > before:
                    return True
                fresh = find_input(page, 1500)
                return fresh is not None and input_text(fresh) == ""

            page.keyboard.press("Enter")
            ok = False
            for _ in range(15):
                page.wait_for_timeout(800)
                if delivered():
                    ok = True
                    break
            if not ok:
                btn = page.locator('[data-e2e="message-send"], [data-e2e="send-button"], [aria-label="Send"]')
                if click_visible(btn):
                    page.wait_for_timeout(3000)
                    ok = delivered()
            if not ok:
                screenshot(page, "not-sent")
                raise RuntimeError("Сообщение набрано, но не отправилось.")
            if before >= 0 and count_bubbles(page, msg) <= before:
                log("ВНИМАНИЕ: поле очистилось, но новое сообщение в чате не видно — проверьте скриншот.")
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
