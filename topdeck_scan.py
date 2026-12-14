"""Interactive local server: search TOPTrade and browse offers in the browser."""

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import sqlite3
import sys
import threading
import time
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen
import webbrowser


BASE_URL = "https://topdeck.ru"
SEARCH_URL = BASE_URL + "/apps/toptrade/singles/search"
MOXFIELD_API = "https://api2.moxfield.com/v3/decks/all/"
MOXFIELD_BOARDS = ("mainboard", "commanders", "companions")
GATHERER_SEARCH = "https://gatherer.wizards.com/search?searchTerm="
BROWSER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
BATCH_SIZE = 10
IMAGE_WORKERS = 4
TEMPLATE_PATH = Path(__file__).with_name("report_template.html")
IMAGE_CACHE_PATH = Path(__file__).with_name("image_cache.json")
SETTINGS_PATH = Path(__file__).with_name("settings.json")
HISTORY_PATH = Path(__file__).with_name("history.db")
HISTORY_POINTS = 40

PAYLOAD = re.compile(r'new\s+SinglesSearchVM\s*\(\s*JSON\.parse\(\s*')
COUNT_PREFIX = re.compile(r"^(\d+)(?:\s*[xх×]\s*|\s+)(\S.*)$", re.IGNORECASE)
EXPORT_MARKERS = re.compile(r"(?:\s+(?:\\?\*[A-Z][A-Z0-9_-]*\\?\*|\[(?i:foil|etched|non-foil)\]))+$")
COLLECTOR_NUMBER = r"(?:[A-Z0-9]+-)?\d+[A-Za-z0-9★☆-]*"
SET_CODE = r"(?=[A-Z0-9]{0,7}[A-Z])[A-Z0-9]{2,8}"
EXPORT_PRINT = re.compile(
    rf"\s+(?:\({SET_CODE}\)|\[{SET_CODE}\])"
    rf"(?:\s+#?{COLLECTOR_NUMBER})?$"
)
EXPORT_COLLECTOR = re.compile(rf"\s+#{COLLECTOR_NUMBER}$")
PRINT_SUFFIX = re.compile(r"\s+\([^()]+\)$")
NONFOIL = re.compile(r"\b(?:non|not|не|без)[\s-]*(?:foil|фойл\w*|фоил\w*)\b", re.I)
FOIL = re.compile(r"\b(?:foil|etched|фойл\w*|фоил\w*)\b", re.I)
GATHERER_CARD = re.compile(r'href="/([A-Z0-9]{2,6})/en-us/\d+/([^"/]+)"')
GATHERER_THUMB = re.compile(r'src="(https://gatherer-static\.wizards\.com/Cards/medium/[^"]+)"')
REPORT_DATA = re.compile(
    r'<script id="report-data" type="application/json">(.*?)</script>', re.S
)
MOXFIELD_LINK = re.compile(r"moxfield\.com/(?:decks|binders)/([A-Za-z0-9_-]+)")
MOXFIELD_ID = re.compile(r"[A-Za-z0-9_-]{5,}")


class ListingTextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag in {"br", "div", "p"}:
            self.parts.append(" ")


def listing_text(value):
    parser = ListingTextParser()
    parser.feed(str(value))
    parser.close()
    return " ".join("".join(parser.parts).split())


def normalize(name):
    name = unicodedata.normalize("NFKC", name).casefold()
    return " ".join(name.replace("’", "'").replace("ё", "е").split())


