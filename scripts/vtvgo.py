"""Discover VTVgo channel names from the public page metadata."""

import re
from html.parser import HTMLParser
from unicodedata import normalize
from urllib.error import HTTPError
from urllib.request import Request, urlopen


CHANNEL_URL = re.compile(r"(?i:https://(?:www\.)?vtvgo\.vn)/channel/([1-9][0-9]*)/?")
LIVE_TITLE = re.compile(r"(.+?)\s+[–—-]\s+trực tiếp(?:\s*\|\s*vtvgo)?", re.IGNORECASE)
PAGE_PREFIX_LIMIT = 256 * 1024


def channel_url(channel_id: int) -> str:
    return f"https://vtvgo.vn/channel/{channel_id}"


def channel_id_from_url(url: str) -> int | None:
    match = CHANNEL_URL.fullmatch(url.strip())
    return int(match[1]) if match else None


def _live_name(title: str) -> str | None:
    match = LIVE_TITLE.fullmatch(normalize("NFC", " ".join(title.split())))
    if not match:
        return None
    name = match[1].strip()
    # Missing IDs echo their number as the name in otherwise valid live metadata.
    return name if any(character.isalpha() for character in name) else None


class _ChannelPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self._title_parts = None
        self.titles = set()
        self.og_titles = set()

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self._title_parts = []
        elif tag == "meta":
            attributes = dict(attrs)
            if (attributes.get("property") or "").lower() == "og:title":
                self.og_titles.add(attributes.get("content") or "")

    def handle_data(self, data):
        if self._title_parts is not None:
            self._title_parts.append(data)

    def handle_endtag(self, tag):
        if tag == "title" and self._title_parts is not None:
            self.titles.add("".join(self._title_parts))
            self._title_parts = None

    def name(self):
        names = {_live_name(title) for title in self.titles}
        if len(names) != 1 or None in names:
            return None
        if self.og_titles and {_live_name(title) for title in self.og_titles} != names:
            return None
        return next(iter(names))


def fetch_channel_name(channel_id: int) -> str | None:
    request = Request(channel_url(channel_id), headers={
        "Accept": "text/html",
        "Accept-Language": "vi-VN,vi;q=0.9",
        "User-Agent": "VTVgo-Channel-Catalog/1.0",
    })
    try:
        with urlopen(request, timeout=10) as response:
            if channel_id_from_url(response.geturl()) != channel_id:
                return None
            html = response.read(PAGE_PREFIX_LIMIT).decode("utf-8", errors="replace")
    except HTTPError as error:
        if error.code in (404, 410):
            return None
        raise
    page = _ChannelPage()
    page.feed(html)
    page.close()
    return page.name()
