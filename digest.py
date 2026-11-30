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


def main():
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
        (ROOT / "LATEST.md").write_text(
            f"Neueste Ausgabe: [digests/{today}.md](digests/{today}.md)\n", encoding="utf-8")

        n_rev = sum(a["kind"] == "review" for a in articles)
        n_rct = sum(a["kind"] == "rct" for a in articles)
        url = f"https://github.com/{REPO}/blob/main/digests/{today}.md" if REPO else None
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
