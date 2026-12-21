"""İş ilanı radarı — şirketlerin kendi kariyer sitelerinden İstanbul ilanlarını toplar.

Çalıştırma:  python scraper/run.py
Çıktı:       data/jobs.json  (ilanlar + "bana uygun" değerlendirmesi)
             data/status.json (her kaynağın durumu)

Desteklenen kaynaklar: Workday, SAP SuccessFactors, Phenom. Yalnızca herkese açık arama
servisleri kullanılır; istekler arasında bekleme yapılır.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

try:  # Windows sertifika deposunu kullan (eksik ara sertifikalı siteler, ör. İş Bankası)
    import truststore
    truststore.inject_into_ssl()
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config"
DATA = ROOT / "data"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
DELAY = 1.5          # istekler arası bekleme (saniye)
SOURCE_GAP = 2       # kaynaklar arası bekleme (saniye)
TIMEOUT = 25
MAX_PER_SOURCE = 150
WORKERS = 8           # aynı anda taranan farklı sunucu sayısı
CLOUD = os.environ.get("RADAR_CLOUD") == "1"   # GitHub sunucusunda: Workday hız sınırına takılmamak için yavaş mod  # bir kaynaktan en fazla bu kadar ilan detayı çekilir
if CLOUD:
    DELAY = 2.5
T0 = time.time()
WD_BUDGET = 35 * 60   # bulutta Workday icin en fazla bu kadar sure; kalanlar eski ilanlariyla kalir


# ----------------------------------------------------------------------------- yardımcılar

def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def strip_html(s: str) -> str:
    if not s:
        return ""
    s = re.sub(r"(?i)<\s*(br|/p|/li|/div|/h\d)\s*/?>", "\n", s)
    s = re.sub(r"(?i)<li[^>]*>", "\n• ", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n", s)
    return s.strip()


class Http:
    def __init__(self) -> None:
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.8"})
        self.last = 0.0

    def _wait(self) -> None:
        gap = time.time() - self.last
        if gap < DELAY:
            time.sleep(DELAY - gap)
        self.last = time.time()

    def _send(self, method: str, url: str, **kw) -> requests.Response:
        """429/503 gelirse bekleyip tekrar dener (bulutta daha sabırlı)."""
        waits = (8,) if CLOUD else (3,)
        for attempt in range(len(waits) + 1):
            self._wait()
            r = self.s.request(method, url, timeout=TIMEOUT, **kw)
            if r.status_code not in (429, 503) or attempt == len(waits):
                r.raise_for_status()
                return r
            ra = r.headers.get("Retry-After", "")
            wait = int(ra) if ra.isdigit() else waits[attempt]
            time.sleep(min(wait, 90 if CLOUD else 5))
        r.raise_for_status()
        return r

    def get(self, url: str, **kw) -> requests.Response:
        return self._send("GET", url, **kw)

    def post_json(self, url: str, body: dict, headers: dict | None = None) -> dict:
        h = {"Accept": "application/json", "Content-Type": "application/json"}
        h.update(headers or {})
        return self._send("POST", url, json=body, headers=h).json()


# ----------------------------------------------------------------------------- kaynak listesi

def load_sources(path: Path = CONFIG / "sources.txt") -> list[dict]:
    out = []
    sector = "Diğer"
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith("## "):
            sector = line[3:].strip()
            continue
        if not line or line.startswith("#"):
            continue
        if "|" in line:
            name, url = [p.strip() for p in line.split("|", 1)]
        else:
            name, url = "", line
        src = classify(name, url)
        src["sector"] = sector
        out.append(src)
    return out


def classify(name: str, url: str) -> dict:
    low = url.lower()
    for prefix, kind in (("sr:", "smartrecruiters"), ("lever:", "lever"), ("gh:", "greenhouse")):
        if low.startswith(prefix):
            key = url.split(":", 1)[1].strip()
            return {"name": name or key, "url": key, "kind": kind, "key": key}
    for host, kind in (("kariyer.garantibbva.com.tr", "garanti"), ("kockariyerim.com", "koc"),
                       ("ik.isbank.com.tr", "isbank"), ("group.bnpparibas", "bnpp"),
                       ("amazon.jobs", "amazon"), ("jooble.org", "jooble")):
        if host in low:
            return {"name": name or host, "url": url, "kind": kind}
    if url.lower().startswith("phenom:"):
        base = url.split(":", 1)[1].strip().rstrip("/")
        base = re.sub(r"/search-results.*$", "", base)
        return {"name": name or base, "url": base, "kind": "phenom"}
    m = re.match(r"https?://([^/]+\.myworkdayjobs\.com)/(?:[a-z]{2}-[A-Z]{2}/)?([^/?#]+)", url)
    if m:
        host, site = m.group(1), m.group(2)
        tenant = host.split(".")[0]
        return {"name": name or tenant, "url": f"https://{host}/{site}", "kind": "workday",
                "host": host, "tenant": tenant, "site": site}
    if "/search" in url or "jobs.hr.cloud.sap" in url or "successfactors" in url:
        root = re.match(r"(https?://[^/]+)", url).group(1)
        return {"name": name or root, "url": root, "kind": "successfactors"}
    return {"name": name or url, "url": url, "kind": "unknown"}


# ----------------------------------------------------------------------------- Workday

LOC_HINT = re.compile(r"istanbul|İstanbul|i̇stanbul|türkiye|turkiye|turkey|\d+\s+(locations|lokasyon|konum)", re.I)


WD_SITE_GUESSES = ["External", "Careers", "careers", "External_Careers", "External_Career_Site", "ExternalCareerSite",
                   "{t}", "{T}", "{T}_Careers", "{T}Careers", "{t}_careers", "{t}careers", "jobs", "Jobs", "Search", "Global", "en-US"]
WD_HOSTS = ["wd1", "wd3", "wd5", "wd12", "wd103", "wd501"]


def _wd_probe(http: Http, host: str, tenant: str, site: str) -> bool:
    try:
        http.post_json(f"https://{host}/wday/cxs/{tenant}/{site}/jobs",
                       {"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""})
        return True
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code in (429, 503):
            raise
        return False
    except requests.RequestException:
        return False


def _wd_autofix(http: Http, src: dict) -> bool:
    """Yanlış Workday adresi için yaygın site adlarını / sunucuları dener; bulursa src'yi günceller."""
    tenant = src["tenant"]
    T = tenant[:1].upper() + tenant[1:]
    sites = [src["site"]] + [g.replace("{t}", tenant).replace("{T}", T) for g in WD_SITE_GUESSES]
    cur = src["host"].split(".")[1]
    hosts = [src["host"]] + [f"{tenant}.{w}.myworkdayjobs.com" for w in WD_HOSTS if w != cur]
    tries = 0
    for host in hosts:
        for site in (sites if host == src["host"] else sites[:6]):
            if host == src["host"] and site == src["site"]:
                continue
            tries += 1
            if tries > 30:
                return False
            if _wd_probe(http, host, tenant, site):
                src.update(host=host, site=site, url=f"https://{host}/{site}")
                src.setdefault("_debug", []).append(f"Adres otomatik düzeltildi: https://{host}/{site}")
                return True
    return False


