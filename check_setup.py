"""Проверка настроек до первого запуска:  python check_setup.py

Ничего не публикует. Спрашивает у Telegram, кто такой бот, существует ли канал,
и есть ли у бота право там писать. При ошибке подсказывает, что именно поправить.

Чтобы дополнительно отправить тестовое сообщение себе в личку и в канал:
    python check_setup.py --send
"""

from __future__ import annotations

import asyncio
import re
import socket
import sys

import httpx

from config import cfg

API = "https://api.telegram.org/bot{token}/{method}"
TOKEN_RE = re.compile(r"^\d{5,16}:[A-Za-z0-9_-]{30,}$")
OK, BAD, WARN = "  OK  ", "[ОШИБКА]", "[ВНИМАНИЕ]"


def call(method: str, **params) -> tuple[bool, dict]:
    try:
        r = httpx.get(
            API.format(token=cfg.bot_token, method=method),
            params=params,
            timeout=20,
            proxy=cfg.proxy_url or None,
        )
        data = r.json()
    except Exception as exc:  # noqa: BLE001
        return False, {"description": f"нет связи с Telegram: {exc}"}
    return bool(data.get("ok")), data.get("result") or data


def candidates(raw: str) -> list[str]:
    """Возможные написания chat_id: как есть и в правильном формате -100…"""
    raw = raw.strip()
    out = [raw]
    if raw.startswith("@") or raw.startswith("-100"):
        return out
    digits = raw.lstrip("-")
    if digits.isdigit():
        out.append("-100" + digits)
    return out


