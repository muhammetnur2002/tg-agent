"""Best-effort public timetable lookup with bounded, validated page reads."""
from __future__ import annotations

import asyncio
import base64
import binascii
import ipaddress
import os
import re
import socket
from datetime import date
from html.parser import HTMLParser
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx

MAX_PAGE = 700_000
MAX_PDF = 4_000_000
MAX_TEXT = 250_000
BRAVE = "https://search.brave.com/search"
SEARCH = "https://www.bing.com/search"
BLOCKS = {"br", "div", "h1", "h2", "h3", "li", "p", "section", "tr"}
HIDDEN = {"script", "style", "noscript", "template", "nav", "svg"}
OFFICIAL_DOMAINS = {
    "кфу": ("kpfu.ru", "edu.kpfu.ru"),
    "книту": ("kstu.ru", "www.kstu.ru"),
    "вшэ": ("hse.ru", "ruz.hse.ru"),
}


class TimetablePage(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.segments = []
        self.hidden = 0
        self.heading = False
        self.links = []
        self.all_links = []

    def handle_starttag(self, tag, attrs):
        if tag in HIDDEN:
            self.hidden += 1
        if self.hidden:
            return
        if tag in BLOCKS:
            self.segments.append("\n")
        if tag in ("h2", "h3"):
            self.heading = True
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.all_links.append(href)
                if self.heading:
                    self.links.append(href)

    def handle_endtag(self, tag):
        if tag in HIDDEN:
            self.hidden = max(0, self.hidden - 1)
        if not self.hidden and tag in ("h2", "h3"):
            self.heading = False

    def handle_data(self, value):
        if not self.hidden:
            clean = " ".join(value.split())
            if clean:
                self.segments.append(clean)

    def text(self):
        return " ".join(self.segments)


def public_hostname(url: str) -> str:
    parts = urlsplit(url)
    host = parts.hostname or ""
    if (
        parts.scheme != "https" or parts.port not in (None, 443)
        or parts.username is not None or parts.password is not None
        or not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]{1,62}", host, re.I)
        or host.endswith((".local", ".internal", ".localhost", ".test", ".invalid"))
    ):
        raise ValueError("Ожидается публичная HTTPS-ссылка.")
    return host


def group_pattern(group: str):
    pattern = r"\s*[-–—]\s*".join(re.escape(piece.strip()) for piece in re.split(r"[-–—]", group))
    return re.compile(r"(?<!\w)" + pattern + r"(?!\w)", re.I)


def group_in_text(group: str, text: str) -> bool:
    return bool(group_pattern(group).search(text))


def timetable_excerpt(group: str, text: str) -> str:
    matches = list(group_pattern(group).finditer(text))
    if not matches:
        raise ValueError("Код группы не найден в источнике.")
    # Keep headings and the surrounding lesson rows even if the group is far below the fold.
    if len(text) <= 18000:
        return text
    parts = [text[:3000]]
    previous_end = 3000
    for match in matches:
        start = max(previous_end, match.start() - 1500)
        end = min(len(text), match.end() + 5500)
        if start >= end:
            continue
        parts.append(text[start:end])
        previous_end = end
        if sum(map(len, parts)) >= 17500:
            break
    return "\n…\n".join(parts)[:18000]


async def extract_pdf(data: bytes) -> str:
    try:
        process = await asyncio.create_subprocess_exec(
            "pdftotext", "-layout", "-f", "1", "-l", "25", "-", "-",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except FileNotFoundError as exc:
        raise ValueError("PDF в этой среде недоступен. Пришлите скриншот.") from exc
    try:
        text, _ = await asyncio.wait_for(process.communicate(data), timeout=12)
    except (TimeoutError, asyncio.CancelledError):
        if process.returncode is None:
            process.kill()
            await process.wait()
        raise
    if process.returncode or not text.strip():
        raise ValueError("В PDF нет читаемого текста. Пришлите скриншот.")
    return text.decode(errors="replace")[:MAX_TEXT]


def date_in_text(day: date, text: str) -> bool:
    formats = (day.isoformat(), day.strftime("%d.%m.%Y"),
               f"{day.day}.{day.month}.{day.year}", day.strftime("%d/%m/%Y"))
    return any(re.search(r"(?<!\d)" + re.escape(value) + r"(?!\d)", text) for value in formats)


def provider_links(html: str, allowed: tuple[str, ...], *, provider=SEARCH):
    page = TimetablePage()
    page.feed(html)
    for href in page.links if provider == SEARCH else page.all_links:
        parts = urlsplit(urljoin(provider, href))
        if parts.hostname == "www.bing.com":
            coded = parse_qs(parts.query).get("u", [""])[0]
            if not coded.startswith("a1"):
                continue
            try:
                href = base64.urlsafe_b64decode(coded[2:] + "===").decode()
            except (binascii.Error, UnicodeError):
                continue
        try:
            host = public_hostname(href)
        except ValueError:
            continue
        if host in {"www.bing.com", "search.brave.com", "brave.com"} or (
            allowed and not any(host == item or host.endswith("." + item) for item in allowed)
        ):
            continue
        yield href


async def resolve_public(host: str, proxy_configured: bool) -> list[str]:
    try:
        records = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM), 3
        )
        addresses = list(dict.fromkeys(record[4][0] for record in records))
    except (OSError, TimeoutError):
        if not proxy_configured:
            raise
        # A managed HTTP proxy can resolve public names even if the shell cannot.
        async with httpx.AsyncClient(timeout=6) as client:
            response = await client.get("https://dns.google/resolve", params={"name": host, "type": "A"})
            response.raise_for_status()
        addresses = [row["data"] for row in response.json().get("Answer", []) if row.get("type") == 1]
    if not addresses or any(not ipaddress.ip_address(ip).is_global for ip in addresses):
        raise ValueError("Расписание должно находиться на публичном сайте.")
    return addresses