def fetch_workday(http: Http, src: dict) -> list[dict]:
    try:
        return _fetch_workday(http, src)
    except requests.HTTPError as e:
        code = e.response.status_code if e.response is not None else 0
        if code in (400, 404, 422) and _wd_autofix(http, src):
            return _fetch_workday(http, src)
        raise


def _fetch_workday(http: Http, src: dict) -> list[dict]:
    host, tenant, site = src["host"], src["tenant"], src["site"]
    api = f"https://{host}/wday/cxs/{tenant}/{site}"
    page = f"https://{host}/{site}"
    # Tarayıcı gibi önce sayfayı aç (çerezler), sonra aramayı aynı oturumla yap
    try:
        http.get(page, headers={"Accept": "text/html,application/xhtml+xml"})
    except Exception:
        pass
    hdr = {"Origin": f"https://{host}", "Referer": page}
    found: dict[str, dict] = {}
    for q in ("Istanbul",):
        offset = 0
        while offset < 200:
            data = http.post_json(f"{api}/jobs", {"appliedFacets": {}, "limit": 20,
                                                  "offset": offset, "searchText": q}, headers=hdr)
            posts = data.get("jobPostings") or []
            for p in posts:
                path = p.get("externalPath")
                if path and path not in found and LOC_HINT.search(p.get("locationsText") or ""):
                    found[path] = p
            total = data.get("total") or 0
            offset += 20
            if not posts or offset >= total:
                break

    jobs = []
    for path, p in list(found.items())[:MAX_PER_SOURCE]:
        try:
            info = http.get(api + path, headers={"Accept": "application/json", **hdr}).json().get("jobPostingInfo", {})
        except Exception:
            info = {}
        locs = [info.get("location") or p.get("locationsText") or ""] + list(info.get("additionalLocations") or [])
        country = ((info.get("country") or {}).get("descriptor")) or ""
        loc = ", ".join(x for x in locs if x)
        if country and country.lower() not in loc.lower():
            loc = f"{loc} ({country})" if loc else country
        rid = info.get("jobReqId") or (p.get("bulletFields") or [path])[0]
        jobs.append({
            "id": f"wd:{tenant}:{rid}",
            "company": src["name"],
            "title": info.get("title") or p.get("title") or "",
            "location": loc,
            "posted": info.get("startDate") or "",
            "url": info.get("externalUrl") or f"https://{host}/{site}{path}",
            "description": strip_html(info.get("jobDescription") or ""),
        })
    return jobs


# ----------------------------------------------------------------------------- SuccessFactors

def fetch_successfactors(http: Http, src: dict) -> list[dict]:
    from bs4 import BeautifulSoup

    root = src["url"]
    rows_all: dict[str, dict] = {}
    start = 0
    while start < 200:
        r = http.get(f"{root}/search/", params={"q": "", "locationsearch": "Istanbul", "startrow": start})
        soup = BeautifulSoup(r.text, "html.parser")
        rows = soup.select("tr.data-row")
        if start == 0:
            src.setdefault("_debug", []).append(
                f"http {r.status_code}, {len(r.text)} bayt, satır={len(rows)}, "
                f"başlık={(soup.title.get_text(strip=True) if soup.title else '')[:60]}")
        if not rows:
            break
        new = 0
        for row in rows:
            a = row.select_one("a.jobTitle-link")
            if not a or not a.get("href"):
                continue
            href = a["href"]
            if href in rows_all:
                continue
            loc = row.select_one(".jobLocation")
            date = row.select_one(".jobDate")
            rows_all[href] = {"title": a.get_text(strip=True),
                              "location": loc.get_text(" ", strip=True) if loc else "",
                              "posted": date.get_text(strip=True) if date else ""}
            new += 1
        if new == 0:
            break
        start += len(rows)

    jobs = []
    for href, j in list(rows_all.items())[:MAX_PER_SOURCE]:
        url = href if href.startswith("http") else root + href
        desc = ""
        try:
            soup = BeautifulSoup(http.get(url).text, "html.parser")
            node = soup.select_one(".jobdescription, [itemprop=description], .job-description, .jobDisplay")
            desc = node.get_text("\n", strip=True) if node else ""
        except Exception:
            pass
        jobs.append({"id": f"sf:{root}:{href}", "company": src["name"], "title": j["title"],
                     "location": j["location"], "posted": j["posted"], "url": url, "description": desc})
    return jobs


# ----------------------------------------------------------------------------- Phenom

DDO = re.compile(r"phApp\.ddo\s*=\s*(\{.*?\});\s*phApp\.", re.S)


def _phenom_ddo(text: str) -> dict:
    m = DDO.search(text)
    return json.loads(m.group(1)) if m else {}


def _ph_val(html_text: str, key: str, default: str = "") -> str:
    m = re.search(rf'"?{key}"?\s*[:=]\s*"([^"]+)"', html_text)
    return m.group(1) if m else default


