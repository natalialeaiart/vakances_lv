"""
Бот вакансий: cv.lv, cvmarket.lv, ss.lv, megadarbs.lv, prakse.lv, NVA (data.gov.lv)
Раз в день собирает вакансии, фильтрует по config.json и сохраняет в data/jobs.json.
Страница index.html читает этот файл и показывает ленту.
"""
import csv
import io
import json
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

ROOT = Path(__file__).parent
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
DATA_FILE = ROOT / "data" / "jobs.json"
TZ = ZoneInfo("Europe/Riga")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/130.0 Safari/537.36",
    "Accept-Language": "lv,en;q=0.8,ru;q=0.6",
}
PAUSE = 1.2  # секунд между запросами к одному сайту


# ---------- сопоставление слов ----------

def make_pattern(words):
    """Короткие слова (<=4 символа) — только целиком, длинные — как часть слова."""
    parts = []
    for w in words:
        w = w.strip().lower()
        if not w:
            continue
        esc = re.escape(w)
        if len(w) <= 4:
            parts.append(rf"(?<!\w){esc}(?!\w)")
        else:
            parts.append(esc)
    return re.compile("|".join(parts), re.IGNORECASE) if parts else None


def whole_words(words):
    parts = [rf"(?<!\w){re.escape(w.lower())}(?!\w)" for w in words if w.strip()]
    return re.compile("|".join(parts), re.IGNORECASE) if parts else None


GROUPS = []
for g in CONFIG["groups"]:
    GROUPS.append({
        "id": g["id"],
        "title": make_pattern(g["title"]),
        "desc": make_pattern(g.get("description", [])),
    })
EXCLUDE = make_pattern(CONFIG["exclude_title"])
REMOTE = make_pattern(CONFIG["remote_words"])
HYBRID = make_pattern(CONFIG["hybrid_words"])
CITIES = whole_words(CONFIG["allowed_cities"])
UNKNOWN_LOC = {w.lower() for w in CONFIG["unknown_location_words"]}


def classify(job):
    """Возвращает (группы, совпало_по_описанию); группы могут быть пустыми.
    None — профессия из списка исключений."""
    # у ss.lv название — начало текста объявления, поэтому добавляем профессию из раздела
    title = f'{job["title"]} {job.get("profession", "")}'
    desc = job["description"]
    if EXCLUDE and EXCLUDE.search(title):
        return None
    groups, by_desc = [], False
    for g in GROUPS:
        if g["title"] and g["title"].search(title):
            groups.append(g["id"])
    if not groups:
        for g in GROUPS:
            if g["desc"] and g["desc"].search(desc):
                groups.append(g["id"])
        by_desc = bool(groups)
    return groups, by_desc


def full_remote(job):
    """«Точно полностью удалённо»: так сказано в поле самого сайта, в названии или в месте работы.
    Описание не считаем; у ss.lv название — это текст объявления, поэтому ss.lv сюда не берём."""
    rt = job.get("remote_type")
    if rt:
        return rt == "FULLY_REMOTE"
    if job.get("source") == "ss.lv":
        return False
    text = f'{job["title"]} {job["location"]}'
    if HYBRID and HYBRID.search(text):
        return False
    return bool(REMOTE and REMOTE.search(text))


def location_tags(job):
    """Удалёнка — вся Латвия; офис/гибрид — только разрешённые города; без города — оставляем."""
    text = f'{job["title"]} {job["description"]} {job["location"]}'
    tags = []
    remote = bool(REMOTE and REMOTE.search(text)) or job.get("remote_type") == "FULLY_REMOTE"
    hybrid = bool(HYBRID and HYBRID.search(text)) or job.get("remote_type") == "HYBRID"
    loc = job["location"].strip().lower()
    if remote:
        tags.append("remote")
    if hybrid:
        tags.append("hybrid")
    if remote:
        return tags
    if CITIES and CITIES.search(loc):
        return tags
    if loc in UNKNOWN_LOC:
        return tags + ["no_city"]
    return None  # другой город, не удалёнка


