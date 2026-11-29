"""uptime-monitor: проверяет, что сайты работают, и пишет в Telegram, если какой-то упал.

Запуск постоянно:       python monitor.py
Одна проверка и выход:  python monitor.py --once     (удобно для cron)
Проверить Telegram:     python monitor.py --test
Без отправки в Telegram: python monitor.py --dry-run  (всё только в консоль)
"""
import argparse
import json
import os
import socket
import ssl
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from html import escape
from pathlib import Path
from urllib.parse import urlparse

import requests

BASE = Path(__file__).parent
STATE_FILE = BASE / "state.json"
USER_AGENT = "uptime-monitor/1.0 (+https://github.com/lagger-dev/uptime-monitor)"


# ---------- конфиг ----------


def load_config(path, need_telegram):
    if not Path(path).exists():
        sys.exit(f"ОШИБКА: нет файла {path}. Скопируй config.example.json в config.json и заполни.")
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    tg = cfg.get("telegram", {})
    token = os.getenv("BOT_TOKEN") or str(tg.get("token", ""))
    chat_id = str(tg.get("chat_id", "")).strip()
    if need_telegram and (":" not in token or "ВСТАВЬ" in token or not chat_id or "ВСТАВЬ" in chat_id):
        sys.exit("ОШИБКА: в config.json не заполнены telegram.token и telegram.chat_id (или запусти с --dry-run).")

    sites = cfg.get("sites", [])
    if not sites:
        sys.exit("ОШИБКА: в config.json пустой список sites.")
    for s in sites:
        if not str(s.get("url", "")).startswith(("http://", "https://")):
            sys.exit(f"ОШИБКА: адрес сайта должен начинаться с http:// или https://, а тут: {s.get('url')}")
        s.setdefault("name", urlparse(s["url"]).hostname or s["url"])

    return {
        "token": token,
        "chat_id": chat_id,
        "sites": sites,
        "interval": max(10, int(cfg.get("interval_seconds", 60))),
        "timeout": max(1, int(cfg.get("timeout_seconds", 10))),
        "fail_threshold": max(1, int(cfg.get("fail_threshold", 2))),
        "remind_minutes": max(0, int(cfg.get("remind_every_minutes", 60))),
        "ssl_warn_days": max(0, int(cfg.get("ssl_warn_days", 14))),
    }


def load_state():
    if STATE_FILE.exists():
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, json.JSONDecodeError):
            pass
    return {}


def save_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


# ---------- проверки ----------


def check_site(site, cfg):
    """Возвращает {"ok": bool, "reason": str, "ms": int}."""
    timeout = cfg["timeout"]
    started = time.monotonic()
    try:
        r = requests.get(
            site["url"],
            timeout=timeout,
            headers={"User-Agent": USER_AGENT},
            stream=True,
            allow_redirects=True,
        )
    except requests.exceptions.Timeout:
        return {"ok": False, "reason": f"таймаут ({timeout} с)", "ms": None}
    except requests.exceptions.SSLError as e:
        return {"ok": False, "reason": f"ошибка SSL: {str(e)[:120]}", "ms": None}
    except requests.exceptions.ConnectionError:
        return {"ok": False, "reason": "не удалось подключиться", "ms": None}
    except requests.exceptions.RequestException as e:
        return {"ok": False, "reason": f"ошибка запроса: {str(e)[:120]}", "ms": None}

    try:
        ms = int((time.monotonic() - started) * 1000)
        expected = site.get("expected_status")
        if expected is not None:
            if r.status_code != int(expected):
                return {"ok": False, "reason": f"код {r.status_code} вместо {expected}", "ms": ms}
        elif r.status_code >= 400:
            return {"ok": False, "reason": f"HTTP {r.status_code}", "ms": ms}

        needle = site.get("contains")
        if needle:
            chunk = next(r.iter_content(1_000_000), b"")
            body = chunk.decode(r.encoding or "utf-8", errors="ignore")
            if needle not in body:
                return {"ok": False, "reason": f"в ответе нет текста «{needle}»", "ms": ms}
        return {"ok": True, "reason": "", "ms": ms}
    except requests.exceptions.RequestException as e:
        return {"ok": False, "reason": f"ошибка чтения ответа: {str(e)[:120]}", "ms": None}
    finally:
        r.close()


def days_from_cert(cert, now=None):
    """Сколько дней осталось у сертификата (по данным getpeercert)."""
    expires = ssl.cert_time_to_seconds(cert["notAfter"])
    return (expires - (now or time.time())) / 86400, expires


def ssl_days_left(url, timeout):
    """Дни до окончания сертификата или None, если проверить не вышло."""
    parsed = urlparse(url)
    host, port = parsed.hostname, parsed.port or 443
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((host, port), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as tls:
                return days_from_cert(tls.getpeercert())
    except (OSError, ssl.SSLError, KeyError, ValueError):
        return None


# ---------- уведомления ----------


def fmt_duration(seconds):
    seconds = int(seconds)
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    if d:
        return f"{d} д {h} ч"
    if h:
        return f"{h} ч {m} мин"
    if m:
        return f"{m} мин {s} сек"
    return f"{s} сек"


def make_notifier(cfg, dry_run):
    def notify(text):
        print("\n--- Уведомление ---\n" + text.replace("<b>", "").replace("</b>", "") + "\n-------------------")
        if dry_run:
            return True
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{cfg['token']}/sendMessage",
                data={
                    "chat_id": cfg["chat_id"],
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": "true",
                },
                timeout=15,
            )
            if not r.ok:
                print(f"[!] Telegram ответил ошибкой: {r.text}")
                return False
            return True
        except requests.exceptions.RequestException as e:
            print(f"[!] Не получилось отправить в Telegram: {e}")
            return False

    return notify


