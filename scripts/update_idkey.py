"""Update the TV360 and VTVgo catalog URLs from public channel pages."""

import argparse
import csv
import re
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from html.parser import HTMLParser
from pathlib import Path
from unicodedata import combining, normalize
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urljoin, urlsplit
from urllib.request import Request, urlopen

if __package__:
    from . import vtvgo
else:
    import vtvgo


CATALOG = Path(__file__).resolve().parents[1] / "idkey.tsv"
PLAYLIST = CATALOG.with_name("TVThanhTho.m3u")
URL_COLUMNS = ["url360", "urlfpt", "urlvtv", "urllocal", "urlhash"]
LEGACY_URL_COLUMNS = ["url360", "urlvtv", "urllocal", "urlhash"]
HEADER = ["name", "tvg-id", *URL_COLUMNS]
LEGACY_HEADERS = (
    ["name", "tvg-id", *LEGACY_URL_COLUMNS],
    ["name", *LEGACY_URL_COLUMNS],
    ["id", "name", *LEGACY_URL_COLUMNS],
    ["id", "name", "url"],
    ["name", "id", "url"],
)
TV360_URL = re.compile(r"https://tv360\.vn/tv/([1-9][0-9]*)\?ch=\1")
EXTINF = re.compile(r'#EXTINF:((?:[^",]|"[^"]*")*),(.*)')
EXTINF_ATTRIBUTE = re.compile(r'(?<!\S)([\w-]+)\s*=\s*(?:"([^"]*)"|([^\s"]+))')
NUMBERED_STATION = re.compile(r"([a-z]+)([1-9][0-9]*)")
VTVGO_NAME_ALIASES = {
    "congannhandan": "antv",
    "quocphongvietnam": "qpvn",
    "daiptthtinhthuathienhue": "hue",
}
LAST_ID = 512
PAGE_PREFIX_LIMIT = 256 * 1024
REQUEST_INTERVAL = 1
SCAN_TIMEOUT = 25 * 60
PARTIAL_SCAN = 3


@dataclass(frozen=True)
class Channel:
    name: str
    url360: str
    urlvtv: str = ""
    urllocal: str = ""
    urlhash: str = ""
    tvg_id: str = ""
    urlfpt: str = ""


def channel_url(channel_id):
    return f"https://tv360.vn/tv/{channel_id}?ch={channel_id}"


def channel_id_from_url(url):
    match = TV360_URL.fullmatch(url.strip())
    return int(match[1]) if match else None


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
            tvg_id = values.get("tvg-id", "")
            if not name.strip() and not normalize_tvg_id(tvg_id):
                raise ValueError(f"Missing name and tvg-id in idkey.tsv row {rows.line_num}.")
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
                tvg_id=tvg_id,
                urlfpt=values.get("urlfpt", ""),
            ))
    return channels, header != HEADER


def scan_channels(first_id, last_id, fetch_name, provider):
    found = {}
    failed = 0
    consecutive_errors = 0
    deadline = time.monotonic() + SCAN_TIMEOUT
    for channel_id in range(first_id, last_id + 1):
        if channel_id > first_id:
            time.sleep(REQUEST_INTERVAL)
        if time.monotonic() >= deadline:
            raise RuntimeError(f"{provider} exceeded the scan time limit.")
        try:
            name = fetch_name(channel_id)
        except (URLError, OSError) as error:
            failed += 1
            consecutive_errors += 1
            if isinstance(error, HTTPError) and error.code in (403, 429):
                raise RuntimeError(f"{provider} rejected requests (HTTP {error.code}).") from None
            print(f"{provider} ID {channel_id} request failed ({type(error).__name__}).", file=sys.stderr)
            if consecutive_errors >= 4:
                raise RuntimeError(f"Four consecutive {provider} requests failed.") from None
        else:
            consecutive_errors = 0
            if name:
                found[channel_id] = name
        if channel_id % 64 == 0:
            print(f"{provider} through ID {channel_id}: {len(found)} confirmed, {failed} request errors.", flush=True)
    if not found:
        raise RuntimeError(f"No {provider} channel IDs could be confirmed.")
    print(f"{provider} confirmed {len(found)} IDs with {failed} request errors.")
    return found


def identity_name(name):
    folded = normalize("NFD", name.casefold()).replace("đ", "d")
    plain = "".join(character for character in folded if not combining(character)).strip()
    plain = re.sub(r"^(?:kenh\s+)?truyen\s+hinh\s+", "", plain)
    plain = re.sub(r"\s+(?:hd|sd|fhd|uhd)$", "", plain)
    compact = "".join(character for character in plain if character.isalnum())
    return VTVGO_NAME_ALIASES.get(compact, compact)


def normalize_tvg_id(value):
    return value.strip().lstrip("#").strip().casefold()


def tvg_ids_by_name(channels, playlist):
    identities = defaultdict(set)
    local_stations = defaultdict(dict)

    def add(name, code):
        code = normalize_tvg_id(code)
        if code:
            identities[identity_name(name)].add(code)
            identities[identity_name(code.removesuffix("hd"))].add(code)

    for row in channels:
        add(row.name, row.tvg_id)
    for line in playlist.splitlines():
        entry = EXTINF.fullmatch(line)
        if not entry:
            continue
        attributes = {
            name.casefold(): quoted if quoted is not None else plain
            for name, quoted, plain in (match.groups() for match in EXTINF_ATTRIBUTE.finditer(entry[1]))
        }
        code = normalize_tvg_id(attributes.get("tvg-id", ""))
        add(entry[2], code)
        number = NUMBERED_STATION.fullmatch(code.removesuffix("hd"))
        if number and "diaphuong" in identity_name(attributes.get("group-title", "")):
            local_stations[number[1]].setdefault(number[2], set()).add(code)

    for station, numbered in local_stations.items():
        first_channel = numbered.get("1", set())
        if len(numbered) > 1 and len(first_channel) == 1:
            identities.setdefault(station, first_channel)
    return {name: next(iter(codes)) for name, codes in identities.items() if name and len(codes) == 1}