def fetch_phenom(http: Http, src: dict) -> list[dict]:
    """Phenom kariyer siteleri: sayfadaki ayarları okuyup /widgets servisine ülke filtresiyle sorar."""
    base = src["url"]
    root = re.match(r"(https?://[^/]+)", base).group(1)
    page = http.get(f"{base}/search-results").text
    ddo = _phenom_ddo(page)
    csrf = _ph_val(page, "csrfToken")
    endpoint = _ph_val(page, "widgetApiEndpoint", f"{root}/widgets")
    if endpoint.startswith("/"):
        endpoint = root + endpoint
    # ülke filtresinin bu sitedeki adı (Türkiye / Turkey)
    aggs = (((ddo.get("eagerLoadRefineSearch") or {}).get("data") or {}).get("aggregations")) or []
    cagg = next((a for a in aggs if isinstance(a, dict) and a.get("field") == "country"), {})
    names = re.findall(r'"(T[üu]rk[^"]*)"', json.dumps(cagg, ensure_ascii=False))
    country_vals = list(dict.fromkeys(names)) or ["Türkiye", "Turkey"]
    body = {"lang": _ph_val(page, "locale", "en_us"), "deviceType": "desktop",
            "country": _ph_val(page, "country", "us"), "pageName": "search-results",
            "ddoKey": "refineSearch", "sortBy": "", "subsearch": "", "from": 0, "jobs": True,
            "counts": True, "all_fields": ["country", "city"], "size": 50, "clearAll": False,
            "jdsource": "facets", "isSliderEnable": False,
            "pageId": _ph_val(page, "pageId", "page1"), "siteType": _ph_val(page, "siteType", "external"),
            "keywords": "", "global": True, "selected_fields": {"country": country_vals}, "locationData": {}}
    hdr = {"x-csrf-token": csrf, "Origin": root, "Referer": f"{base}/search-results"}
    found: list[dict] = []
    total = None
    while total is None or body["from"] < min(total, 300):
        data = http.post_json(endpoint, body, headers=hdr)
        rs = data.get("refineSearch") or {}
        jobs = ((rs.get("data") or {}).get("jobs")) or []
        total = rs.get("totalHits") or 0
        found.extend(jobs)
        if not jobs:
            break
        body["from"] += len(jobs)
    src.setdefault("_debug", []).append(f"ülke={country_vals}, csrf={'var' if csrf else 'yok'}, toplam={total}")

    out = []
    for j in found[:MAX_PER_SOURCE]:
        seq = j.get("jobSeqNo") or j.get("jobId")
        if not seq:
            continue
        url = f"{base}/job/{seq}"
        desc = strip_html(j.get("descriptionTeaser") or "")
        try:
            d = _phenom_ddo(http.get(url).text)
            full = (((d.get("jobDetail") or {}).get("data") or {}).get("job") or {}).get("description")
            if full:
                desc = strip_html(full)
        except Exception:
            pass
        out.append({"id": f"ph:{base}:{seq}", "company": src["name"], "title": j.get("title") or "",
                    "location": j.get("cityStateCountry") or j.get("location") or "",
                    "posted": (j.get("postedDate") or "")[:10], "url": url, "description": desc})
    return out


# ----------------------------------------------------------------------------- SmartRecruiters / Lever / Greenhouse (herkese açık API)

TR_LOC = re.compile(r"istanbul|İstanbul|i̇stanbul|türkiye|turkiye|turkey", re.I)


def fetch_smartrecruiters(http: Http, src: dict) -> list[dict]:
    key = src["key"]
    out, offset = [], 0
    while offset < 500:
        d = http.get(f"https://api.smartrecruiters.com/v1/companies/{key}/postings",
                     params={"country": "tr", "limit": 100, "offset": offset}).json()
        items = d.get("content") or []
        for p in items:
            loc = p.get("location") or {}
            where = ", ".join(x for x in (loc.get("city"), loc.get("region"), loc.get("country")) if x)
            if not TR_LOC.search(where) and (loc.get("country") or "").lower() != "tr":
                continue
            desc = ""
            try:
                det = http.get(f"https://api.smartrecruiters.com/v1/companies/{key}/postings/{p['id']}").json()
                secs = ((det.get("jobAd") or {}).get("sections")) or {}
                desc = strip_html(" ".join((v or {}).get("text", "") for v in secs.values()))
            except Exception:
                pass
            out.append({"id": f"sr:{key}:{p['id']}", "company": src["name"], "title": p.get("name") or "",
                        "location": where + (" (Türkiye)" if "tür" not in where.lower() and "turk" not in where.lower() else ""),
                        "posted": (p.get("releasedDate") or "")[:10],
                        "url": f"https://jobs.smartrecruiters.com/{key}/{p['id']}", "description": desc})
        offset += len(items)
        if len(items) < 100:
            break
    return out


def fetch_lever(http: Http, src: dict) -> list[dict]:
    key = src["key"]
    data = http.get(f"https://api.lever.co/v0/postings/{key}", params={"mode": "json"}).json()
    out = []
    for p in data:
        cats = p.get("categories") or {}
        where = " ".join([cats.get("location") or ""] + list(cats.get("allLocations") or []))
        if not TR_LOC.search(where):
            continue
        desc = strip_html((p.get("descriptionPlain") or "") + " " +
                          " ".join(strip_html(x.get("content", "")) for x in p.get("lists") or []))
        ts = p.get("createdAt")
        out.append({"id": f"lv:{key}:{p['id']}", "company": src["name"], "title": p.get("text") or "",
                    "location": cats.get("location") or where.strip(),
                    "posted": dt.datetime.fromtimestamp(ts / 1000, dt.timezone.utc).date().isoformat() if ts else "",
                    "url": p.get("hostedUrl") or "", "description": desc})
    return out


def fetch_greenhouse(http: Http, src: dict) -> list[dict]:
    key = src["key"]
    data = http.get(f"https://boards-api.greenhouse.io/v1/boards/{key}/jobs", params={"content": "true"}).json()
    out = []
    for p in data.get("jobs") or []:
        where = (p.get("location") or {}).get("name") or ""
        offices = " ".join(o.get("name", "") for o in p.get("offices") or [])
        if not TR_LOC.search(where + " " + offices):
            continue
        out.append({"id": f"gh:{key}:{p['id']}", "company": src["name"], "title": p.get("title") or "",
                    "location": where or offices, "posted": (p.get("updated_at") or "")[:10],
                    "url": p.get("absolute_url") or "", "description": strip_html(html.unescape(p.get("content") or ""))})
    return out


