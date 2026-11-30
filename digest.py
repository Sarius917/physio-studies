"""
Physio-Studien – Wochenüberblick
Holt neue Studien aus wichtigen Physio-Fachzeitschriften von PubMed,
schreibt einen Überblick nach digests/ und schickt eine Push-Nachricht (ntfy).

Optional: Ist das Secret ANTHROPIC_API_KEY gesetzt, wird jede Studie
zusätzlich auf Deutsch zusammengefasst (kostet ein paar Cent pro Woche).
"""

import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

# ---------------- KONFIGURATION ----------------
DAYS_BACK = 7
JOURNALS = [
    "J Orthop Sports Phys Ther",
    "Br J Sports Med",
    "Phys Ther",
    "J Physiother",
    "Clin Rehabil",
    "Arch Phys Med Rehabil",
    "Physiotherapy",
    "Musculoskelet Sci Pract",
    "Braz J Phys Ther",
    "Physiother Theory Pract",
    "J Man Manip Ther",
    "Int J Sports Phys Ther",
    "J Sport Rehabil",
]
EXTRA_QUERY = ""          # z. B. 'AND (breathing OR dysfunctional breathing)' zum Eingrenzen
MAX_ARTICLES = 60
CLAUDE_MODEL = "claude-haiku-5-5"
# ------------------------------------------------

TZ = ZoneInfo("Europe/Berlin")
ROOT = Path(__file__).parent
STATE_FILE = ROOT / "state.json"
DIGEST_DIR = ROOT / "digests"
EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
API_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
REPO = os.environ.get("GITHUB_REPOSITORY", "")


def http_get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "physio-studies-digest/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def search_pmids() -> list[str]:
    journals = " OR ".join(f'"{j}"[ta]' for j in JOURNALS)
    term = f"({journals}) AND hasabstract {EXTRA_QUERY}".strip()
    params = urllib.parse.urlencode({
        "db": "pubmed", "retmode": "json", "datetype": "edat",
        "reldate": DAYS_BACK, "retmax": MAX_ARTICLES, "term": term,
    })
    data = json.loads(http_get(f"{EUTILS}/esearch.fcgi?{params}"))
    return data["esearchresult"]["idlist"]


def text_of(el) -> str:
    return re.sub(r"\s+", " ", "".join(el.itertext())).strip() if el is not None else ""


def classify(title: str, pubtypes: list[str]) -> str:
    t = title.lower()
    pt = " ".join(pubtypes).lower()
    if "meta-analysis" in pt or "systematic review" in pt or re.search(
            r"systematic review|meta-analys|umbrella review|scoping review", t):
        return "review"
    if "randomized controlled trial" in pt or re.search(r"randomi[sz]ed|randomi[sz]ation", t):
        return "rct"
    return "other"


def fetch_articles(pmids: list[str]) -> list[dict]:
    if not pmids:
        return []
    params = urllib.parse.urlencode({"db": "pubmed", "retmode": "xml", "id": ",".join(pmids)})
    root = ET.fromstring(http_get(f"{EUTILS}/efetch.fcgi?{params}"))
    out = []
    for art in root.findall(".//PubmedArticle"):
        pmid = text_of(art.find(".//MedlineCitation/PMID"))
        title = text_of(art.find(".//ArticleTitle"))
        journal = text_of(art.find(".//Journal/Title")) or text_of(art.find(".//MedlineTA"))
        parts = art.findall(".//Abstract/AbstractText")
        abstract = "\n".join(
            (f"{p.get('Label')}: " if p.get("Label") else "") + text_of(p) for p in parts)
        conclusion = ""
        for p in parts:
            label = (p.get("Label") or p.get("NlmCategory") or "").upper()
            if "CONCLUSION" in label or "IMPLICATION" in label or "INTERPRETATION" in label:
                conclusion = text_of(p)
        if not conclusion and parts:
            sentences = re.split(r"(?<=[.!?])\s+", text_of(parts[-1]))
            conclusion = " ".join(sentences[-2:])
        conclusion = re.sub(r"\s*(CONTRIBUTION OF THE PAPER|TRIAL REGISTRATION).*$", "",
                            conclusion, flags=re.I).strip()
        pubtypes = [text_of(x) for x in art.findall(".//PublicationType")]
        out.append({
            "pmid": pmid, "title": title, "journal": journal,
            "abstract": abstract, "conclusion": conclusion,
            "kind": classify(title, pubtypes),
        })
    return out


