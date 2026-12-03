"""Update the TV360 channel catalog from public channel pages."""

import argparse
import csv
import re
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from html.parser import HTMLParser
from pathlib import Path
from unicodedata import normalize
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urljoin, urlsplit
from urllib.request import Request, urlopen


CATALOG = Path(__file__).resolve().parents[1] / "idkey.tsv"
HEADER = ["name", "url360", "urlvtv", "urllocal", "urlhash"]
LEGACY_HEADERS = (["id", *HEADER], ["id", "name", "url"], ["name", "id", "url"])
TV360_URL = re.compile(r"https://tv360\.vn/tv/([1-9][0-9]*)\?ch=\1")
LAST_ID = 512
PAGE_PREFIX_LIMIT = 256 * 1024
REQUEST_INTERVAL = 1


@dataclass(frozen=True)
class Channel:
    name: str
    url360: str
    urlvtv: str = ""
    urllocal: str = ""
    urlhash: str = ""


def channel_url(channel_id):
    return f"https://tv360.vn/tv/{channel_id}?ch={channel_id}"


def channel_id_from_url(url):
    match = TV360_URL.fullmatch(url.strip())
    return int(match[1]) if match else None


def channel_order(channel):
    channel_id = channel_id_from_url(channel.url360)
    return channel_id is None, channel_id or 0


def channel_link(page, href):
    if not href:
        return None, {}
    try:
        link = urlsplit(urljoin(page, href))
    except ValueError:
        return None, {}
    path = link.path.rstrip("/")
    if (link.scheme == "https" and link.netloc in {"tv360.vn", "www.tv360.vn"}
            and path.startswith("/tv/") and path.count("/") == 2 and len(path) > 4):
        return path, parse_qs(link.query, keep_blank_values=True)
    return None, {}


class ChannelPage(HTMLParser):
    def __init__(self, channel_id):
        super().__init__()
        self.channel_id = str(channel_id)
        self.url = channel_url(channel_id)
        self.canonical = None
        self.og_path = None
        self.labels = {}

    def handle_starttag(self, tag, attrs):
        attrs = {key: value or "" for key, value in attrs}
        if tag == "link" and "canonical" in attrs.get("rel", "").lower().split():
            self.canonical, _ = channel_link(self.url, attrs.get("href", ""))
        elif tag == "meta" and attrs.get("property") == "og:url":
            self.og_path, _ = channel_link(self.url, attrs.get("content", ""))
        elif tag == "a" and attrs.get("aria-label") and attrs.get("href"):
            path, query = channel_link(self.url, attrs["href"])
            if path and query.get("ch") == [self.channel_id] and query.get("c", ["0"]) == ["0"]:
                name = normalize("NFC", " ".join(attrs["aria-label"].split()))
                if name:
                    self.labels.setdefault(path, set()).add(name)

    def name(self):
        # Invalid IDs can serve another channel's page with HTTP 200.
        if self.canonical and self.og_path and self.canonical != self.og_path:
            return None
        matches = self.labels.get(self.canonical or self.og_path, set())
        return next(iter(matches)) if len(matches) == 1 else None


def fetch_channel_name(channel_id):
    request = Request(channel_url(channel_id), headers={
        "Accept": "text/html",
        "Accept-Language": "vi-VN,vi;q=0.9",
        "User-Agent": "TV360-Channel-Catalog/1.0",
    })
    try:
        with urlopen(request, timeout=10) as response:
            if not channel_link(channel_url(channel_id), response.geturl())[0]:
                return None
            html = response.read(PAGE_PREFIX_LIMIT).decode("utf-8", errors="replace")
    except HTTPError as error:
        if error.code in (404, 410):
            return None
        raise
    page = ChannelPage(channel_id)
    page.feed(html)
    page.close()
    return page.name()