async def fetch_timetable(url: str) -> tuple[str, str]:
    proxy_configured = bool(os.getenv("HTTPS_PROXY") or os.getenv("https_proxy"))
    for _ in range(3):
        host = public_hostname(url)
        addresses = await resolve_public(host, proxy_configured)
        # Pin direct connections and preserve hostname policy when using a configured proxy.
        ip = next((item for item in addresses if ":" not in item), addresses[0])
        ip_authority = f"[{ip}]" if ":" in ip else ip
        parts = urlsplit(url)
        destination = url if proxy_configured else parts._replace(netloc=ip_authority).geturl()
        async with httpx.AsyncClient(timeout=8, follow_redirects=False) as client:
            async with client.stream("GET", destination, headers={"Host": host},
                                     extensions={"sni_hostname": host}) as response:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location:
                        raise ValueError("Сайт расписания не указал адрес перенаправления.")
                    url = urljoin(url, location)
                    continue
                response.raise_for_status()
                content_type = response.headers.get("content-type", "")
                is_pdf = "application/pdf" in content_type or parts.path.lower().endswith(".pdf")
                if not is_pdf and "html" not in content_type and "text/plain" not in content_type:
                    raise ValueError("Источник должен содержать доступный текст или PDF.")
                limit = MAX_PDF if is_pdf else MAX_PAGE
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > limit:
                        raise ValueError("Страница расписания слишком большая.")
                if is_pdf:
                    return url, await extract_pdf(bytes(data))
                html = data.decode(response.encoding or "utf-8", errors="replace")
                page = TimetablePage()
                page.feed(html)
                return url, page.text()[:MAX_TEXT]
    raise ValueError("Сайт расписания возвращает слишком много перенаправлений.")


async def search_timetable(profile: dict):
    university = profile["university"]
    sites = next((hosts for alias, hosts in OFFICIAL_DOMAINS.items()
                  if re.search(r"(?<!\w)" + alias + r"(?!\w)", university.casefold())), ())
    query = f'{university} расписание {profile.get("program", "")} {profile["name"]} {profile.get("course", "")} курс'
    if sites:
        query += " site:" + sites[0]
    async def links(provider):
        try:
            async with httpx.AsyncClient(timeout=8, follow_redirects=False) as client:
                result = await client.get(provider, params={"q": query})
                result.raise_for_status()
            return list(provider_links(result.text[:MAX_PAGE], sites, provider=provider))
        except (httpx.HTTPError, ValueError):
            return []

    found = await asyncio.gather(links(SEARCH), links(BRAVE))
    candidates = list(dict.fromkeys(url for page in found for url in page))[:6]
    if "книту" in university.casefold():
        candidates.append("https://www.kstu.ru/www_BFgrid.jsp")

    async def inspect(candidate):
        try:
            link, text = await asyncio.wait_for(fetch_timetable(candidate), timeout=16)
            host = public_hostname(link)
            if sites and not any(host == item or host.endswith("." + item) for item in sites):
                return None
            if not group_in_text(profile["name"], text):
                return None
            dates_match = all(date_in_text(date.fromisoformat(profile[key]), text)
                              for key in ("start", "end"))
            return link, timetable_excerpt(profile["name"], text), dates_match
        except (httpx.HTTPError, OSError, ValueError, TimeoutError):
            return None

    matches = [item for item in await asyncio.gather(*(inspect(url) for url in dict.fromkeys(candidates)))
               if item is not None]
    return next((item for item in matches if item[2]), matches[0] if matches else None)
