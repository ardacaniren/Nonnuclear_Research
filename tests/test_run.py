import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scraper"))
import run  # noqa: E402

RULES = json.loads((Path(__file__).resolve().parent.parent / "config" / "filters.json").read_text(encoding="utf-8"))


def ev(title, loc="Istanbul, Türkiye", desc=""):
    return run.evaluate({"title": title, "location": loc, "description": desc}, RULES)


def test_classify():
    s = run.classify("Medtronic", "https://medtronic.wd1.myworkdayjobs.com/en-US/MedtronicCareers/job/x")
    assert s["kind"] == "workday" and s["tenant"] == "medtronic" and s["site"] == "MedtronicCareers"
    assert run.classify("G", "https://careers.getinge.com/search/?q=")["kind"] == "successfactors"
    assert run.classify("A", "phenom:https://www.jobs.abbott/us/en/search-results")["url"] == "https://www.jobs.abbott/us/en"


def test_sources_file_parses():
    src = run.load_sources()
    assert len(src) > 10 and all(s["kind"] != "unknown" for s in src)


def test_fit_good():
    r = ev("Proposal Engineer", desc="Bachelor’s degree in Electrical Engineering. No prior work experience is required. Excellent English.")
    assert r["fit"], r


def test_years():
    assert run.required_years("Minimum of 5 years of work experience in regulatory") == 5
    assert run.required_years("2-3 years of relevant work experience") == 2
    assert run.required_years("En az 2 yıl deneyimli") == 2
    assert not ev("Regulatory Affairs Specialist", desc="Minimum of 5 years of work experience in Medical Devices")["fit"]


def test_title_and_location():
    assert not ev("Senior Field Service Engineer")["fit"]
    assert not ev("Service Specialist", loc="Ümraniye, İstanbul")["fit"]
    assert not ev("Service Specialist", loc="Ankara, Türkiye")["fit"]
    assert not ev("Software Development Engineer")["fit"]
    assert not ev("Financial Controller")["fit"]  # rol alanı dışı


def test_language_and_travel():
    assert not ev("Service Specialist", desc="Fluent German is required.")["fit"]
    assert ev("Service Specialist", desc="French is an advantage.")["fit"]
    assert not ev("Technical Specialist", desc="Willingness to travel up to 70% of the time.")["fit"]


class FakeHttp:
    def post_json(self, url, body, headers=None):
        if body["searchText"] == "Istanbul" and body["offset"] == 0:
            return {"total": 2, "jobPostings": [
                {"title": "Service Specialist", "externalPath": "/job/Istanbul/Service-Specialist_R1",
                 "locationsText": "Istanbul, Türkiye", "bulletFields": ["R1"]},
                {"title": "Sales Rep", "externalPath": "/job/Paris/Sales_R2", "locationsText": "Paris, France",
                 "bulletFields": ["R2"]}]}
        return {"total": 0, "jobPostings": []}

    def get(self, url, **kw):
        class R:
            def json(self_inner):
                return {"jobPostingInfo": {"title": "Service Specialist", "location": "Istanbul, Türkiye",
                                           "jobReqId": "R1", "startDate": "2026-12-01",
                                           "externalUrl": "https://x/job/R1",
                                           "jobDescription": "<p>2+ years of experience</p>"}}
        return R()


def test_fetch_workday_filters_location():
    src = run.classify("X", "https://x.wd1.myworkdayjobs.com/Ext")
    jobs = run.fetch_workday(FakeHttp(), src)
    assert len(jobs) == 1 and jobs[0]["id"] == "wd:x:R1" and "2+ years" in jobs[0]["description"]


def test_sectors_and_kinds():
    src = run.load_sources()
    by = {s["name"]: s for s in src}
    assert by["Medtronic"]["sector"] == "Medikal Cihaz"
    assert by["Visa"]["kind"] == "smartrecruiters" and by["Visa"]["key"] == "Visa"
    assert by["Dream Games"]["kind"] == "greenhouse"
    assert run.classify("X", "lever:abc")["kind"] == "lever"