def parse_cards(text):
    cards = {}
    for line_number, line in enumerate(text.lstrip("\ufeff").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        match = COUNT_PREFIX.fullmatch(line)
        quantity, name = (int(match[1]), match[2]) if match else (1, line)
        name = " ".join(name.split())
        # A plain trailing number can be part of a name. Strip it only with a set or # marker.
        name = EXPORT_MARKERS.sub("", name)
        name = EXPORT_PRINT.sub("", name)
        name = EXPORT_COLLECTOR.sub("", name)
        if quantity < 1:
            raise ValueError(f"Строка {line_number}: количество должно быть больше нуля")
        if not name:
            raise ValueError(f"Строка {line_number}: не указано название карты")
        key = normalize(name)
        card = cards.setdefault(key, {"key": key, "name": name, "quantity": 0})
        card["quantity"] += quantity
    if not cards:
        raise ValueError("Список карт пуст")
    return list(cards.values())


def fetch_batch(cards):
    query = "\r\n".join(card["name"] for card in cards)
    request = Request(f"{SEARCH_URL}?{urlencode({'q': query})}", headers={
        "Accept": "text/html",
        "User-Agent": "TopdeckScan/1.0",
    })
    for attempt in range(2):
        try:
            with urlopen(request, timeout=30) as response:
                charset = response.headers.get_content_charset() or "utf-8"
                return extract_listings(response.read().decode(charset))
        except HTTPError as exc:
            if attempt or exc.code not in {502, 503, 504}:
                raise
        except (URLError, TimeoutError, ConnectionError):
            if attempt:
                raise
        time.sleep(2)


def extract_listings(html):
    match = PAYLOAD.search(html)
    if not match:
        raise ValueError("В ответе Topdeck отсутствуют данные поиска")
    payload, _ = json.JSONDecoder().raw_decode(html, match.end())
    rows = json.loads(payload)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("Topdeck вернул данные в неизвестном формате")
    return rows


def moxfield_id(value):
    text = value.strip()
    match = MOXFIELD_LINK.search(text)
    if match:
        return match.group(1)
    if MOXFIELD_ID.fullmatch(text):
        return text
    raise ValueError("Не удалось разобрать ссылку Moxfield")


def fetch_moxfield(public_id):
    request = Request(MOXFIELD_API + quote(public_id), headers={
        "Accept": "application/json, text/plain, */*",
        "User-Agent": BROWSER_AGENT,
        "Referer": "https://moxfield.com/",
    })
    try:
        with urlopen(request, timeout=60) as response:
            data = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        if exc.code == 404:
            raise ValueError("Вишлист не найден: проверьте ссылку") from exc
        if exc.code in {401, 403}:
            raise ValueError("Moxfield не отдал вишлист: он должен быть публичным") from exc
        raise
    except (URLError, TimeoutError, ConnectionError, OSError) as exc:
        raise ValueError(f"Не удалось получить вишлист Moxfield: {exc}") from exc
    except ValueError as exc:
        raise ValueError("Moxfield вернул данные в неизвестном формате") from exc
    if not isinstance(data, dict):
        raise ValueError("Moxfield вернул данные в неизвестном формате")
    return data


def moxfield_lines(data):
    boards = data.get("boards")
    if not isinstance(boards, dict):
        raise ValueError("В ответе Moxfield нет карт")
    lines = []
    for board_name in MOXFIELD_BOARDS:
        board = boards.get(board_name)
        cards = board.get("cards") if isinstance(board, dict) else None
        if not isinstance(cards, dict):
            continue
        for entry in cards.values():
            if not isinstance(entry, dict):
                continue
            card = entry.get("card")
            if not isinstance(card, dict):
                continue
            name = str(card.get("name") or "").strip()
            if not name:
                continue
            try:
                quantity = int(entry.get("quantity") or 1)
            except (TypeError, ValueError):
                quantity = 1
            if quantity < 1:
                continue
            set_code = str(card.get("set") or "").upper()
            number = str(card.get("cn") or "").strip()
            printing = f" ({set_code}) {number}" if set_code and number else f" ({set_code})" if set_code else ""
            finish = str(entry.get("finish") or "").lower()
            foil = bool(entry.get("isFoil")) or finish in {"foil", "etched"}
            lines.append(f"{quantity} {name}{printing}{' *F*' if foil else ''}")
    if not lines:
        raise ValueError("В вишлисте нет карт")
    return lines


def identity(row):
    actual = normalize(str(row.get("name") or ""))
    english = normalize(str(row.get("eng_name") or ""))
    russian = normalize(str(row.get("rus_name") or ""))
    aliases = {actual} - {""}
    # TOPTrade can assign the queried canonical name to a substring match.
    official = {english, russian} - {""}
    if aliases & official or PRINT_SUFFIX.sub("", actual) in official:
        return english or russian, aliases | official
    return actual, aliases


def public_url(value):
    if not value:
        return ""
    try:
        url = urljoin(BASE_URL, str(value))
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme in {"https", "http"} and parts.hostname and parts.username is None:
        return url
    return ""


def make_offer(row, card):
    try:
        price = Decimal(str(row["cost"]))
        quantity = int(row["qty"])
        if not price.is_finite() or price <= 0 or quantity <= 0:
            return None
        cents = int((price * 100).quantize(Decimal(1)))
    except (InvalidOperation, KeyError, TypeError, ValueError, OverflowError):
        return None
    if cents <= 0:
        return None

    source = str(row.get("source") or "")
    seller = row.get("seller")
    if isinstance(seller, dict):
        member = str(seller.get("id") or "")
        seller_name = str(seller.get("name") or "")
        city = str(seller.get("city") or "")
    else:
        member = ""
        seller_name = str(seller or source)
        city = str(row.get("city") or "")
    if not seller_name:
        return None

    name = str(row.get("name") or card["name"]).strip()
    details = listing_text(row.get("line") or "")
    # Skip the name itself when it appears in the listing description.
    description = re.sub(re.escape(name), "", details, count=1, flags=re.I)
    foil = bool(FOIL.search(NONFOIL.sub("", description)))
    return {
        "card": card["key"], "name": name, "quantity": quantity, "price": cents,
        "foil": foil, "details": details, "url": public_url(row.get("url")),
        "seller": "member:" + member if member.isascii() and member.isdecimal()
        else "store:" + normalize(seller_name),
        "sellerName": seller_name, "city": city,
        "profile": f"{BASE_URL}/apps/toptrade/member/{member}"
        if member.isascii() and member.isdecimal() else "",
    }


def build_report_data(cards, rows, failed):
    requested = {card["key"]: card for card in cards}
    aliases = defaultdict(set)
    identified_rows = []
    for row in rows:
        canonical, names = identity(row)
        english = str(row.get("eng_name") or row.get("name") or "").strip()
        identified_rows.append((row, canonical, names, english))
        for name in names:
            aliases[name].add(canonical)

    # Merge requested English and Russian aliases when TOPTrade links them uniquely.
    grouped = {}
    for key, card in requested.items():
        matches = aliases[key]
        canonical = next(iter(matches)) if len(matches) == 1 else key
        group = grouped.setdefault(canonical, {
            **card, "key": canonical, "keys": [], "quantity": 0, "failed": False,
            "english": "", "image": "",
        })
        group["quantity"] += card["quantity"]
        group["failed"] |= key in failed
        if key not in group["keys"]:
            group["keys"].append(key)

    offers = {}
    for row, canonical, names, english in identified_rows:
        if canonical not in grouped or not names.intersection(requested):
            continue
        group = grouped[canonical]
        if english and not group["english"]:
            group["english"] = english
        offer = make_offer(row, group)
        if offer is None:
            continue
        fingerprint = tuple(offer[key] for key in (
            "card", "seller", "url", "price", "quantity", "foil", "details",
        ))
        offers.setdefault(fingerprint, offer)

    prices = defaultdict(list)
    for offer in offers.values():
        prices[offer["card"], offer["foil"]].append(offer["price"])
    statistics = {key: (sum(sample), len(sample)) for key, sample in prices.items()}
    for offer in offers.values():
        total, count = statistics[offer["card"], offer["foil"]]
        offer["average"] = round(total / count)
        offer["difference"] = round(100 * (offer["price"] * count - total) / total, 1)
    return {
        "cards": list(grouped.values()), "offers": list(offers.values()),
        "errors": list(dict.fromkeys(failed.values())),
    }


def card_slug(name):
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"['’,.:!?()\[\]\"]", "", text.casefold())
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def gatherer_image(name):
    """Return the card artwork URL from the Gatherer page of the latest printing."""
    front = name.split("//")[0].strip()
    slug = card_slug(front)
    if not slug:
        return ""
    request = Request(GATHERER_SEARCH + quote(front), headers={
        "Accept": "text/html",
        "User-Agent": BROWSER_AGENT,
    })
    html = ""
    for attempt in range(2):
        try:
            with urlopen(request, timeout=20) as response:
                html = response.read().decode("utf-8", "replace")
            break
        except (HTTPError, URLError, TimeoutError, ConnectionError, OSError):
            if attempt:
                return ""
            time.sleep(1)
    for match in GATHERER_CARD.finditer(html):
        if match[2] != slug:
            continue
        # Search results put the card preview right after the link to the card.
        preview = GATHERER_THUMB.search(html, match.end(), match.end() + 4000)
        if preview:
            return preview[1]
        break
    return ""