# ----------------------------------------------------------------------------- Türk kurumlarının kendi portalları

def _soup(text: str):
    from bs4 import BeautifulSoup
    return BeautifulSoup(text, "html.parser")


def _text(node) -> str:
    return node.get_text("\n", strip=True) if node else ""


def fetch_garanti(http: Http, src: dict) -> list[dict]:
    """kariyer.garantibbva.com.tr — Garanti BBVA ve grup şirketleri (JSON arama servisi)."""
    root = "https://kariyer.garantibbva.com.tr"
    seen, items = set(), []
    for page in range(0, 10):
        body = {"searchText": None, "locations": [], "companies": [], "jobs": [], "jobAdvertGroups": [],
                "numberOfRecordsShownOnThePage": 100, "onPageIndex": page, "sortingType": None,
                "extendedProperties": {"PriorityJobAdverts": []}}
        data = http.post_json(f"{root}/api/JobAdvert/custom/SearchJobAdverts", body)
        lst = data.get("searchJobAdvertList") or []
        new = [x for x in lst if x.get("id") not in seen]
        for x in new:
            seen.add(x.get("id"))
        items += new
        if data.get("isLastJobPage") or not new:
            break
    jobs = []
    for x in items:
        loc = ", ".join(x.get("locationList") or [])
        if not TR_IST.search(loc):
            continue
        url = root + (x.get("detailUrl") or "")
        desc = x.get("description") or ""
        try:
            soup = _soup(http.get(url).text)
            parts = [_text(n) for n in soup.select(".o-section--job-posting-text")]
            desc = "\n".join(p for p in parts if p) or desc
        except Exception:
            pass
        company = x.get("companyName") or "Garanti BBVA"
        jobs.append({"id": f"garanti:{x.get('id')}", "company": src["name"],
                     "title": x.get("name", "") + ("" if company == "Garanti BBVA" else f" ({company})"),
                     "location": loc + ", Türkiye", "posted": (x.get("publishDate") or "")[:10], "url": url,
                     "description": desc})
    return jobs


def fetch_koc(http: Http, src: dict) -> list[dict]:
    """kockariyerim.com — Koç Grubu'nun tüm şirketleri (Yapı Kredi, Arçelik/Beko, Ford Otosan, Tüpraş, Otokoç...)."""
    root = "https://www.kockariyerim.com"
    links: list[str] = []
    for page in range(1, 30):
        t = http.get(f"{root}/jobAd/list", params={"pageIndex": page}).text
        found = re.findall(r"/jobAd/[^\"'\s<>]+/[0-9a-f-]{36}", t)
        new = [l for l in dict.fromkeys(found) if l not in links]
        if not new:
            break
        links += new
    jobs = []
    for href in links[:400]:
        try:
            soup = _soup(http.get(root + href).text)
        except Exception:
            continue
        g = lambda sel: (soup.select_one(sel).get_text(" ", strip=True) if soup.select_one(sel) else "")
        loc = g(".job-location")
        if not TR_IST.search(loc):
            continue
        title = re.sub(r"\s*\|\s*Koç Kariyerim\s*$", "", g(".job-title"))
        title = re.sub(r",\s*[^,]*$", "", title) if "," in title else title
        company = g(".job-company")
        sector = "Bankacılık & Finans" if re.search(r"yap[ıi] ?kredi|koç ?finans|koc ?finans", company, re.I) else None
        jobs.append({"id": f"koc:{href.rsplit('/', 1)[-1]}", "company": src["name"], "sector": sector,
                     "title": f"{title.strip()} ({company})" if company else title.strip(),
                     "location": loc, "posted": "", "url": root + href,
                     "description": "\n".join(_text(n) for n in soup.select(".job-description-raw"))})
    return jobs


def fetch_isbank(http: Http, src: dict) -> list[dict]:
    """ik.isbank.com.tr — İş Bankası ilanları (sayfa içinde listelenir)."""
    root = "https://ik.isbank.com.tr"
    t = http.get(f"{root}/is-ilanlari-listesi").text
    links = list(dict.fromkeys(re.findall(r"/is-ilani-detayi/[^\"'\s<>#?]+", t)))
    jobs = []
    for href in links[:MAX_PER_SOURCE]:
        try:
            soup = _soup(http.get(root + href).text)
        except Exception:
            continue
        h = soup.select_one("h1, h2")
        main = soup.select_one("main") or soup.body
        desc = _text(main)
        title = h.get_text(" ", strip=True) if h else href.rsplit("/", 1)[-1].replace("-", " ")
        cities = TR_CITY.findall(desc)
        loc = ", ".join(dict.fromkeys(c.title() for c in cities)) if cities else "İstanbul"
        jobs.append({"id": f"isbank:{href}", "company": src["name"], "title": title, "location": loc + ", Türkiye",
                     "posted": "", "url": root + href, "description": desc[:20000]})
    return jobs


def fetch_bnpp(http: Http, src: dict) -> list[dict]:
    """group.bnpparibas — Türkiye ilanları (TEB dahil)."""
    root = "https://group.bnpparibas"
    links: list[str] = []
    for page in range(1, 15):
        t = http.get(f"{root}/en/careers/all-job-offers/turkey", params={"page": page} if page > 1 else None).text
        new = [l for l in dict.fromkeys(re.findall(r"/en/careers/job-offer/[^\"'\s<>#?]+", t)) if l not in links]
        if not new:
            break
        links += new
    jobs = []
    for href in links[:MAX_PER_SOURCE]:
        try:
            soup = _soup(http.get(root + href).text)
        except Exception:
            continue
        h = soup.select_one("h1")
        main = soup.select_one("main") or soup.body
        desc = _text(main)
        m = re.search(r"([A-ZÇĞİÖŞÜ][A-ZÇĞİÖŞÜa-zçğıöşü .]+,\s*[A-ZÇĞİÖŞÜa-zçğıöşü .]+,\s*T(?:Ü|U)RK[İI]YE)", desc, re.I)
        loc = m.group(1) if m else "Türkiye"
        jobs.append({"id": f"bnpp:{href}", "company": src["name"], "title": h.get_text(" ", strip=True) if h else href,
                     "location": loc, "posted": "", "url": root + href, "description": desc[:20000]})
    return jobs


