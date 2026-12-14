"""Pure parsing helpers shared by the seed loader and the PDF ingestion pipeline."""
import hashlib
import re
from datetime import date, datetime

MONTHS = {m.lower(): i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"], 1)}

DATE_PATTERNS = [
    re.compile(r"\b(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})\b"),
    re.compile(r"\b([A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4})\b"),
    re.compile(r"\bdated\s+(\d{1,2}[./]\d{1,2}[./]\d{4})\b", re.I),
    re.compile(r"\b(\d{1,2}[./]\d{1,2}[./]\d{4})\b"),
]


def cap(v, n):
    if v is None:
        return ""
    v = str(v)
    return v if len(v) <= n else v[: n - 1] + "…"


def extract_date_from_sub(sub: str) -> str:
    """The case's own date lives in a short citation fragment, never in long holding text."""
    if not sub:
        return ""
    segs = [s for s in sub.split(" · ") if len(s) <= 60]
    pre = " · ".join(segs)
    for rx in DATE_PATTERNS:
        m = rx.search(pre)
        if m:
            return m.group(1)
    return ""


def parse_date(text: str) -> date | None:
    if not text:
        return None
    t = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", text.strip(), flags=re.I).replace(",", " ")
    t = re.sub(r"\s+", " ", t)
    m = re.match(r"^(\d{1,2})[./](\d{1,2})[./](\d{4})$", t)
    try:
        if m:
            return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        m = re.match(r"^(\d{1,2}) ([A-Za-z]{3,9}) (\d{4})$", t)
        if m and m.group(2)[:3].lower() in {k[:3] for k in MONTHS}:
            mon = next(v for k, v in MONTHS.items() if k[:3] == m.group(2)[:3].lower())
            return date(int(m.group(3)), mon, int(m.group(1)))
        m = re.match(r"^([A-Za-z]{3,9}) (\d{1,2}) (\d{4})$", t)
        if m and m.group(1)[:3].lower() in {k[:3] for k in MONTHS}:
            mon = next(v for k, v in MONTHS.items() if k[:3] == m.group(1)[:3].lower())
            return date(int(m.group(3)), mon, int(m.group(2)))
    except ValueError:
        return None
    return None


def year_from(*texts: str) -> int | None:
    for t in texts:
        m = re.findall(r"(?<!\d)(20[0-3]\d)(?!\d)", t or "")
        if m:
            return int(m[-1]) if t is texts[0] else int(m[-1])
    return None


def trailing_paren_date(sub: str) -> str:
    m = re.search(r"\(([^()]*\d{4})\)\s*$", sub or "")
    return m.group(1).strip() if m else ""


CASE_TYPE_PATTERNS = [
    (re.compile(r"writ tax", re.I), "Writ Tax"),
    (re.compile(r"w\.?p\.?\s*\(?c\)?|writ petition", re.I), "Writ Petition"),
    (re.compile(r"wpa\b", re.I), "Writ Petition"),
    (re.compile(r"civil appeal", re.I), "Civil Appeal"),
    (re.compile(r"criminal appeal", re.I), "Criminal Appeal"),
    (re.compile(r"special leave petition|slp", re.I), "SLP"),
    (re.compile(r"civil application", re.I), "Civil Application"),
    (re.compile(r"appeal", re.I), "Appeal"),
]

COURT_LABELS = {"sc": "Supreme Court", "hc": "High Court", "gstat": "GSTAT", "aaar": "AAAR", "aar": "AAR"}

HIGH_COURTS = [
    ("Andhra Pradesh", [r"andhra\s+pradesh"]),
    ("Allahabad", [r"allahabad", r"judicature\s+at\s+allahabad"]),
    ("Bombay", [r"bombay", r"judicature\s+at\s+bombay"]),
    ("Calcutta", [r"calcutta", r"kolkata"]),
    ("Chhattisgarh", [r"chhattisgarh"]),
    ("Delhi", [r"delhi"]),
    ("Gauhati", [r"gauhati", r"guwahati"]),
    ("Gujarat", [r"gujarat"]),
    ("Himachal Pradesh", [r"himachal\s+pradesh"]),
    ("Jammu & Kashmir", [r"jammu\s*(?:&|and)\s*kashmir"]),
    ("Jharkhand", [r"jharkhand"]),
    ("Karnataka", [r"karnataka"]),
    ("Kerala", [r"kerala"]),
    ("Madhya Pradesh", [r"madhya\s+pradesh"]),
    ("Madras", [r"madras", r"judicature\s+at\s+madras"]),
    ("Manipur", [r"manipur"]),
    ("Meghalaya", [r"meghalaya"]),
    ("Orissa", [r"orissa", r"odisha"]),
    ("Patna", [r"patna", r"judicature\s+at\s+patna"]),
    ("Punjab and Haryana", [r"punjab\s*(?:&|and)\s*haryana"]),
    ("Rajasthan", [r"rajasthan", r"judicature\s+for\s+rajasthan"]),
    ("Sikkim", [r"sikkim"]),
    ("Telangana", [r"telangana"]),
    ("Tripura", [r"tripura"]),
    ("Uttarakhand", [r"uttarakhand"]),
]


def _detect_high_court(text: str) -> str:
    head = (text or "")[:2000]
    for name, pats in HIGH_COURTS:
        for p in pats:
            if re.search(rf"(?:high\s+court\s+(?:of|for)(?:\s+the\s+state\s+of|\s+judicature\s+(?:at|for))?\s+{p}|{p}\s+high\s+court)", head, re.I):
                return name
    m = re.search(r"([A-Z][a-z]+)\s+High\s+Court", head)
    if m and m.group(1).lower() not in {"hon", "the", "this", "said", "a"}:
        return m.group(1)
    return ""


def derive_court(court: str, title: str, sub: str) -> tuple[str, str]:
    """Returns (court_name, court_line) matching the prototype's card header."""
    if court == "sc":
        t = next((n for rx, n in CASE_TYPE_PATTERNS if rx.search(sub)), None)
        return "Supreme Court", f"Supreme Court ({t})" if t else "Supreme Court"
    if court == "hc":
        city = _detect_high_court(sub)
        t = next((n for rx, n in CASE_TYPE_PATTERNS if rx.search(sub) or rx.search(title)), "Writ Petition")
        return (f"{city} High Court" if city else "High Court",
                f"High Court - {city} ({t})" if city else f"High Court ({t})")
    if court == "gstat":
        m = re.search(r"(Principal Bench|State Bench|Anti-Profiteering)", sub, re.I)
        return "GSTAT", f"GSTAT ({m.group(1)})" if m else "GSTAT"
    label = COURT_LABELS.get(court, court.upper())
    m = re.search(r"·\s*([A-Za-z\s]+?)\s*·", sub)
    if m:
        return f"{m.group(1).strip()} {label}", f"{label} - {m.group(1).strip()}"
    m = re.match(r"^([A-Za-z ]+?) (AAR|AAAR)\b", sub)
    if m:
        return f"{m.group(1).strip()} {label}", f"{label} - {m.group(1).strip()}"
    return label, label


NON_DESC = re.compile("|".join([
    r"high court(,?\s*\d{4})?$", r"^supreme court", r"^\d{4}\s*aar", r"^\d{4}\s*aaar", r"aar$", r"aaar$",
    r"^coram:", r"^\[\d{4}\]", r"civil appeal", r"criminal appeal", r"special leave petition", r"^slp",
    r"writ (tax|petition)", r"^wpa\b", r"civil application", r"^\d{1,2}[./]\d{1,2}[./]\d{4}$",
    r"^\d{1,2}\s+[a-z]{3,9}\s+\d{4}$", r"^[a-z]{3,9}\s+\d{1,2},?\s+\d{4}$",
    r"^aaar/|^gst/|^kar/|^tn/|^haaar/|^goa/", r"^\d{4}\s*insc",
    r"^\(\d{4}\)\s*\d+\s*gstat e-journal\s*\d+", r"^(principal|state) bench,?\s*appeal",
    r"^revenue's appeal against", r"^appeal nos?\.",
]), re.I)


def split_case_description(sub: str) -> str:
    if not sub:
        return ""
    i = sub.find(" — ")
    usable = sub[:i] if (i > -1 and re.match(r"against\s", sub[i + 3:], re.I)) else sub
    parts = [p.strip() for p in usable.split(" · ")]
    parts = [p for p in parts if p and not NON_DESC.search(p) and not (len(p) <= 20 and re.fullmatch(r"[A-Za-z\s]+", p))]
    return " · ".join(parts)


CITATION_RX = re.compile(r"^(\[\d{4}\]|\(\d{4}\)|\d{4}\s*\(\d+\)|\d{4}[- ]VIL|\d{4}\s*INSC|\d{4}-VIL)", re.I)
CASE_NO_RX = re.compile(r"(civil appeal|criminal appeal|special leave|slp|writ|w\.?p|appeal no|apl/|aaar/|haaar|guj/|wpa)", re.I)


def derive_citation_and_case_no(sub: str) -> tuple[str, str]:
    cit, no = [], []
    for seg in [s.strip() for s in (sub or "").split(" · ")]:
        if len(seg) > 120:
            continue
        if CITATION_RX.search(seg):
            cit.append(seg)
        elif CASE_NO_RX.search(seg):
            no.append(seg)
    return " · ".join(cit), " · ".join(no)


def md5_file(path: str, chunk: int = 1 << 20) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        while b := f.read(chunk):
            h.update(b)
    return h.hexdigest()


def sha(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()