def json_for_html(value):
    return json.dumps(value, ensure_ascii=False).replace("<", "\\u003c")


def empty_report():
    return {"cards": [], "offers": [], "errors": []}


def load_previous_report(path):
    try:
        html = path.read_text(encoding="utf-8")
    except OSError:
        return empty_report()
    match = REPORT_DATA.search(html)
    if not match:
        return empty_report()
    try:
        data = json.loads(match[1])
    except ValueError:
        return empty_report()
    if not isinstance(data, dict) or not isinstance(data.get("cards"), list):
        return empty_report()
    if not isinstance(data.get("offers"), list):
        return empty_report()
    data.setdefault("errors", [])
    return data


class ImageCache:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        try:
            items = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            items = {}
        self.items = items if isinstance(items, dict) else {}

    def get(self, name):
        return self.items.get(name.casefold())

    def put(self, name, url):
        key = name.casefold()
        with self.lock:
            if self.items.get(key) == url:
                return
            self.items[key] = url
            try:
                self.path.write_text(
                    json.dumps(self.items, ensure_ascii=False, indent=0, sort_keys=True),
                    encoding="utf-8",
                )
            except OSError:
                pass

    def resolve(self, names, progress):
        unique = list(dict.fromkeys(name for name in names if name))
        missing = [name for name in unique if self.get(name) is None]
        progress(0, len(missing))
        if missing:
            done = 0
            done_lock = threading.Lock()

            def work(name):
                nonlocal done
                self.put(name, gatherer_image(name))
                with done_lock:
                    done += 1
                    progress(done, len(missing))

            with ThreadPoolExecutor(max_workers=IMAGE_WORKERS) as pool:
                list(pool.map(work, missing))
        return {name: self.get(name) or "" for name in unique}