def merge_catalog(existing, found, *, column="url360", page_url=channel_url, id_from_url=channel_id_from_url,
                  identities=None):
    def name_key(name):
        return ("name", normalize("NFC", " ".join(name.split())).casefold())

    declared_codes = {normalize_tvg_id(channel.tvg_id) for channel in existing}

    def found_key(name):
        code = identities.get(identity_name(name)) if identities is not None else None
        return ("tvg-id", code) if code else name_key(name)

    def existing_key(channel):
        if identities is not None:
            code = normalize_tvg_id(channel.tvg_id)
            if code:
                return ("tvg-id", code)
            inferred = found_key(channel.name)
            if inferred[0] == "tvg-id" and inferred[1] not in declared_codes:
                return inferred
        return name_key(channel.name)

    ids_by_key = defaultdict(list)
    for channel_id, name in found.items():
        ids_by_key[found_key(name)].append(channel_id)

    existing_entries = defaultdict(set)
    for channel in existing:
        existing_entries[existing_key(channel)].add(channel)
    used_ids = {id_from_url(getattr(channel, column)) for channel in existing}
    matched_ids = {}
    updated = []
    for channel in existing:
        current_url = getattr(channel, column)
        channel_id = id_from_url(current_url)
        if channel_id is None and (column == "url360" or not current_url.strip()):
            key = existing_key(channel)
            matches = ids_by_key.get(key, [])
            if key in matched_ids:
                channel_id = matched_ids[key]
            elif len(existing_entries[key]) == 1 and len(matches) == 1 and matches[0] not in used_ids:
                channel_id = matches[0]
                matched_ids[key] = channel_id
                used_ids.add(channel_id)
        if channel_id in found:
            fields = {column: page_url(channel_id)}
            if not channel.name.strip():
                fields["name"] = found[channel_id]
            channel = replace(channel, **fields)
        updated.append(channel)

    names = {name_key(channel.name) for channel in existing}
    keys = set(existing_entries)
    for channel_id, name in found.items():
        key = found_key(name)
        label = name_key(name)
        if channel_id in used_ids or key in keys or label in names:
            continue
        if key[0] == "tvg-id" and len(ids_by_key[key]) != 1:
            continue
        names.add(label)
        keys.add(key)
        tvg_id = key[1] if key[0] == "tvg-id" else ""
        updated.append(replace(Channel(name, "", tvg_id=tvg_id), **{column: page_url(channel_id)}))
    return updated


def write_catalog(path, channels):
    temporary = path.with_suffix(".tsv.tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="") as output:
            writer = csv.writer(output, delimiter="\t")
            writer.writerow(HEADER)
            for channel in channels:
                writer.writerow([
                    channel.name, channel.tvg_id, channel.url360, channel.urlfpt,
                    channel.urlvtv, channel.urllocal, channel.urlhash,
                ])
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def main():
    available_sources = {
        "tv360": ("TV360", fetch_channel_name),
        "vtvgo": ("VTVgo", vtvgo.fetch_channel_name),
    }
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--first-id", type=int, default=1)
    parser.add_argument("--last-id", type=int, default=LAST_ID)
    parser.add_argument("--source", action="append", choices=tuple(available_sources),
                        help="Select a provider. Repeat to scan both, which is also the default.")
    parser.add_argument("--dry-run", action="store_true", help="Report changes without writing idkey.tsv.")
    args = parser.parse_args()
    if not 1 <= args.first_id <= args.last_id <= LAST_ID:
        parser.error(f"IDs must satisfy 1 <= first-id <= last-id <= {LAST_ID}.")
    try:
        existing, needs_reformat = read_catalog(CATALOG)
        selected = args.source or available_sources
        sources = {name: fetch for key, (name, fetch) in available_sources.items() if key in selected}
        found = {}
        with ThreadPoolExecutor(max_workers=len(sources)) as pool:
            scans = {
                provider: pool.submit(scan_channels, args.first_id, args.last_id, fetch_name, provider)
                for provider, fetch_name in sources.items()
            }
            for provider, scan in scans.items():
                try:
                    found[provider] = scan.result()
                except RuntimeError as error:
                    print(error, file=sys.stderr, flush=True)
        if not found:
            return 1
        playlist = PLAYLIST.read_text(encoding="utf-8-sig")
        updated = existing
        if "TV360" in found:
            updated = merge_catalog(updated, found["TV360"], identities=tvg_ids_by_name(updated, playlist))
        if "VTVgo" in found:
            identities = tvg_ids_by_name(updated, playlist)
            updated = merge_catalog(
                updated, found["VTVgo"], column="urlvtv", page_url=vtvgo.channel_url,
                id_from_url=vtvgo.channel_id_from_url, identities=identities,
            )
        added = len(updated) - len(existing)
        refreshed360 = sum(old.url360 != new.url360 for old, new in zip(existing, updated))
        refreshed_vtv = sum(old.urlvtv != new.urlvtv for old, new in zip(existing, updated))
        print(
            f"Catalog: {len(updated)} channels, {added} added, "
            f"{refreshed360} TV360 and {refreshed_vtv} VTVgo URLs updated."
        )
        if (updated != existing or needs_reformat) and not args.dry_run:
            write_catalog(CATALOG, updated)
        return 0 if len(found) == len(sources) else PARTIAL_SCAN
    except (csv.Error, UnicodeError, OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