# ---------- общее ----------

def clean(s):
    return re.sub(r"\s+", " ", (s or "").replace("\xa0", " ")).strip()


def short(s, n):
    s = clean(s)
    return s if len(s) <= n else s[:n].rsplit(" ", 1)[0] + "…"


def make_session():
    """Сессия с повтором при обрыве связи: 2 повтора с паузой ~5 и ~10 секунд."""
    s = requests.Session()
    retry = Retry(total=2, connect=2, read=2, backoff_factor=5,
                  status_forcelist=(429, 500, 502, 503, 504), allowed_methods=("GET",),
                  raise_on_status=False)
    s.mount("https://", HTTPAdapter(max_retries=retry))
    return s


def get(session, url, headers=None, **kw):
    r = session.get(url, headers=headers or HEADERS, timeout=(10, 30), **kw)
    r.raise_for_status()
    time.sleep(PAUSE)
    return r


REL = re.compile(r"pirms\s+(?:(\d+)\s+)?(min|stund|dien|nedēļ|mēneš|mēnes)", re.IGNORECASE)


def posted_date(text, today):
    """«pirms 5 dienām», «pirms nedēļas», «vakar» → дата."""
    t = text.lower()
    if "vakar" in t:
        return today - timedelta(days=1)
    m = REL.search(t)
    if not m:
        return today
    n, unit = int(m.group(1) or 1), m.group(2).lower()
    if unit.startswith("dien"):
        return today - timedelta(days=n)
    if unit.startswith("nedēļ"):
        return today - timedelta(weeks=n)
    if unit.startswith("mēne"):
        return today - timedelta(days=30 * n)
    return today  # минуты / часы


# ---------- cv.lv (открытый JSON поиска сайта) ----------

def collect_cvlv(session, today):
    api = "https://www.cv.lv/api/v1"
    loc = get(session, f"{api}/locations-service/list").json()
    # towns приходит списком, counties/countries — словарём {"id": {...}}
    def names(key):
        items = loc.get(key) or []
        if isinstance(items, dict):
            items = items.values()
        return {x["id"]: x["name"] for x in items if isinstance(x, dict)}
    towns, counties, countries = names("towns"), names("counties"), names("countries")

    jobs, offset, total = [], 0, None
    while total is None or offset < total:
        d = get(session, f"{api}/vacancy-search-service/search",
                params={"limit": 100, "offset": offset, "sorting": "LATEST"}).json()
        total = d.get("total", 0)
        batch = d.get("vacancies") or []
        if not batch:
            break
        for v in batch:
            title = clean(v.get("positionTitle"))
            if v.get("countryId") not in (None, 101):  # 101 = Латвия
                location = countries.get(v["countryId"], "ārzemes")
            else:
                location = towns.get(v.get("townId")) or counties.get(v.get("countyId")) or ""
            content = clean(v.get("positionContent"))
            if content.lower().startswith(title.lower()):
                content = content[len(title):]
            dates = [x for x in (v.get("publishDate"), v.get("renewedDate")) if x]
            posted = max(datetime.fromisoformat(x).astimezone(TZ).date() for x in dates) if dates else today
            jobs.append({
                "id": f'cv-{v["id"]}',
                "title": title,
                "url": f'https://www.cv.lv/lv/vacancy/{v["id"]}',
                "company": clean(v.get("employerName")),
                "location": location,
                "description": short(content, 300),
                "source": "CV.lv",
                "posted": posted.isoformat(),
                # «Termiņa beigas»: последний день, когда вакансия действует
                "expires": (v.get("expirationDate") or "")[:10],
                "remote_type": v.get("remoteWorkType") or "",
            })
        offset += len(batch)
        print(f"  cv.lv: {offset}/{total}")
    # вся база получена → пропавшие с cv.lv можно удалять
    complete = bool(total) and offset >= total * 0.95
    return jobs, (lambda j: complete)


