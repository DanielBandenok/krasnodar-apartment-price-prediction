"""
Парсер вторичного жилья с Циана.

    pip install playwright
    playwright install chromium
    python cian_light.py "https://krasnodar.cian.ru/cat.php?..." --pages 50 --out data

Циан отдаёт максимум ~54 страницы (≈1500 объявлений) на один поиск. Требуется несколько запусков
"""
import argparse
import csv
import json
import random
import re
import time
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from playwright.sync_api import sync_playwright

COLUMNS = [
    "cian_id", "url", "price", "mortgage_allowed", "rooms_count", "flat_type", "total_area",
    "living_area", "kitchen_area", "floor", "floors_total", "house_material", "build_year",
    "parking_type", "passenger_lifts", "cargo_lifts", "loggias", "balconies", "has_furniture",
    "is_apartments", "address", "district", "microdistrict", "street", "house_number",
    "lat", "lng", "repair_text", "description", "created_date",
]
PHONE_RE = re.compile(r"(?:\+7|8)[\s\-()]*\d{3}[\s\-()]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}")
# Продавцы пишут слова вперемешку латиницей и кириллицей (пpоcторной), приводим к кириллице
LATIN_TO_CYR = str.maketrans("aceopxykmthbABCEHKMOPTXY", "асеорхукмтнвАВСЕНКМОРТХУ")
REPAIR_RULES = [(name, re.compile(rx)) for name, rx in [
    ("none", r"без ремонта|без отделки|черновая|предчистов|под чистовую|white ?box|вайт ?бокс|"
             r"(?<!не )требу\w* (?:косметическ\w* |капитальн\w* )?ремонт|нужен ремонт|"
             r"нуждается в (?:косметическ\w* |капитальн\w* )?ремонте|под ремонт"),
    ("designer", r"дизайнерск\w*|авторск\w* (?:ремонт|дизайн)"),
    ("euro", r"евро\s*-?\s*ремонт\w*|ремонт\w*\s+(?:в\s+стиле\s+)?евро"),
    ("cosmetic", r"косметическ\w*"),
    ("good", r"ремонт"),
]]


def repair_type(title, desc):
    """Ремонт по тексту заголовка и описания; None, если не упомянут."""
    text = f"{title or ''} {desc or ''}".translate(LATIN_TO_CYR).lower().replace("ё", "е")
    return next((name for name, rx in REPAIR_RULES if rx.search(text)), None)


def g(d, *path):
    for key in path:
        d = d.get(key) if isinstance(d, dict) else None
    return d


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def addr_part(geo, typ):
    for a in geo.get("address") or []:
        if a.get("type") == typ:
            return a.get("fullName") or a.get("name")
    return None


def is_share_or_room(o):
    """Доля или комната: по полям Циана (category / shareAmount / roomArea / roomsForSaleCount)."""
    cat = str(o.get("category") or "").lower()
    share = str(o.get("shareAmount") or "").strip().lower()
    return ("share" in cat or "room" in cat or bool(o.get("roomArea")) or bool(o.get("roomsForSaleCount"))
            or share not in ("", "1/1", "1", "100", "100%"))


def make_row(o):
    geo = o.get("geo") or {}
    url, desc, created = o.get("fullUrl"), o.get("description"), o.get("creationDate")
    rooms = o.get("roomsCount")
    if rooms is None and o.get("flatType") in ("studio", "openPlan"):
        rooms = 0
    year = g(o, "building", "buildYear") or g(o, "newbuilding", "house", "finishDate", "year")
    if year and year > time.localtime().tm_year + 1:  # нереальный год -> пусто
        year = None
    return {
        "cian_id": o.get("cianId") or o.get("id"),
        "url": url.split("?")[0] if isinstance(url, str) else url,
        "price": g(o, "bargainTerms", "priceRur") or g(o, "bargainTerms", "price"),
        "mortgage_allowed": g(o, "bargainTerms", "mortgageAllowed"),
        "rooms_count": rooms,
        "flat_type": o.get("flatType"),
        "total_area": num(o.get("totalArea")),
        "living_area": num(o.get("livingArea")),
        "kitchen_area": num(o.get("kitchenArea")),
        "floor": o.get("floorNumber"),
        "floors_total": g(o, "building", "floorsCount"),
        "house_material": g(o, "building", "materialType"),
        "build_year": year,
        "parking_type": g(o, "building", "parking", "type"),
        "passenger_lifts": g(o, "building", "passengerLiftsCount"),
        "cargo_lifts": g(o, "building", "cargoLiftsCount"),
        "loggias": o.get("loggiasCount"),
        "balconies": o.get("balconiesCount"),
        "has_furniture": o.get("hasFurniture"),
        "is_apartments": o.get("isApartments"),
        "address": ", ".join(a.get("fullName") or a.get("name") or ""
                             for a in (geo.get("address") or [])) or geo.get("userInput"),
        "district": addr_part(geo, "okrug") or addr_part(geo, "raion"),
        "microdistrict": addr_part(geo, "mikroraion"),
        "street": addr_part(geo, "street"),
        "house_number": addr_part(geo, "house"),
        "lat": g(geo, "coordinates", "lat"),
        "lng": g(geo, "coordinates", "lng"),
        "repair_text": repair_type(o.get("title"), desc),
        "description": PHONE_RE.sub("[phone]", desc).replace("\n", " ") if isinstance(desc, str) else desc,
        "created_date": created[:10] if isinstance(created, str) else None,  # дата создания объявления
    }


