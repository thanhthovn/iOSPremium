"""Update the TV360 channel catalog from public channel pages."""

import argparse
import csv
import sys
import time
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path
from unicodedata import normalize
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urljoin, urlsplit
from urllib.request import Request, urlopen


CATALOG = Path(__file__).resolve().parents[1] / "idkey.tsv"
HEADER = ["id", "name", "url"]
LEGACY_HEADER = ["name", "id", "url"]
LAST_ID = 512
PAGE_PREFIX_LIMIT = 256 * 1024
REQUEST_INTERVAL = 1


def channel_url(channel_id):
    return f"https://tv360.vn/tv/{channel_id}?ch={channel_id}"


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
        if header not in (HEADER, LEGACY_HEADER):
            raise ValueError("idkey.tsv must have id, name, and url columns.")
        id_column = header.index("id")
        name_column = header.index("name")
        url_column = header.index("url")
        channels = {}
        for row in rows:
            if not row:
                continue
            if len(row) != 3:
                raise ValueError(f"Invalid idkey.tsv row {rows.line_num}.")
            channel_id, name, url = row[id_column], row[name_column], row[url_column]
            if not name.strip() or not channel_id.isascii() or not channel_id.isdecimal():
                raise ValueError(f"Invalid name or ID in idkey.tsv row {rows.line_num}.")
            number = int(channel_id)
            if number <= 0 or channel_id != str(number) or number in channels or url != channel_url(number):
                raise ValueError(f"Invalid or duplicate ID/URL in idkey.tsv row {rows.line_num}.")
            channels[number] = name
    needs_reformat = header != HEADER or list(channels) != sorted(channels)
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

    updated = existing.copy()
    names = Counter(name_key(name) for name in existing.values())
    # Preserve an existing name/ID pair when another ID reports the same name.
    for channel_id in sorted(found, key=lambda number: (number not in existing, number)):
        name = found[channel_id]
        previous = name_key(existing.get(channel_id, ""))
        key = name_key(name)
        if key != previous and names[key]:
            continue
        if previous:
            names[previous] -= 1
        names[key] += 1
        updated[channel_id] = name
    return updated


def write_catalog(path, channels):
    temporary = path.with_suffix(".tsv.tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="") as output:
            writer = csv.writer(output, delimiter="\t")
            writer.writerow(HEADER)
            for channel_id, name in sorted(channels.items()):
                writer.writerow([channel_id, name, channel_url(channel_id)])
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
        added = updated.keys() - existing.keys()
        renamed = sum(existing[channel_id] != updated[channel_id] for channel_id in existing.keys() & updated.keys())
        print(f"Catalog: {len(updated)} channels, {len(added)} added, {renamed} renamed.")
        if (updated != existing or needs_reformat) and not args.dry_run:
            write_catalog(CATALOG, updated)
    except (csv.Error, UnicodeError, OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
