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
import re
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config"
DATA = ROOT / "data"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
DELAY = 1.5          # istekler arası bekleme (saniye)
SOURCE_GAP = 5       # kaynaklar arası bekleme (saniye)
TIMEOUT = 25
MAX_PER_SOURCE = 150  # bir kaynaktan en fazla bu kadar ilan detayı çekilir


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
        """429/503 gelirse bekleyip en fazla 4 kez dener."""
        for attempt in range(2):
            self._wait()
            r = self.s.request(method, url, timeout=TIMEOUT, **kw)
            if r.status_code not in (429, 503) or attempt == 1:
                r.raise_for_status()
                return r
            ra = r.headers.get("Retry-After", "")
            wait = int(ra) if ra.isdigit() else 3
            time.sleep(min(wait, 5))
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
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "|" in line:
            name, url = [p.strip() for p in line.split("|", 1)]
        else:
            name, url = "", line
        out.append(classify(name, url))
    return out


def classify(name: str, url: str) -> dict:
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


def fetch_workday(http: Http, src: dict) -> list[dict]:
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


FETCHERS = {"workday": fetch_workday, "successfactors": fetch_successfactors, "phenom": fetch_phenom}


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


def sentences(desc: str) -> list[str]:
    return [s.strip() for s in re.split(r"[\n.;•]", desc) if s.strip()]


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
    if any(d.lower() in low_loc for d in rules["haric_ilceler"]):
        tag("Anadolu yakası", "bad"); fail = True
    elif any(w.lower() in low_loc for w in rules["istanbul_kelimeleri"]) or "i̇stanbul" in low_loc:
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
    if not any(re.search(p, title, re.I) for p in rules["baslikta_arti"]):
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
    if re.search(r"master'?s degree|master degree|msc\b|yüksek lisans", desc, re.I):
        tag("Yüksek lisans isteniyor", "warn")

    # yazılım / PLC
    hits = [p for p in rules["yazilim_sart_kelimeleri"] if re.search(p, desc, re.I)]
    if hits:
        tag("Yazılım/PLC geçiyor", "warn")

    # seyahat
    m = (re.search(r"(\d{2,3})\s*%[^.\n]{0,50}travel", desc, re.I)
         or re.search(r"travel[^.\n]{0,50}?(\d{2,3})\s*%", desc, re.I))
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
    return {"fit": not fail, "tags": tags, "years": yrs, "req": [r[:220] for r in req[:5]]}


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

    http = Http()
    jobs, status, carried = [], [], []
    stamp = now_iso()
    for n, src in enumerate(sources):
        if n:
            time.sleep(SOURCE_GAP)
        st = {"name": src["name"], "url": src["url"], "kind": src["kind"], "checked": stamp}
        fn = FETCHERS.get(src["kind"])
        if not fn:
            st.update(ok=False, count=0, error="Link türü tanınmadı")
            status.append(st); continue
        try:
            got = fn(http, src)
            st.update(ok=True, count=len(got), error="")
            jobs.extend(got)
            print(f"[ok] {src['name']}: {len(got)}", flush=True)
        except Exception as e:  # kaynak bozuksa diğerleri devam etsin
            msg = f"{type(e).__name__}: {e}"[:200]
            # Erişilemeyen kaynağın daha önce (ör. tarayıcıyla) eklenmiş ilanlarını koru
            old = [j for j in prev.values() if j.get("company") == src["name"]]
            carried.extend(old)
            st.update(ok=False, count=len(old), error=msg, kept=bool(old))
            print(f"[hata] {src['name']}: {msg} ({len(old)} eski ilan korundu)", flush=True)
        if src.get("_debug"):
            st["debug"] = " | ".join(src["_debug"])[:600]
        status.append(st)

    # Workday bazen rastgele 429 veriyor: başarısız olanları tur sonunda bir kez daha dene
    retry = [i for i, (src, st) in enumerate(zip(sources, status)) if not st["ok"] and src["kind"] == "workday"]
    if retry:
        time.sleep(60)
    for i in retry:
        src, st = sources[i], status[i]
        try:
            got = FETCHERS["workday"](http, src)
            ids = {j["id"] for j in got}
            carried[:] = [j for j in carried if j.get("company") != src["name"]]
            jobs.extend(got)
            st.update(ok=True, count=len(got), error="", kept=False)
            print(f"[ok-2] {src['name']}: {len(got)}", flush=True)
        except Exception:
            pass
        time.sleep(SOURCE_GAP)

    seen = set()
    out = []
    for j in jobs:
        if j["id"] in seen:
            continue
        seen.add(j["id"])
        ev = evaluate(j, rules)
        old = prev.get(j["id"], {})
        out.append({
            "id": j["id"], "company": j["company"], "title": j["title"], "location": j["location"],
            "posted": j["posted"], "url": j["url"],
            "first_seen": old.get("first_seen") or stamp,
            **ev,
        })
    for j in carried:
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
