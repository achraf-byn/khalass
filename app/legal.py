"""Legal search (RAG retrieval) over the official Moroccan texts placed in data/legal/.

- Texts are provided by the company (PDF, DOCX, TXT, MD). Nothing is downloaded or invented.
- Each text is split by article ("Article 12", "Art. 12 bis") and indexed in SQLite.
- Search is local BM25 on normalized French words: no API call, no cost.
- Results are shown to the manager and in the lawyer file, always as verbatim excerpts with
  their source, marked "à vérifier par un avocat". They are NEVER sent to a client or given
  to the LLM that writes client emails (project rule: never cite a law to a client).
"""

import hashlib
import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from sqlmodel import Session, delete, select

from app import config
from app.models import Case, CaseState, LegalChunk

SUPPORTED = (".pdf", ".docx", ".txt", ".md")
MAX_CHUNK = 3000          # characters kept per article
EXCERPT = 700             # characters shown on screen
DISCLAIMER = "Extraits fournis à titre indicatif – à vérifier par un avocat."

ARTICLE_RE = re.compile(
    r"(?im)^[ \t]*(?:article|art\.)[ \t]+((?:premier|1er|\d+)(?:[ \t]*[-–][ \t]*\d+)?(?:[ \t]*(?:bis|ter|quater))?)\b[ \t]*[.:–-]?")

STOPWORDS = set("""
a au aux avec ce ces cette dans de des du elle en et est il ils la le les leur lui mais ne ni nous on ou par pas
pour qu que qui sa se ses son sont sur ta te tes ton tu un une vos votre vous y d l s n c j m qu etre avoir ete
fait faire peut doit sera sont tout tous toute toutes plus moins entre sans sous apres avant lorsque si dont
article articles alinea present presente loi dahir
""".split())


# ---------------------------------------------------------------- text and words

def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in text if not unicodedata.combining(c))


def words(text: str) -> list[str]:
    out = []
    for w in re.findall(r"[a-z0-9]+", normalize(text)):
        if len(w) < 3 or w in STOPWORDS:
            continue
        # light French stemming: plural and common endings, so "paiements" matches "paiement"
        for suffix in ("ements", "ement", "ations", "ation", "ances", "ance", "ences", "ence", "ites", "ite",
                       "ees", "ee", "es", "s", "e"):
            if w.endswith(suffix) and len(w) - len(suffix) >= 4:
                w = w[: -len(suffix)]
                break
        out.append(w)
    return out