def fetch_amazon(http: Http, src: dict) -> list[dict]:
    """amazon.jobs — Amazon/AWS İstanbul ilanları (herkese açık JSON)."""
    data = http.get("https://www.amazon.jobs/en/search.json",
                    params={"loc_query": "Istanbul, Turkey", "country": "TUR", "result_limit": 100, "offset": 0}).json()
    jobs = []
    for p in data.get("jobs") or []:
        loc = p.get("location") or p.get("normalized_location") or ""
        if not TR_IST.search(loc + " " + (p.get("city") or "")):
            continue
        desc = "\n".join(strip_html(p.get(k) or "") for k in ("description", "basic_qualifications", "preferred_qualifications"))
        jobs.append({"id": f"amazon:{p.get('id_icims') or p.get('id')}", "company": src["name"], "title": p.get("title", ""),
                     "location": loc, "posted": p.get("posted_date", ""), "url": "https://www.amazon.jobs" + (p.get("job_path") or ""),
                     "description": desc})
    return jobs


JOOBLE_QUERIES = ["service engineer", "field service engineer", "application specialist", "product specialist",
                  "clinical specialist", "technical support engineer", "technical specialist", "biomedical engineer",
                  "medical device", "tender specialist", "customer success", "teknik servis mühendisi",
                  "biyomedikal mühendisi", "uygulama uzmanı", "ürün uzmanı", "ihale uzmanı", "teknik destek mühendisi"]


# Kendi sitesi okunamayan (Kariyer.net / LinkedIn'de ilan veren) firmalar: Jooble'da firma adıyla aranır,
# sadece o firmanın ilanları alınır. (arama kelimesi, firma adında geçmesi gereken parça)
JOOBLE_COMPANIES = [
    ("Bıçakcılar", "bıçakcılar"), ("KoçMedical", "koç"), ("Tıpsan", "tıpsan"), ("Hipokrat", "hipokrat"),
    ("Ortopro", "ortopro"), ("Monrol", "monrol"), ("Boz Tıbbi Malzeme", "boz"), ("Teknomar", "teknomar"),
    ("İncekaralar", "incekaralar"), ("Genomed", "genomed"), ("Medsantek", "medsantek"), ("Kardiosis", "kardiosis"),
    ("Aselsan Sağlık", "aselsan"), ("Dräger", "dr"), ("Draeger", "draeger"), ("B. Braun", "braun"),
    ("Canon Medical", "canon"), ("Sysmex", "sysmex"), ("Werfen", "werfen"), ("Fresenius", "fresenius"),
    ("Olympus", "olympus"), ("Hologic", "hologic"), ("Bio-Rad", "bio-rad"), ("QIAGEN", "qiagen"),
    ("Cochlear", "cochlear"), ("MED-EL", "med-el"), ("Nihon Kohden", "nihon"), ("Fujifilm", "fujifilm"),
    ("Varian", "varian"), ("Roche Diagnostik", "roche"),
]


def fetch_jooble(http: Http, src: dict) -> list[dict]:
    """jooble.org resmi API'si: Kariyer.net, LinkedIn, Indeed vb. birçok siteden toplanmış ilanlar.
    Ücretsiz anahtar gerekir (JOOBLE_KEY ortam değişkeni / GitHub secret)."""
    key = os.environ.get("JOOBLE_KEY", "").strip()
    if not key:
        raise RuntimeError("JOOBLE_KEY tanımlı değil (README'deki adımlarla ücretsiz anahtar eklenebilir)")
    seen, jobs = set(), []
    # Anahtar ülkeye bağlı olabilir: hangi adres + konum yazımı sonuç veriyorsa onu kullan
    combo, tried = None, []
    for host in ("tr.jooble.org", "jooble.org"):
        for loc in ("Istanbul", "İstanbul", "Istanbul, Turkey", ""):
            try:
                d = http.post_json(f"https://{host}/api/{key}", {"keywords": "engineer", "location": loc})
                n = d.get("totalCount") or len(d.get("jobs") or [])
            except Exception as e:  # noqa: BLE001
                n = f"hata {type(e).__name__}"
            tried.append(f"{host}/{loc or '-'}={n}")
            if isinstance(n, int) and n > 0:
                combo = (host, loc)
                break
        if combo:
            break
    src.setdefault("_debug", []).append("Jooble deneme: " + ", ".join(tried))
    if not combo:
        raise RuntimeError("Jooble hiç sonuç döndürmedi: " + ", ".join(tried))
    host, loc = combo
    queries = [(q, None) for q in JOOBLE_QUERIES] + list(JOOBLE_COMPANIES)
    for q, must in queries:
        for page in (1, 2):
            data = http.post_json(f"https://{host}/api/{key}", {"keywords": q, "location": loc, "page": str(page)})
            items = data.get("jobs") or []
            for j in items:
                jid = str(j.get("id") or j.get("link"))
                if jid in seen:
                    continue
                seen.add(jid)
                company = (j.get("company") or "").strip() or "?"
                if must and must not in company.lower().replace("ı", "i").replace("İ", "i") and must not in company.lower():
                    continue
                jobs.append({"id": f"jooble:{jid}", "company": src["name"], "title": f"{j.get('title', '').strip()} ({company})",
                             "location": (j.get("location") or "İstanbul") + ", Türkiye", "posted": (j.get("updated") or "")[:10],
                             "url": j.get("link", ""), "description": strip_html(j.get("snippet") or "")})
            if len(items) < 20:
                break
    return jobs


TR_IST = re.compile(r"istanbul|İstanbul|i̇stanbul|ISTANBUL", re.I)
TR_CITY = re.compile(r"\b(İstanbul|Ankara|İzmir|Bursa|Kocaeli|Antalya|Adana|Konya|Gaziantep|Kayseri)\b")


