# İş Radarı

Şirketlerin kendi kariyer sitelerinden (Workday, SuccessFactors, Phenom) İstanbul ilanlarını günde 2 kez toplayan ve kişisel kriterlere göre eleyen statik site.

- `config/sources.txt` — taranan şirketler (bir satır = bir şirket)
- `config/filters.json` — "Bana uygun" kuralları
- `scraper/run.py` — toplayıcı; GitHub Actions ile çalışır (`.github/workflows/update.yml`)
- `index.html`, `app.js`, `style.css` — site (GitHub Pages)

Elle çalıştırma: Actions → "İlanları güncelle" → Run workflow.

## Jooble (Kariyer.net, LinkedIn, Indeed ilanlarını toplu getiren resmi API)

1. https://jooble.org/api/about adresinden formu doldurup ücretsiz API anahtarı iste (e-postana gelir).
2. GitHub'da repo → Settings → Secrets and variables → Actions → **New repository secret**.
   Name: `JOOBLE_KEY`, Secret: e-postadaki anahtar.
3. Bir sonraki taramada "Jooble" kaynağı çalışmaya başlar.
