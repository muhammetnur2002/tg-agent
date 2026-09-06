"""Проверка перед git push: нет ли ключей в файлах, которые уйдут в репозиторий.

Запуск:  python check_secrets.py

GitHub блокирует push, если находит в коммите настоящий ключ. Этот скрипт
находит то же самое заранее — до того, как ключ попадёт в историю.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

# как выглядят настоящие ключи разных сервисов
PATTERNS = {
    "Telegram Bot Token": re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{35}\b"),
    "Groq API Key": re.compile(r"\bgsk_[A-Za-z0-9]{40,}\b"),
    "Anthropic API Key": re.compile(r"\bsk-ant-[A-Za-z0-9_-]{30,}\b"),
    "OpenRouter API Key": re.compile(r"\bsk-or-v1-[A-Za-z0-9]{40,}\b"),
    "OpenAI API Key": re.compile(r"\bsk-proj-[A-Za-z0-9_-]{30,}\b"),
    "Yandex API Key": re.compile(r"\bAQVN[A-Za-z0-9_-]{30,}\b"),
    "GigaChat Auth Key": re.compile(r"\b[A-Za-z0-9+/]{60,}={0,2}\b"),
}

SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", "node_modules"}
SKIP_SUFFIX = {".db", ".log", ".png", ".jpg", ".mp4", ".gif", ".zip", ".svg"}


def tracked_files() -> list[Path] | None:
    """Файлы, которые git реально отправит. None — если это не git-репозиторий."""
    try:
        out = subprocess.run(
            ["git", "ls-files"], capture_output=True, text=True, timeout=20, check=True
        )
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired):
        return None
    return [Path(line) for line in out.stdout.splitlines() if line.strip()]


def all_files() -> list[Path]:
    result = []
    for path in Path(".").rglob("*"):
        if path.is_file() and not any(part in SKIP_DIRS for part in path.parts):
            result.append(path)
    return result


def scan(paths: list[Path]) -> list[tuple[Path, int, str, str]]:
    findings = []
    for path in paths:
        if path.suffix.lower() in SKIP_SUFFIX or not path.exists():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for num, line in enumerate(text.splitlines(), 1):
            # строки-образцы вида gsk_... или sk-ant-... не считаем
            if "..." in line or line.strip().startswith("#"):
                continue
            for name, pattern in PATTERNS.items():
                match = pattern.search(line)
                if match:
                    findings.append((path, num, name, match.group()[:14] + "…"))
    return findings


def main() -> int:
    tracked = tracked_files()
    if tracked is None:
        print("Это не git-репозиторий — проверяю все файлы в папке.\n")
        paths, where = all_files(), "в папке"
    else:
        print(f"Проверяю {len(tracked)} файлов, которые git отправит в репозиторий.\n")
        paths, where = tracked, "под контролем git"

    findings = scan(paths)
    if not findings:
        print(f"Ключей {where} не нашёл. Можно пушить.")
        return 0

    print("НАЙДЕНЫ КЛЮЧИ — так пушить нельзя:\n")
    for path, num, name, sample in findings:
        print(f"  {path}:{num}  {name}  {sample}")

    print("\nЧто сделать:")
    print("  1. Убери ключ из файла (в .env.example должны быть только образцы).")
    print("  2. Если файл с ключом уже в git — вынь его:  git rm --cached <файл>")
    print("  3. Убедись, что он в .gitignore.")
    print("  4. Ключ, который побывал в коммите, считай скомпрометированным —")
    print("     отзови его у провайдера и создай новый.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