FETCHERS = {"workday": fetch_workday, "successfactors": fetch_successfactors, "phenom": fetch_phenom,
            "smartrecruiters": fetch_smartrecruiters, "lever": fetch_lever, "greenhouse": fetch_greenhouse,
            "garanti": fetch_garanti, "koc": fetch_koc, "isbank": fetch_isbank, "bnpp": fetch_bnpp, "amazon": fetch_amazon, "jooble": fetch_jooble}


# ----------------------------------------------------------------------------- "bana uygun" değerlendirmesi

YEARS_PATTERNS = [
    r"(\d{1,2})\s*\+?\s*(?:-|–|to)\s*\d{1,2}\s*(?:years|yrs|yıl)",
    r"(?:minimum|min\.?|at least|en az)\s*(?:of\s*)?(\d{1,2})\s*\+?\s*(?:years|yrs|yıl)",
    r"(\d{1,2})\s*\+\s*(?:years|yrs|yıl)",
    r"(\d{1,2})\s*(?:years|yrs|yıl)(?:'?[a-zı]*)?\s*(?:of\s*)?(?:\w+\s){0,4}(?:experience|deneyim|tecrübe)",
]
SOFT = re.compile(r"advantage|a plus|plus\b|preferred|nice to have|desirable|artı|tercih|avantaj", re.I)


def required_years(desc: str) -> int | None:
    best = None
    covered: list[tuple[int, int]] = []
    for pat in YEARS_PATTERNS:
        for m in re.finditer(pat, desc, re.I):
            if any(a <= m.start(1) < b for a, b in covered):
                continue
            covered.append((m.start(), m.end()))
            ctx = desc[max(0, m.start() - 80): m.end() + 80].lower()
            if not re.search(r"experience|deneyim|tecrübe|tecrube|background|work", ctx):
                continue
            n = int(m.group(1))
            if 0 < n <= 20:
                best = n if best is None else max(best, n)
    return best


ROLE_CATS = [
    ("İhale & Teklif", r"tender|ihale|proposal|teklif|\bbid\b|quotation|pricing|order management|sipariş"),
    ("Bankacılık & Finans", r"bank|banka|credit|kredi|risk|treasury|hazine|audit|denetim|müfettiş|teftiş|finance|finans|payment|ödeme|fraud|compliance analyst|kyc|aml"),
    ("Klinik Araştırma", r"clinical research|\bcra\b|clinical trial|site (activation|management)|study (start|coordinator)"),
    ("Uygulama & Ürün Uzmanı", r"application|product specialist|clinical specialist|ürün uzman|uygulama uzman|clinical application"),
    ("Teknik Servis & Destek", r"customer success|service|servis|support|destek|field|saha|maintenance|bakım|helpdesk|technical specialist|installation"),
    ("Satış & Presales", r"sales|satış|pre-?sales|account|business development|territory|solution(s)? (engineer|consultant|specialist)|commercial"),
    ("Kalite & Regülasyon", r"quality|kalite|regulatory|regülasyon|ruhsat|compliance|\bqa\b|validation|registration"),
    ("IT & Altyapı", r"network|system(s)? (engineer|admin)|infrastructure|\bit\b|cloud|\bnoc\b|data ?center|helpdesk"),
    ("Operasyon & Tedarik", r"operations|operasyon|supply|logistics|lojistik|planning|planlama|procurement|purchasing|satın ?alma|customer service|coordinator|koordinatör"),
    ("Mühendislik & Proje", r"engineer|mühendis|project|proje"),
]

CV_KEYS = {  # CV'deki deneyim ve becerilerden: anahtar kelime -> ağırlık
    r"technical service|teknik servis|field service": 3, r"service|servis": 2, r"support|destek": 2,
    r"troubleshoot|root.cause|arıza|fault": 2, r"medical device|tıbbi cihaz|medikal|medtech": 3, r"hospital|hastane|clinical|klinik": 1,
    r"tender|ihale|proposal|teklif|bid": 3, r"technical (report|documentation)|şartname|specification": 1,
    r"customer|müşteri": 1, r"warranty|garanti|spare part|yedek parça": 2, r"installation|kurulum|maintenance|bakım": 2,
    r"electrical|electronic|elektrik|elektronik": 2, r"engineer|mühendis": 1,
    r"erp|odoo|crm|ticket": 1, r"english|ingilizce": 1, r"cross.?functional|coordinat|koordin|global team|regional": 1,
    r"operations|operasyon|process improvement|süreç": 1, r"equipment|device|cihaz|hardware|donanım": 1,
}


def role_category(title: str) -> str:
    for name, pat in ROLE_CATS:
        if re.search(pat, title, re.I):
            return name
    return "Diğer"


CV_ROLE = [  # başlık -> rol uyumu (en fazla 45): CV'deki işe ne kadar yakın
    (45, r"field service|service engineer|technical service|service specialist|servis mühendis|teknik servis|biomedical|biyomedikal|"
         r"technical support (engineer|specialist)|support engineer|application(s)? (specialist|engineer)|clinical (specialist|application)|"
         r"product specialist|ürün uzman|uygulama uzman|installation|customer (support|service) engineer|technical specialist|teknik uzman"),
    (42, r"tender|\bbid\b|ihale|quotation|teklif|contract(s)? specialist|proposal"),
    (35, r"customer success|technical sales|sales engineer|pre-?sales|solution(s)? (engineer|consultant|specialist)|key account|satış mühendis"),
    (30, r"customer service|customer care|order management|service (coordinator|operations|planner|admin)|müşteri hizmet"),
    (25, r"quality|regulatory|ruhsat|registration|compliance specialist|kalite"),
    (20, r"project|proje|operations|operasyon|supply|planner|planning|logistics|lojistik|coordinator|koordinatör|sales|satış"),
    (12, r"engineer|mühendis|specialist|uzman|analyst|analist"),
]
CV_DOMAIN = {"Medikal Cihaz": 20, "İlaç & Klinik Araştırma": 10, "Teknoloji & IT": 6, "Enerji & Endüstri": 6}


