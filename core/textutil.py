"""Подготовка текста к отправке в Telegram.

Модель пишет обычным Markdown, а Telegram-Markdown ломается на любом лишнем
символе. Поэтому конвертируем в HTML и экранируем всё остальное — так надёжнее.
"""
from __future__ import annotations

import html
import re

MAX_TEXT = 4096
MAX_CAPTION = 1024


def md_to_html(text: str) -> str:
    placeholders: list[str] = []

    def stash(value: str) -> str:
        placeholders.append(value)
        return f"\x00{len(placeholders) - 1}\x00"

    # 1. Убираем markdown-заголовки — Telegram их не понимает
    text = re.sub(r"^#{1,6}\s*", "", text, flags=re.M)

    # 2. Прячем ссылки и код до экранирования
    text = re.sub(
        r"\[([^\]]+)\]\((https?://[^\s)]+)\)",
        lambda m: stash(f'<a href="{html.escape(m.group(2), quote=True)}">'
                        f'{html.escape(m.group(1))}</a>'),
        text,
    )
    text = re.sub(r"`([^`\n]+)`", lambda m: stash(f"<code>{html.escape(m.group(1))}</code>"), text)

    # 3. Экранируем всё остальное
    text = html.escape(text, quote=False)

    # 4. Возвращаем разметку
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text, flags=re.S)
    text = re.sub(r"(?<![\w*])\*(?!\s)([^*\n]+?)(?<!\s)\*(?![\w*])", r"<i>\1</i>", text)
    text = re.sub(r"(?<![\w_])_(?!\s)([^_\n]+?)(?<!\s)_(?![\w_])", r"<i>\1</i>", text)

    # 5. Ставим на место ссылки и код
    for i, value in enumerate(placeholders):
        text = text.replace(f"\x00{i}\x00", value)

    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text


def clean_draft(text: str, max_chars: int) -> str:
    """Чистим типовой мусор моделей и режем по границе предложения."""
    text = text.strip()
    text = re.sub(r"^(Вот|Держи|Готово)[^\n]{0,40}:\s*\n+", "", text, flags=re.I)
    text = text.strip().strip('"').strip()
    text = re.sub(r"^#{1,6}\s*", "", text, flags=re.M)
    text = re.sub(r"\n{3,}", "\n\n", text)

    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    for sep in ("\n\n", ". ", "! ", "? ", "\n"):
        idx = cut.rfind(sep)
        if idx > max_chars * 0.6:
            return cut[: idx + len(sep)].strip()
    return cut.rstrip() + "…"


def fits_caption(text_html: str) -> bool:
    return len(text_html) <= MAX_CAPTION


def looks_broken(text: str, language: str = "ru") -> str:
    """Проверяет, не выдала ли модель бессвязный текст.

    Слабые модели на русском «разваливаются»: получается набор слов, обрывки,
    латиница вперемешку с кириллицей. Такой черновик лучше поймать до модерации.
    Возвращает причину или пустую строку, если текст в порядке.
    """
    body = re.sub(r"https?://\S+|#\w+|<[^>]+>", " ", text)
    letters = [c for c in body if c.isalpha()]
    if len(letters) < 80:
        return "текст слишком короткий"

    if language == "ru":
        cyrillic = sum(1 for c in letters if "а" <= c.lower() <= "я" or c.lower() == "ё")
        share = cyrillic / len(letters)
        if share < 0.75:
            return f"мало русского текста ({share:.0%} кириллицы)"

    words = [w for w in re.findall(r"[^\W\d_]+", body, re.UNICODE) if len(w) > 1]
    if len(words) < 25:
        return "слишком мало слов"

    lowered = [w.lower() for w in words]
    top = max(set(lowered), key=lowered.count)
    if lowered.count(top) / len(words) > 0.12:
        return f"слово «{top}» повторяется {lowered.count(top)} раз"

    # Главный признак развала: слова, которых не бывает в языке.
    # Ловим три вещи, каждая из которых почти не встречается в нормальном тексте.
    garbage = [w for w in words if _is_garbage(w)]
    if len(garbage) >= 2 or len(garbage) / len(words) > 0.04:
        return "похоже на бессвязный текст: " + ", ".join(f"«{w}»" for w in garbage[:4])

    return ""


CONSONANTS = "бвгджзйклмнпрстфхцчшщ"


def _is_garbage(word: str) -> bool:
    """Слово выглядит как мусор, который выдаёт сломавшаяся модель."""
    if len(word) < 4:
        return False

    # ПИэЧВм — заглавные в середине слова (аббревиатуры целиком заглавными — норма)
    if not word.isupper() and any(c.isupper() for c in word[1:]):
        return True

    # смесь кириллицы и латиницы внутри одного слова
    has_cyr = any("а" <= c.lower() <= "я" or c.lower() == "ё" for c in word)
    has_lat = any("a" <= c.lower() <= "z" for c in word)
    if has_cyr and has_lat:
        return True

    # Яккншн — пять согласных подряд, в русском такого не бывает
    run = 0
    for char in word.lower():
        run = run + 1 if char in CONSONANTS else 0
        if run >= 5:
            return True

    return False


def preview(text: str, limit: int = 120) -> str:
    flat = re.sub(r"\s+", " ", text).strip()
    return flat[:limit] + ("…" if len(flat) > limit else "")
