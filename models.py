"""Какие модели сейчас доступны твоему ключу:  python models.py

Провайдеры регулярно выводят модели из обращения и добавляют новые, поэтому
список берётся не из документации, а прямо у сервиса — по твоему ключу.

Можно указать другого провайдера:  python models.py openrouter
"""
from __future__ import annotations

import sys

from config import cfg
from core.llm import fetch_models, text_models


def main() -> int:
    provider = (sys.argv[1] if len(sys.argv) > 1 else cfg.llm_provider).lower()
    key = cfg.key_for(provider)
    if not key:
        print(f"Для провайдера {provider} в .env нет ключа.")
        return 1

    print(f"Спрашиваю у {provider}, какие модели доступны твоему ключу…\n")
    try:
        models = fetch_models(provider, key, cfg.llm_base_url)
    except Exception as exc:  # noqa: BLE001
        print(f"Не получилось: {exc}")
        print("Проверь ключ и связь (для зарубежных сервисов нужен VPN).")
        return 1

    usable = text_models(models)
    if not usable:
        print("Сервис не вернул ни одной текстовой модели.")
        return 1

    print(f"Доступно моделей для текста: {len(usable)}\n")
    for m in usable:
        print("   " + m)

    good_ru = [m for m in usable if any(k in m.lower() for k in
               ("qwen", "kimi", "gpt-oss", "gemma", "mistral", "deepseek", "glm"))]
    if good_ru:
        print("\nЛучше других пишут по-русски (проверь через dryrun.py):")
        for m in good_ru[:6]:
            print("   " + m)
        print("   Модели Llama на русском заметно слабее — берут их в последнюю очередь.")

    print("\nЧто с этим делать:")
    print("  • для MODEL_WRITER выбери самую крупную модель — она пишет посты;")
    print("    обычно в названии есть 70b, 120b, 405b, maverick, large или versatile;")
    print("  • для MODEL_SELECTOR — самую быструю и мелкую, она только отбирает новости;")
    print("    обычно 8b, mini, instant, flash, nano, scout.")
    print("\nВпиши их в .env:")
    print(f"  MODEL_WRITER={usable[0]}")
    print(f"  MODEL_SELECTOR={usable[0]}")
    print("\nПотом проверь:  python check_setup.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