def set_page(url, n):
    parts = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "p"]
    return urlunparse(parts._replace(query=urlencode(q + [("p", str(n))])))


def walk(node, out):
    if isinstance(node, list):
        if node and all(isinstance(x, dict) and ("cianId" in x or ("bargainTerms" in x and "id" in x))
                        for x in node):
            out.extend(node)
            return
        for x in node:
            walk(x, out)
    elif isinstance(node, dict):
        for v in node.values():
            walk(v, out)


def get_offers(page):
    offers = []
    try:
        walk(page.evaluate("() => window._cianConfig || null"), offers)
    except Exception:
        pass
    if not offers:
        html, dec = page.content(), json.JSONDecoder()
        for m in re.finditer(r"_cianConfig\['frontend-serp'\]\s*=\s*", html):
            try:
                walk(dec.raw_decode(html, m.end())[0], offers)
            except ValueError:
                pass
    return list({o.get("cianId") or o.get("id"): o for o in offers}.values())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("url", help="URL поиска с Циана (вторичка, нужный город и цены)")
    ap.add_argument("--pages", type=int, default=50, help="сколько страниц выдачи (максимум ~54)")
    ap.add_argument("--out", default="data", help="имя выходного файла без .csv")
    ap.add_argument("--keep-all", action="store_true", help="не пропускать доли и комнаты")
    ap.add_argument("--min-delay", type=float, default=6)
    ap.add_argument("--max-delay", type=float, default=13)
    args = ap.parse_args()

    seen, total = set(), 0
    with open(f"{args.out}.csv", "w", newline="", encoding="utf-8-sig") as f, sync_playwright() as pw:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        browser = pw.chromium.launch(headless=False)
        page = browser.new_context(locale="ru-RU").new_page()
        try:
            for n in range(1, args.pages + 1):
                try:
                    page.goto(set_page(args.url, n), wait_until="domcontentloaded", timeout=60000)
                    page.wait_for_function("() => /объявлен/i.test(document.title)", timeout=20000)
                except Exception:
                    pass
                page.wait_for_timeout(1500)
                offers, stop = get_offers(page), False
                while not offers:
                    cmd = input(f"[стр. {n}] объявлений не найдено (капча?). Реши её в окне "
                                f"и нажми Enter (q = закончить): ").strip().lower()
                    if cmd == "q":
                        stop = True
                        break
                    offers = get_offers(page)
                if stop:
                    break
                new = [o for o in offers if (o.get("cianId") or o.get("id")) not in seen]
                if not new:
                    print(f"[стр. {n}] новых объявлений нет, конец выдачи")
                    break
                skipped = 0
                for o in new:
                    seen.add(o.get("cianId") or o.get("id"))
                    if not args.keep_all and is_share_or_room(o):
                        skipped += 1
                        continue
                    writer.writerow(make_row(o))
                    total += 1
                f.flush()
                print(f"[стр. {n}] +{len(new) - skipped}, пропущено долей/комнат: {skipped}, всего {total}")
                time.sleep(random.uniform(args.min_delay, args.max_delay))
        except KeyboardInterrupt:
            print("Остановлено, собранное уже сохранено")
        finally:
            browser.close()
    print(f"Готово: {total} объявлений -> {args.out}.csv")


if __name__ == "__main__":
    main()