def cv_match(title: str, desc: str, fit: bool, years: int | None, eng_ok: bool = False,
             sector: str = "", warns: int = 0) -> int:
    """0-100 CV uyumu: rol (45) + alan (25) + şartlar (30) - uyarılar."""
    t, d = title.lower(), desc.lower()
    role = next((pts for pts, pat in CV_ROLE if re.search(pat, t)), 5)
    domain = CV_DOMAIN.get(sector, 3)
    if re.search(r"medical device|medtech|tıbbi cihaz|medikal|hospital|hastane|clinical|klinik|healthcare", d + " " + t):
        domain += 5
    req = 0
    if eng_ok or re.search(r"engineering|mühendislik", d):
        req += 10
    if re.search(r"electric|electronic|elektrik|elektronik|biomedical|biyomedikal", d):
        req += 5
    req += 10 if (years is not None and years <= 3) else (5 if years is None else 0)
    if re.search(r"english|ingilizce", d):
        req += 5
    score = role + min(domain, 25) + min(req, 30) - 4 * warns
    if not fit:
        score = min(score, 40)
    return max(0, min(100, score))


def sentences(desc: str) -> list[str]:
    return [s.strip() for s in re.split(r"[\n.;•]", desc) if s.strip()]


def load_applied() -> list[tuple[str, str]]:
    """config/basvurdum.txt: 'Firma | Pozisyon' satırları — başvurulan ilanlar sitede işaretlenir."""
    f = CONFIG / "basvurdum.txt"
    if not f.exists():
        return []
    out = []
    for line in f.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "|" not in line:
            continue
        c, t = (x.strip().lower() for x in line.split("|", 1))
        out.append((c, t))
    return out


def is_applied(job: dict, applied: list[tuple[str, str]]) -> bool:
    c, t = job.get("company", "").lower(), job.get("title", "").lower()
    return any(ac in c and at in t for ac, at in applied)


def evaluate(job: dict, rules: dict) -> dict:
    title = job["title"]
    loc = job.get("location") or ""
    desc = job.get("description") or ""
    tags: list[dict] = []
    fail = False

    def tag(text: str, kind: str) -> None:  # kind: ok | warn | bad
        tags.append({"t": text, "k": kind})

    # konum
    low_loc = loc.lower()
    low_title = title.lower()
    if any(d.lower() in low_loc or d.lower() in low_title for d in rules["haric_ilceler"]):
        tag("Anadolu yakası", "bad"); fail = True
    elif any(w.lower() in low_loc for w in rules["istanbul_kelimeleri"]) or "i̇stanbul" in low_loc:
        if any(c.lower() in low_title for c in rules.get("diger_sehirler", [])):
            tag("Başlıkta başka şehir", "bad"); fail = True
        else:
            tag("İstanbul", "ok")
    elif any(c.lower() in low_loc for c in rules.get("diger_sehirler", [])):
        tag("İstanbul dışı", "bad"); fail = True
    elif any(w in low_loc for w in rules["turkiye_kelimeleri"]):
        tag("Türkiye (şehir belirsiz)", "warn")
    else:
        tag("İstanbul dışı", "bad"); fail = True

    # başlık
    for pat in rules["baslikta_olmasin"]:
        m = re.search(pat, title, re.I)
        if m:
            tag(f"Başlık: {m.group(0).strip()}", "bad"); fail = True
            break
    eng_ok = any(re.search(r"degree|bachelor|graduat|universit|mezun|lisans|bölüm|faculty|fakülte", s_, re.I)
                 and re.search(r"engineer|mühendis", s_, re.I) for s_ in sentences(desc))
    if eng_ok:
        tag("Mühendislik mezunu kabul", "ok")
    elif not any(re.search(p, title, re.I) for p in rules["baslikta_arti"]):
        tag("Rol alanı uymuyor", "bad"); fail = True

    # deneyim
    yrs = required_years(desc)
    if yrs is not None:
        if yrs > rules["en_fazla_istenen_yil"]:
            tag(f"{yrs}+ yıl deneyim", "bad"); fail = True
        else:
            tag(f"{yrs} yıl deneyim", "ok")

    # dil
    lang_hit = None
    for s in sentences(desc):
        lang = next((l for l in rules["dil_sart_kelimeleri"] if re.search(rf"\b{l}\b", s, re.I)), None)
        if lang:
            lang_hit = (lang, bool(SOFT.search(s)))
            break
    if lang_hit:
        lang, soft = lang_hit
        if soft:
            tag(f"{lang.title()} artı", "warn")
        else:
            tag(f"{lang.title()} şartı", "bad"); fail = True

    # yüksek lisans
    ms_req = False
    for snt in sentences(desc):
        if re.search(r"master'?s degree|master degree|\bmsc\b|\bmba\b|yüksek lisans", snt, re.I):
            if (re.search(r"bachelor|\bbsc\b|\bbs\b|lisans mezunu|university degree|preferred|plus|advantage|tercih|artı", snt, re.I)
                    and not re.search(r"required|must|zorunlu", snt, re.I)):
                continue
            ms_req = True
    if ms_req:
        tag("Yüksek lisans şartı", "bad"); fail = True
    elif re.search(r"master'?s degree|master degree|\bmsc\b|yüksek lisans", desc, re.I):
        tag("Yüksek lisans artı", "warn")

    # yazılım / PLC
    hits = [p for p in rules["yazilim_sart_kelimeleri"] if re.search(p, desc, re.I)]
    if hits:
        tag("Yazılım/PLC geçiyor", "warn")

    # seyahat
    m = (re.search(r"(\d{2,3})\s*%[^.\n]{0,80}travel", desc, re.I)
         or re.search(r"travel[^.\n]{0,160}?(\d{2,3})\s*%", desc, re.I))
    if m:
        pct = int(m.group(1))
        if pct > rules["en_fazla_seyahat_yuzde"]:
            tag(f"%{pct} seyahat", "bad"); fail = True
        else:
            tag(f"%{pct} seyahat", "warn")
    elif re.search(r"\bfield\b|saha", title, re.I):
        tag("Saha işi", "warn")

    # özet: şartlardan birkaç satır
    req = [s for s in sentences(desc)
           if re.search(r"experience|years|degree|bachelor|english|travel|deneyim|tecrübe|lisans|mezun|ingilizce|seyahat", s, re.I)]
    return {"fit": not fail, "tags": tags, "years": yrs, "req": [r[:220] for r in req[:5]],
            "role": role_category(title), "cv": cv_match(title, desc, not fail, yrs, eng_ok, job.get("sector", ""), sum(1 for x in tags if x["k"] == "warn")),
            "eng": eng_ok}


