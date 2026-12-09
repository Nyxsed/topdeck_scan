"""Search TOPTrade in batches and write a standalone HTML report."""

import argparse
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
import time
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen
import webbrowser


BASE_URL = "https://topdeck.ru"
SEARCH_URL = BASE_URL + "/apps/toptrade/singles/search"
BATCH_SIZE = 10
REPORT_TEMPLATE = Path(__file__).with_name("report_template.html")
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


def read_cards(path):
    cards = {}
    for line_number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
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
        key = normalize(name)
        card = cards.setdefault(key, {"key": key, "name": name, "quantity": 0})
        card["quantity"] += quantity
    if not cards:
        raise ValueError("Список карт пуст")
    return list(cards.values())


def extract_listings(html):
    match = PAYLOAD.search(html)
    if not match:
        raise ValueError("В ответе Topdeck отсутствуют данные поиска")
    payload, _ = json.JSONDecoder().raw_decode(html, match.end())
    rows = json.loads(payload)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("Topdeck вернул данные в неизвестном формате")
    return rows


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
        identified_rows.append((row, canonical, names))
        for name in names:
            aliases[name].add(canonical)

    # Merge requested English and Russian aliases when TOPTrade links them uniquely.
    grouped = {}
    for key, card in requested.items():
        matches = aliases[key]
        canonical = next(iter(matches)) if len(matches) == 1 else key
        group = grouped.setdefault(canonical, {
            **card, "key": canonical, "quantity": 0, "failed": False,
        })
        group["quantity"] += card["quantity"]
        group["failed"] |= key in failed

    offers = {}
    for row, canonical, names in identified_rows:
        if canonical not in grouped or not names.intersection(requested):
            continue
        offer = make_offer(row, grouped[canonical])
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


def write_report(path, data):
    template = REPORT_TEMPLATE.read_text(encoding="utf-8")
    payload = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    output = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    temporary_path = Path(output.name)
    try:
        with output:
            output.write(template.replace("__REPORT_DATA__", payload, 1))
        temporary_path.replace(path)
    finally:
        temporary_path.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description="Поиск карт MTG на Topdeck и создание HTML-отчёта")
    parser.add_argument("cards", type=Path, default=Path("cards.txt"), nargs="?", help="список карт в UTF-8")
    parser.add_argument("-o", "--output", type=Path, default=Path("report.html"), help="путь к HTML-отчёту")
    args = parser.parse_args()
    try:
        if args.cards.resolve() == args.output.resolve():
            raise ValueError("Укажите разные пути для списка карт и HTML-отчёта")
        cards = read_cards(args.cards)
        rows = []
        failed = {}
        batch_count = (len(cards) + BATCH_SIZE - 1) // BATCH_SIZE
        for offset in range(0, len(cards), BATCH_SIZE):
            batch = cards[offset:offset + BATCH_SIZE]
            print(f"Запрос {offset // BATCH_SIZE + 1}/{batch_count} · {len(batch)} карт", flush=True)
            try:
                rows.extend(fetch_batch(batch))
            except (OSError, ValueError) as exc:
                print(f"  Ошибка поиска: {exc}", file=sys.stderr)
                failed.update((card["key"], str(exc)) for card in batch)
                if isinstance(exc, HTTPError) and exc.code == 429:
                    failed.update((card["key"], str(exc)) for card in cards[offset + BATCH_SIZE:])
                    break
            if offset + BATCH_SIZE < len(cards):
                time.sleep(1)
        report = build_report_data(cards, rows, failed)
        write_report(args.output, report)
    except (OSError, ValueError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
    report_path = args.output.resolve()
    print(f"Отчёт: {report_path}")
    try:
        opened = webbrowser.open_new_tab(report_path.as_uri())
    except (OSError, webbrowser.Error):
        opened = False
    if not opened:
        print("Не удалось открыть браузер. Отчёт можно открыть по указанному пути.", file=sys.stderr)
    return int(bool(failed))


if __name__ == "__main__":
    sys.exit(main())