def port_open(host: str, port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# Порты, на которых обычно висит локальный прокси популярных VPN-клиентов
KNOWN_PROXY_PORTS = [
    (1080, "стандартный SOCKS"),
    (10808, "v2rayN / Nekoray, SOCKS"),
    (10809, "v2rayN / Nekoray, HTTP"),
    (2080, "Hiddify"),
    (7890, "Clash"),
    (8080, "HTTP-прокси"),
]


def check_proxy_setting() -> list[str]:
    """Разбираемся с PROXY_URL до того, как лезть в Telegram."""
    problems: list[str] = []
    print("\n0) Сеть")

    if not cfg.proxy_url:
        print(f"{OK} PROXY_URL пуст — идём напрямую (или через системный VPN)")
        return problems

    print(f"       PROXY_URL = {cfg.proxy_url}")

    if cfg.proxy_url.startswith(("socks4", "socks5")):
        try:
            import socksio  # noqa: F401

            print(f"{OK} пакет для SOCKS установлен")
        except ImportError:
            print(f"{BAD} для SOCKS нужен пакет, которого нет")
            print('     pip install "httpx[socks]" aiohttp-socks')
            print("     …или просто очисти строку PROXY_URL в .env — см. ниже.")
            problems.append("установи пакеты для SOCKS или очисти PROXY_URL")

    # прокси-сервер должен реально слушать порт
    try:
        without_scheme = cfg.proxy_url.split("://", 1)[-1].split("@")[-1]
        host, _, port_s = without_scheme.partition(":")
        port = int(port_s.split("/")[0])
    except (ValueError, IndexError):
        print(f"{BAD} не разобрал адрес прокси")
        return problems + ["проверь формат PROXY_URL"]

    if port_open(host, port):
        print(f"{OK} прокси отвечает на {host}:{port}")
    else:
        print(f"{BAD} на {host}:{port} никто не слушает — прокси не запущен")
        print("     Эта строка в .env — просто образец адреса, а не готовый прокси.")
        print("     Прокси должен работать у тебя на компьютере (VPN-клиент,")
        print("     который отдаёт локальный порт) или на сервере.")
        problems.append("очисти PROXY_URL или укажи адрес работающего прокси")

        found = [
            (p, name) for p, name in KNOWN_PROXY_PORTS if port_open("127.0.0.1", p)
        ]
        if found:
            print("\n     Но кое-что на твоём компьютере всё-таки слушает:")
            for p, name in found:
                scheme = "http" if "HTTP" in name else "socks5"
                print(f"       • порт {p} ({name}) → попробуй {scheme}://127.0.0.1:{p}")
        else:
            print("\n     Локальных прокси на обычных портах не нашёл.")
            print(
                "     Самый простой путь: очисти PROXY_URL и включи VPN на весь компьютер."
            )

    return problems


def suggest_models(provider: str, key: str) -> None:
    """Спрашиваем у провайдера актуальный список и подсказываем, что вписать."""
    from core.llm import fetch_models, text_models

    try:
        models = text_models(fetch_models(provider, key, cfg.llm_base_url))
    except Exception as exc:  # noqa: BLE001
        print(f"     Список моделей получить не удалось: {str(exc)[:120]}")
        return
    if not models:
        return

    big = (
        "405b",
        "120b",
        "70b",
        "72b",
        "maverick",
        "large",
        "versatile",
        "opus",
        "sonnet",
    )
    small = ("8b", "9b", "instant", "mini", "nano", "flash", "scout", "haiku", "lite")
    writer = next((m for m in models if any(k in m.lower() for k in big)), models[0])
    selector = next((m for m in models if any(k in m.lower() for k in small)), writer)

    print(
        f"\n     Сейчас у {provider} доступно {len(models)} текстовых моделей. Впиши в .env:"
    )
    print(f"       MODEL_WRITER={writer}")
    print(f"       MODEL_SELECTOR={selector}")
    print("     Весь список:  python models.py")


def check_model() -> list[str]:
    """Крошечный запрос к модели: ловит неверный ключ, чужой ID и пустой баланс."""
    print("\n7) Модель")
    from core.llm import build_llm

    pairs = [("пишет посты", cfg.llm_provider, cfg.llm_key, cfg.model_writer)]
    if cfg.selector_provider:
        pairs.append(
            (
                "отбирает новости",
                cfg.selector_provider,
                cfg.key_for(cfg.selector_provider),
                cfg.model_selector,
            )
        )

    problems: list[str] = []
    for role, provider, key, model in pairs:
        print(f"       {role}: {provider} / {model}")
        try:
            llm = build_llm(provider, key, base_url=cfg.llm_base_url)
            answer = asyncio.run(
                llm.complete(
                    model,
                    "Отвечай одним словом.",
                    "Скажи: готово",
                    max_tokens=20,
                    retries=1,
                )
            )
            print(f"{OK} модель ответила: {answer[:40]}")
        except SystemExit as exc:
            print(f"{BAD} {exc}")
            problems.append("заполни ключ модели")
        except Exception as exc:  # noqa: BLE001
            text = str(exc)
            print(f"{BAD} {text[:220]}")
            low = text.lower()
            if "404" in text or "not found" in low or "does not exist" in low:
                print(
                    f"     У {provider} нет модели «{model}» — её переименовали или убрали."
                )
                suggest_models(provider, key)
            problems.append("проверь модель и ключ")
    return problems


def main() -> int:
    problems: list[str] = check_proxy_setting()

    print("\n1) Переменные в .env")
    for name, value in (
        ("BOT_TOKEN", cfg.bot_token),
        ("CHANNEL_ID", cfg.channel_id),
        ("ADMIN_ID", str(cfg.admin_id or "")),
        ("ключ модели", cfg.llm_key),
    ):
        if value:
            shown = value if name == "CHANNEL_ID" else value[:6] + "…"
            print(f"{OK} {name:<14} {shown}")
        else:
            print(f"{BAD} {name:<14} пусто")
            problems.append(f"заполни {name}")

    if not cfg.bot_token:
        print("\nБез BOT_TOKEN проверять нечего.")
        return 1

    # формат токена: <цифры>:<35+ символов>. Ловим обрезку, кавычки, пробелы
    raw = cfg.bot_token
    if not TOKEN_RE.match(raw):
        print(f"{WARN} Токен выглядит необычно (длина {len(raw)}, ожидается ~46)")
        if raw != raw.strip() or " " in raw:
            print("     Внутри есть пробелы — убери их.")
        if raw[0] in "\"'" or raw[-1] in "\"'":
            print("     Токен взят в кавычки — в .env кавычки не нужны.")
        if ":" not in raw:
            print("     Нет двоеточия — значит скопирована только часть токена.")
        print(
            "     Правильный вид:  BOT_TOKEN=8907482104:AAH...  (одной строкой, целиком)"
        )

    print("\n2) Бот")
    ok, me = call("getMe")
    if not ok:
        reason = str(me.get("description"))
        print(f"{BAD} {reason}")
        if "нет связи" in reason or "timed out" in reason.lower():
            print("     До api.telegram.org не достучаться — это сеть, а не токен.")
            print("     Что делать:")
            print("     • включи VPN и запусти проверку снова;")
            print(
                "     • или пропиши прокси в .env:  PROXY_URL=socks5://127.0.0.1:1080"
            )
            print(
                '       (для socks нужен пакет: pip install "httpx[socks]" aiohttp-socks)'
            )
            print(
                "     • или разверни агента на зарубежном VPS — там связь есть всегда."
            )
        elif "unauthorized" in reason.lower():
            print(
                "     Telegram на связи, но этот токен не признаёт. Обычно это значит:"
            )
            print(
                "     • ты делал /revoke — старый токен умер, а новый ещё не вписан в .env;"
            )
            print("     • токен скопирован не целиком (он длинный, ~46 символов);")
            print("     • токен от другого бота, которого уже удалили.")
            print("\n     Как взять действующий токен:")
            print(
                "     @BotFather → /mybots → выбери бота → API Token → скопируй целиком."
            )
            print(
                "     Вставь в .env одной строкой, без кавычек и пробелов, и запусти снова."
            )
        else:
            print(
                "     Токен неверный или отозван. Возьми новый у @BotFather (/token или /revoke)."
            )
        return 1
    print(f"{OK} @{me.get('username')} — {me.get('first_name')} (id {me.get('id')})")

    print("\n3) Канал")
    working_id = None
    for cand in candidates(cfg.channel_id):
        ok, chat = call("getChat", chat_id=cand)
        if ok:
            working_id = cand
            title = chat.get("title") or chat.get("username")
            print(f"{OK} {cand} — «{title}», тип: {chat.get('type')}")
            break
        print(f"{BAD} {cand} — {chat.get('description')}")

    if not working_id:
        print("     Что проверить:")
        print(
            "     • у приватного канала ID начинается с -100 (например -1003331684031);"
        )
        print("     • у публичного можно писать просто @имя_канала;")
        print("     • бот должен быть добавлен в канал администратором — без этого")
        print("       Telegram отвечает «chat not found», даже если ID верный.")
        problems.append("поправь CHANNEL_ID")
    elif working_id != cfg.channel_id:
        print(f"{WARN} В .env стоит {cfg.channel_id}, а работает {working_id}")
        print(f"     Впиши в .env:  CHANNEL_ID={working_id}")
        problems.append("обнови CHANNEL_ID в .env")

    if working_id:
        print("\n4) Права бота в канале")
        ok, member = call("getChatMember", chat_id=working_id, user_id=me.get("id"))
        if not ok:
            print(f"{BAD} не удалось проверить: {member.get('description')}")
            problems.append("проверь права бота")
        else:
            status = member.get("status")
            can_post = member.get("can_post_messages")
            if status == "administrator" and can_post:
                print(f"{OK} администратор, публиковать может")
            elif status == "administrator":
                print(f"{BAD} администратор, но без права «Публикация сообщений»")
                print(
                    "     Канал → Управление → Администраторы → бот → включи публикацию."
                )
                problems.append("включи боту право публиковать")
            else:
                print(f"{BAD} бот в канале как «{status}», нужен администратор")
                problems.append("сделай бота администратором канала")

    print("\n5) Твой ID")
    if cfg.admin_id:
        ok, chat = call("getChat", chat_id=cfg.admin_id)
        if ok:
            name = chat.get("username") or chat.get("first_name")
            print(f"{OK} {cfg.admin_id} — {name}")
        else:
            print(f"{WARN} Telegram пока не знает этот чат: {chat.get('description')}")
            print("     Это нормально, если ты ещё ни разу не писал боту. Открой его")
            print("     в Telegram и нажми «Начать», потом запусти проверку снова.")

    if "--send" in sys.argv and working_id:
        print("\n6) Тестовые сообщения")
        for target, label in ((cfg.admin_id, "тебе в личку"), (working_id, "в канал")):
            ok, res = call(
                "sendMessage",
                chat_id=target,
                text="Проверка связи. Агент настроен верно.",
            )
            print(
                f"{OK if ok else BAD} {label}"
                + ("" if ok else f" — {res.get('description')}")
            )

    problems += check_model()

    print("\n" + "─" * 56)
    if problems:
        print("Осталось поправить:")
        for p in problems:
            print(f"  • {p}")
        return 1
    print("Всё в порядке. Можно запускать:  python main.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