# ----------------------------------------------------------------------------- ana akış

def main() -> int:
    rules = json.loads((CONFIG / "filters.json").read_text(encoding="utf-8"))
    sources = load_sources()
    prev = {}
    prev_path = DATA / "jobs.json"
    if prev_path.exists():
        try:
            prev = {j["id"]: j for j in json.loads(prev_path.read_text(encoding="utf-8")).get("jobs", [])}
        except Exception:
            prev = {}

    jobs, status, carried = [], [None] * len(sources), []
    stamp = now_iso()
    lock = threading.Lock()

    def run_one(http: Http, src: dict, retry: bool = False) -> bool:
        st = {"name": src["name"], "url": src["url"], "kind": src["kind"], "sector": src.get("sector", "Diğer"), "checked": stamp}
        fn = FETCHERS.get(src["kind"])
        if not fn:
            st.update(ok=False, count=0, error="Link türü tanınmadı")
            return st, [], []
        try:
            if CLOUD and src["kind"] == "workday" and time.time() - T0 > WD_BUDGET:
                raise RuntimeError("Bulut süre sınırı: bu turda atlandı")
            got = fn(http, src)
            st.update(ok=True, count=len(got), error="", url=src["url"])
            print(f"[ok{'-2' if retry else ''}] {src['name']}: {len(got)}", flush=True)
            old = []
        except Exception as e:  # kaynak bozuksa diğerleri devam etsin
            msg = f"{type(e).__name__}: {e}"[:200]
            # Erişilemeyen kaynağın daha önceki ilanlarını koru
            old = [j for j in prev.values() if j.get("company") == src["name"]]
            got = []
            st.update(ok=False, count=len(old), error=msg, kept=bool(old))
            print(f"[hata] {src['name']}: {msg} ({len(old)} eski ilan korundu)", flush=True)
        if src.get("_debug"):
            st["debug"] = " | ".join(src["_debug"])[:600]
        return st, got, old

    # Aynı sunucuya giden kaynaklar sırayla, farklı sunucular paralel taranır
    lanes: dict[str, list[int]] = {}
    for i, src in enumerate(sources):
        key = src.get("host") or (re.match(r"(?:https?://)?([^/]+)", src["url"]).group(1) if src["kind"] != "unknown" else "x")
        if src["kind"] in ("smartrecruiters", "lever", "greenhouse"):
            key = src["kind"]
        if CLOUD and src["kind"] == "workday":
            key = "workday"  # bulutta tüm Workday kaynakları tek sırada, yavaş
        lanes.setdefault(key, []).append(i)

    # En son ne zaman başarıyla okunduğu (önceki status.json'dan); bulutta en eskiler önce denenir
    last_ok = {}
    try:
        for x in json.loads((DATA / "status.json").read_text(encoding="utf-8")).get("sources", []):
            lo = x.get("last_ok") or (x.get("checked") if x.get("ok") else "")
            if lo:
                last_ok[x["name"]] = lo
    except Exception:
        pass
    if CLOUD and "workday" in lanes:
        lanes["workday"].sort(key=lambda i: last_ok.get(sources[i]["name"], ""))

    def run_lane(idx: list[int]) -> None:
        http = Http()
        for n, i in enumerate(idx):
            if n:
                time.sleep(SOURCE_GAP)
            st, got, old = run_one(http, sources[i])
            if not st["ok"] and sources[i]["kind"] == "workday" and not CLOUD:
                time.sleep(30)  # Workday bazen rastgele 429 veriyor: bir kez daha dene
                st2, got2, old2 = run_one(http, sources[i], retry=True)
                if st2["ok"]:
                    st, got, old = st2, got2, []
            with lock:
                st["last_ok"] = stamp if st["ok"] else last_ok.get(sources[i]["name"], "")
                status[i] = st
                jobs.extend(got)
                carried.extend(old)

    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        list(ex.map(run_lane, lanes.values()))

    sector_of = {src["name"]: src.get("sector", "Diğer") for src in sources}
    applied = load_applied()
    seen, seen_key = set(), set()
    out = []
    for j in jobs:
        key = (j["company"].lower(), re.sub(r"\W+", " ", j["title"].lower()).strip())
        if j["id"] in seen or key in seen_key:  # aynı ilan iki kez (ör. iki farklı linkle) gelmesin
            continue
        seen.add(j["id"]); seen_key.add(key)
        j["sector"] = j.get("sector") or sector_of.get(j["company"], "Diğer")
        ev = evaluate(j, rules)
        old = prev.get(j["id"], {})
        out.append({
            "id": j["id"], "company": j["company"], "title": j["title"], "location": j["location"],
            "posted": j["posted"], "url": j["url"], "sector": j.get("sector") or sector_of.get(j["company"], "Diğer"),
            "first_seen": old.get("first_seen") or stamp,
            "applied": is_applied(j, applied),
            **ev,
        })
    for j in carried:
        j.setdefault("sector", sector_of.get(j.get("company"), "Diğer"))
        j.setdefault("role", role_category(j.get("title", "")))
        j.setdefault("cv", 0)
        if j["id"] not in seen:
            seen.add(j["id"])
            out.append(j)
    out.sort(key=lambda x: (x["first_seen"], x["posted"]), reverse=True)

    DATA.mkdir(exist_ok=True)
    (DATA / "jobs.json").write_text(json.dumps({"updated": stamp, "jobs": out}, ensure_ascii=False, indent=1),
                                    encoding="utf-8")
    (DATA / "status.json").write_text(json.dumps({"updated": stamp, "sources": status}, ensure_ascii=False, indent=1),
                                      encoding="utf-8")
    print(f"Toplam {len(out)} ilan, {sum(1 for x in out if x['fit'])} uygun.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