# ---------- cvmarket.lv (поиск по словам из config.json) ----------

def cvmarket_city(art, title, company):
    """Город в карточке CVMarket идёт строкой сразу после названия компании."""
    parts = [clean(s) for s in art.stripped_strings]
    if company in parts:
        nxt = parts[parts.index(company) + 1:parts.index(company) + 2]
        if nxt and nxt[0] != title and "€" not in nxt[0] \
                and not re.match(r"(pirms|atliku|vakar|šodien|vip|jauns)", nxt[0], re.I):
            return nxt[0]
    return ""


def collect_cvmarket(session, today):
    base = "https://www.cvmarket.lv"
    jobs, ok, errors, capped = [], 0, 0, 0
    max_pages = CONFIG.get("cvmarket_max_pages", 10)
    for q in all_queries():
        n = 0
        for page in range(max_pages):
            params = {"op": "search", "search[keyword]": q}
            if page:  # start=0 сайт понимает как «без поиска» и отдаёт всю базу
                params["start"] = page * 30
            try:
                r = get(session, f"{base}/darba-piedavajumi", params=params)
            except requests.HTTPError as e:
                if page == 0:  # следующей страницы нет — это не ошибка
                    errors += 1
                    print(f"  ! cvmarket {q!r}: {e}", file=sys.stderr)
                break
            ok += page == 0
            soup = BeautifulSoup(r.content, "html.parser")
            arts = soup.select('article[data-component="jobad"]')
            for art in arts:
                a = art.select_one("a.jobad-url")
                h = art.select_one("h2")
                if not a or not h:
                    continue
                job_id = art.get("data-component-jobid") or re.sub(r"\D", "", a["href"][-12:])
                comp = art.select_one(".job-company")
                title = clean(h.get_text(" "))
                company = clean(comp.get_text(" ")) if comp else ""
                city = art.select_one(".location")
                location = (clean(city.get_text(" ")) if city else "") or cvmarket_city(art, title, company)
                when = next((s.get_text(strip=True) for s in art.select("span")
                             if re.match(r"(pirms|vakar|šodien)", s.get_text(strip=True), re.I)), "")
                # «atlikušas 2 dienas» / «atlikusi 1 diena» → последний день вакансии
                left = re.search(r"atliku\w*\s+(\d+)\s+dien", art.get_text(" "), re.I)
                expires = (today + timedelta(days=int(left.group(1)))).isoformat() if left else ""
                href = a["href"]
                jobs.append({
                    "id": f"cvm-{job_id}",
                    "title": title,
                    "url": href if href.startswith("http") else base + href,
                    "company": company,
                    "location": location,
                    "description": "",
                    "source": "CVMarket.lv",
                    "posted": posted_date(when, today).isoformat(),
                    "expires": expires,
                })
                n += 1
            if len(arts) < 30:
                break  # последняя страница
        else:
            capped += 1  # дошли до лимита страниц — дальше не смотрели
        print(f"  cvmarket {q!r}: {n}")
    if not ok and errors:
        raise RuntimeError(f"все {errors} запросов к cvmarket.lv с ошибкой")
    # удалять пропавшие можно, только если каждый поиск просмотрен до конца
    complete = not errors and not capped
    return jobs, (lambda j: complete)


# ---------- ss.lv (разделы профессий из config.json) ----------