def test_role_and_cv():
    assert run.role_category("Technical Service Engineer") == "Teknik Servis & Destek"
    assert run.role_category("Proposal Engineer") == "İhale & Teklif"
    assert run.role_category("Clinical Research Associate") == "Klinik Araştırma"
    good = ev("Field Service Engineer - Medical Devices", desc="Troubleshooting medical device equipment, installation and maintenance. 2 years of experience. English.")
    weak = ev("Marketing Analyst", desc="Brand campaigns.")
    assert good["cv"] > weak["cv"] and good["cv"] >= 50


def test_engineering_accepted_rule():
    r = ev("Credit Risk Analyst", desc="Bachelor's degree in Engineering, Statistics, Economics or Logistics. Good English.")
    assert r["fit"] and r["eng"] and any(t["t"] == "Mühendislik mezunu kabul" for t in r["tags"])
    assert r["role"] == "Bankacılık & Finans"
    assert not ev("Credit Risk Officer", desc="Degree in Economics or Business.")["fit"]
    assert ev("Credit Risk Officer", desc="Degree in Engineering or Economics.")["fit"]


def test_workday_autofix():
    class H:
        calls = []
        def post_json(self, url, body, headers=None):
            if "/Careers/" in url:
                return {"total": 0, "jobPostings": []}
            import requests
            r = requests.Response(); r.status_code = 422
            raise requests.HTTPError(response=r)
    src = run.classify("X", "https://acme.wd3.myworkdayjobs.com/Wrong")
    assert run._wd_autofix(H(), src) and src["site"] == "Careers"


def test_turkish_portals_classify():
    assert run.classify("x", "https://kariyer.garantibbva.com.tr")["kind"] == "garanti"
    assert run.classify("x", "https://www.kockariyerim.com")["kind"] == "koc"
    assert run.classify("x", "https://ik.isbank.com.tr/is-ilanlari-listesi")["kind"] == "isbank"
    assert run.classify("x", "https://group.bnpparibas/en/careers/all-job-offers/turkey")["kind"] == "bnpp"
    assert run.classify("x", "https://www.amazon.jobs")["kind"] == "amazon"


def test_masters_and_far_travel():
    rules = json.loads((run.CONFIG / "filters.json").read_text(encoding="utf-8"))
    d = ("Master's degree in Industrial Engineering or Business and 3+ years of experience. "
         "Travel within Türkiye and occasionally across the Middle East and North Africa region is expected, representing approximately 60% of the role.")
    ev = run.evaluate({"title": "Consultant", "location": "Istanbul, Türkiye", "description": d, "company": "X"}, rules)
    tags = {t["t"] for t in ev["tags"]}
    assert not ev["fit"] and "Yüksek lisans şartı" in tags and "%60 seyahat" in tags
    d2 = "Bachelor's degree in Engineering required; Master's degree is a plus. 2 years of experience."
    ev2 = run.evaluate({"title": "Service Engineer", "location": "Istanbul, Türkiye", "description": d2, "company": "X"}, rules)
    assert "Yüksek lisans şartı" not in {t["t"] for t in ev2["tags"]}


def test_cv_score_ranks_core_roles_high():
    rules = json.loads((run.CONFIG / "filters.json").read_text(encoding="utf-8"))
    d = "Bachelor's degree in Electrical or Biomedical Engineering. 1-3 years of experience in medical devices. Fluent English."
    ps = run.evaluate({"title": "Product Specialist", "location": "Istanbul", "description": d, "company": "X", "sector": "Medikal Cihaz"}, rules)
    po = run.evaluate({"title": "Local Product Owner", "location": "Istanbul", "description": "Degree in Business. English.", "company": "X", "sector": "Teknoloji & IT"}, rules)
    assert ps["cv"] >= 80 and po["cv"] < 50