class History:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.ready = True
        try:
            self.init()
        except sqlite3.Error as exc:
            print(f"История цен недоступна: {exc}", file=sys.stderr)
            self.ready = False

    def connect(self):
        connection = sqlite3.connect(self.path, timeout=15)
        connection.execute("PRAGMA journal_mode=WAL")
        return connection

    def init(self):
        with self.lock, closing(self.connect()) as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS scans (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scanned_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS card_prices (
                    scan_id INTEGER NOT NULL,
                    card TEXT NOT NULL,
                    name TEXT NOT NULL,
                    min_nonfoil INTEGER,
                    min_foil INTEGER,
                    avg_nonfoil INTEGER,
                    avg_foil INTEGER,
                    offers INTEGER NOT NULL,
                    PRIMARY KEY (scan_id, card)
                );
                CREATE INDEX IF NOT EXISTS card_prices_card ON card_prices (card, scan_id);
            """)
            connection.commit()

    def record(self, report):
        if not self.ready or not report["offers"]:
            return
        names = {card["key"]: card["name"] for card in report["cards"]}
        prices = defaultdict(lambda: defaultdict(list))
        for offer in report["offers"]:
            prices[offer["card"]][bool(offer["foil"])].append(offer["price"])
        rows = []
        for card, finishes in prices.items():
            nonfoil = finishes.get(False) or []
            foil = finishes.get(True) or []
            rows.append((
                card, names.get(card, card),
                min(nonfoil) if nonfoil else None,
                min(foil) if foil else None,
                round(sum(nonfoil) / len(nonfoil)) if nonfoil else None,
                round(sum(foil) / len(foil)) if foil else None,
                len(nonfoil) + len(foil),
            ))
        if not rows:
            return
        try:
            with self.lock, closing(self.connect()) as connection:
                scan_id = connection.execute(
                    "INSERT INTO scans (scanned_at) VALUES (?)", (int(time.time()),),
                ).lastrowid
                connection.executemany(
                    "INSERT INTO card_prices (scan_id, card, name, min_nonfoil, min_foil,"
                    " avg_nonfoil, avg_foil, offers) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [(scan_id, *row) for row in rows],
                )
                connection.commit()
        except sqlite3.Error as exc:
            print(f"Не удалось сохранить историю цен: {exc}", file=sys.stderr)

    def summary(self, keys):
        result = {key: {"points": [], "min": [None, None]} for key in keys}
        if not self.ready or not result:
            return result
        try:
            with self.lock, closing(self.connect()) as connection:
                recent = connection.execute(
                    "SELECT id FROM scans ORDER BY id DESC LIMIT ?", (HISTORY_POINTS,),
                ).fetchall()
                if not recent:
                    return result
                first_id = recent[-1][0]
                cards = list(result)
                for start in range(0, len(cards), 500):
                    chunk = cards[start:start + 500]
                    marks = ",".join("?" * len(chunk))
                    for card, scanned_at, nonfoil, foil in connection.execute(
                        "SELECT p.card, s.scanned_at, p.min_nonfoil, p.min_foil"
                        " FROM card_prices p JOIN scans s ON s.id = p.scan_id"
                        f" WHERE p.scan_id >= ? AND p.card IN ({marks}) ORDER BY p.scan_id",
                        (first_id, *chunk),
                    ):
                        result[card]["points"].append([scanned_at, nonfoil, foil])
                    for card, nonfoil, foil in connection.execute(
                        "SELECT card, MIN(min_nonfoil), MIN(min_foil) FROM card_prices"
                        f" WHERE card IN ({marks}) GROUP BY card",
                        chunk,
                    ):
                        result[card]["min"] = [nonfoil, foil]
        except sqlite3.Error as exc:
            print(f"Не удалось прочитать историю цен: {exc}", file=sys.stderr)
        return result


class Settings:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        self.data = data if isinstance(data, dict) else {}

    def get(self, key):
        value = self.data.get(key)
        return value if isinstance(value, str) else ""

    def set(self, key, value):
        with self.lock:
            if self.data.get(key) == value:
                return
            self.data[key] = value
            try:
                self.path.write_text(
                    json.dumps(self.data, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            except OSError:
                pass


class App:
    def __init__(self, template_path, deck_path, report_path):
        self.template_path = template_path
        self.deck_path = deck_path
        self.report_path = report_path
        self.cache = ImageCache(IMAGE_CACHE_PATH)
        self.settings = Settings(SETTINGS_PATH)
        self.history = History(HISTORY_PATH)
        self.report = load_previous_report(report_path)
        self.scanning = False
        self.scan_lock = threading.Lock()
        self.progress = {"phase": "idle", "done": 0, "total": 0}
        self.progress_lock = threading.Lock()

    def set_progress(self, phase, done, total):
        with self.progress_lock:
            self.progress = {"phase": phase, "done": done, "total": total}

    def deck_text(self):
        try:
            return self.deck_path.read_text(encoding="utf-8-sig")
        except OSError:
            return ""

    def save_deck(self, text):
        try:
            self.deck_path.write_text(text, encoding="utf-8")
        except OSError as exc:
            print(f"Не удалось сохранить {self.deck_path}: {exc}", file=sys.stderr)

    def page(self):
        template = self.template_path.read_text(encoding="utf-8")
        return (template
                .replace("__REPORT_DATA__", json_for_html(self.report), 1)
                .replace("__DECK_TEXT__", json_for_html(self.deck_text()), 1)
                .replace("__MOXFIELD_URL__", json_for_html(self.settings.get("moxfield")), 1)
                .replace("__LIVE__", "true", 1))

    def begin_scan(self):
        with self.scan_lock:
            if self.scanning:
                return False
            self.scanning = True
            return True

    def end_scan(self):
        with self.scan_lock:
            self.scanning = False

    def add_images(self, report):
        found = {offer["card"] for offer in report["offers"]}
        groups = [card for card in report["cards"] if card["key"] in found]
        names = [card["english"] for card in groups]
        self.set_progress("images", 0, len(names))
        images = self.cache.resolve(names, lambda done, total: self.set_progress("images", done, total))
        for card in groups:
            card["image"] = images.get(card["english"], "")

    def attach_history(self, report):
        summary = self.history.summary([card["key"] for card in report["cards"]])
        for card in report["cards"]:
            card["history"] = summary.get(card["key"], {"points": [], "min": [None, None]})

    def scan(self, text):
        cards = parse_cards(text)
        batches = [cards[offset:offset + BATCH_SIZE] for offset in range(0, len(cards), BATCH_SIZE)]
        self.set_progress("search", 0, len(batches))
        rows = []
        failed = {}
        for index, batch in enumerate(batches):
            try:
                rows.extend(fetch_batch(batch))
            except (OSError, ValueError) as exc:
                failed.update((card["key"], str(exc)) for card in batch)
                if isinstance(exc, HTTPError) and exc.code == 429:
                    failed.update(
                        (card["key"], str(exc)) for rest in batches[index + 1:] for card in rest
                    )
                    break
            self.set_progress("search", index + 1, len(batches))
            if index + 1 < len(batches):
                time.sleep(1)
        report = build_report_data(cards, rows, failed)
        self.add_images(report)
        self.history.record(report)
        self.attach_history(report)
        self.set_progress("idle", 0, 0)
        write_report(self.report_path, report, self.template_path)
        self.save_deck(text)
        self.report = report
        return report


def write_report(path, data, template_path=TEMPLATE_PATH):
    template = template_path.read_text(encoding="utf-8")
    payload = json_for_html(data)
    output = path.with_name(path.name + ".tmp")
    try:
        page = (template
                .replace("__REPORT_DATA__", payload, 1)
                .replace("__DECK_TEXT__", '""', 1)
                .replace("__MOXFIELD_URL__", '""', 1)
                .replace("__LIVE__", "false", 1))
        output.write_text(page, encoding="utf-8")
        output.replace(path)
    finally:
        output.unlink(missing_ok=True)


class Server(ThreadingHTTPServer):
    # Windows lets a second socket bind the same port with SO_REUSEADDR, so keep it off.
    allow_reuse_address = False


class Handler(BaseHTTPRequestHandler):
    server_version = "TopdeckScan/2.0"

    @property
    def app(self):
        return self.server.app

    def log_message(self, format, *args):
        pass

    def send_body(self, body, content_type, status=200, headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, value, status=200):
        self.send_body(
            json.dumps(value, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8", status,
        )

    def send_html(self, html, download=""):
        headers = {"Content-Disposition": f'attachment; filename="{download}"'} if download else {}
        self.send_body(html.encode("utf-8"), "text/html; charset=utf-8", headers=headers)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path in {"/", "/index.html"}:
            self.send_html(self.app.page())
        elif url.path == "/report.html":
            name = self.app.report_path.name if "download" in parse_qs(url.query) else ""
            self.send_html(self.app.page(), download=name)
        elif url.path == "/api/progress":
            self.send_json(self.app.progress)
        else:
            self.send_error(404)

    def read_payload(self):
        if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
            raise ValueError("Некорректный запрос")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > 2_000_000:
            raise ValueError("Слишком большой список карт")
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw or b"{}")
        except ValueError:
            raise ValueError("Некорректный запрос")
        if not isinstance(payload, dict):
            raise ValueError("Некорректный запрос")
        return payload

    def do_POST(self):
        path = urlsplit(self.path).path
        if path not in {"/api/parse", "/api/scan", "/api/deck", "/api/moxfield"}:
            self.send_error(404)
            return
        try:
            payload = self.read_payload()
        except ValueError as exc:
            self.send_json({"error": str(exc)}, 400)
            return
        if path == "/api/moxfield":
            self.load_moxfield(payload)
            return
        text = payload.get("text")
        if not isinstance(text, str):
            self.send_json({"error": "Некорректный запрос"}, 400)
            return
        if path == "/api/deck":
            self.app.save_deck(text)
            self.send_json({"ok": True})
            return
        if path == "/api/parse":
            try:
                cards = parse_cards(text)
            except ValueError as exc:
                self.send_json({"error": str(exc)}, 400)
                return
            self.send_json({"cards": cards})
            return
        if not self.app.begin_scan():
            self.send_json({"error": "Поиск уже выполняется"}, 409)
            return
        try:
            self.send_json(self.app.scan(text))
        except ValueError as exc:
            self.send_json({"error": str(exc)}, 400)
        except (OSError, RuntimeError) as exc:
            self.send_json({"error": f"Ошибка поиска: {exc}"}, 502)
        finally:
            self.app.end_scan()

    def load_moxfield(self, payload):
        url = payload.get("url")
        if not isinstance(url, str):
            self.send_json({"error": "Укажите ссылку на вишлист Moxfield"}, 400)
            return
        try:
            public_id = moxfield_id(url)
            data = fetch_moxfield(public_id)
            lines = moxfield_lines(data)
        except ValueError as exc:
            self.send_json({"error": str(exc)}, 400)
            return
        except (OSError, RuntimeError) as exc:
            self.send_json({"error": f"Ошибка Moxfield: {exc}"}, 502)
            return
        self.app.settings.set("moxfield", f"https://moxfield.com/decks/{public_id}")
        self.send_json({
            "text": "\n".join(lines), "count": len(lines),
            "name": str(data.get("name") or ""),
        })


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Локальный сервер поиска карт MTG на Topdeck",
    )
    parser.add_argument("cards", type=Path, default=Path("cards.txt"), nargs="?",
                        help="файл со списком карт (по умолчанию cards.txt)")
    parser.add_argument("-o", "--output", type=Path, default=Path("report.html"),
                        help="путь к автономному HTML-отчёту")
    parser.add_argument("-p", "--port", type=int, default=0,
                        help="порт сервера (по умолчанию свободный)")
    parser.add_argument("--no-browser", action="store_true", help="не открывать браузер")
    args = parser.parse_args(argv)

    if not TEMPLATE_PATH.exists():
        print(f"Не найден шаблон страницы: {TEMPLATE_PATH}", file=sys.stderr)
        return 1
    if args.cards.resolve() == args.output.resolve():
        print("Ошибка: укажите разные пути для списка карт и HTML-отчёта", file=sys.stderr)
        return 1
    app = App(TEMPLATE_PATH, args.cards, args.output)
    try:
        server = Server(("127.0.0.1", args.port), Handler)
    except OSError as exc:
        print(f"Не удалось запустить сервер: {exc}", file=sys.stderr)
        return 1
    server.app = app
    server.daemon_threads = True
    host, port = server.server_address[:2]
    url = f"http://{host}:{port}/"
    print(f"Сервер запущен: {url}")
    print("Добавьте карты на странице и нажмите «Сканировать». Остановить — Ctrl+C.")
    if not args.no_browser:
        try:
            webbrowser.open_new_tab(url)
        except (OSError, webbrowser.Error):
            print(f"Не удалось открыть браузер. Откройте {url} вручную.", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nСервер остановлен.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