def collect_ss(session, today):
    base = "https://www.ss.lv"
    jobs, complete_sections = [], set()
    for section, profession in CONFIG.get("ss_sections", {}).items():
        url = f"{base}/lv/work/are-required/{section}/"
        # даты берём из RSS этого же раздела
        dates = {}
        try:
            rss = ET.fromstring(get(session, url + "rss/").content)
            for it in rss.iter("item"):
                link, pub = it.findtext("link", "").strip(), it.findtext("pubDate", "").strip()
                if link and pub:
                    dates[link] = parsedate_to_datetime(pub).astimezone(TZ).date()
        except Exception as e:
            print(f"  ! ss.lv {section} rss: {e}", file=sys.stderr)

        n, ids = 0, set()
        for page in range(1, 11):
            page_url = url if page == 1 else f"{url}page{page}.html"
            r = get(session, page_url)
            if page > 1 and r.url.rstrip("/") != page_url.rstrip("/"):
                complete_sections.add(section)  # за последней страницей ss.lv отправляет на первую
                break
            soup = BeautifulSoup(r.content, "html.parser")
            new = 0
            for tr in soup.select('tr[id^="tr_"]'):
                if not tr["id"][3:].isdigit():
                    continue  # рекламные строки
                a = tr.select_one("a.am")
                if not a or tr["id"] in ids:
                    continue
                ids.add(tr["id"])
                new += 1
                text = clean(a.get_text(" "))
                region = tr.select_one(".ads_region")
                cells = tr.find_all("td", recursive=False)
                link = base + a["href"]
                jobs.append({
                    "id": f'ss-{tr["id"][3:]}',
                    "title": short(text, 110),
                    "url": link,
                    "company": clean(cells[3].get_text(" ")) if len(cells) >= 5 else "",
                    "location": clean(region.get_text(" ")) if region else "",
                    "description": text if len(text) > 110 else "",
                    "source": "ss.lv",
                    "posted": dates.get(link, today).isoformat(),
                    "profession": profession,
                })
                n += 1
            if not new or not soup.select_one(f'a.navi[href$="/{section}/page{page + 1}.html"]'):
                complete_sections.add(section)  # следующей страницы нет
                break
        print(f"  ss.lv {section}: {n}")

    def removable(j):
        """Удалять пропавшее с ss.lv можно, если его раздел просмотрен до конца."""
        m = re.search(r"/are-required/([^/]+)/", j.get("url", ""))
        return bool(m) and m.group(1) in complete_sections
    return jobs, removable


# ---------- megadarbs.lv (вся лента по 20 на странице) ----------

def match_key(title, location):
    """Megadarbs повторяет вакансии NVA: одинаковое название и город → одна вакансия."""
    return f"{title.lower()}|{location.lower()}"


def collect_megadarbs(session, today):
    base = "https://megadarbs.lv"
    jobs, ids, complete = [], set(), False
    for page in range(1, CONFIG.get("megadarbs_max_pages", 100) + 1):
        r = get(session, f"{base}/vakances", params={"page": page} if page > 1 else None)
        soup = BeautifulSoup(r.content, "html.parser")
        arts = soup.select("main article")
        for art in arts:
            a = art.select_one('h2 a[href^="/vakances/"]')
            m = re.match(r"/vakances/(\d+)", a["href"]) if a else None
            if not m or m.group(1) in ids:
                continue
            ids.add(m.group(1))
            title = clean(a.get_text(" "))
            # строка под названием: «Компания · Город · klātienē» или «Privātpersona · Attālināti»
            meta = next((p for p in art.select("p") if "€" not in p.get_text()), None)
            parts = [clean(s) for s in meta.stripped_strings] if meta else []
            parts = [p for p in parts if p and p != "·"]
            company = parts[0] if parts else ""
            where = parts[-1] if len(parts) > 1 else ""
            city, _, mode = where.partition("·")
            city, mode = clean(city), clean(mode).lower()
            remote_type = ""
            if city.lower().startswith("attālināt"):
                remote_type, city = "FULLY_REMOTE", ""
            elif "hibrīd" in mode:
                remote_type = "HYBRID"
            elif "klātien" in mode:
                remote_type = "ON_SITE"
            when = art.find("span", title=re.compile(r"^\d{2}\.\d{2}\.\d{4}$"))
            posted = datetime.strptime(when["title"], "%d.%m.%Y").date() if when else today
            jobs.append({
                "id": f"mega-{m.group(1)}",
                "title": title,
                "url": base + a["href"],
                "company": company,
                "location": city,
                "description": "",
                "source": "Megadarbs.lv",
                "posted": posted.isoformat(),
                "remote_type": remote_type,
                "match_key": match_key(title, city),
            })
        print(f"  megadarbs стр. {page}: {len(arts)}")
        if len(arts) < 20:
            complete = page > 1 or bool(arts)
            break
    return jobs, (lambda j: complete)


