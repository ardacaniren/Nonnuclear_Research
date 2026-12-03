# İş Radarı

Şirketlerin kendi kariyer sitelerinden (Workday, SuccessFactors, Phenom) İstanbul ilanlarını günde 2 kez toplayan ve kişisel kriterlere göre eleyen statik site.

- `config/sources.txt` — taranan şirketler (bir satır = bir şirket)
- `config/filters.json` — "Bana uygun" kuralları
- `scraper/run.py` — toplayıcı; GitHub Actions ile çalışır (`.github/workflows/update.yml`)
- `index.html`, `app.js`, `style.css` — site (GitHub Pages)

Elle çalıştırma: Actions → "İlanları güncelle" → Run workflow.
