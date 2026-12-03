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