# ---------- prakse.lv (практики и работа для начинающих) ----------

def collect_prakse(session, today):
    base = "https://www.prakse.lv"
    jobs, ids, total, page = [], set(), None, 1
    while page and page <= 30:
        d = get(session, f"{base}/vacancies/{page}/0/0/0/0",
                headers={**HEADERS, "X-Requested-With": "XMLHttpRequest"}).json()
        total = d.get("totalItemsCount", total)
        soup = BeautifulSoup("".join(d.get("items") or []), "html.parser")
        for item in soup.select("section.item"):
            a = item.select_one("h2 a")
            m = re.search(r"/vacancy/(\d+)", a["href"]) if a else None
            if not m or m.group(1) in ids:
                continue
            ids.add(m.group(1))
            comp = item.select_one("h5")
            info = item.select_one("ul.item-middle-additional")
            info = clean(info.get_text(" ")) if info else ""   # «Darbs • līdz 14.01.2027 • Rīga, Latvia»
            bits = [clean(b) for b in info.split("•")]
            till = re.search(r"(\d{2})\.(\d{2})\.(\d{4})", info)
            place = bits[-1] if len(bits) > 1 and not re.search(r"\d{2}\.\d{2}\.\d{4}", bits[-1]) else ""
            place = re.sub(r",\s*(Latvia|Latvija)$", "", place, flags=re.I)
            jobs.append({
                "id": f"prakse-{m.group(1)}",
                "title": clean(a.get_text(" ")),
                "url": a["href"] if a["href"].startswith("http") else base + a["href"],
                "company": clean(comp.get_text(" ")) if comp else "",
                "location": place,
                "description": bits[0] if bits else "",   # «Prakse» или «Darbs»
                "source": "Prakse.lv",
                "posted": today.isoformat(),  # в списке даты нет — считаем днём, когда бот её увидел
                "expires": f"{till.group(3)}-{till.group(2)}-{till.group(1)}" if till else "",
            })
        nxt = re.search(r"/vacancies/(\d+)", d.get("nextPage") or "")
        page = int(nxt.group(1)) if nxt else None
        print(f"  prakse.lv: {len(jobs)}/{total}")
    complete = bool(total) and len(jobs) >= total * 0.95
    return jobs, (lambda j: complete)


# ---------- NVA (официальные открытые данные, data.gov.lv, обновляются каждый день) ----------

def nva_city(address):
    """«Gaujas iela 33A, Ādaži, Ādažu nov.» → «Ādaži»; без города — «Ādažu nov.»."""
    parts = [clean(p) for p in address.split(",") if clean(p)]
    names = [p for p in parts if not re.search(r"\d", p)]
    towns = [p for p in names if not re.search(r"\b(nov|pag)\.?$", p, re.I)]
    return (towns or names or [""])[-1]