def read_text(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        import pdfplumber
        with pdfplumber.open(path) as pdf:
            return "\n".join(page.extract_text() or "" for page in pdf.pages)
    if suffix == ".docx":
        import docx
        return "\n".join(p.text for p in docx.Document(str(path)).paragraphs)
    return path.read_text(encoding="utf-8", errors="replace")


def title_of(path: Path) -> str:
    return re.sub(r"[_-]+", " ", path.stem).strip().capitalize()


def split_articles(text: str) -> list[tuple[str, str]]:
    """[(ref, text)] by article; plain excerpts when the text has no article headings."""
    text = re.sub(r"[ \t]+\n", "\n", text).strip()
    marks = list(ARTICLE_RE.finditer(text))
    if len(marks) >= 2:
        parts = []
        for i, m in enumerate(marks):
            end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
            body = text[m.start():end].strip()
            number = re.sub(r"\s+", " ", m.group(1)).strip()
            parts.append((f"Article {number}", body[:MAX_CHUNK]))
        return parts
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    parts, buf = [], ""
    for p in paragraphs:
        if buf and len(buf) + len(p) > 1200:
            parts.append(buf)
            buf = ""
        buf = f"{buf}\n\n{p}".strip()
    if buf:
        parts.append(buf)
    return [(f"Extrait {n}", t[:MAX_CHUNK]) for n, t in enumerate(parts, 1)]


# ---------------------------------------------------------------- index

@dataclass
class IndexReport:
    indexed: list[str]
    unchanged: list[str]
    skipped: list[str]      # "file: reason"
    removed: list[str]


def reindex(session: Session, folder: Path | None = None) -> IndexReport:
    """Bring the index in line with the files in data/legal/ (new, changed, removed)."""
    folder = Path(folder or config.LEGAL_DIR)
    folder.mkdir(parents=True, exist_ok=True)
    report = IndexReport([], [], [], [])
    present = {}
    for path in sorted(folder.iterdir()):
        if not path.is_file() or path.suffix.lower() not in SUPPORTED:
            continue
        present[path.name] = path
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        known = session.exec(select(LegalChunk.file_sha256).where(LegalChunk.source == path.name)).first()
        if known == sha:
            report.unchanged.append(path.name)
            continue
        try:
            text = read_text(path)
        except Exception as exc:  # unreadable file: say so, keep going
            report.skipped.append(f"{path.name} : illisible ({type(exc).__name__})")
            continue
        if len(text.strip()) < 50:
            report.skipped.append(f"{path.name} : aucun texte (PDF scanné ?)")
            continue
        session.exec(delete(LegalChunk).where(LegalChunk.source == path.name))
        for ref, body in split_articles(text):
            session.add(LegalChunk(source=path.name, title=title_of(path), ref=ref, text=body, file_sha256=sha))
        report.indexed.append(path.name)
    for source in session.exec(select(LegalChunk.source).distinct()).all():
        if source not in present:
            session.exec(delete(LegalChunk).where(LegalChunk.source == source))
            report.removed.append(source)
    session.commit()
    _CACHE.clear()
    return report


def sources(session: Session) -> list[tuple[str, str, int]]:
    """[(file, title, number of articles)] currently indexed."""
    counts = Counter((c.source, c.title) for c in session.exec(select(LegalChunk)).all())
    return sorted((s, t, n) for (s, t), n in counts.items())


# ---------------------------------------------------------------- search (BM25)

_CACHE: dict = {}


def _index(session: Session):
    chunks = list(session.exec(select(LegalChunk).order_by(LegalChunk.id)).all())
    key = (len(chunks), chunks[-1].id if chunks else 0)
    if _CACHE.get("key") != key:
        docs = [Counter(words(f"{c.title} {c.text}")) for c in chunks]
        df = Counter(w for d in docs for w in d)
        avg = sum(sum(d.values()) for d in docs) / len(docs) if docs else 1
        _CACHE.update(key=key, chunks=chunks, docs=docs, df=df, avg=avg)
    return _CACHE


@dataclass
class Hit:
    source: str
    title: str
    ref: str
    text: str
    score: float

    @property
    def excerpt(self) -> str:
        return self.text if len(self.text) <= EXCERPT else self.text[:EXCERPT].rsplit(" ", 1)[0] + " […]"


def search(session: Session, query: str, k: int = 5) -> list[Hit]:
    idx = _index(session)
    terms = words(query)
    if not idx["chunks"] or not terms:
        return []
    n, k1, b = len(idx["chunks"]), 1.5, 0.75
    scored = []
    for chunk, doc in zip(idx["chunks"], idx["docs"]):
        length = sum(doc.values()) or 1
        score = 0.0
        for t in set(terms):
            tf = doc.get(t, 0)
            if not tf:
                continue
            idf = math.log(1 + (n - idx["df"][t] + 0.5) / (idx["df"][t] + 0.5))
            score += idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * length / idx["avg"]))
        if score > 0:
            scored.append(Hit(chunk.source, chunk.title, chunk.ref, chunk.text, round(score, 2)))
    scored.sort(key=lambda h: -h.score)
    return scored[:k]


# ---------------------------------------------------------------- what to look for, per case

BASE_QUERY = "retard de paiement délai de paiement facture créance commerçant intérêts de retard pénalités"


def case_query(case: Case) -> str:
    """Search words built from the case situation only (no client data, no names)."""
    q = [BASE_QUERY]
    state = CaseState(case.state)
    if state in (CaseState.NEGOTIATING, CaseState.AWAITING_APPROVAL, CaseState.AWAITING_SIGNATURE,
                 CaseState.AGREED):
        q.append("reconnaissance de dette échéancier engagement paiement échelonné délai de grâce")
    if state in (CaseState.BROKEN, CaseState.LEGAL_READY):
        q.append("mise en demeure injonction de payer recouvrement tribunal de commerce prescription débiteur")
    reason = (case.manager_reason or "").lower()
    if "contest" in reason or "litige" in reason:
        q.append("contestation litige marchandise non conforme livraison vice garantie")
    if "payé" in reason or "paye" in reason:
        q.append("preuve du paiement quittance libération du débiteur")
    return " ".join(q)


def references_for_case(session: Session, case: Case, k: int = 5) -> list[Hit]:
    return search(session, case_query(case), k)
