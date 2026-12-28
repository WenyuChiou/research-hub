"""Real HTTP verification of paper identifiers, bibliographic metadata, and OA texts."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import html
import io
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any
import unicodedata
from urllib.parse import quote, urljoin
import xml.etree.ElementTree as ET

import requests
from research_hub._useragent import user_agent
from research_hub.audit import audited, http_request, read_json, read_xml
from research_hub.source_fetch import _is_public_url, _new_public_session
from research_hub.utils.doi import normalize_doi as _normalize_doi

try:
    from rapidfuzz import fuzz
except ImportError:  # pragma: no cover - fallback for environments missing the optional wheel
    from difflib import SequenceMatcher

    class _FuzzFallback:
        @staticmethod
        def ratio(left: str, right: str) -> float:
            return SequenceMatcher(None, _normalize_title(left), _normalize_title(right)).ratio() * 100

        @staticmethod
        def token_sort_ratio(left: str, right: str) -> float:
            lt = " ".join(sorted(_normalize_title(left).split()))
            rt = " ".join(sorted(_normalize_title(right).split()))
            return SequenceMatcher(None, lt, rt).ratio() * 100

        @staticmethod
        def token_set_ratio(left: str, right: str) -> float:
            left_tokens = set(_normalize_title(left).split())
            right_tokens = set(_normalize_title(right).split())
            left_text = " ".join(sorted(left_tokens))
            right_text = " ".join(sorted(right_tokens))
            return SequenceMatcher(None, left_text, right_text).ratio() * 100

    fuzz = _FuzzFallback()

_DOI_ORG_URL = "https://doi.org/{doi}"
_ARXIV_ABS_URL = "https://arxiv.org/abs/{arxiv_id}"
_ARXIV_API_URL = "https://export.arxiv.org/api/query"
_CROSSREF_WORK_URL = "https://api.crossref.org/works/{doi}"
_CROSSREF_SEARCH_URL = "https://api.crossref.org/works"
_OPENALEX_WORK_URL = "https://api.openalex.org/works/doi:{doi}"
_OPENALEX_SEARCH_URL = "https://api.openalex.org/works"
_DATACITE_WORK_URL = "https://api.datacite.org/dois/{doi}"
_EUROPEPMC_SEARCH_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
_EUROPEPMC_FULLTEXT_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/{pmcid}/fullTextXML"
_S2_PAPER_SEARCH = "https://api.semanticscholar.org/graph/v1/paper/search"

_DEFAULT_TIMEOUT = 5.0
_META_TIMEOUT = 10.0
_OA_PDF_TIMEOUT = 20.0
_OA_PDF_MAX_BYTES = 25 * 1024 * 1024
_OA_XML_MAX_BYTES = 15 * 1024 * 1024
_OA_CHUNK_BYTES = 65536
_OA_MAX_REDIRECTS = 6
_OA_MAX_TEXT_CHARS = 500_000
_DEFAULT_RETRIES = 1
_RETRY_BACKOFF_S = 2.0
_CACHE_TTL_DAYS = 7
_TITLE_MATCH_THRESHOLD = 80

_SOURCE_DOI = "doi.org"
_SOURCE_ARXIV = "arxiv.org"
_SOURCE_S2 = "semantic-scholar"
_SOURCE_UNRESOLVED = "unresolved"

_ATOM_NS = "{http://www.w3.org/2005/Atom}"
_ARXIV_NS = "{http://arxiv.org/schemas/atom}"

_STOPWORDS = frozenset({
    "a", "an", "the", "of", "in", "on", "for", "and", "to", "with", "by", "from", "at", "into", "via", "using",
})
_PARTICLES = frozenset({"van", "von", "de", "del", "der", "den", "di", "da", "du", "la", "le"})
_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv"})

_TITLE_MARKER_RE = re.compile(
    r"\b(?:erratum|corrigendum|retraction|retracted|comment\s+on|reply\s+to|"
    r"part\s+(?:i|ii|iii|iv|1|2|3|4)|vol(?:ume)?\.?\s*\d+)\b",
    re.IGNORECASE,
)

_VENUE_ALIASES: dict[str, str] = {
    "wrr": "water resources research",
    "water resour res": "water resources research",
    "hess": "hydrology and earth system sciences",
    "hydrol earth syst sci": "hydrology and earth system sciences",
    "j hydrol": "journal of hydrology",
    "erl": "environmental research letters",
    "environ res lett": "environmental research letters",
    "grl": "geophysical research letters",
    "geophys res lett": "geophysical research letters",
    "pnas": "proceedings of the national academy of sciences",
    "nat clim chang": "nature climate change",
    "npj digit med": "npj digital medicine",
    "acl": "annual meeting of the association for computational linguistics",
    "emnlp": "empirical methods in natural language processing",
    "neurips": "neural information processing systems",
    "nips": "neural information processing systems",
    "icml": "international conference on machine learning",
    "iclr": "international conference on learning representations",
}
_PREPRINT_VENUES = frozenset({
    "arxiv", "arxiv preprint", "corr", "biorxiv", "medrxiv", "eartharxiv", "ssrn", "research square", "chemrxiv",
})


@dataclass
class VerificationResult:
    """Outcome of a single verification attempt."""

    ok: bool
    source: str
    resolved_url: str = ""
    title_match: float = 0.0
    reason: str = ""
    cached_at: str = ""

    def __bool__(self) -> bool:
        return self.ok


_VR_FIELDS = frozenset({"ok", "source", "resolved_url", "title_match", "reason", "cached_at"})


@dataclass
class CanonicalWork:
    """Canonical bibliographic metadata assembled from scholarly registries."""

    title: str = ""
    authors: list[str] = field(default_factory=list)
    year: int | None = None
    known_years: list[int] = field(default_factory=list)
    venue: str = ""
    short_venues: list[str] = field(default_factory=list)
    volume: str = ""
    issue: str = ""
    pages: str = ""
    doi: str = ""
    arxiv_id: str = ""
    url: str = ""
    oa_pdf_url: str = ""
    oa_pdf_urls: list[str] = field(default_factory=list)
    abstract: str = ""
    abstract_source: str = ""
    source: str = ""
    pmcid: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ReferenceMetadataResult:
    """Rich multi-registry bibliographic & identifier verification outcome."""

    ok: bool
    status: str  # verified | needs_correction | hijacked_doi | hijacked_arxiv | not_found | unresolved
    source: str
    identifier_ok: bool = False
    work_found: bool = False
    resolved_url: str = ""
    title_match: float = 0.0
    first_author_match: bool | None = None
    year_note: str = ""
    author_note: str = ""
    bib_note: str = ""
    reason: str = ""
    field_mismatches: dict[str, dict[str, Any]] = field(default_factory=dict)
    minor_field_mismatches: dict[str, dict[str, Any]] = field(default_factory=dict)
    canonical: dict[str, Any] | None = None
    resolved_record: dict[str, Any] | None = None
    corrected_citation: str = ""
    abstract: str = ""
    abstract_source: str = ""
    oa_pdf_url: str = ""
    oa_pdf_urls: list[str] = field(default_factory=list)
    cached_at: str = ""

    def __bool__(self) -> bool:
        return self.ok

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class VerifyCache:
    """7-day JSON cache for verification results."""

    def __init__(self, path: Path, ttl_days: int = _CACHE_TTL_DAYS) -> None:
        self.path = path
        self.ttl = timedelta(days=ttl_days)
        self._data: dict[str, dict[str, Any]] | None = None

    def get(self, key: str) -> VerificationResult | None:
        payload = self.get_raw(key)
        if payload is None:
            return None
        filtered = {k: v for k, v in payload.items() if k in _VR_FIELDS}
        return VerificationResult(**filtered)

    def put(self, key: str, result: VerificationResult) -> None:
        if not result.cached_at:
            result.cached_at = _utc_now_iso()
        self.put_raw(key, asdict(result))

    def get_raw(self, key: str) -> dict[str, Any] | None:
        self._load()
        self._prune_expired()
        assert self._data is not None
        payload = self._data.get(key)
        return dict(payload) if isinstance(payload, dict) else None

    def put_raw(self, key: str, payload: dict[str, Any]) -> None:
        self._load()
        assert self._data is not None
        record = dict(payload)
        if not record.get("cached_at"):
            record["cached_at"] = _utc_now_iso()
        self._data[key] = record
        self._write()

    def _load(self) -> None:
        if self._data is not None:
            return
        if not self.path.exists():
            self._data = {}
            return
        try:
            self._data = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            self._data = {}

    def _write(self) -> None:
        assert self._data is not None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f"{self.path.name}.",
            suffix=".tmp",
            dir=str(self.path.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self._data, handle, ensure_ascii=False, indent=2)
            Path(tmp_name).replace(self.path)
        finally:
            tmp_path = Path(tmp_name)
            if tmp_path.exists():
                tmp_path.unlink()

    def _prune_expired(self) -> None:
        assert self._data is not None
        now = datetime.now(timezone.utc)
        expired = []
        for key, payload in self._data.items():
            cached_at = _parse_cached_at(payload.get("cached_at", "") if isinstance(payload, dict) else "")
            if cached_at is None or now - cached_at > self.ttl:
                expired.append(key)
        if not expired:
            return
        for key in expired:
            self._data.pop(key, None)
        self._write()


@audited("verify-doi", backend="doi.org", evidence="http")
def verify_doi(
    doi: str,
    *,
    expected_title: str | None = None,
    expected_authors: list[str] | None = None,
    expected_year: int | None = None,
    session: requests.Session | None = None,
    cache: VerifyCache | None = None,
) -> VerificationResult:
    """HEAD a DOI at doi.org (or validate metadata if expected_title/authors supplied)."""
    normalized = _normalize_doi(doi)
    if not normalized:
        return VerificationResult(ok=False, source=_SOURCE_UNRESOLVED, reason="empty DOI")
    if expected_title is not None or expected_authors:
        meta = verify_reference_metadata(
            title=expected_title or "",
            authors=expected_authors or [],
            year=expected_year,
            doi=normalized,
            session=session,
            cache=cache,
        )
        src = _SOURCE_DOI if meta.source != _SOURCE_UNRESOLVED else _SOURCE_UNRESOLVED
        return VerificationResult(
            ok=meta.ok,
            source=src,
            resolved_url=meta.resolved_url or _DOI_ORG_URL.format(doi=normalized),
            title_match=meta.title_match,
            reason=meta.reason,
        )
    key = _cache_key("doi", normalized)
    cached = cache.get(key) if cache else None
    if cached is not None:
        return cached
    result = _head_exists(_DOI_ORG_URL.format(doi=normalized), _SOURCE_DOI, session=session)
    if cache:
        cache.put(key, result)
    return result


@audited("verify-arxiv", backend="arxiv.org", evidence="http")
def verify_arxiv(
    arxiv_id: str,
    *,
    expected_title: str | None = None,
    expected_authors: list[str] | None = None,
    expected_year: int | None = None,
    session: requests.Session | None = None,
    cache: VerifyCache | None = None,
) -> VerificationResult:
    """HEAD an arXiv abstract URL (or validate Atom metadata if expected_title/authors supplied)."""
    normalized = _normalize_arxiv_id(arxiv_id)
    if not normalized:
        return VerificationResult(ok=False, source=_SOURCE_UNRESOLVED, reason="empty arXiv ID")
    if expected_title is not None or expected_authors:
        meta = verify_reference_metadata(
            title=expected_title or "",
            authors=expected_authors or [],
            year=expected_year,
            arxiv_id=normalized,
            session=session,
            cache=cache,
        )
        src = _SOURCE_ARXIV if meta.source != _SOURCE_UNRESOLVED else _SOURCE_UNRESOLVED
        return VerificationResult(
            ok=meta.ok,
            source=src,
            resolved_url=meta.resolved_url or _ARXIV_ABS_URL.format(arxiv_id=normalized),
            title_match=meta.title_match,
            reason=meta.reason,
        )
    key = _cache_key("arxiv", normalized)
    cached = cache.get(key) if cache else None
    if cached is not None:
        return cached
    result = _head_exists(_ARXIV_ABS_URL.format(arxiv_id=normalized), _SOURCE_ARXIV, session=session)
    if cache:
        cache.put(key, result)
    return result


@audited("verify-paper", backend="semantic-scholar", evidence="parsed")
def verify_paper(
    title: str,
    authors: list[str] | None = None,
    year: int | None = None,
    *,
    session: requests.Session | None = None,
    cache: VerifyCache | None = None,
) -> VerificationResult:
    """Fuzzy-match a paper title against Semantic Scholar."""
    normalized_title = _normalize_title(title)
    if not normalized_title:
        return VerificationResult(ok=False, source=_SOURCE_UNRESOLVED, reason="empty title")
    key = _cache_key("paper", f"{normalized_title}|{year or ''}")
    cached = cache.get(key) if cache else None
    if cached is not None:
        return cached

    client = session or requests.Session()
    try:
        response = http_request(
            "get",
            _S2_PAPER_SEARCH,
            client=client,
            params={"query": title, "limit": 3, "fields": "title,year,authors,url"},
            timeout=_DEFAULT_TIMEOUT,
        )
        response.raise_for_status()
    except requests.exceptions.RequestException as exc:
        return VerificationResult(
            ok=False,
            source=_SOURCE_UNRESOLVED,
            reason=f"request failed: {exc.__class__.__name__}",
        )

    author_surnames = {_surname(name) for name in authors or [] if _surname(name)}
    best_result: VerificationResult | None = None
    best_reason = "no candidate matched"
    for item in read_json(response, collection=("data",)).get("data", []):
        candidate_title = item.get("title") or ""
        score = float(fuzz.token_set_ratio(title, candidate_title))
        if score < _TITLE_MATCH_THRESHOLD:
            best_reason = f"title match below threshold ({score:.1f})"
            continue
        candidate_year = item.get("year")
        if year is not None and candidate_year is not None and abs(int(candidate_year) - year) > 1:
            best_reason = f"year mismatch ({candidate_year})"
            continue
        if author_surnames:
            candidate_surnames = {
                _surname(author.get("name", ""))
                for author in item.get("authors") or []
                if isinstance(author, dict)
            }
            if not author_surnames.intersection(candidate_surnames):
                best_reason = "author mismatch"
                continue
        best_result = VerificationResult(
            ok=True,
            source=_SOURCE_S2,
            resolved_url=item.get("url", "") or "",
            title_match=score,
            reason=f"title match {score:.1f}",
        )
        break

    result = best_result or VerificationResult(
        ok=False,
        source=_SOURCE_UNRESOLVED,
        reason=best_reason,
    )
    if cache:
        cache.put(key, result)
    return result


# ---------------------------------------------------------------------------
# Multi-registry bibliographic & hijacked-identifier verification
# ---------------------------------------------------------------------------

_CORP_STOP = frozenset({"of", "the", "and", "for", "in", "on", "at", "to", "by", "de", "la", "et"})


def _fold_umlauts_and_accents(text: str) -> str:
    s = (
        text.replace("ä", "ae").replace("ö", "oe").replace("ü", "ue")
        .replace("Ä", "Ae").replace("Ö", "Oe").replace("Ü", "Ue")
        .replace("ß", "ss")
        .replace("ø", "o").replace("Ø", "O")
        .replace("ł", "l").replace("Ł", "L")
        .replace("æ", "ae").replace("Æ", "AE")
        .replace("œ", "oe").replace("Œ", "OE")
        .replace("đ", "d").replace("Đ", "D")
        .replace("ð", "d").replace("Ð", "D")
        .replace("þ", "th").replace("Þ", "TH")
        .replace("ı", "i")
    )
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii")


def _fold_diacritics_preserve_unicode(text: str) -> str:
    s = (
        (text or "").replace("ä", "ae").replace("ö", "oe").replace("ü", "ue")
        .replace("Ä", "Ae").replace("Ö", "Oe").replace("Ü", "Ue")
        .replace("ß", "ss")
        .replace("ø", "o").replace("Ø", "O")
        .replace("ł", "l").replace("Ł", "L")
        .replace("æ", "ae").replace("Æ", "AE")
        .replace("œ", "oe").replace("Œ", "OE")
        .replace("đ", "d").replace("Đ", "D")
        .replace("ð", "d").replace("Ð", "D")
        .replace("þ", "th").replace("Þ", "TH")
        .replace("ı", "i")
    )
    # Strip combining diacritics only from Latin characters so Japanese dakuten/handakuten,
    # Cyrillic й/ё, and Thai tone marks are preserved intact.
    out_chars: list[str] = []
    for ch in unicodedata.normalize("NFC", s):
        if ord(ch) < 0x0250:
            dec = unicodedata.normalize("NFKD", ch)
            out_chars.append("".join(c for c in dec if unicodedata.category(c) != "Mn"))
        else:
            out_chars.append(ch)
    return unicodedata.normalize("NFKC", "".join(out_chars))


def _normalize_title_strict(title: str) -> str:
    folded = _fold_diacritics_preserve_unicode(title or "")
    norm = re.sub(r"[^\w]+", " ", folded.lower(), flags=re.UNICODE).replace("_", " ").strip()
    return re.sub(r"\s+", " ", norm)


def _title_markers(title: str) -> set[str]:
    return {re.sub(r"\s+", " ", m.group(0).lower().strip()) for m in _TITLE_MARKER_RE.finditer(title or "")}


def _title_similarity(cited: str, candidate: str) -> float:
    """Composite title similarity immune to token_set_ratio short-subset inflation."""
    if not cited or not candidate:
        return 0.0
    if _title_markers(cited) != _title_markers(candidate):
        return 0.0
    norm_a = _normalize_title_strict(cited)
    norm_b = _normalize_title_strict(candidate)
    if not norm_a or not norm_b:
        return 0.0
    if norm_a == norm_b:
        return 100.0

    toks_a = norm_a.split()
    toks_b = norm_b.split()
    content_a = [t for t in toks_a if t not in _STOPWORDS] or toks_a
    content_b = [t for t in toks_b if t not in _STOPWORDS] or toks_b

    rat = float(fuzz.ratio(norm_a, norm_b))
    if min(len(content_a), len(content_b)) <= 2:
        return rat

    ca, cb = Counter(content_a), Counter(content_b)
    shared = sum((ca & cb).values())
    token_f1 = 100.0 * (2.0 * shared) / (len(content_a) + len(content_b))
    sort_rat = float(fuzz.token_sort_ratio(norm_a, norm_b))
    set_rat = float(fuzz.token_set_ratio(norm_a, norm_b))

    base = 0.45 * rat + 0.35 * sort_rat + 0.20 * min(set_rat, token_f1 + 15.0)

    sub_split = re.compile(r"\s*(?:[:—–]|\s-\s)\s*")
    prefix_a = _normalize_title_strict(sub_split.split(cited, maxsplit=1)[0])
    prefix_b = _normalize_title_strict(sub_split.split(candidate, maxsplit=1)[0])
    subtitle_match = False
    if prefix_a and prefix_b:
        if len(prefix_a.split()) >= 4 and (
            float(fuzz.ratio(prefix_a, norm_b)) >= 90.0 or float(fuzz.ratio(norm_a, prefix_b)) >= 90.0
        ):
            subtitle_match = True
            base = max(base, 92.0)

    if not subtitle_match:
        base = min(base, token_f1 + 18.0)
    return round(min(100.0, max(0.0, base)), 2)


def _surname_norm_forms(family: str) -> set[str]:
    nfkd = unicodedata.normalize("NFKD", family).encode("ascii", "ignore").decode("ascii").lower()
    uml = _fold_umlauts_and_accents(family).lower()
    out: set[str] = set()
    for s in (nfkd, uml):
        clean = re.sub(r"[^a-z0-9-]+", "", s).strip("-")
        if clean:
            out.add(clean)
            out.add(clean.replace("-", ""))
    return out


def _org_acronym_forms(name: str) -> set[str]:
    clean = _fold_umlauts_and_accents(name or "").strip()
    if not clean:
        return set()
    alpha_only = re.sub(r"[^A-Za-z]", "", clean)
    words = [re.sub(r"[^A-Za-z]", "", w) for w in re.split(r"[\s/-]+", clean) if re.sub(r"[^A-Za-z]", "", w)]
    forms: set[str] = set()
    if 2 <= len(alpha_only) <= 8 and clean.isupper():
        forms.add(alpha_only.lower())
    if len(words) >= 3:
        sig_words = [w for w in words if w.lower() not in _CORP_STOP]
        if len(sig_words) >= 2:
            forms.add("".join(w[0].lower() for w in sig_words))
    return forms


def _author_surname_variants(raw_name: str) -> set[str]:
    text = (raw_name or "").strip()
    if not text or re.fullmatch(r"(?:and\s+)?(?:et\s+al\.?|others)", text, re.IGNORECASE):
        return set()
    acro_forms = _org_acronym_forms(text)
    if "," in text:
        family = text.split(",", 1)[0].strip()
        variants = set(_surname_norm_forms(family)) | acro_forms
        fam_toks = [t for t in re.split(r"\s+", family) if t and t.lower().rstrip(".") not in _PARTICLES]
        if fam_toks:
            variants |= _surname_norm_forms(" ".join(fam_toks))
            # Spanish/Portuguese double surnames: "García Márquez, Gabriel" -> match "García Márquez" or "Márquez" or "García"
            if len(fam_toks) == 2 and all(len(t.rstrip(".")) >= 3 for t in fam_toks):
                variants |= _surname_norm_forms(fam_toks[0])
                variants |= _surname_norm_forms(fam_toks[1])
        return {v for v in variants if v}

    tokens = [t for t in re.split(r"\s+", text) if t]
    while tokens and re.sub(r"[^a-z]", "", tokens[-1].lower()) in _SUFFIXES:
        tokens.pop()
    family = tokens[-1] if tokens else text
    variants = set(_surname_norm_forms(family)) | acro_forms
    if len(tokens) >= 2 and tokens[-2].lower().rstrip(".") in _PARTICLES:
        family_with_p = " ".join(tokens[-2:])
        if len(tokens) >= 3 and tokens[-3].lower().rstrip(".") in _PARTICLES:
            family_with_p = " ".join(tokens[-3:])
        variants |= _surname_norm_forms(family_with_p)
    # Multi-word name without comma: include trailing double surname (e.g. "Gabriel García Márquez")
    if len(tokens) >= 3 and all(len(t.rstrip(".")) >= 3 for t in tokens[-2:]):
        if tokens[-2].lower().rstrip(".") not in _PARTICLES and tokens[-1].lower().rstrip(".") not in _PARTICLES:
            variants |= _surname_norm_forms(f"{tokens[-2]} {tokens[-1]}")
    return {v for v in variants if v}


def _compare_authors(cited_authors: list[str], cand_authors: list[str]) -> tuple[str, bool | None, float]:
    """Return (status: 'missing'|'match'|'partial'|'conflict', first_author_match, overlap_ratio)."""
    cited_clean = [a.strip() for a in (cited_authors or []) if a and a.strip()]
    has_et_al = any(re.search(r"\b(?:et\s+al\.?|and\s+others|^others$)\b", a, re.IGNORECASE) for a in cited_clean)
    cited_sets = [_author_surname_variants(a) for a in cited_clean]
    cited_sets = [s for s in cited_sets if s]
    if not cited_sets:
        return "missing", None, 0.0
    cand_sets = [_author_surname_variants(a) for a in (cand_authors or []) if a and a.strip()]
    cand_sets = [s for s in cand_sets if s]
    if not cand_sets:
        return "partial", None, 0.0

    first_match = bool(cited_sets[0] & cand_sets[0])
    if not first_match:
        c0_toks = {
            _fold_umlauts_and_accents(t).lower().strip(".,")
            for t in re.split(r"[\s,]+", cited_clean[0])
            if len(t.strip(".,")) > 1
        }
        k0_toks = {
            _fold_umlauts_and_accents(t).lower().strip(".,")
            for t in re.split(r"[\s,]+", cand_authors[0])
            if len(t.strip(".,")) > 1
        }
        if len(c0_toks) >= 2 and c0_toks == k0_toks:
            first_match = True

    matched_count = sum(1 for cs in cited_sets if any(bool(cs & ks) for ks in cand_sets))
    overlap = matched_count / float(len(cited_sets))

    if first_match and (overlap >= 0.75 or (has_et_al and overlap == 1.0) or len(cited_sets) == 1):
        return "match", True, overlap
    if (first_match and overlap >= 0.50) or (not first_match and len(cited_sets) >= 2 and overlap >= 0.67):
        return "partial", first_match, overlap
    return "conflict", first_match, overlap


def _clean_venue_string(raw_venue: str) -> str:
    v = (raw_venue or "").strip()
    if not v:
        return ""
    v = re.sub(r"https?://\S+", " ", v)
    v = re.sub(r"\b(?:doi:\s*)?10\.\d{4,9}/\S+", " ", v, flags=re.IGNORECASE)
    v = re.sub(r"\barXiv(?:\s+preprint)?\s*:?\s*\d{4}\.\d{4,5}(?:v\d+)?\b", "arXiv", v, flags=re.IGNORECASE)
    v = re.sub(r"\s*\(((?:19|20)\d{2}[a-z]?)\)", " ", v)
    # Strip explicit volume/issue/page suffixes without truncating conference names like
    # "Proceedings of the 2026 Annual Meeting of the ACL" or "Proceedings of the 41st ICML".
    v = re.sub(r"[,;.]?\s*\b(?:vol(?:ume)?\.?|no\.?|issue|pp\.?|pages)\s*[\w.-]+.*$", "", v, flags=re.IGNORECASE)
    is_proceedings = bool(re.match(r"^\s*(?:in\s+)?(?:proceedings|advances|findings)\s+(?:of|in)\b", v, re.IGNORECASE))
    if not is_proceedings:
        v = re.sub(
            r"(?<!\bthe)(?<!\bof)(?<!\bin)(?<!\bon)(?<!\bfor)[,;.]?\s+"
            r"(?!(?:19|20)\d{2}\b)(?!\d+(?:st|nd|rd|th)\b)"
            r"\d+\s*(?:\([^)]+\))?\s*[,:]?\s*[eE]?\d[\w.-]*(?:\s*[-–—]\s*\d+)?.*$",
            "",
            v,
            flags=re.IGNORECASE,
        )
    v = _normalize_title_strict(v)
    return _VENUE_ALIASES.get(v, v)


def _is_abbrev_prefix_match(short_norm: str, full_norm: str) -> bool:
    s_toks = [t for t in short_norm.split() if t not in _STOPWORDS]
    f_toks = [t for t in full_norm.split() if t not in _STOPWORDS]
    if not s_toks or not f_toks or len(s_toks) > len(f_toks):
        return False
    fi = 0
    for st in s_toks:
        while fi < len(f_toks) and not f_toks[fi].startswith(st[: min(len(st), 4)]):
            fi += 1
        if fi >= len(f_toks):
            return False
        fi += 1
    return len(s_toks) >= 2


def _venues_compatible(cited_venue: str, work: CanonicalWork) -> bool:
    c_norm = _clean_venue_string(cited_venue)
    if not c_norm:
        return True
    candidates = [_clean_venue_string(work.venue)] + [_clean_venue_string(sv) for sv in work.short_venues]
    candidates = [c for c in candidates if c]
    if not candidates:
        return True

    if c_norm in _PREPRINT_VENUES:
        if work.arxiv_id or any(c in _PREPRINT_VENUES for c in candidates):
            return True
    # Only allow preprint-to-preprint matching; never rubber-stamp a prestige journal on an arXiv-only preprint.
    if all(c in _PREPRINT_VENUES for c in candidates):
        return c_norm in _PREPRINT_VENUES or "arxiv" in c_norm

    for cand in candidates:
        if c_norm == cand:
            return True
        if len(c_norm) >= 5 and len(cand) >= 5 and (c_norm in cand or cand in c_norm):
            return True
        if float(fuzz.ratio(c_norm, cand)) >= 86.0:
            return True
        if _is_abbrev_prefix_match(c_norm, cand) or _is_abbrev_prefix_match(cand, c_norm):
            return True
        inits = "".join(t[0] for t in cand.split() if t not in _STOPWORDS)
        if len(inits) >= 3 and c_norm == inits:
            return True
    return False


def _strip_jats_and_html(raw: str) -> str:
    if not raw:
        return ""
    cleaned = re.sub(r"<[^>]+>", " ", raw)
    cleaned = html.unescape(cleaned)
    cleaned = re.sub(r"^\s*abstract[\s.:—–-]+", "", cleaned, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", cleaned).strip()


def _reconstruct_openalex_abstract(inv: dict[str, list[int]] | None) -> str:
    if not isinstance(inv, dict) or not inv:
        return ""
    pairs: list[tuple[int, str]] = []
    for word, positions in inv.items():
        if isinstance(positions, list):
            for pos in positions:
                if isinstance(pos, int):
                    pairs.append((pos, str(word)))
    if not pairs:
        return ""
    pairs.sort(key=lambda x: x[0])
    return re.sub(r"\s+", " ", " ".join(w for _, w in pairs)).strip()


def _is_substantive_abstract(text: str) -> bool:
    return bool(text and len(text.split()) >= 18)


_OA_TRUSTED_HOSTS = (
    "arxiv.org",
    "pmc.ncbi.nlm.nih.gov",
    "europepmc.org",
    "zenodo.org",
    "hal.science",
    "copernicus.org",
    "mdpi.com",
    "plos.org",
    "frontiersin.org",
    "biomedcentral.com",
    "peerj.com",
    "nature.com/articles/",
)


def _normalize_oa_pdf_url(url: str) -> str:
    u = (url or "").strip()
    if not u.startswith(("https://", "http://")):
        return ""
    low = u.lower()
    if low.endswith("_reference.pdf"):
        return ""
    if "link.springer.com/content/pdf/" in low and not low.split("?", 1)[0].endswith(".pdf"):
        parts = u.split("?", 1)
        u = parts[0].rstrip("/") + ".pdf" + (f"?{parts[1]}" if len(parts) > 1 else "")
    return u


def _oa_url_priority(url: str) -> int:
    low = url.lower()
    if any(h in low for h in ("arxiv.org/pdf/", "pmc.ncbi.nlm.nih.gov", "europepmc.org", "zenodo.org", "hal.science", "escholarship.org", "repository", "dspace")):
        return 0
    if any(h in low for h in ("copernicus.org", "plos.org", "mdpi.com", "frontiersin.org", "biomedcentral.com", "nature.com/articles/", "peerj.com")):
        return 1
    if "link.springer.com/content/pdf/" in low:
        return 2
    if low.split("?", 1)[0].endswith(".pdf"):
        return 3
    return 4


def _rank_oa_pdf_urls(urls: list[str]) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in urls:
        norm = _normalize_oa_pdf_url(raw)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        cleaned.append(norm)
    cleaned.sort(key=lambda u: _oa_url_priority(u))
    return cleaned


def _crossref_has_cc_license(msg: dict[str, Any]) -> bool:
    for lic in msg.get("license") or []:
        if isinstance(lic, dict) and "creativecommons.org" in str(lic.get("URL") or "").lower():
            return True
    return False


def _infer_publisher_oa_pdf_url(doi: str, arxiv_id: str) -> str:
    """Deterministic direct OA PDF URL patterns for Gold OA publishers & arXiv."""
    if arxiv_id:
        base = re.sub(r"v\d+$", "", _normalize_arxiv_id(arxiv_id), flags=re.IGNORECASE)
        return f"https://arxiv.org/pdf/{base}.pdf"
    d = (doi or "").lower().strip()
    if d.startswith("10.48550/arxiv."):
        aid = d.split("10.48550/arxiv.", 1)[1]
        return f"https://arxiv.org/pdf/{aid}.pdf"
    m_cop = re.match(r"^10\.5194/([a-z]+)-(\d+)-(\d+)-(\d{4})$", d)
    if m_cop:
        j, vol, page, yr = m_cop.groups()
        return f"https://{j}.copernicus.org/articles/{vol}/{page}/{yr}/{j}-{vol}-{page}-{yr}.pdf"
    return ""


def _parse_crossref_work(msg: dict[str, Any]) -> CanonicalWork:
    titles = msg.get("title") or []
    title = str(titles[0] if isinstance(titles, list) and titles else (titles or "")).strip()
    title = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", title))).strip()

    authors: list[str] = []
    for a in msg.get("author") or []:
        if not isinstance(a, dict):
            continue
        fam = str(a.get("family") or "").strip()
        giv = str(a.get("given") or "").strip()
        name = str(a.get("name") or "").strip()
        if fam and giv:
            authors.append(f"{fam}, {giv}")
        elif fam or name:
            authors.append(fam or name)

    years: list[int] = []
    for field_name in ("issued", "published-print", "published-online", "published", "created"):
        node = msg.get(field_name)
        if isinstance(node, dict):
            dp = node.get("date-parts")
            if isinstance(dp, list) and dp and isinstance(dp[0], list) and dp[0]:
                yr = dp[0][0]
                if isinstance(yr, int) and 1800 <= yr <= 2100 and yr not in years:
                    years.append(yr)

    ct = msg.get("container-title") or []
    venue = str(ct[0] if isinstance(ct, list) and ct else (ct or "")).strip()
    if not venue and isinstance(msg.get("event"), dict):
        venue = str(msg["event"].get("name") or "").strip()
    venue = html.unescape(venue)

    sct = msg.get("short-container-title") or []
    short_venues = [html.unescape(str(x).strip()) for x in (sct if isinstance(sct, list) else [sct]) if str(x).strip()]

    doi = _normalize_doi(str(msg.get("DOI") or ""))
    arxiv_id = _normalize_arxiv_id(doi.split("10.48550/arxiv.", 1)[1]) if "10.48550/arxiv." in doi else ""
    abstract = _strip_jats_and_html(str(msg.get("abstract") or ""))
    if not _is_substantive_abstract(abstract):
        abstract = ""

    has_cc = _crossref_has_cc_license(msg)
    cr_pdf_urls: list[str] = []
    for link in msg.get("link") or []:
        if not isinstance(link, dict):
            continue
        if "pdf" in str(link.get("content-type") or "").lower():
            u = _normalize_oa_pdf_url(str(link.get("URL") or ""))
            if not u:
                continue
            low_u = u.lower()
            if has_cc or any(h in low_u for h in _OA_TRUSTED_HOSTS):
                cr_pdf_urls.append(u)
    cr_pdf_urls = _rank_oa_pdf_urls(cr_pdf_urls)
    oa_pdf_url = cr_pdf_urls[0] if cr_pdf_urls else ""

    return CanonicalWork(
        title=title,
        authors=authors,
        year=years[0] if years else None,
        known_years=years,
        venue=venue,
        short_venues=short_venues,
        volume=str(msg.get("volume") or "").strip(),
        issue=str(msg.get("issue") or "").strip(),
        pages=str(msg.get("page") or msg.get("article-number") or "").strip(),
        doi=doi,
        arxiv_id=arxiv_id,
        url=f"https://doi.org/{doi}" if doi else str(msg.get("URL") or ""),
        oa_pdf_url=oa_pdf_url,
        oa_pdf_urls=cr_pdf_urls,
        abstract=abstract,
        abstract_source="crossref" if abstract else "",
        source="crossref",
    )


def _parse_openalex_work(item: dict[str, Any]) -> CanonicalWork:
    raw_t = str(item.get("title") or item.get("display_name") or "")
    title = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw_t))).strip()
    authors: list[str] = []
    for auth in item.get("authorships") or []:
        if isinstance(auth, dict):
            aname = str((auth.get("author") or {}).get("display_name") or auth.get("raw_author_name") or "").strip()
            if aname:
                authors.append(aname)
    pub_yr = item.get("publication_year")
    years = [int(pub_yr)] if isinstance(pub_yr, int) and 1800 <= pub_yr <= 2100 else []
    pub_date = str(item.get("publication_date") or "")
    if len(pub_date) >= 4 and pub_date[:4].isdigit():
        dy = int(pub_date[:4])
        if 1800 <= dy <= 2100 and dy not in years:
            years.append(dy)

    prim = item.get("primary_location") or {}
    src = (prim.get("source") or {}) if isinstance(prim, dict) else {}
    venue = str(src.get("display_name") or "").strip()

    biblio = item.get("biblio") or {}
    fp = str(biblio.get("first_page") or "").strip()
    lp = str(biblio.get("last_page") or "").strip()
    pages = f"{fp}-{lp}" if (fp and lp and fp != lp) else fp

    raw_doi = str(item.get("doi") or "")
    doi = _normalize_doi(raw_doi)
    arxiv_id = _normalize_arxiv_id(doi.split("10.48550/arxiv.", 1)[1]) if "10.48550/arxiv." in doi else ""
    if not arxiv_id:
        ids = item.get("ids") or {}
        if isinstance(ids, dict):
            for v in ids.values():
                if isinstance(v, str) and "arxiv.org" in v.lower():
                    arxiv_id = _normalize_arxiv_id(v)
                    break

    best_oa = item.get("best_oa_location") or {}
    oa_info = item.get("open_access") or {}
    oa_urls: list[str] = []
    if isinstance(best_oa, dict) and best_oa.get("pdf_url"):
        oa_urls.append(str(best_oa["pdf_url"]).strip())
    for loc in item.get("locations") or []:
        if isinstance(loc, dict) and loc.get("is_oa") and loc.get("pdf_url"):
            oa_urls.append(str(loc["pdf_url"]).strip())
    if isinstance(prim, dict) and prim.get("pdf_url"):
        oa_urls.append(str(prim["pdf_url"]).strip())
    if isinstance(oa_info, dict) and oa_info.get("oa_url") and str(oa_info.get("oa_url")).lower().split("?", 1)[0].endswith(".pdf"):
        oa_urls.append(str(oa_info["oa_url"]).strip())
    if arxiv_id:
        oa_urls.append(f"https://arxiv.org/pdf/{arxiv_id}.pdf")
    ids_dict = item.get("ids") if isinstance(item.get("ids"), dict) else {}
    pmcid = ""
    raw_pmcid = str(ids_dict.get("pmcid") or "").strip()
    if raw_pmcid:
        m_pmc = re.search(r"(PMC\d+)", raw_pmcid, re.IGNORECASE)
        if m_pmc:
            pmcid = m_pmc.group(1).upper()
            oa_urls.append(f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/pdf/")
    oa_urls = _rank_oa_pdf_urls(oa_urls)
    oa_pdf_url = oa_urls[0] if oa_urls else ""

    abstract = _reconstruct_openalex_abstract(item.get("abstract_inverted_index"))
    if not _is_substantive_abstract(abstract):
        abstract = ""

    return CanonicalWork(
        title=title,
        authors=authors,
        year=years[0] if years else None,
        known_years=years,
        venue=venue,
        short_venues=[],
        volume=str(biblio.get("volume") or "").strip(),
        issue=str(biblio.get("issue") or "").strip(),
        pages=pages,
        doi=doi,
        arxiv_id=arxiv_id,
        url=f"https://doi.org/{doi}" if doi else str(item.get("id") or ""),
        oa_pdf_url=oa_pdf_url,
        oa_pdf_urls=oa_urls,
        abstract=abstract,
        abstract_source="openalex" if abstract else "",
        source="openalex",
        pmcid=pmcid,
    )


def _parse_datacite_work(payload: dict[str, Any]) -> CanonicalWork | None:
    data = payload.get("data") if isinstance(payload, dict) else None
    attrs = data.get("attributes") if isinstance(data, dict) else None
    if not isinstance(attrs, dict):
        return None
    titles = attrs.get("titles") or []
    title = ""
    if isinstance(titles, list) and titles and isinstance(titles[0], dict):
        title = str(titles[0].get("title") or "").strip()
    authors: list[str] = []
    for c in attrs.get("creators") or []:
        if not isinstance(c, dict):
            continue
        fam = str(c.get("familyName") or "").strip()
        giv = str(c.get("givenName") or "").strip()
        name = str(c.get("name") or "").strip()
        if fam and giv:
            authors.append(f"{fam}, {giv}")
        elif fam or name:
            authors.append(fam or name)
    pub_yr = attrs.get("publicationYear")
    years = [int(pub_yr)] if isinstance(pub_yr, int) and 1800 <= pub_yr <= 2100 else []
    doi = _normalize_doi(str(attrs.get("doi") or ""))
    arxiv_id = ""
    oa_urls: list[str] = []
    if "10.48550/arxiv." in doi:
        arxiv_id = _normalize_arxiv_id(doi.split("10.48550/arxiv.", 1)[1])
        base_aid = re.sub(r"v\d+$", "", arxiv_id, flags=re.IGNORECASE)
        if base_aid:
            oa_urls.append(f"https://arxiv.org/pdf/{base_aid}.pdf")
    venue = str(attrs.get("publisher") or "").strip()
    if isinstance(attrs.get("container"), dict) and attrs["container"].get("title"):
        venue = str(attrs["container"]["title"]).strip()
    abstract = ""
    for desc in attrs.get("descriptions") or []:
        if isinstance(desc, dict) and str(desc.get("descriptionType") or "").lower() == "abstract":
            cand_abs = _strip_jats_and_html(str(desc.get("description") or ""))
            if _is_substantive_abstract(cand_abs):
                abstract = cand_abs
                break
    return CanonicalWork(
        title=title,
        authors=authors,
        year=years[0] if years else None,
        known_years=years,
        venue=venue,
        doi=doi,
        arxiv_id=arxiv_id,
        url=f"https://doi.org/{doi}" if doi else str(attrs.get("url") or ""),
        oa_pdf_url=oa_urls[0] if oa_urls else "",
        oa_pdf_urls=oa_urls,
        abstract=abstract,
        abstract_source="datacite" if abstract else "",
        source="datacite",
    )


def _merge_canonical_works(primary: CanonicalWork, secondary: CanonicalWork) -> CanonicalWork:
    known_years = list(primary.known_years)
    for y in secondary.known_years:
        if y not in known_years:
            known_years.append(y)
    short_venues = list(primary.short_venues)
    for sv in secondary.short_venues:
        if sv not in short_venues:
            short_venues.append(sv)
    if secondary.venue and secondary.venue not in short_venues and secondary.venue != primary.venue:
        short_venues.append(secondary.venue)

    abstract = primary.abstract or secondary.abstract
    abstract_source = primary.abstract_source if primary.abstract else secondary.abstract_source
    combined_source = "+".join(dict.fromkeys(s for s in (primary.source, secondary.source) if s))
    merged_urls = _rank_oa_pdf_urls(
        list(primary.oa_pdf_urls or ([primary.oa_pdf_url] if primary.oa_pdf_url else []))
        + list(secondary.oa_pdf_urls or ([secondary.oa_pdf_url] if secondary.oa_pdf_url else []))
    )
    # Prefer non-preprint venue when merging arXiv with published CrossRef/OpenAlex record
    p_is_preprint = _clean_venue_string(primary.venue) in _PREPRINT_VENUES if primary.venue else True
    s_is_preprint = _clean_venue_string(secondary.venue) in _PREPRINT_VENUES if secondary.venue else True
    if p_is_preprint and secondary.venue and not s_is_preprint:
        venue = secondary.venue
    else:
        venue = primary.venue or secondary.venue
    return CanonicalWork(
        title=primary.title or secondary.title,
        authors=primary.authors or secondary.authors,
        year=primary.year or secondary.year,
        known_years=known_years,
        venue=venue,
        short_venues=short_venues,
        volume=primary.volume or secondary.volume,
        issue=primary.issue or secondary.issue,
        pages=primary.pages or secondary.pages,
        doi=primary.doi or secondary.doi,
        arxiv_id=primary.arxiv_id or secondary.arxiv_id,
        url=primary.url or secondary.url,
        oa_pdf_url=merged_urls[0] if merged_urls else "",
        oa_pdf_urls=merged_urls,
        abstract=abstract,
        abstract_source=abstract_source,
        source=combined_source,
        pmcid=primary.pmcid or secondary.pmcid,
    )


def _fetch_arxiv_atom(arxiv_id: str, client: requests.Session) -> tuple[CanonicalWork | None, bool]:
    """Return (work_or_None, catalog_responded_definitively)."""
    clean_id = _normalize_arxiv_id(arxiv_id)
    if not clean_id:
        return None, False
    m_req_v = re.search(r"(v\d+)$", clean_id, re.IGNORECASE)
    req_ver = m_req_v.group(1).lower() if m_req_v else ""
    base_id = re.sub(r"v\d+$", "", clean_id, flags=re.IGNORECASE)
    query_id = f"{base_id}{req_ver}" if req_ver else base_id
    resp = None
    for attempt in range(2):
        try:
            resp = http_request(
                "get",
                _ARXIV_API_URL,
                client=client,
                params={"id_list": query_id},
                timeout=_META_TIMEOUT,
                headers={"User-Agent": user_agent(None)},
            )
        except requests.exceptions.RequestException:
            resp = None
            if attempt == 0:
                time.sleep(1.0)
                continue
            return None, False
        if resp.status_code in (429, 500, 502, 503, 504) and attempt == 0:
            time.sleep(1.0)
            continue
        break
    if resp is None:
        return None, False
    if resp.status_code != 200:
        return None, resp.status_code in (400, 404)
    try:
        root = read_xml(resp.text, root_tag=f"{_ATOM_NS}feed")
    except Exception:
        return None, False
    entry = root.find(f"{_ATOM_NS}entry")
    if entry is None:
        return None, True
    entry_id = (entry.findtext(f"{_ATOM_NS}id") or "").strip()
    m_id = re.search(r"arxiv\.org/abs/(\d{4}\.\d{4,5}|[a-z-]+(?:\.[A-Z]{2})?/\d{7})(v\d+)?", entry_id, re.IGNORECASE)
    if not m_id:
        return None, True
    obs_base = m_id.group(1)
    obs_ver = (m_id.group(2) or "").lower()
    if obs_base.lower() != base_id.lower():
        return None, True
    if req_ver and obs_ver and obs_ver != req_ver:
        return None, True

    title = re.sub(r"\s+", " ", (entry.findtext(f"{_ATOM_NS}title") or "").strip()).strip()
    if not title or title.lower() == "error":
        return None, True

    authors = [
        (a_el.findtext(f"{_ATOM_NS}name") or "").strip()
        for a_el in entry.findall(f"{_ATOM_NS}author")
        if (a_el.findtext(f"{_ATOM_NS}name") or "").strip()
    ]
    years: list[int] = []
    for tag in ("published", "updated"):
        dt = (entry.findtext(f"{_ATOM_NS}{tag}") or "").strip()
        if len(dt) >= 4 and dt[:4].isdigit():
            yr = int(dt[:4])
            if 1990 <= yr <= 2100 and yr not in years:
                years.append(yr)

    summary = re.sub(r"\s+", " ", (entry.findtext(f"{_ATOM_NS}summary") or "").strip())
    if not _is_substantive_abstract(summary):
        summary = ""
    jref = re.sub(r"\s+", " ", (entry.findtext(f"{_ARXIV_NS}journal_ref") or "").strip())
    adoi = _normalize_doi((entry.findtext(f"{_ARXIV_NS}doi") or "").strip())
    if not adoi:
        adoi = f"10.48550/arxiv.{obs_base}".lower()
    pdf_id = f"{obs_base}{obs_ver}" if (req_ver and obs_ver) else obs_base

    return CanonicalWork(
        title=title,
        authors=authors,
        year=years[0] if years else None,
        known_years=years,
        venue=jref or "arXiv",
        short_venues=["arXiv"] if jref else [],
        doi=adoi,
        arxiv_id=pdf_id,
        url=f"https://arxiv.org/abs/{pdf_id}",
        oa_pdf_url=f"https://arxiv.org/pdf/{pdf_id}.pdf",
        oa_pdf_urls=[f"https://arxiv.org/pdf/{pdf_id}.pdf"],
        abstract=summary,
        abstract_source="arxiv" if summary else "",
        source="arxiv",
    ), True


def _fetch_doi_metadata(norm_doi: str, client: requests.Session) -> tuple[CanonicalWork | None, bool]:
    """Query CrossRef + OpenAlex (+ DataCite fallback) by DOI. Return (work_or_None, any_authoritative_response)."""
    cr_work: CanonicalWork | None = None
    oa_work: CanonicalWork | None = None
    any_authoritative = False

    try:
        resp = http_request(
            "get",
            _CROSSREF_WORK_URL.format(doi=quote(norm_doi, safe="")),
            client=client,
            timeout=_META_TIMEOUT,
            headers={"User-Agent": user_agent(None)},
        )
        if resp.status_code == 200:
            any_authoritative = True
            payload = read_json(resp)
            msg = payload.get("message") if isinstance(payload, dict) else None
            if isinstance(msg, dict) and _normalize_doi(str(msg.get("DOI") or "")) == norm_doi:
                cr_work = _parse_crossref_work(msg)
        elif resp.status_code == 404:
            any_authoritative = True
    except (requests.exceptions.RequestException, ValueError):
        pass

    # Always query OpenAlex too so real OA PDFs / PMC IDs are never masked by CrossRef TDM links.
    try:
        resp_oa = http_request(
            "get",
            _OPENALEX_WORK_URL.format(doi=quote(norm_doi, safe="")),
            client=client,
            timeout=_META_TIMEOUT,
            headers={"User-Agent": user_agent(None)},
        )
        if resp_oa.status_code == 200:
            any_authoritative = True
            data_oa = read_json(resp_oa)
            if isinstance(data_oa, dict) and _normalize_doi(str(data_oa.get("doi") or "")) == norm_doi:
                oa_work = _parse_openalex_work(data_oa)
        elif resp_oa.status_code == 404:
            any_authoritative = True
    except (requests.exceptions.RequestException, ValueError):
        pass

    merged = _merge_canonical_works(cr_work, oa_work) if (cr_work and oa_work) else (cr_work or oa_work)

    # DataCite fallback for Zenodo / Figshare / Dryad / software & dataset DOIs
    if merged is None:
        try:
            resp_dc = http_request(
                "get",
                _DATACITE_WORK_URL.format(doi=quote(norm_doi, safe="")),
                client=client,
                timeout=_META_TIMEOUT,
                headers={"User-Agent": user_agent(None)},
            )
            if resp_dc.status_code == 200:
                any_authoritative = True
                data_dc = read_json(resp_dc)
                dc_work = _parse_datacite_work(data_dc) if isinstance(data_dc, dict) else None
                if dc_work is not None and dc_work.doi == norm_doi:
                    merged = dc_work
            elif resp_dc.status_code == 404:
                any_authoritative = True
        except (requests.exceptions.RequestException, ValueError):
            pass

    if merged:
        inferred = _infer_publisher_oa_pdf_url(merged.doi, merged.arxiv_id)
        if inferred:
            merged.oa_pdf_urls = _rank_oa_pdf_urls([inferred] + list(merged.oa_pdf_urls or []))
            merged.oa_pdf_url = merged.oa_pdf_urls[0] if merged.oa_pdf_urls else ""
    return merged, any_authoritative


def _search_bibliographic_candidates(
    title: str,
    authors: list[str],
    client: requests.Session,
) -> tuple[list[CanonicalWork], bool]:
    """Search CrossRef + OpenAlex (+ S2 fallback) by title & lead author."""
    if not _normalize_title_strict(title):
        return [], False
    lead_variants = _author_surname_variants(authors[0]) if authors else set()
    lead_hint = sorted(lead_variants, key=len, reverse=True)[0] if lead_variants else ""

    by_key: dict[str, CanonicalWork] = {}
    ordered_keys: list[str] = []
    any_200 = False

    def _add_candidate(w: CanonicalWork) -> None:
        if not w.title:
            return
        inferred = _infer_publisher_oa_pdf_url(w.doi, w.arxiv_id)
        ranked = _rank_oa_pdf_urls(list(w.oa_pdf_urls or ([w.oa_pdf_url] if w.oa_pdf_url else [])) + ([inferred] if inferred else []))
        w.oa_pdf_urls = ranked
        w.oa_pdf_url = ranked[0] if ranked else ""
        k = w.doi or (f"arxiv:{w.arxiv_id}" if w.arxiv_id else f"t:{_normalize_title_strict(w.title)[:80]}|{w.year or ''}")
        if k in by_key:
            by_key[k] = _merge_canonical_works(by_key[k], w)
        else:
            by_key[k] = w
            ordered_keys.append(k)

    # 1. CrossRef bibliographic search (no year filter so multi-year typos still recover canonical work!)
    cr_params: dict[str, Any] = {
        "query.bibliographic": f"{title} {lead_hint}".strip(),
        "rows": 5,
    }
    if lead_hint:
        cr_params["query.author"] = lead_hint
    try:
        r_cr = http_request(
            "get",
            _CROSSREF_SEARCH_URL,
            client=client,
            params=cr_params,
            timeout=_META_TIMEOUT,
            headers={"User-Agent": user_agent(None)},
        )
        if r_cr.status_code == 200:
            any_200 = True
            payload = read_json(r_cr)
            items = ((payload.get("message") or {}).get("items") or []) if isinstance(payload, dict) else []
            for it in items:
                if isinstance(it, dict):
                    _add_candidate(_parse_crossref_work(it))
    except (requests.exceptions.RequestException, ValueError):
        pass

    # 2. OpenAlex title search (also enriches abstracts & OA PDF URLs on DOI-matched CrossRef hits!)
    clean_oa_q = re.sub(r"\s+", " ", re.sub(r"[^\w\s-]", " ", title)).strip()
    if clean_oa_q:
        try:
            r_oa = http_request(
                "get",
                _OPENALEX_SEARCH_URL,
                client=client,
                params={"search": clean_oa_q, "per-page": 5},
                timeout=_META_TIMEOUT,
                headers={"User-Agent": user_agent(None)},
            )
            if r_oa.status_code == 200:
                any_200 = True
                payload_oa = read_json(r_oa)
                results_oa = (payload_oa.get("results") or []) if isinstance(payload_oa, dict) else []
                for it in results_oa:
                    if isinstance(it, dict):
                        _add_candidate(_parse_openalex_work(it))
        except (requests.exceptions.RequestException, ValueError):
            pass

    # 3. Semantic Scholar fallback only when CrossRef + OpenAlex yielded no strong title match
    has_strong = any(_title_similarity(title, by_key[k].title) >= 85.0 for k in ordered_keys)
    if not has_strong:
        try:
            r_s2 = http_request(
                "get",
                _S2_PAPER_SEARCH,
                client=client,
                params={
                    "query": title,
                    "limit": 5,
                    "fields": "title,abstract,year,authors,externalIds,venue,url,openAccessPdf,journal",
                },
                timeout=_META_TIMEOUT,
                headers={"User-Agent": user_agent(None)},
            )
            if r_s2.status_code == 200:
                any_200 = True
                data_s2 = read_json(r_s2, collection=("data",)).get("data", [])
                for it in data_s2:
                    if not isinstance(it, dict):
                        continue
                    ext = it.get("externalIds") or {}
                    doi_s2 = _normalize_doi(str(ext.get("DOI") or "")) if isinstance(ext, dict) else ""
                    arx_s2 = _normalize_arxiv_id(str(ext.get("ArXiv") or "")) if isinstance(ext, dict) else ""
                    yr_s2 = it.get("year")
                    yrs_s2 = [int(yr_s2)] if isinstance(yr_s2, int) else []
                    oa_s2 = (
                        str((it.get("openAccessPdf") or {}).get("url") or "").strip()
                        if isinstance(it.get("openAccessPdf"), dict)
                        else ""
                    )
                    abs_s2 = re.sub(r"\s+", " ", str(it.get("abstract") or "").strip())
                    if not _is_substantive_abstract(abs_s2):
                        abs_s2 = ""
                    j_s2 = it.get("journal") or {}
                    venue_s2 = str((j_s2.get("name") if isinstance(j_s2, dict) else "") or it.get("venue") or "").strip()
                    _add_candidate(CanonicalWork(
                        title=str(it.get("title") or "").strip(),
                        authors=[
                            str(a.get("name") or "").strip()
                            for a in (it.get("authors") or [])
                            if isinstance(a, dict) and a.get("name")
                        ],
                        year=yrs_s2[0] if yrs_s2 else None,
                        known_years=yrs_s2,
                        venue=venue_s2,
                        volume=str(j_s2.get("volume") or "").strip() if isinstance(j_s2, dict) else "",
                        pages=str(j_s2.get("pages") or "").strip() if isinstance(j_s2, dict) else "",
                        doi=doi_s2,
                        arxiv_id=arx_s2,
                        url=f"https://doi.org/{doi_s2}" if doi_s2 else str(it.get("url") or ""),
                        oa_pdf_url=_normalize_oa_pdf_url(oa_s2),
                        oa_pdf_urls=[_normalize_oa_pdf_url(oa_s2)] if _normalize_oa_pdf_url(oa_s2) else [],
                        abstract=abs_s2,
                        abstract_source="semantic-scholar" if abs_s2 else "",
                        source="semantic-scholar",
                    ))
        except (requests.exceptions.RequestException, ValueError):
            pass

    return [by_key[k] for k in ordered_keys], any_200


def _format_corrected_citation(work: CanonicalWork) -> str:
    auth_str = ", ".join(work.authors[:6])
    if len(work.authors) > 6:
        auth_str += ", et al."
    yr_str = str(work.year) if work.year else "n.d."
    parts = [f"{auth_str} ({yr_str})." if auth_str else f"({yr_str})."]
    if work.title:
        parts.append(f"{work.title.rstrip('.')}.")
    if work.venue:
        vpart = work.venue
        if work.volume:
            vpart += f", {work.volume}"
            if work.issue:
                vpart += f"({work.issue})"
        if work.pages:
            vpart += f", {work.pages}"
        parts.append(f"{vpart.rstrip('.')}.")
    if work.doi:
        parts.append(f"https://doi.org/{work.doi}")
    elif work.arxiv_id:
        parts.append(f"https://arxiv.org/abs/{work.arxiv_id}")
    elif work.url:
        parts.append(work.url)
    return " ".join(parts).strip()


def _parse_year_int(year: int | str | None) -> int | None:
    if isinstance(year, int):
        return year if 1800 <= year <= 2100 else None
    if isinstance(year, str):
        m = re.match(r"^\s*((?:18|19|20)\d{2})", year)
        if m:
            return int(m.group(1))
    return None


@audited("verify-reference-metadata", backend="multi", evidence="http")
def verify_reference_metadata(
    title: str = "",
    authors: list[str] | None = None,
    year: int | str | None = None,
    venue: str = "",
    doi: str = "",
    arxiv_id: str = "",
    *,
    volume: str = "",
    issue: str = "",
    pages: str = "",
    session: requests.Session | None = None,
    cache: VerifyCache | None = None,
) -> ReferenceMetadataResult:
    """Verify identity, metadata accuracy, hijacked IDs, and OA abstract/PDF across arXiv, CrossRef, OpenAlex, DataCite, and S2."""
    norm_doi = _normalize_doi(doi)
    norm_arxiv = _normalize_arxiv_id(arxiv_id)
    if not norm_arxiv and "10.48550/arxiv." in norm_doi:
        norm_arxiv = _normalize_arxiv_id(norm_doi.split("10.48550/arxiv.", 1)[1])
    cited_authors = [a.strip() for a in (authors or []) if a and a.strip()]
    cited_year = _parse_year_int(year)
    cited_title = (title or "").strip()
    cited_venue = (venue or "").strip()
    cited_volume = str(volume or "").strip()
    cited_issue = str(issue or "").strip()
    cited_pages = str(pages or "").strip()

    if not norm_doi and not norm_arxiv and not _normalize_title_strict(cited_title):
        return ReferenceMetadataResult(
            ok=False,
            status="unresolved",
            source=_SOURCE_UNRESOLVED,
            reason="no_identifier_or_title",
        )

    cache_ident = json.dumps(
        [
            norm_doi,
            norm_arxiv,
            _normalize_title_strict(cited_title),
            [_fold_umlauts_and_accents(a).lower() for a in cited_authors],
            cited_year,
            _clean_venue_string(cited_venue),
            cited_volume,
            cited_issue,
            cited_pages,
        ],
        ensure_ascii=False,
    )
    ckey = "refmeta_v2:" + _cache_key("refmeta_v2", cache_ident)
    if cache is not None:
        raw_cached = cache.get_raw(ckey)
        if raw_cached is not None:
            allowed = set(ReferenceMetadataResult.__dataclass_fields__.keys())
            return ReferenceMetadataResult(**{k: v for k, v in raw_cached.items() if k in allowed})

    client = session or requests.Session()
    any_catalog_ok = False
    id_not_found_label = ""

    # 0. Detect explicit conflicting arXiv DOI vs explicit arXiv ID up front
    if norm_doi and "10.48550/arxiv." in norm_doi and arxiv_id:
        doi_aid = _normalize_arxiv_id(norm_doi.split("10.48550/arxiv.", 1)[1])
        doi_base = re.sub(r"v\d+$", "", doi_aid, flags=re.IGNORECASE).lower()
        exp_base = re.sub(r"v\d+$", "", norm_arxiv, flags=re.IGNORECASE).lower()
        m_dv = re.search(r"(v\d+)$", doi_aid, re.IGNORECASE)
        m_ev = re.search(r"(v\d+)$", norm_arxiv, re.IGNORECASE)
        if doi_base != exp_base or (m_dv and m_ev and m_dv.group(1).lower() != m_ev.group(1).lower()):
            conflict_res = ReferenceMetadataResult(
                ok=False,
                status="hijacked_arxiv",
                source="arxiv",
                identifier_ok=False,
                work_found=False,
                reason=f"Conflicting arXiv identifiers: DOI {norm_doi} vs arXiv:{norm_arxiv}",
                field_mismatches={"identifier": {"doi": norm_doi, "arxiv_id": norm_arxiv}},
            )
            if cache is not None:
                cache.put_raw(ckey, conflict_res.to_dict())
            return conflict_res

    # 1. Explicit arXiv ID via arXiv Atom API (with DataCite/OpenAlex/CrossRef 10.48550/arxiv.<id> fallback on transient outage)
    if norm_arxiv and (not norm_doi or "10.48550/arxiv." in norm_doi):
        arx_work, arx_responded = _fetch_arxiv_atom(norm_arxiv, client)
        any_catalog_ok = any_catalog_ok or arx_responded
        if arx_work is None and not arx_responded:
            base_aid = re.sub(r"v\d+$", "", norm_arxiv, flags=re.IGNORECASE)
            arx_doi = f"10.48550/arxiv.{base_aid}".lower()
            fb_work, fb_resp = _fetch_doi_metadata(arx_doi, client)
            any_catalog_ok = any_catalog_ok or fb_resp
            if fb_work is not None:
                if not fb_work.arxiv_id:
                    fb_work.arxiv_id = base_aid
                pdf_url = f"https://arxiv.org/pdf/{base_aid}.pdf"
                fb_work.oa_pdf_urls = _rank_oa_pdf_urls([pdf_url] + list(fb_work.oa_pdf_urls or []))
                fb_work.oa_pdf_url = fb_work.oa_pdf_urls[0] if fb_work.oa_pdf_urls else pdf_url
                arx_work = fb_work
        if arx_work is not None:
            # If arXiv record has only preprint venue but cited entry claims a published venue, check registries
            c_venue_norm = _clean_venue_string(cited_venue)
            if (
                c_venue_norm
                and c_venue_norm not in _PREPRINT_VENUES
                and _clean_venue_string(arx_work.venue) in _PREPRINT_VENUES
                and _normalize_title_strict(arx_work.title)
            ):
                pub_cands, _ = _search_bibliographic_candidates(arx_work.title, arx_work.authors, client)
                for pc in pub_cands:
                    if pc.venue and _clean_venue_string(pc.venue) not in _PREPRINT_VENUES:
                        if _title_similarity(arx_work.title, pc.title) >= 90.0:
                            pc_astat, _, _ = _compare_authors(arx_work.authors[:2], pc.authors)
                            if pc_astat in {"match", "partial"}:
                                arx_work = _merge_canonical_works(arx_work, pc)
                                break
            res = _evaluate_identifier_match(
                work=arx_work,
                id_kind="arxiv",
                cited_id=norm_arxiv,
                cited_title=cited_title,
                cited_authors=cited_authors,
                cited_year=cited_year,
                cited_venue=cited_venue,
                cited_volume=cited_volume,
                cited_issue=cited_issue,
                cited_pages=cited_pages,
                client=client,
            )
            if cache is not None:
                cache.put_raw(ckey, res.to_dict())
            return res
        if arx_responded:
            id_not_found_label = f"arXiv:{norm_arxiv}"

    # 2. Explicit DOI via CrossRef + OpenAlex (+ DataCite fallback)
    if norm_doi and "10.48550/arxiv." not in norm_doi:
        doi_work, doi_responded = _fetch_doi_metadata(norm_doi, client)
        any_catalog_ok = any_catalog_ok or doi_responded
        if doi_work is not None:
            # Cross-check explicit arXiv ID when supplied alongside a publication DOI
            if norm_arxiv:
                arx_chk, arx_chk_resp = _fetch_arxiv_atom(norm_arxiv, client)
                if arx_chk is None and not arx_chk_resp:
                    base_aid = re.sub(r"v\d+$", "", norm_arxiv, flags=re.IGNORECASE)
                    arx_chk, arx_chk_resp = _fetch_doi_metadata(f"10.48550/arxiv.{base_aid}".lower(), client)
                if arx_chk is None and arx_chk_resp:
                    mm_res = ReferenceMetadataResult(
                        ok=False,
                        status="needs_correction",
                        source=doi_work.source or "crossref+openalex",
                        identifier_ok=False,
                        work_found=True,
                        resolved_url=doi_work.url,
                        reason=f"DOI {norm_doi} resolved, but explicit arXiv:{norm_arxiv} was not found.",
                        field_mismatches={"arxiv_id": {"cited": norm_arxiv, "canonical": doi_work.arxiv_id or ""}},
                        canonical=doi_work.to_dict(),
                        corrected_citation=_format_corrected_citation(doi_work),
                    )
                    if cache is not None:
                        cache.put_raw(ckey, mm_res.to_dict())
                    return mm_res
                if arx_chk is not None:
                    if _title_similarity(doi_work.title, arx_chk.title) < 80.0:
                        cf_res = ReferenceMetadataResult(
                            ok=False,
                            status="hijacked_arxiv",
                            source="arxiv+doi",
                            identifier_ok=False,
                            work_found=True,
                            resolved_url=doi_work.url,
                            reason=(
                                f"Conflicting identifiers: DOI {norm_doi} resolves to '{doi_work.title}', "
                                f"whereas arXiv:{norm_arxiv} resolves to '{arx_chk.title}'"
                            ),
                            field_mismatches={
                                "identifier": {
                                    "doi": norm_doi,
                                    "doi_title": doi_work.title,
                                    "arxiv_id": norm_arxiv,
                                    "arxiv_title": arx_chk.title,
                                }
                            },
                            canonical=doi_work.to_dict(),
                            resolved_record=arx_chk.to_dict(),
                            corrected_citation=_format_corrected_citation(doi_work),
                        )
                        if cache is not None:
                            cache.put_raw(ckey, cf_res.to_dict())
                        return cf_res
                    doi_work = _merge_canonical_works(doi_work, arx_chk)
            res = _evaluate_identifier_match(
                work=doi_work,
                id_kind="doi",
                cited_id=norm_doi,
                cited_title=cited_title,
                cited_authors=cited_authors,
                cited_year=cited_year,
                cited_venue=cited_venue,
                cited_volume=cited_volume,
                cited_issue=cited_issue,
                cited_pages=cited_pages,
                client=client,
            )
            if cache is not None:
                cache.put_raw(ckey, res.to_dict())
            return res
        if doi_responded:
            id_not_found_label = f"DOI {norm_doi}"

    # 3. Bibliographic Title + Author Search (no identifier, or supplied identifier 404'd)
    if _normalize_title_strict(cited_title):
        candidates, search_responded = _search_bibliographic_candidates(cited_title, cited_authors, client)
        any_catalog_ok = any_catalog_ok or search_responded
        best_res = _select_best_bibliographic_candidate(
            candidates=candidates,
            cited_title=cited_title,
            cited_authors=cited_authors,
            cited_year=cited_year,
            cited_venue=cited_venue,
            cited_volume=cited_volume,
            cited_issue=cited_issue,
            cited_pages=cited_pages,
            broken_identifier_note=id_not_found_label,
        )
        if best_res is not None:
            if cache is not None:
                cache.put_raw(ckey, best_res.to_dict())
            return best_res

    status = "not_found" if any_catalog_ok else "unresolved"
    reason = (
        f"{id_not_found_label} not found and no matching work in CrossRef/OpenAlex/S2"
        if (any_catalog_ok and id_not_found_label)
        else (
            "no matching bibliographic work in CrossRef/OpenAlex/S2"
            if any_catalog_ok
            else "upstream registries unreachable or rate-limited"
        )
    )
    final_res = ReferenceMetadataResult(
        ok=False,
        status=status,
        source="crossref+openalex" if any_catalog_ok else _SOURCE_UNRESOLVED,
        identifier_ok=False,
        work_found=False,
        reason=reason,
    )
    if cache is not None and any_catalog_ok:
        cache.put_raw(ckey, final_res.to_dict())
    return final_res


def _evaluate_identifier_match(
    *,
    work: CanonicalWork,
    id_kind: str,
    cited_id: str,
    cited_title: str,
    cited_authors: list[str],
    cited_year: int | None,
    cited_venue: str,
    cited_volume: str = "",
    cited_issue: str = "",
    cited_pages: str = "",
    client: requests.Session,
) -> ReferenceMetadataResult:
    title_sim = _title_similarity(cited_title, work.title) if cited_title else 100.0
    auth_status, first_match, overlap = _compare_authors(cited_authors, work.authors)

    is_hijacked = False
    if cited_title and title_sim < 65.0:
        is_hijacked = True
    elif cited_title and title_sim < 85.0 and auth_status == "conflict":
        is_hijacked = True
    elif not cited_title and cited_authors and auth_status == "conflict":
        is_hijacked = True

    if is_hijacked:
        hijack_status = "hijacked_doi" if id_kind == "doi" else "hijacked_arxiv"
        actual_auth = work.authors[0] if work.authors else "Unknown"
        if len(work.authors) > 1:
            actual_auth += " et al."
        reason = (
            f"Cited {id_kind.upper()} {cited_id} resolves to an unrelated work: "
            f"'{work.title}' ({actual_auth}, {work.year or 'n.d.'}, {work.venue or work.source}); "
            f"title similarity={title_sim:.1f}%"
        )
        true_canonical: dict[str, Any] | None = None
        corrected = ""
        if _normalize_title_strict(cited_title):
            cands, _ = _search_bibliographic_candidates(cited_title, cited_authors, client)
            recovered = _select_best_bibliographic_candidate(
                candidates=cands,
                cited_title=cited_title,
                cited_authors=cited_authors,
                cited_year=cited_year,
                cited_venue=cited_venue,
                broken_identifier_note="",
            )
            if recovered is not None and recovered.work_found and recovered.canonical:
                true_canonical = recovered.canonical
                corrected = recovered.corrected_citation
                reason += (
                    f". Cited title actually matches "
                    f"{true_canonical.get('doi') or true_canonical.get('url') or 'another record'}."
                )
        return ReferenceMetadataResult(
            ok=False,
            status=hijack_status,
            source=work.source or id_kind,
            identifier_ok=False,
            work_found=bool(true_canonical),
            resolved_url=work.url,
            title_match=title_sim,
            first_author_match=first_match,
            reason=reason,
            field_mismatches={
                id_kind: {"cited": cited_id, "resolves_to_title": work.title, "resolves_to_year": work.year},
            },
            canonical=true_canonical,
            resolved_record=work.to_dict(),
            corrected_citation=corrected,
            abstract="",
            abstract_source="",
            oa_pdf_url="",
        )

    return _build_matched_work_result(
        work=work,
        title_sim=title_sim,
        auth_status=auth_status,
        first_match=first_match,
        auth_overlap=overlap,
        cited_title=cited_title,
        cited_authors=cited_authors,
        cited_year=cited_year,
        cited_venue=cited_venue,
        cited_volume=cited_volume,
        cited_issue=cited_issue,
        cited_pages=cited_pages,
        identifier_ok=True,
        broken_identifier_note="",
    )


def _select_best_bibliographic_candidate(
    *,
    candidates: list[CanonicalWork],
    cited_title: str,
    cited_authors: list[str],
    cited_year: int | None,
    cited_venue: str,
    cited_volume: str = "",
    cited_issue: str = "",
    cited_pages: str = "",
    broken_identifier_note: str,
) -> ReferenceMetadataResult | None:
    best_pair: tuple[float, CanonicalWork, float, str, bool | None, float] | None = None
    for cand in candidates:
        tsim = _title_similarity(cited_title, cand.title)
        if tsim < 85.0:
            continue
        astatus, fmatch, overlap = _compare_authors(cited_authors, cand.authors)
        if astatus == "conflict":
            continue
        if astatus == "missing" and tsim < 92.0:
            continue
        if not broken_identifier_note and tsim < 88.0 and astatus != "match":
            continue
        yr_bonus = 0.0
        if cited_year and cand.known_years:
            min_diff = min(abs(cited_year - y) for y in cand.known_years)
            yr_bonus = 4.0 if min_diff == 0 else (2.0 if min_diff == 1 else 0.0)
        rank = tsim + (6.0 * overlap) + yr_bonus + (1.5 if cand.abstract else 0.0)
        if best_pair is None or rank > best_pair[0]:
            best_pair = (rank, cand, tsim, astatus, fmatch, overlap)

    if best_pair is None:
        return None
    _, work, tsim, astatus, fmatch, overlap = best_pair
    return _build_matched_work_result(
        work=work,
        title_sim=tsim,
        auth_status=astatus,
        first_match=fmatch,
        auth_overlap=overlap,
        cited_title=cited_title,
        cited_authors=cited_authors,
        cited_year=cited_year,
        cited_venue=cited_venue,
        cited_volume=cited_volume,
        cited_issue=cited_issue,
        cited_pages=cited_pages,
        identifier_ok=not bool(broken_identifier_note),
        broken_identifier_note=broken_identifier_note,
    )


def _norm_bib_pages(val: str) -> str:
    s = re.sub(r"[–—−]", "-", str(val or "").strip()).lower()
    s = re.sub(r"\s+", "", s)
    s = re.sub(r"^(?:pp?\.?|art\.?)", "", s)
    return s.strip(".,;")


def _build_matched_work_result(
    *,
    work: CanonicalWork,
    title_sim: float,
    auth_status: str,
    first_match: bool | None,
    auth_overlap: float,
    cited_title: str,
    cited_authors: list[str],
    cited_year: int | None,
    cited_venue: str,
    cited_volume: str = "",
    cited_issue: str = "",
    cited_pages: str = "",
    identifier_ok: bool,
    broken_identifier_note: str,
) -> ReferenceMetadataResult:
    mismatches: dict[str, dict[str, Any]] = {}
    minor_mismatches: dict[str, dict[str, Any]] = {}
    year_note = ""
    author_note = ""
    bib_notes: list[str] = []

    if broken_identifier_note:
        mismatches["identifier"] = {
            "cited": broken_identifier_note,
            "canonical": work.doi or (f"arXiv:{work.arxiv_id}" if work.arxiv_id else work.url),
        }

    if cited_year is not None and work.known_years:
        min_diff = min(abs(cited_year - y) for y in work.known_years)
        if min_diff >= 2:
            mismatches["year"] = {"cited": cited_year, "canonical": work.year, "known_years": work.known_years}
        elif min_diff == 1 or (work.year is not None and cited_year != work.year):
            year_note = f"Online-first/issue year tolerance: cited {cited_year}, registry years {work.known_years}"

    if cited_venue and not _venues_compatible(cited_venue, work):
        mismatches["venue"] = {"cited": cited_venue, "canonical": work.venue}

    if auth_status in {"partial", "conflict"}:
        mismatches["authors"] = {"cited": cited_authors, "canonical": work.authors}
    elif auth_status == "match" and len(work.authors) > len(cited_authors) and cited_authors:
        author_note = f"Cited {len(cited_authors)} of {len(work.authors)} registry authors."

    if cited_title and title_sim < 89.0:
        mismatches["title"] = {"cited": cited_title, "canonical": work.title, "similarity": title_sim}

    # Advisory minor bibliographic checks (never block a valid DOI / identity match)
    if cited_volume and work.volume and cited_volume.strip().lower() != work.volume.strip().lower():
        minor_mismatches["volume"] = {"cited": cited_volume, "canonical": work.volume}
        bib_notes.append(f"volume differs: cited {cited_volume} vs registry {work.volume}")
    if cited_issue and work.issue and cited_issue.strip().lower() != work.issue.strip().lower():
        minor_mismatches["issue"] = {"cited": cited_issue, "canonical": work.issue}
        bib_notes.append(f"issue differs: cited {cited_issue} vs registry {work.issue}")
    c_pg = _norm_bib_pages(cited_pages)
    w_pg = _norm_bib_pages(work.pages)
    if c_pg and w_pg and c_pg != w_pg:
        # Handle single start-page match on article page range (e.g. cited "4073" vs "4073-4092")
        if "-" in w_pg and "-" not in c_pg and w_pg.split("-", 1)[0] == c_pg:
            pass
        else:
            minor_mismatches["pages"] = {"cited": cited_pages, "canonical": work.pages}
            bib_notes.append(f"pages/article number differs: cited {cited_pages} vs registry {work.pages}")
    bib_note = "; ".join(bib_notes)

    ranked_urls = _rank_oa_pdf_urls(list(work.oa_pdf_urls or ([work.oa_pdf_url] if work.oa_pdf_url else [])))
    primary_pdf = ranked_urls[0] if ranked_urls else ""

    corrected = _format_corrected_citation(work)
    if mismatches:
        mm_keys = ", ".join(mismatches.keys())
        reason = f"Matched real work '{work.title}' ({work.year or 'n.d.'}), but metadata differs on: {mm_keys}"
        return ReferenceMetadataResult(
            ok=False,
            status="needs_correction",
            source=work.source or "crossref+openalex",
            identifier_ok=identifier_ok,
            work_found=True,
            resolved_url=work.url,
            title_match=title_sim,
            first_author_match=first_match,
            year_note=year_note,
            author_note=author_note,
            bib_note=bib_note,
            reason=reason,
            field_mismatches=mismatches,
            minor_field_mismatches=minor_mismatches,
            canonical=work.to_dict(),
            corrected_citation=corrected,
            abstract=work.abstract if (first_match is not False and title_sim >= 88.0) else "",
            abstract_source=work.abstract_source if (first_match is not False and title_sim >= 88.0) else "",
            oa_pdf_url=primary_pdf,
            oa_pdf_urls=ranked_urls,
        )

    reason = f"Verified against {work.source} (title match {title_sim:.1f}%)"
    if year_note:
        reason += f" [{year_note}]"
    if bib_note:
        reason += f" [advisory: {bib_note}]"
    return ReferenceMetadataResult(
        ok=True,
        status="verified",
        source=work.source or "crossref+openalex",
        identifier_ok=True,
        work_found=True,
        resolved_url=work.url,
        title_match=title_sim,
        first_author_match=first_match,
        year_note=year_note,
        author_note=author_note,
        bib_note=bib_note,
        reason=reason,
        field_mismatches={},
        minor_field_mismatches=minor_mismatches,
        canonical=work.to_dict(),
        corrected_citation=corrected,
        abstract=work.abstract,
        abstract_source=work.abstract_source,
        oa_pdf_url=primary_pdf,
        oa_pdf_urls=ranked_urls,
    )


def extract_pdf_bytes_text_with_meta(
    pdf_bytes: bytes,
    *,
    max_pages: int = 40,
    max_chars: int = _OA_MAX_TEXT_CHARS,
) -> tuple[str, bool]:
    """Extract page-indexed text and a truncation flag from PDF bytes (bounded & skips encrypted)."""
    if not pdf_bytes or not pdf_bytes.lstrip().startswith(b"%PDF-"):
        return "", False
    pages_out: list[str] = []

    def _join_capped(chunks: list[str], hit_limit: bool) -> tuple[str, bool]:
        joined = "\n\n".join(chunks)
        return joined[:max_chars], (hit_limit or len(joined) > max_chars)

    try:
        import pypdf  # type: ignore

        reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
        if getattr(reader, "is_encrypted", False):
            return "", False
        page_count = len(reader.pages)
        total = 0
        hit_limit = page_count > max_pages
        for idx, page in enumerate(reader.pages[:max_pages], start=1):
            txt = (page.extract_text() or "").strip()
            if txt:
                chunk = f"[Page {idx}]\n{txt}"
                pages_out.append(chunk)
                total += len(chunk)
                if total >= max_chars:
                    hit_limit = True
                    break
        if total >= 400:
            return _join_capped(pages_out, hit_limit)
    except Exception:
        pages_out = []

    try:
        import fitz  # type: ignore

        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        try:
            if getattr(doc, "is_encrypted", False):
                return "", False
            page_count = len(doc)
            total = 0
            hit_limit = page_count > max_pages
            for idx in range(min(page_count, max_pages)):
                txt = (doc[idx].get_text("text") or "").strip()
                if txt:
                    chunk = f"[Page {idx + 1}]\n{txt}"
                    pages_out.append(chunk)
                    total += len(chunk)
                    if total >= max_chars:
                        hit_limit = True
                        break
        finally:
            doc.close()
        if sum(len(p) for p in pages_out) >= 400:
            return _join_capped(pages_out, hit_limit)
    except Exception:
        pages_out = []

    try:
        import pdfplumber  # type: ignore

        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            page_count = len(pdf.pages)
            total = 0
            hit_limit = page_count > max_pages
            for idx, page in enumerate(pdf.pages[:max_pages], start=1):
                txt = (page.extract_text() or "").strip()
                if txt:
                    chunk = f"[Page {idx}]\n{txt}"
                    pages_out.append(chunk)
                    total += len(chunk)
                    if total >= max_chars:
                        hit_limit = True
                        break
        if pages_out:
            return _join_capped(pages_out, hit_limit)
    except Exception:
        pass

    return "", False


def extract_pdf_bytes_text(pdf_bytes: bytes, *, max_pages: int = 40, max_chars: int = _OA_MAX_TEXT_CHARS) -> str:
    """Extract page-indexed text from PDF bytes using pypdf, fitz, or pdfplumber (bounded & skips encrypted)."""
    text, _truncated = extract_pdf_bytes_text_with_meta(pdf_bytes, max_pages=max_pages, max_chars=max_chars)
    return text


def _download_public_bytes_bounded(
    url: str,
    *,
    session: requests.Session | None = None,
    max_bytes: int = _OA_PDF_MAX_BYTES,
    max_redirects: int = _OA_MAX_REDIRECTS,
    timeout: float = _OA_PDF_TIMEOUT,
) -> tuple[bytes, str]:
    """Download public HTTP/HTTPS bytes with SSRF guard, manual redirect hops, and streaming byte cap."""
    own_session = session is None
    client = _new_public_session() if own_session else session
    current = (url or "").strip()
    try:
        for _hop in range(max_redirects + 1):
            if not _is_public_url(current, resolve_dns=True):
                return b"", "blocked_unsafe_url"
            try:
                if isinstance(client, requests.Session):
                    if own_session:
                        client.cookies.clear()
                    req = requests.Request(
                        "GET",
                        current,
                        headers={"User-Agent": user_agent(None)},
                    )
                    prep = client.prepare_request(req)
                    settings = client.merge_environment_settings(prep.url, {}, True, None, None)
                    adapter = client.get_adapter(url=prep.url)
                    # Call adapter.send directly so requests 2.34+ never invokes
                    # Session.resolve_redirects() and buffers 3xx response bodies.
                    resp = adapter.send(prep, timeout=timeout, **settings)
                else:
                    resp = client.get(
                        current,
                        stream=True,
                        allow_redirects=False,
                        timeout=timeout,
                        headers={"User-Agent": user_agent(None)},
                    )
            except (requests.exceptions.RequestException, OSError) as exc:
                return b"", f"download_failed:{exc.__class__.__name__}"

            try:
                status = int(resp.status_code)
                if status in (301, 302, 303, 307, 308):
                    location = str((resp.headers or {}).get("Location") or "").strip()
                    if not location:
                        return b"", f"http_{status}"
                    current = urljoin(current, location)
                    continue
                if status != 200:
                    return b"", f"http_{status}"
                cl_raw = str((resp.headers or {}).get("Content-Length") or "").strip()
                if cl_raw.isdigit() and int(cl_raw) > max_bytes:
                    return b"", "exceeds_max_pdf_bytes"
                buf = bytearray()
                try:
                    for chunk in resp.iter_content(chunk_size=_OA_CHUNK_BYTES):
                        if not chunk:
                            continue
                        buf.extend(chunk)
                        if len(buf) > max_bytes:
                            return b"", "exceeds_max_pdf_bytes"
                except (requests.exceptions.RequestException, OSError) as exc:
                    return b"", f"download_failed:{exc.__class__.__name__}"
                return bytes(buf), "ok"
            finally:
                close_fn = getattr(resp, "close", None)
                if callable(close_fn):
                    close_fn()
        return b"", "too_many_redirects"
    finally:
        if own_session:
            close_s = getattr(client, "close", None)
            if callable(close_s):
                close_s()


def _extract_jats_fulltext_xml(xml_bytes: bytes, *, max_chars: int = _OA_MAX_TEXT_CHARS) -> str:
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return ""
    blocks: list[str] = []
    total = 0
    for elem in root.iter():
        tag = elem.tag.split("}")[-1].lower()
        if tag in ("article-title", "title", "p"):
            txt = re.sub(r"\s+", " ", "".join(elem.itertext())).strip()
            if txt and (tag != "p" or len(txt) >= 25):
                blocks.append(txt)
                total += len(txt)
                if total >= max_chars:
                    break
    return "\n\n".join(blocks)[:max_chars]


def _fetch_europepmc_fulltext_xml(
    doi: str,
    *,
    session: requests.Session | None = None,
) -> tuple[str, str]:
    """Fetch open-access JATS fullTextXML from EuropePMC when publisher PDFs return 403/503."""
    norm_doi = _normalize_doi(doi)
    if not norm_doi:
        return "", "no_doi"
    search_url = f"{_EUROPEPMC_SEARCH_URL}?query={quote(f'DOI:{norm_doi}', safe='')}&format=json&pageSize=1"
    raw_json, status = _download_public_bytes_bounded(
        search_url,
        session=session,
        max_bytes=2 * 1024 * 1024,
        timeout=_META_TIMEOUT,
    )
    if status != "ok":
        return "", f"epmc_search_{status}"
    try:
        payload = json.loads(raw_json.decode("utf-8", errors="replace"))
        results = ((payload.get("resultList") or {}).get("result") or []) if isinstance(payload, dict) else []
        pmcid = str(results[0].get("pmcid") or "").strip().upper() if results and isinstance(results[0], dict) else ""
    except (ValueError, KeyError, IndexError):
        return "", "epmc_parse_error"
    if not pmcid or not re.fullmatch(r"PMC\d+", pmcid):
        return "", "epmc_no_pmcid"
    xml_url = _EUROPEPMC_FULLTEXT_URL.format(pmcid=pmcid)
    raw_xml, xstatus = _download_public_bytes_bounded(
        xml_url,
        session=session,
        max_bytes=_OA_XML_MAX_BYTES,
        timeout=_OA_PDF_TIMEOUT,
    )
    if xstatus != "ok":
        return "", f"epmc_xml_{xstatus}"
    text = _extract_jats_fulltext_xml(raw_xml)
    if len(text.split()) < 80:
        return "", "epmc_insufficient_text"
    return text, "ok_europepmc_xml"


@audited("fetch-oa-fulltext", backend="oa-pdf")
def fetch_oa_fulltext(
    oa_pdf_url: str,
    *,
    session: requests.Session | None = None,
    max_pages: int = 35,
    fallback_urls: list[str] | None = None,
    doi: str = "",
) -> tuple[str, str]:
    """Download an open-access PDF (with SSRF/size/redirect guards and EuropePMC XML fallback)."""
    candidates = _rank_oa_pdf_urls(
        ([oa_pdf_url] if oa_pdf_url else []) + list(fallback_urls or [])
    )
    if not candidates and not doi:
        return "", "no_oa_pdf_url"
    last_reason = "no_oa_pdf_url"
    for cand_url in candidates:
        raw, status = _download_public_bytes_bounded(
            cand_url,
            session=session,
            max_bytes=_OA_PDF_MAX_BYTES,
            max_redirects=_OA_MAX_REDIRECTS,
            timeout=_OA_PDF_TIMEOUT,
        )
        if status != "ok":
            last_reason = status
            continue
        if not raw.lstrip().startswith(b"%PDF-"):
            last_reason = "not_pdf_payload"
            continue
        text, truncated = extract_pdf_bytes_text_with_meta(raw, max_pages=max_pages, max_chars=_OA_MAX_TEXT_CHARS)
        if len(text.split()) < 80:
            last_reason = "insufficient_extracted_text"
            continue
        return text, ("ok_partial" if truncated else "ok")

    # Fallback: EuropePMC JATS fullTextXML for open-access DOI articles blocked by publisher WAF/403
    if doi and last_reason in {"no_oa_pdf_url", "http_403", "http_503", "http_404", "not_pdf_payload", "insufficient_extracted_text"}:
        xml_text, xml_status = _fetch_europepmc_fulltext_xml(doi, session=session)
        if xml_status.startswith("ok") and xml_text:
            return xml_text, xml_status

    return "", last_reason


def _head_exists(
    url: str,
    source: str,
    *,
    session: requests.Session | None = None,
) -> VerificationResult:
    client = session or requests.Session()
    last_error: str | None = None
    for attempt in range(_DEFAULT_RETRIES + 1):
        try:
            response = http_request(
                "head",
                url,
                client=client,
                allow_redirects=True,
                timeout=_DEFAULT_TIMEOUT,
                headers={"User-Agent": user_agent(None)},
            )
        except requests.exceptions.ConnectionError as exc:
            last_error = exc.__class__.__name__
            if attempt < _DEFAULT_RETRIES:
                time.sleep(_RETRY_BACKOFF_S)
                continue
            return VerificationResult(ok=False, source=source, reason=f"connection error: {last_error}")
        except requests.exceptions.RequestException as exc:
            return VerificationResult(
                ok=False,
                source=source,
                reason=f"request failed: {exc.__class__.__name__}",
            )

        status = response.status_code
        if status in (200, 401, 403):
            return VerificationResult(
                ok=True,
                source=source,
                resolved_url=response.url,
                reason=f"{status} {response.reason}".strip(),
            )
        if status in (404, 410):
            return VerificationResult(
                ok=False,
                source=source,
                resolved_url=response.url,
                reason=f"{status} {response.reason}".strip(),
            )
        return VerificationResult(
            ok=False,
            source=source,
            resolved_url=response.url,
            reason=f"{status} {response.reason}".strip(),
        )
    return VerificationResult(ok=False, source=source, reason="unreachable")


def _cache_key(kind: str, identifier: str) -> str:
    return hashlib.sha1(f"{kind}:{identifier}".encode("utf-8")).hexdigest()


def _normalize_arxiv_id(arxiv_id: str) -> str:
    value = (arxiv_id or "").strip()
    match = re.search(r"(\d{4}\.\d{4,5}(?:v\d+)?|[a-z-]+(?:\.[A-Z]{2})?/\d{7}(?:v\d+)?)", value, re.IGNORECASE)
    return match.group(1) if match else value


def _normalize_title(title: str) -> str:
    normalized = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    normalized = re.sub(r"[^a-z0-9]+", " ", normalized.lower()).strip()
    return re.sub(r"\s+", " ", normalized)


def _surname(name: str) -> str:
    parts = [part for part in re.split(r"\s+", name.strip()) if part]
    if not parts:
        return ""
    return re.sub(r"[^a-z0-9-]", "", parts[-1].lower())


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_cached_at(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