def collect_nva(session, today):
    pkg = get(session, "https://data.gov.lv/dati/api/3/action/package_show",
              params={"id": CONFIG.get("nva_dataset", "cb6831cb-1d89-44a3-b889-b43c411df4fe")}).json()
    res = next(r for r in pkg["result"]["resources"] if (r.get("format") or "").upper() == "CSV")
    text = get(session, res["url"]).content.decode("utf-8-sig")
    jobs = []
    for row in csv.DictReader(io.StringIO(text)):
        nr = clean(row.get("Vakances_Nr"))
        raw = clean(row.get("Vakances_nosaukums"))
        if not nr or not raw:
            continue
        title = raw[:1].upper() + raw[1:].lower() if raw.isupper() else raw
        city = nva_city(row.get("Vieta") or "")
        link = clean(row.get("Vakances_paplasinats_apraksts"))
        lo, hi = clean(row.get("Alga_no")), clean(row.get("Alga_lidz"))
        money = lambda x: f"{float(x):.0f}" if re.match(r"^\d+(\.\d+)?$", x) else x
        salary = (f"{money(lo)}–{money(hi)} €" if lo and hi and lo != hi else f"{money(lo or hi)} €") if (lo or hi) else ""
        jobs.append({
            "id": f"nva-{nr}",
            "title": title,
            "url": link if link.startswith("http") else "https://cvvp.nva.gov.lv/#/pub/vakances",
            "company": "",  # в открытых данных только регистрационный номер работодателя
            "location": city,
            "description": " · ".join(x for x in (clean(row.get("Vakances_kategorija")), salary,
                                                  clean(row.get("Slodzes_tips"))) if x),
            "source": "NVA.gov.lv",
            "posted": clean(row.get("Aktualizacijas_datums"))[:10] or today.isoformat(),
            "expires": clean(row.get("Pieteiksanas_termins"))[:10],
            "match_key": match_key(title, city),
        })
    print(f"  NVA: {len(jobs)} (файл {(res.get('last_modified') or '')[:10]})")
    complete = len(jobs) > 0
    return jobs, (lambda j: complete)


def all_queries():
    qs = []
    for g in CONFIG["groups"]:
        qs += g["search"]
    qs += CONFIG.get("extra_searches", [])
    seen, out = set(), []
    for q in qs:
        k = q.lower()
        if k not in seen:
            seen.add(k)
            out.append(q)
    return out


# порядок важен: Megadarbs раньше NVA — из двух копий одной вакансии остаётся карточка Megadarbs
# (там есть название компании), а срок подачи берётся из NVA
SOURCES = {"cv.lv": collect_cvlv, "cvmarket.lv": collect_cvmarket, "ss.lv": collect_ss,
           "megadarbs.lv": collect_megadarbs, "prakse.lv": collect_prakse, "nva.gov.lv": collect_nva}


def dedupe_key(j):
    """Одна вакансия на двух сайтах. Без компании (NVA) различаем по городу."""
    return (j["title"].lower(), j["company"].lower() or "@" + j["location"].lower())


# ---------- сбор ----------