def read_catalog(path):
    with path.open(encoding="utf-8-sig", newline="") as source:
        rows = csv.reader(source, delimiter="\t", strict=True)
        header = next(rows, None)
        if header != HEADER and header not in LEGACY_HEADERS:
            raise ValueError("idkey.tsv requires these columns in order " + ", ".join(HEADER) + ".")
        channels = []
        legacy_ids = set()
        for row in rows:
            if not any(cell.strip() for cell in row):
                continue
            if len(row) != len(header):
                raise ValueError(f"Invalid idkey.tsv row {rows.line_num}.")
            values = dict(zip(header, row))
            name = values["name"]
            if not name.strip():
                raise ValueError(f"Missing name in idkey.tsv row {rows.line_num}.")
            url360 = values.get("url360", values.get("url", ""))
            if "id" in values:
                legacy_id = values["id"]
                if not re.fullmatch(r"[1-9][0-9]*", legacy_id) or legacy_id in legacy_ids:
                    raise ValueError(f"Invalid or duplicate ID in idkey.tsv row {rows.line_num}.")
                url_id = channel_id_from_url(url360)
                if url_id is not None and url_id != int(legacy_id):
                    raise ValueError(f"URL and ID disagree in idkey.tsv row {rows.line_num}.")
                legacy_ids.add(legacy_id)
            channels.append(Channel(
                name,
                url360,
                values.get("urlvtv", ""),
                values.get("urllocal", ""),
                values.get("urlhash", ""),
            ))
    needs_reformat = header != HEADER or channels != sorted(channels, key=channel_order)
    return channels, needs_reformat


def scan_channels(first_id, last_id):
    found = {}
    failed = 0
    consecutive_errors = 0
    for channel_id in range(first_id, last_id + 1):
        if channel_id > first_id:
            time.sleep(REQUEST_INTERVAL)
        try:
            name = fetch_channel_name(channel_id)
        except (URLError, OSError) as error:
            failed += 1
            consecutive_errors += 1
            if isinstance(error, HTTPError) and error.code in (403, 429):
                raise RuntimeError(f"TV360 rejected requests (HTTP {error.code}); catalog left unchanged.") from None
            print(f"ID {channel_id}: request failed ({type(error).__name__}).", file=sys.stderr)
            if consecutive_errors >= 4:
                raise RuntimeError("Four consecutive requests failed; catalog left unchanged.") from None
        else:
            consecutive_errors = 0
            if name:
                found[channel_id] = name
        if channel_id % 64 == 0:
            print(f"Through ID {channel_id}: {len(found)} confirmed, {failed} request errors.", flush=True)
    if not found:
        raise RuntimeError("No channel IDs could be confirmed; catalog left unchanged.")
    print(f"Confirmed {len(found)} IDs. Request errors: {failed}.")
    return found


def merge_catalog(existing, found):
    def name_key(name):
        return normalize("NFC", " ".join(name.split())).casefold()

    ids_by_name = defaultdict(list)
    for channel_id, name in sorted(found.items()):
        ids_by_name[name_key(name)].append(channel_id)

    existing_names = Counter(name_key(channel.name) for channel in existing)
    used_ids = {channel_id_from_url(channel.url360) for channel in existing}
    updated = []
    for channel in existing:
        channel_id = channel_id_from_url(channel.url360)
        if channel_id is None:
            key = name_key(channel.name)
            matches = ids_by_name.get(key, [])
            if existing_names[key] == 1 and len(matches) == 1 and matches[0] not in used_ids:
                channel_id = matches[0]
                used_ids.add(channel_id)
        if channel_id in found:
            channel = replace(channel, url360=channel_url(channel_id))
        updated.append(channel)

    names = set(existing_names)
    for channel_id, name in sorted(found.items()):
        key = name_key(name)
        if channel_id in used_ids or key in names:
            continue
        names.add(key)
        updated.append(Channel(name, channel_url(channel_id)))
    return updated


def write_catalog(path, channels):
    temporary = path.with_suffix(".tsv.tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="") as output:
            writer = csv.writer(output, delimiter="\t")
            writer.writerow(HEADER)
            for channel in sorted(channels, key=channel_order):
                writer.writerow([
                    channel.name, channel.url360, channel.urlvtv,
                    channel.urllocal, channel.urlhash,
                ])
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--first-id", type=int, default=1)
    parser.add_argument("--last-id", type=int, default=LAST_ID)
    parser.add_argument("--dry-run", action="store_true", help="Report changes without writing idkey.tsv.")
    args = parser.parse_args()
    if not 1 <= args.first_id <= args.last_id <= LAST_ID:
        parser.error(f"IDs must satisfy 1 <= first-id <= last-id <= {LAST_ID}.")
    try:
        existing, needs_reformat = read_catalog(CATALOG)
        found = scan_channels(args.first_id, args.last_id)
        updated = merge_catalog(existing, found)
        added = len(updated) - len(existing)
        refreshed = sum(old.url360 != new.url360 for old, new in zip(existing, updated))
        print(f"Catalog: {len(updated)} channels, {added} added, {refreshed} TV360 URLs updated.")
        if (updated != existing or needs_reformat) and not args.dry_run:
            write_catalog(CATALOG, updated)
    except (csv.Error, UnicodeError, OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