def summarize_de(article: dict) -> str:
    prompt = (
        "Fasse diese physiotherapeutische Studie für einen Physiotherapeuten auf Deutsch "
        "in 2–3 Sätzen zusammen: Was wurde untersucht, was kam heraus, und was bedeutet "
        "das (vorsichtig formuliert) für die Praxis? Keine Einleitung, nur die Sätze. "
        "Erfinde nichts, was nicht im Abstract steht.\n\n"
        f"Titel: {article['title']}\n\nAbstract:\n{article['abstract']}"
    )
    body = json.dumps({
        "model": CLAUDE_MODEL, "max_tokens": 400,
        "messages": [{"role": "user", "content": prompt}],
    }).encode()
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", data=body,
        headers={"x-api-key": API_KEY, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = json.loads(r.read())
    return "".join(b.get("text", "") for b in data.get("content", [])).strip()


def notify(title: str, message: str, click: str | None = None):
    if not NTFY_TOPIC:
        print("WARNUNG: NTFY_TOPIC nicht gesetzt – keine Push-Nachricht.")
        return
    headers = {"Title": title.encode("utf-8"), "Tags": "books"}
    if click:
        headers["Click"] = click
    req = urllib.request.Request(f"https://ntfy.sh/{NTFY_TOPIC}",
                                 data=message.encode("utf-8"), headers=headers)
    urllib.request.urlopen(req, timeout=20)


SECTIONS = [
    ("review", "📚 Reviews & Meta-Analysen"),
    ("rct", "🧪 Randomisierte Studien (RCTs)"),
    ("other", "📄 Weitere Studien"),
]


def build_markdown(articles: list[dict], today: str) -> str:
    lines = [f"# Physio-Studien – Woche bis {today}", "",
             f"{len(articles)} neue Studien aus {len(JOURNALS)} Physio-Fachzeitschriften "
             f"(letzte {DAYS_BACK} Tage auf PubMed).", ""]
    if not API_KEY:
        lines += ["_Zusammenfassung = Schlussfolgerung der Autoren aus dem Abstract (Englisch)._", ""]
    else:
        lines += ["_Deutsche Zusammenfassungen automatisch per KI erstellt – bei Wichtigem "
                  "bitte das Original lesen._", ""]
    for kind, heading in SECTIONS:
        group = [a for a in articles if a["kind"] == kind]
        if not group:
            continue
        lines += [f"## {heading} ({len(group)})", ""]
        for a in group:
            lines.append(f"### [{a['title']}](https://pubmed.ncbi.nlm.nih.gov/{a['pmid']}/)")
            lines.append(f"*{a['journal']}*")
            lines.append("")
            if a.get("summary_de"):
                lines.append(a["summary_de"])
                lines.append("")
            if a["conclusion"]:
                lines.append(f"> **Fazit der Autoren:** {a['conclusion']}")
                lines.append("")
    return "\n".join(lines) + "\n"


SITE_URL = (f"https://{REPO.split('/')[0].lower()}.github.io/{REPO.split('/')[1]}"
            if "/" in REPO else "")

CSS = """
:root{color-scheme:light dark;--bg:#f7f7f5;--card:#fff;--text:#1d1d1f;--muted:#6b6b70;--accent:#0a7d5a;--line:#e4e4e0}
@media (prefers-color-scheme:dark){:root{--bg:#141415;--card:#1e1e20;--text:#ececec;--muted:#9a9aa0;--accent:#3ccf9a;--line:#2c2c30}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);
font:16px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
main{max-width:720px;margin:0 auto;padding:20px 16px 60px}
h1{font-size:1.5rem;margin:.2em 0}h2{font-size:1.1rem;margin:28px 0 10px;color:var(--muted);
text-transform:uppercase;letter-spacing:.04em}
.meta{color:var(--muted);font-size:.9rem;margin-bottom:6px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;margin:10px 0}
.card a.t{color:var(--text);text-decoration:none;font-weight:600;display:block}
.card a.t:hover{color:var(--accent)}.j{color:var(--muted);font-size:.85rem;margin:2px 0 8px}
.de{margin:0 0 8px}.fz{font-size:.92rem;color:var(--muted);border-left:3px solid var(--accent);
padding-left:10px;margin:0}
nav a,.list a{color:var(--accent)}.list a{display:block;padding:10px 0;border-bottom:1px solid var(--line);
text-decoration:none}
"""


def esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def page(title: str, body: str) -> str:
    return (f'<!DOCTYPE html><html lang="de"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{esc(title)}</title><style>{CSS}</style></head>'
            f'<body><main>{body}</main></body></html>')


def build_week_html(articles: list[dict], day: str) -> str:
    body = [f'<nav><a href="index.html">← Alle Wochen</a></nav>',
            f"<h1>Physio-Studien</h1><div class='meta'>Woche bis {datetime.strptime(day, '%Y-%m-%d'):%d.%m.%Y} · "
            f"{len(articles)} neue Studien</div>"]
    if not any(a.get("summary_de") for a in articles):
        body.append("<div class='meta'>Kurz-Fazit = Schlussfolgerung der Autoren (Englisch).</div>")
    else:
        body.append("<div class='meta'>Deutsche Zusammenfassungen per KI – bei Wichtigem das Original lesen.</div>")
    for kind, heading in SECTIONS:
        group = [a for a in articles if a["kind"] == kind]
        if not group:
            continue
        body.append(f"<h2>{esc(heading)} ({len(group)})</h2>")
        for a in group:
            html = (f"<div class='card'><a class='t' href='https://pubmed.ncbi.nlm.nih.gov/{a['pmid']}/'>"
                    f"{esc(a['title'])}</a><div class='j'>{esc(a['journal'])}</div>")
            if a.get("summary_de"):
                html += f"<p class='de'>{esc(a['summary_de'])}</p>"
            if a["conclusion"]:
                html += f"<p class='fz'>{esc(a['conclusion'])}</p>"
            body.append(html + "</div>")
    return page(f"Physio-Studien {day}", "\n".join(body))


def build_site():
    """Baut aus allen gespeicherten Wochen (digests/*.json) die Website in site/."""
    site = ROOT / "site"
    site.mkdir(exist_ok=True)
    weeks = sorted(DIGEST_DIR.glob("*.json"), reverse=True) if DIGEST_DIR.exists() else []
    links = []
    for f in weeks:
        day = f.stem
        arts = json.loads(f.read_text(encoding="utf-8"))
        (site / f"{day}.html").write_text(build_week_html(arts, day), encoding="utf-8")
        d = datetime.strptime(day, "%Y-%m-%d").strftime("%d.%m.%Y")
        links.append(f"<a href='{day}.html'>Woche bis {d} · {len(arts)} Studien</a>")
    body = ("<h1>Physio-Studien</h1><div class='meta'>Wöchentlicher Überblick neuer Studien "
            "aus Physio-Fachzeitschriften (PubMed)</div><div class='list'>"
            + ("".join(links) or "<p>Noch keine Ausgabe.</p>") + "</div>")
    (site / "index.html").write_text(page("Physio-Studien", body), encoding="utf-8")


def main():
    if "--site-only" in sys.argv:
        build_site()
        return
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {"seen": []}
    seen = set(state["seen"])

    pmids = [p for p in search_pmids() if p not in seen]
    articles = fetch_articles(pmids)
    print(f"Neue Studien: {len(articles)}")

    if API_KEY:
        for a in articles:
            try:
                a["summary_de"] = summarize_de(a)
                time.sleep(0.5)
            except Exception as e:
                print(f"Zusammenfassung fehlgeschlagen für {a['pmid']}: {e}")

    today = datetime.now(TZ).strftime("%Y-%m-%d")
    if articles:
        DIGEST_DIR.mkdir(exist_ok=True)
        path = DIGEST_DIR / f"{today}.md"
        path.write_text(build_markdown(articles, today), encoding="utf-8")
        (DIGEST_DIR / f"{today}.json").write_text(
            json.dumps([{k: a.get(k) for k in ("pmid", "title", "journal", "conclusion",
                                               "kind", "summary_de")} for a in articles],
                       ensure_ascii=False, indent=1), encoding="utf-8")
        (ROOT / "LATEST.md").write_text(
            f"Neueste Ausgabe: [digests/{today}.md](digests/{today}.md)\n", encoding="utf-8")
        build_site()

        n_rev = sum(a["kind"] == "review" for a in articles)
        n_rct = sum(a["kind"] == "rct" for a in articles)
        url = f"{SITE_URL}/{today}.html" if SITE_URL else None
        notify(f"Physio-Studien: {len(articles)} neue",
               f"{n_rev} Reviews/Meta-Analysen, {n_rct} RCTs, "
               f"{len(articles) - n_rev - n_rct} weitere. Tippen zum Lesen.",
               click=url)

    state["seen"] = (list(seen) + [a["pmid"] for a in articles])[-2000:]
    STATE_FILE.write_text(json.dumps(state, indent=1) + "\n")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"FEHLER: {e}", file=sys.stderr)
        try:
            notify("Physio-Studien: Fehler", f"Wochenüberblick fehlgeschlagen: {e}")
        except Exception:
            pass
        sys.exit(1)