def main():
    now = datetime.now(TZ)
    today = now.date()
    session = make_session()
    found, keys, failed = {}, set(), []
    matched_by = {}  # match_key → id (Megadarbs ↔ NVA)
    seen = {}       # источник → все id, которые он вернул сегодня
    removable = {}  # источник → можно ли удалить пропавшую вакансию
    counts = {}     # источник → сколько объявлений вернул

    prev_data = json.loads(DATA_FILE.read_text(encoding="utf-8")) if DATA_FILE.exists() else {}
    prev_counts = prev_data.get("source_counts", {})

    enabled = CONFIG.get("sources", {k: True for k in SOURCES})
    for name, collect in SOURCES.items():
        if not enabled.get(name, False):
            continue
        print(f"== {name}")
        try:
            jobs, can_remove = collect(session, today)
        except Exception as e:
            failed.append(name)
            print(f"  ! {name} не ответил: {e}", file=sys.stderr)
            continue
        counts[name] = len(jobs)
        seen[name] = {j["id"] for j in jobs}
        # защита: если сайт вдруг вернул меньше половины обычного (сменилась вёрстка и т. п.),
        # ничего с него не удаляем
        if len(jobs) < prev_counts.get(name, 0) * 0.5:
            print(f"  ! {name}: {len(jobs)} объявлений вместо обычных {prev_counts[name]} — "
                  f"пропавшие сегодня не удаляю", file=sys.stderr)
            counts[name] = prev_counts[name]  # не занижаем «норму» из-за сбоя
        else:
            removable[name] = can_remove
        added = 0
        for j in jobs:
            # одна и та же вакансия может быть на двух сайтах
            key = dedupe_key(j)
            mk = j.get("match_key")
            if mk and mk in matched_by:
                twin = found[matched_by[mk]]
                if j.get("expires") and not twin.get("expires"):
                    twin["expires"] = j["expires"]  # срок подачи из NVA для карточки Megadarbs
                continue
            if j["id"] in found or key in keys:
                continue
            found[j["id"]] = j
            keys.add(key)
            if mk:
                matched_by[mk] = j["id"]
            added += 1
        print(f"  {name}: {len(jobs)} объявлений, новых в выборке {added}")

    if not found:
        sys.exit("Ни один источник не ответил — данные не обновлены.")

    # слияние с прошлыми днями (старые тоже перепроверяются — если вы поменяли config.json)
    old = {j["id"]: j for j in prev_data.get("jobs", [])}

    # вакансии, которых сегодня нет на сайте, где их нашли, — удаляем
    gone = 0
    for jid, j in list(old.items()):
        src = j.get("source", "").lower()
        if src in removable and jid not in seen[src] and removable[src](j):
            del old[jid]
            gone += 1

    # «новое сегодня» — только опубликованное не раньше чем за день до прошлого запуска; более
    # старое, которое бот раньше не брал (например, из-за срока архива), идёт в архив под датой
    # публикации
    prev_run = prev_data.get("today")
    fresh_from = (date.fromisoformat(prev_run) - timedelta(days=1)).isoformat() if prev_run else ""
    for jid, j in found.items():
        prev = old.get(jid, {})
        first = j["posted"] if j["posted"] < fresh_from else today.isoformat()
        j["first_seen"] = prev.get("first_seen", first)
        j["posted"] = min(j["posted"], prev.get("posted", j["posted"]))
        old[jid] = j

    # фильтры
    cutoff = (today - timedelta(days=CONFIG["archive_days"])).isoformat()
    jobs = []
    for j in old.values():
        if j["posted"] < cutoff:
            continue
        if j.get("expires") and j["expires"] < today.isoformat():
            continue  # срок вакансии вышел, даже если сайт её ещё показывает
        c = classify(j)
        if c is None:
            continue  # профессия из списка исключений
        loc = location_tags(j)
        if loc is None:
            continue
        groups, by_desc = c
        fr = "hybrid" not in loc and full_remote(j)
        if not groups and not fr:
            continue  # вне групп берём только точно удалённые — для вкладки «Полностью удалённо»
        j["groups"] = groups
        if fr:
            loc = ["full_remote" if t == "remote" else t for t in loc]
            if "full_remote" not in loc:
                loc.insert(0, "full_remote")
        j["tags"] = loc + (["by_desc"] if by_desc else [])
        jobs.append(j)
    jobs.sort(key=lambda j: (j["first_seen"], j["posted"]), reverse=True)
    # одна и та же вакансия с двух сайтов — оставляем одну
    uniq, keys = [], set()
    for j in jobs:
        key, mk = dedupe_key(j), j.get("match_key")
        if key not in keys and (not mk or mk not in keys):
            keys.add(key)
            if mk:
                keys.add(mk)
            uniq.append(j)
    jobs = uniq
    matched = [j for j in jobs if j["first_seen"] == today.isoformat()]

    DATA_FILE.parent.mkdir(exist_ok=True)
    DATA_FILE.write_text(json.dumps({
        "updated": now.strftime("%Y-%m-%d %H:%M"),
        "today": today.isoformat(),
        "archive_days": CONFIG["archive_days"],
        "source_counts": {**prev_counts, **counts},
        "groups": [{"id": g["id"], "name": g["name"]} for g in CONFIG["groups"]],
        "jobs": jobs,
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"Просмотрено: {len(found)}, подошло сегодня: {len(matched)}, в ленте: {len(jobs)}, "
          f"удалено пропавших: {gone}" + (f". Не ответили: {', '.join(failed)}" if failed else ""))


if __name__ == "__main__":
    main()
