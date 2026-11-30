# Physio-Studien – Wochenüberblick

Jeden **Sonntag um 18 Uhr** werden die neuen Studien der letzten 7 Tage aus wichtigen
Physio-Fachzeitschriften von PubMed geholt, sortiert (Reviews/Meta-Analysen → RCTs → Weitere)
und als Seite im Ordner `digests/` abgelegt. Dazu kommt eine Push-Nachricht (ntfy)
mit Link zum Lesen. → **Website: https://sarius917.github.io/physio-studies/**

Zeitschriften: JOSPT, BJSM, Physical Therapy, Journal of Physiotherapy, Clinical Rehabilitation,
Archives of PM&R, Physiotherapy, Musculoskeletal Science & Practice, Brazilian Journal of PT,
Physiotherapy Theory & Practice, Journal of Manual & Manipulative Therapy, IJSPT,
Journal of Sport Rehabilitation.

## Einstellungen

- Zeitschriften, Zeitraum, Themen-Filter: Block KONFIGURATION oben in `digest.py`.
- Wochentag/Uhrzeit: `cron`-Zeile in `.github/workflows/digest.yml` (UTC).

## Pausieren

Actions → „Physio-Studien Wochenüberblick“ → „…“ → **Disable workflow** (bzw. Enable).