# ---------- основной цикл ----------


def run_cycle(cfg, state, notify):
    """Одна проверка всех сайтов. Возвращает список упавших сайтов."""
    sites = cfg["sites"]
    with ThreadPoolExecutor(max_workers=min(10, len(sites))) as pool:
        results = list(pool.map(lambda s: check_site(s, cfg), sites))

    now = time.time()
    failing = []
    stamp = datetime.now().strftime("%H:%M:%S")

    for site, res in zip(sites, results):
        url, name = site["url"], escape(site["name"])
        st = state.setdefault(
            url,
            {"fails": 0, "down_since": None, "is_down": False, "last_reminder": 0, "ssl_checked": 0, "ssl_warned": 0},
        )

        if res["ok"]:
            print(f"[{stamp}] OK    {site['name']}  {res['ms']} мс")
            if st["is_down"]:
                text = (
                    f"🟢 <b>{name}</b> снова работает\n{escape(url)}\n"
                    f"Простой: {fmt_duration(now - (st['down_since'] or now))}\n"
                    f"Ответ: {res['ms']} мс"
                )
                if notify(text):
                    st.update(is_down=False, fails=0, down_since=None)
            else:
                st.update(fails=0, down_since=None)

            if url.startswith("https://") and cfg["ssl_warn_days"] and now - st["ssl_checked"] >= 3600:
                st["ssl_checked"] = now
                info = ssl_days_left(url, cfg["timeout"])
                if info:
                    days, expires = info
                    if days <= cfg["ssl_warn_days"]:
                        if now - st["ssl_warned"] >= 86400:
                            date = datetime.fromtimestamp(expires).strftime("%d.%m.%Y")
                            text = (
                                f"⚠️ У <b>{name}</b> сертификат HTTPS истекает через {max(0, int(days))} дн "
                                f"({date})\n{escape(url)}"
                            )
                            if notify(text):
                                st["ssl_warned"] = now
                    else:
                        st["ssl_warned"] = 0
        else:
            failing.append(site["name"])
            print(f"[{stamp}] DOWN  {site['name']}  {res['reason']}")
            st["fails"] += 1
            if st["fails"] == 1 or st["down_since"] is None:
                st["down_since"] = now

            if not st["is_down"] and st["fails"] >= cfg["fail_threshold"]:
                text = (
                    f"🔴 <b>{name}</b> недоступен\n{escape(url)}\n"
                    f"Причина: {escape(res['reason'])}\n"
                    f"Проверок подряд с ошибкой: {st['fails']}"
                )
                if notify(text):
                    st.update(is_down=True, last_reminder=now)
            elif st["is_down"] and cfg["remind_minutes"] and now - st["last_reminder"] >= cfg["remind_minutes"] * 60:
                text = (
                    f"🔴 <b>{name}</b> всё ещё недоступен уже {fmt_duration(now - st['down_since'])}\n"
                    f"{escape(url)}\nПричина: {escape(res['reason'])}"
                )
                if notify(text):
                    st["last_reminder"] = now

    # забываем сайты, которых больше нет в конфиге
    for url in list(state):
        if url not in {s["url"] for s in sites}:
            del state[url]
    return failing


def main():
    parser = argparse.ArgumentParser(description="Следит за сайтами и пишет в Telegram, если они упали")
    parser.add_argument("--config", default=str(BASE / "config.json"), help="путь к config.json")
    parser.add_argument("--once", action="store_true", help="сделать одну проверку и выйти")
    parser.add_argument("--test", action="store_true", help="отправить тестовое сообщение в Telegram")
    parser.add_argument("--dry-run", action="store_true", help="не отправлять в Telegram, только печатать")
    args = parser.parse_args()

    cfg = load_config(args.config, need_telegram=not args.dry_run)
    notify = make_notifier(cfg, args.dry_run)

    if args.test:
        ok = notify(f"✅ uptime-monitor на связи. Слежу за сайтами: {len(cfg['sites'])}")
        sys.exit(0 if ok else 1)

    state = load_state()
    if args.once:
        failing = run_cycle(cfg, state, notify)
        save_state(state)
        sys.exit(1 if failing else 0)

    print(f"Слежу за {len(cfg['sites'])} сайтами, проверка каждые {cfg['interval']} сек. Ctrl+C чтобы остановить.")
    try:
        while True:
            run_cycle(cfg, state, notify)
            save_state(state)
            time.sleep(cfg["interval"])
    except KeyboardInterrupt:
        save_state(state)
        print("\nОстановлено")


if __name__ == "__main__":
    main()
