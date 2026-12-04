"""Data-driven report renderer: assembled report JSON -> branded HTML -> PDF.

Visual system matches the Valuatum equity-research design (green palette,
Archivo + Source Sans 3, range bar, confidence pills, method/weight charts,
combo bar+line, heatmap). Everything is derived from the pipeline JSON so any
company renders automatically. No report content is hardcoded; internal pipeline
tokens ([input_data] etc.) are sanitised out — the reader never sees them.

PDF is produced with the already-installed headless Chromium (new-headless mode,
which supports CSS @page margin boxes, so page numbers are pure CSS).
"""
from .report_i18n import (t as _t, tf as _tf, tx as _tx, localized_input, current, number, money_scale,
                          validate_report_units, rules, foreign, decimal_comma, LOCALES)
import html
import math
import os
import re
from contextvars import ContextVar
import shutil
import subprocess
import tempfile

from .runner import APPENDIX_SECTION_IDS, SECTION_ORDER
from valuatum_kit.config import CURRENCIES, SOURCE_VERIFIED_COUNTRIES

_CURRENCY_RE = "|".join(CURRENCIES)

REPORTS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "_reports"))
_CHROME_CANDIDATES = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "google-chrome", "chromium", "chromium-browser",
    "C:/Program Files/Google/Chrome/Application/chrome.exe",
    "C:/Program Files (x86)/Google/Chrome/Application/chrome.exe",
]

# Brand palette 2026-07: primary #12352B (Valuatum's new brand green); the
# accent is a tonal sage green — no second hue, everything stays in the brand
# family. "lime"/"limeDeep" keys kept so callers don't churn — they now hold
# the sage accent.
C = {
    "ink": "#1A1D1A", "lime": "#4F7A6A", "limeDeep": "#33604F", "green": "#12352B",
    "greenSoft": "#E8EEEA", "greenLine": "#C3D2C9", "red": "#C0504D",
    "redSoft": "#F6E7E6", "gray": "#6B7280", "line": "#E1E4DE",
    "lineStrong": "#CBD0C9",
}
# Gelasio is metric-compatible with Georgia — the PDF container has no
# Georgia, so the imported webfont keeps print identical to browser view.
HEAD = "Georgia, Gelasio, 'Times New Roman', serif"
SANS = ("-apple-system, 'Segoe UI', Roboto, 'Helvetica Neue', system-ui, "
        "sans-serif")
SNAP_COLORS = ["#4F7A6A", "#12352B", "#6B7280", "#7FA391"]


class CoverGuardError(RuntimeError):
    """Rendered cover does not contain the headline/base-case figures intact."""


def find_chrome():
    for c in _CHROME_CANDIDATES:
        if os.path.isabs(c):
            if os.path.exists(c):
                return c
        elif shutil.which(c):
            return shutil.which(c)
    return None


def pdf_available():
    return find_chrome() is not None


# --------------------------------------------------------------------------- #
# text / numbers
# --------------------------------------------------------------------------- #
_VAR_RE = re.compile(r"\{\{[^}]*\}\}")
_PLACEHOLDER_RE = re.compile(r"\[\[[^\]]*\]\]")
# Capture any trailing Finnish case suffix (input_datassa, input_datan, ...) so
# the inflected token doesn't slip past a \b boundary. The suffix carries over to
# the replacement noun, which also ends in -data, so it stays grammatical.
_INPUT_TOK = re.compile(r"\[?\binput[_ ]?data([a-zäöå]*)\]?", re.IGNORECASE)
# The writer sometimes names its own input block in prose ("[enrichment]-aineiston
# mukaan"). Swapping the token for the fixed nominative "julkinen lähde" left the
# adjective disagreeing with the case the model had already written — Apogee Oy's
# report shipped with "julkinen lähde-aineiston mukaan" three times. So when the
# token carries a compound, keep the model's own inflection and replace only the
# head noun; a bare token still becomes the standalone phrase.
_ENRICH_TOK = re.compile(
    r"\[?\benrichment([a-zäöå]*)\]?(?:[- ]?aineisto([a-zäöå]*))?", re.IGNORECASE)
# A bare token the model already inflected ("enrichmentin mukaan") carries an
# English stem, so its ending cannot be reused verbatim — map the cases that
# actually occur onto "lähdeaineisto" and fall back to the standalone phrase.
_ENRICH_CASES = {"in": "n", "issa": "ssa", "issä": "ssa", "ista": "sta",
                 "istä": "sta", "iin": "on", "illa": "lla", "ille": "lle"}
# Raw schema field names the model quotes from its instructions/context
# ("market_signals ja client_reported_signals ovat tyhjät", "(tukee_kasvua)").
# Each maps to reader-facing Finnish; inflections are handled by matching the
# stem and letting the replacement stand alone.
_SCHEMA_TOKENS = [
    (re.compile(r"\(?\btukee[_ ]kasvua\b\)?", re.I), "(tukee kasvua)"),
    (re.compile(r"\(?\brajoittaa[_ ]kasvua\b\)?", re.I), "(rajoittaa kasvua)"),
    (re.compile(r"\bclient[_ ]reported[_ ]signals\b[a-zäöå]*", re.I), "asiakkaan ilmoittamat signaalit"),
    (re.compile(r"\bmarket[_ ]signals\b[a-zäöå]*", re.I), "markkinasignaalit"),
    (re.compile(r"\brevenue[_ ]anomaly[_ ]review\b[a-zäöå]*", re.I), "liikevaihtopoikkeaman tarkistus"),
    (re.compile(r"\bsource[_ ]register\b[a-zäöå]*", re.I), "lähderekisteri"),
    (re.compile(r"\bno[_ ]of[_ ]shares[_ ]total\b", re.I), "osakemäärä"),
    (re.compile(r"\bfair[_ ]value[_ ]dcf\b", re.I), "osakekohtainen DCF-arvo"),
    (re.compile(r"\bbusiness[_ ]profile\b[a-zäöå]*", re.I), "liiketoimintaprofiili"),
    (re.compile(r"\bgrowth[_ ]assessment\b[a-zäöå]*", re.I), "kasvuarvio"),
    (re.compile(r"\bvaluation[_ ]engine\b[a-zäöå]*", re.I), "arvonmääritysmoottori"),
    (re.compile(r"\bkey[_ ]ratios\b[a-zäöå]*", re.I), "tunnusluvut"),
    (re.compile(r"\bcredit[_ ]risk\b[a-zäöå]*", re.I), "luottoriskitiedot"),
    (re.compile(r"\buser[_ ]input\b[a-zäöå]*", re.I), "käyttäjän antamat lisätiedot"),
]


def _flat_text(v):
    """Coerce a text-ish field the model may emit as a list/dict/number (instead
    of a string) into a readable string — so it never renders as a raw '[...]' or
    '{...}' dump. Mirrors the table-row robustness for every free-text field."""
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        return " ".join(p for p in (_flat_text(x) for x in v) if p)
    if isinstance(v, dict):
        for k in ("text", "value", "arvo", "label", "content", "teksti"):
            if k in v:
                return _flat_text(v[k])
        return " ".join(p for p in (_flat_text(x) for x in v.values()) if p)
    return str(v)   # int/float/bool -> exact prior scalar behavior (no reformatting)


_CITE_TAG = re.compile(r"</?cite\b[^>]*>", re.I)

# Prompt rule 35 bans the "floorattu" anglicism family, but the writer keeps
# emitting it (SaaShop 2026-07-10: "ennen flooria", "Floorattu skenaario-
# haarukka", "ennen floor-käsittelyä"). Deterministic replacement here fixes
# stored reports on re-render instead of hoping the model obeys.
_FLOOR_MAP = {
    "floorattuna": "lattiaan nostettuna",
    "floorattua": "lattiaan nostettua",
    "flooratun": "lattiaan nostetun",
    "floorattava": "lattiaan nostettava",
    "floorattu": "lattiaan nostettu",
    "floorataan": "nostetaan lattiaan",
    "flooria": "lattiaa",
    "floorin": "lattian",
    "flooraus": "lattiaan nosto",
}
_FLOOR_WORD_RE = re.compile(r"\bfloor(?:a\w*|ia|in)\b", re.I)
_FLOOR_KASITTELY_RE = re.compile(r"\bfloor-(käsittely\w*)", re.I)


def _defloor(s):
    def repl(m):
        w = m.group(0)
        out = _FLOOR_MAP.get(w.lower(), "lattiaan nostettu")
        return out[0].upper() + out[1:] if w[0].isupper() else out
    return _FLOOR_KASITTELY_RE.sub(r"lattia\1", _FLOOR_WORD_RE.sub(repl, s))


def _enrichment_phrase(m) -> str:
    """Reader-facing name for the writer's own input block, in the case the
    writer already used."""
    if foreign():
        return rules()["public_source"]
    compound = m.group(2)
    if compound is not None:          # "[enrichment]-aineiston" -> keep its ending
        return f"lähdeaineisto{compound}"
    case = _ENRICH_CASES.get((m.group(1) or "").lower())
    return f"lähdeaineisto{case}" if case else _t('julkinen lähde')


def _clean(s):
    """Strip leaked pipeline tokens; the reader must never see [input_data]."""
    if s is None:
        return ""
    if not isinstance(s, str):
        s = _flat_text(s)   # lists/dicts/numbers -> readable string, never a dump
    # Web-search plugin citation markup (<cite index="25-1">…</cite>) leaks into
    # prose when a stage uses live web search; the reader must never see it.
    s = _CITE_TAG.sub("", s)
    s = _VAR_RE.sub("", s)
    s = _PLACEHOLDER_RE.sub("", s)
    s = _INPUT_TOK.sub(lambda m: rules()["input"] if foreign() else "tilinpäätösdata" + m.group(1), s)
    s = _ENRICH_TOK.sub(_enrichment_phrase, s)
    # English prose and headings use these words naturally ("BUSINESS PROFILE");
    # only rewrite raw field names there.
    en = foreign()
    for pat, repl in _SCHEMA_TOKENS:
        s = pat.sub(lambda m, r=_t(repl): m.group(0) if en and "_" not in m.group(0) else r, s)
    # Em dashes between words read as machine-written prose in the non-Finnish reports.
    if current().language == "fi":
        return _defloor(s)
    for pattern, repl in _CALQUES.get(current().language, ()):
        s = pattern.sub(lambda m, r=repl: _same_case(m.group(0), r + m.group(1)), s)
    return _PAREN_PAIR_RE.sub("; ", _EM_DASH_RE.sub(", ", s))


# Finnish calques the writer sometimes carries into Danish and Swedish prose.
_CALQUES = {
    "da": ((re.compile(r"\bperus(scenari\w*)", re.I), "basis"), (re.compile(r"\bejerværdi(\w*)", re.I), "egenkapitalværdi")),
    "sv": ((re.compile(r"\bperus(scenari\w*)", re.I), "bas"), (re.compile(r"\bägarvärde(\w*)", re.I), "aktievärde")),
}
# "(source: x) (see section 4)" reads as two stacked asides; join them in one parenthesis.
_PAREN_PAIR_RE = re.compile(r"\)\s+\((?=(?:see|se)\s)", re.I)


def _same_case(original, replacement):
    return replacement[:1].upper() + replacement[1:] if original[:1].isupper() else replacement


_EM_DASH_RE = re.compile(r"(?<=[\w)%])\s*—\s*(?=[\w(])")


def _esc(s):
    return html.escape(_clean(s))


_MD_BOLD = re.compile(r"\*\*([^*\n]+)\*\*")
_MD_ITALIC = re.compile(r"(?<![\*\w])\*([^*\n]+)\*(?!\w)")

# Prose carries source citations as bare "(lähde: domain.fi, 2026-06-30)" text
# (see prompts rule 11) while the §15 source-register table holds the matching
# full URL. Readers had to hunt down the table to click through — this makes
# the inline citation itself a link, using the domain map built once per
# render_html() call (ContextVar, not a module global, so concurrent renders
# in different request threads never cross-contaminate each other's sources).
_source_domain_map: ContextVar[dict] = ContextVar("_source_domain_map", default={})
# Report headline scale (div, unit, dec) — set once per render so summary
# metric cards print in the same unit as the cover's hero figure.
_report_scale_ctx: ContextVar[tuple] = ContextVar("_report_scale_ctx",
                                                  default=(1.0, current().unit, 0))
# Canonical derived figures {expected_value, range_low, range_high} — the
# single source of truth for the two numbers the model restates most often
# and most often gets wrong (2026-08-11 Smartly run).
_canonical_ctx: ContextVar[dict] = ContextVar("_canonical_ctx", default={})
_SOURCE_CITE_RE = re.compile(r"\((?:lähde|source|kilde|källa):\s*([a-zA-Z0-9][\w.-]*\.[a-zA-Z]{2,})((?:\s*[,;]\s*[^)]*)?)\)")


def _linkify_citation(m):
    domain, rest = m.group(1), m.group(2)
    url = _source_domain_map.get().get(domain.lower())
    if not url:
        return m.group(0)
    href = html.escape(url, quote=True)
    return _tf('(lähde: <a class="src" href="{0}">{1}</a>{2})', f'{href}', f'{domain}', f'{rest}')


_SECREF_MARKER_RE = re.compile("\x00(\\d+)\x00([^\x00]+)\x00")


def _resolve_secref_markers(m):
    return f'<a href="#sec-{m.group(1)}" class="secref">{m.group(2)}</a>'


def _inline(s):
    """Escape, then render the markdown emphasis the prompt contract promises
    (**lihava**, *kursiivi*) — otherwise raw asterisks reach the client PDF.
    Also turns an inline "(lähde: domain, pvm)" citation into a clickable link
    when that domain's full URL is known from elsewhere in the report, and a
    "osio N" cross-reference (already marker-wrapped by _resolve_section_refs)
    into a clickable deep link back to that section — a reader chasing a
    restated figure like "256 tEUR" should be able to jump straight back to
    where it was first derived, not just read a section number."""
    t = _esc(s)
    t = _MD_BOLD.sub(r"<strong>\1</strong>", t)
    t = _MD_ITALIC.sub(r"<em>\1</em>", t)
    t = _SOURCE_CITE_RE.sub(_linkify_citation, t)
    t = _SECREF_MARKER_RE.sub(_resolve_secref_markers, t)
    return t


def _short(v):
    """Cover figure for display: clean + drop a trailing parenthetical the model
    sometimes appends (e.g. '2 693 tEUR (konservatiivinen base case)')."""
    if v is None or str(v).strip() == "":
        return ""
    return re.sub(r"\s*\([^)]*\)\s*$", "", _clean(str(v))).strip()


def _strip_tags(h):
    return re.sub(r"<[^>]+>", " ", h)


def _norm_ws(s):
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def _to_num(x):
    if isinstance(x, bool):
        return None
    if isinstance(x, (int, float)):
        return float(x)
    if isinstance(x, str):
        pattern = (r"[−-]?(?:\d{1,3}(?:,\d{3})+|\d[\d\s  ]*)(?:\.\d+)?"
                   if not decimal_comma() else r"[−-]?\d[\d\s  ]*(?:[.,]\d+)?")
        m = re.search(pattern, x)
        if m and decimal_comma():
            # "15,697,433" or Danish "15.697.433": two or more thousand groups are unambiguous.
            g = re.match(r"[−-]?\d{1,3}([.,])\d{3}(?:\1\d{3})+(?!\d)", x[m.start():])
            if g:
                return float(re.sub(r"[.,]", "", g.group(0)).replace("−", "-"))
        if m:
            t = re.sub(r"[\s  ]", "", m.group(0)).replace("−", "-")
            t = t.replace(",", "") if not decimal_comma() else t.replace(",", ".")
            try:
                return float(t)
            except ValueError:
                return None
    return None


def _fmt(n, decimals=0):
    return number(n, decimals)


def _fmt_teur(n):
    if n is None:
        return "–"
    if isinstance(n, str):
        return _clean(n)
    return _tf('{0} tEUR', f'{_fmt(n)}')


# A report renders its *headline* monetary figures in one unit chosen from the
# largest figure on the cover: tEUR up to ~10 M€, then M€, then mrd. €. Without
# this a large-cap report prints a seven-digit tEUR number on the 50pt cover
# ("5 100 000 tEUR"), which reads as broken. Detail tables stay in tEUR.
_PURE_TEUR_RE = re.compile(rf"^\s*(-?\d[\d,\s  ]*(?:[.,]\d+)?)\s*t(?:{_CURRENCY_RE})\s*$", re.I)


def _scale_from_teur(teur):
    """(divisor, unit_label, decimals) for a tEUR magnitude."""
    return money_scale(teur)


def _report_scale(report, derived):
    """One headline unit for the cover's primary valuation figure (the
    scenario expected value — the cover's promoted headline). Anchoring to
    that figure, not the wider scenario range, keeps the hero number from
    reading in an awkward unit just because the optimistic scenario is much
    larger.
    """
    cand = []
    cover = report.get("cover") or {}
    if cover.get("headline_value") not in (None, ""):
        v = _to_num(_short(cover.get("headline_value")))
        if v is not None:
            cand.append(v)
    elif cover.get("base_case_value") not in (None, ""):
        v = _to_num(_short(cover.get("base_case_value")))
        if v is not None:
            cand.append(v)
    if not cand:
        if foreign():
            base = _to_num(cover.get("base_case_value"))
            if base is not None:
                cand.append(base)
        sc = report.get("_scenarios") or {}
        v = _to_num(sc.get("expected_value_teur"))
        if v is not None:
            cand.append(v)
    return _scale_from_teur(max((abs(c) for c in cand), default=0))


def _fmt_scaled(teur, scale):
    div, unit, dec = scale
    if teur is None:
        return "–"
    return f"{_fmt(teur / div, dec)} {unit}"


def _scaled_cover_str(s, scale):
    """Re-express a single pure '<n> tEUR' cover string in the report unit. Any
    other string (range, prose, non-numeric) is returned cleaned but unscaled."""
    div, unit, dec = scale
    cleaned = _short(s)
    if div == 1.0 and current().language == "fi":
        return cleaned
    m = _PURE_TEUR_RE.match(cleaned)
    if not m:
        return cleaned
    n = _to_num(m.group(1))
    return f"{_fmt(n / div, dec)} {unit}" if n is not None else cleaned


_TEUR_RANGE_RE = re.compile(
    rf"^\s*(-?\d[\d,\s  ]*(?:[.,]\d+)?)\s*[–-]\s*(-?\d[\d,\s  ]*(?:[.,]\d+)?)\s*t(?:{_CURRENCY_RE})\s*$")


def _scaled_card_str(s, scale):
    """Re-express a metric-card value ('9 983 tEUR' or '3 471–29 196 tEUR')
    in the report headline unit so the summary cards match the cover figure.
    Anything else passes through cleaned but unscaled."""
    div, unit, dec = scale
    cleaned = _short(s)
    if div == 1.0 and current().language == "fi":
        return cleaned
    m = _TEUR_RANGE_RE.match(cleaned)
    if m:
        lo, hi = _to_num(m.group(1)), _to_num(m.group(2))
        if lo is not None and hi is not None:
            return f"{_fmt(lo / div, dec)}–{_fmt(hi / div, dec)} {unit}"
    return _scaled_cover_str(cleaned, scale)


def _display_industry(meta):
    """Cover-safe industry label.

    Stage output can contain an analysis note such as
    "Ei tiedossa (input-datassa industry_code puuttuu; julkinen lähde mukaan ...)".
    That is a data-quality caveat, not a cover line. Prefer the source-backed
    industry embedded in the note; otherwise omit the cover industry.
    """
    meta = meta or {}
    s = _clean(meta.get("industry_display_en") if foreign() and meta.get("industry_display_en") else meta.get("industry")).strip()
    if not s:
        return ""
    low = s.lower()
    bad_markers = ("ei tiedossa", "input-data", "input_data", "industry_code", "puutt")
    if any(m in low for m in bad_markers):
        without_caveat = re.sub(
            r"\s*\([^)]*(?:input[-_ ]?data|industry_code|puutt)[^)]*\)",
            "",
            s,
            flags=re.IGNORECASE,
        ).strip(" .;")
        if without_caveat and "ei tiedossa" not in without_caveat.lower():
            return without_caveat
        m = re.search(r"mukaan\s+([^);.]+)", s, flags=re.IGNORECASE)
        if m:
            candidate = m.group(1).strip(" .;)")
            return candidate[:1].upper() + candidate[1:] if candidate else ""
        return ""
    return s


_URL_CELL_RE = re.compile(r"^\s*https?://(?:www\.)?([^/\s]+)(?:/\S*)?\s*$", re.I)


def _source_inline(v):
    if not v:
        return ""
    if isinstance(v, str):
        m = _URL_CELL_RE.match(v)
        if m:
            href = html.escape(v.strip(), quote=True)
            return f'<a class="src" href="{href}">{_esc(m.group(1))}</a>'
    return _esc(v)


def _fmt_raw_number(v):
    """Finnish-format a raw numeric JSON value for a table cell. LLM stages
    sometimes emit full-precision engine floats (4289677.53181) which read as
    US-formatted garbage in a Finnish PDF. Ints that look like years (1900-2100)
    pass through untouched — '2 026' as a column value would be worse."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    if isinstance(v, int) and 1900 <= v <= 2100:
        return None
    if abs(v) >= 1000:
        return _fmt(float(round(v)))
    r = round(float(v), 2)
    if r == int(r):
        return str(int(r))
    return str(r) if not decimal_comma() else str(r).replace(".", ",")


def _num_cell(v):
    """Render a table value, colouring positive growth green / negative red."""
    # A bare URL in a source column reads as scraped data in a client PDF; show
    # just the domain (e.g. ytj.fi) as the visible text, but keep it a clickable
    # link to the full source so the reader can verify the claim ("verify me").
    if isinstance(v, str):
        if foreign() and _SECREF_MARKER_RE.search(v):
            return _inline(v)
        m = _URL_CELL_RE.match(v)
        if m:
            href = html.escape(v.strip(), quote=True)
            return f'<a class="src" href="{href}">{_esc(m.group(1))}</a>'
    n = _to_num(v)
    formatted = _fmt_raw_number(v)
    txt = _esc(formatted) if formatted is not None else _esc(v)
    # Colour only cells that ARE figures — a prose sentence that merely contains
    # a negative number ("...FCFF n. −112 tEUR; arvo muodostuu...") must not
    # turn red wholesale.
    numish = bool(_cell_numish(v)) if isinstance(v, str) else True
    if numish and n is not None and isinstance(v, str) and (
            "%" in v or v.strip().startswith(("+", "-", "−"))):
        cls = "neg" if n < 0 else ("pos" if v.strip().startswith("+") else "")
        if cls:
            return f'<span class="{cls}">{txt}</span>'
    if numish and n is not None and n < 0:
        return f'<span class="neg">{txt}</span>'
    return txt


# --------------------------------------------------------------------------- #
# SVG charts (ported from the original lib/charts.js; pure SVG, no JS)
# --------------------------------------------------------------------------- #
def _nums(values):
    out = []
    for v in values or []:
        out.append(_to_num(v))
    return out


def _svg(vb_w, vb_h, inner):
    return (f'<svg viewBox="0 0 {vb_w} {vb_h}" width="100%" '
            f'preserveAspectRatio="xMidYMid meet" font-family="{SANS}" '
            f'xmlns="http://www.w3.org/2000/svg">{inner}</svg>')


def _nice_step(rng, ticks):
    raw = (rng or 1) / max(1, ticks)
    mag = 10 ** math.floor(math.log10(raw)) if raw > 0 else 1
    f = raw / mag
    nf = 1 if f <= 1 else 2 if f <= 2 else 2.5 if f <= 2.5 else 5 if f <= 5 else 10
    return nf * mag


def _nice_scale(dmin, dmax, ticks=4):
    lo, hi = min(0, dmin), max(0, dmax)
    if lo == hi:
        hi = lo + 1
    step = _nice_step(hi - lo, ticks)
    lo = math.floor(lo / step) * step
    hi = math.ceil(hi / step) * step
    count = max(1, round((hi - lo) / step))
    return lo, hi, step, count


def _nice_max(v):
    if v <= 0:
        return 1
    mag = 10 ** math.floor(math.log10(v))
    f = v / mag
    nf = 1 if f <= 1 else 2 if f <= 2 else 5 if f <= 5 else 10
    return nf * mag


def _grow(sc, ticks):
    lo, hi, step, count = sc
    while count < ticks:
        if lo < 0 and (hi <= 0 or -lo <= hi):
            lo -= step
        else:
            hi += step
        count += 1
    return lo, hi, step, count


def _svg_bars(labels, series, forecast_from=None):
    W, H = 600, 250
    pt, pr, pb, pl = 16, 14, 34, 42
    allv = [v for s in series for v in _nums(s.get("values")) if v is not None]
    if not allv or not labels:
        return ""
    lo, hi, step, count = _nice_scale(min(0, *allv), max(0, *allv))
    plotW, plotH = W - pl - pr, H - pt - pb

    def y(v):
        return pt + plotH * (1 - (v - lo) / (hi - lo))
    g = []
    if forecast_from is not None and forecast_from < len(labels):
        gx = pl + plotW * forecast_from / len(labels)
        g.append(f'<rect x="{gx:.1f}" y="{pt}" width="{pl + plotW - gx:.1f}" '
                 f'height="{plotH}" fill="{C["greenSoft"]}" opacity="0.5"/>')
        g.append(f'<line x1="{gx:.1f}" y1="{pt}" x2="{gx:.1f}" y2="{pt + plotH}" '
                 f'stroke="{C["lineStrong"]}" stroke-dasharray="3 3"/>')
    for i in range(count + 1):
        val = lo + (hi - lo) * i / count
        yy = y(val)
        g.append(f'<line x1="{pl}" y1="{yy:.1f}" x2="{W - pr}" y2="{yy:.1f}" '
                 f'stroke="{C["line"]}"/>')
        g.append(f'<text x="{pl - 6}" y="{yy + 3:.1f}" text-anchor="end" '
                 f'font-size="9" fill="{C["gray"]}">{_fmt(val).replace(" ", " ")}</text>')
    groupW = plotW / len(labels)
    bw = (groupW * 0.62) / max(1, len(series))
    palette = [C["lime"], C["green"], C["gray"]]
    for i, lab in enumerate(labels):
        gx = pl + groupW * i + groupW * 0.19
        for si, s in enumerate(series):
            vals = _nums(s.get("values"))
            v = vals[i] if i < len(vals) else None
            if v is None:
                continue
            yy, y0 = y(v), y(0)
            color = s.get("color") or palette[si % len(palette)]
            if forecast_from is not None and i >= forecast_from:
                color = C["greenLine"] if si else C["lime"]
            g.append(f'<rect x="{gx + bw * si:.1f}" y="{min(yy, y0):.1f}" '
                     f'width="{bw * 0.86:.1f}" height="{max(abs(yy - y0), 0.5):.1f}" '
                     f'fill="{color}"/>')
        g.append(f'<text x="{pl + groupW * i + groupW / 2:.1f}" y="{H - pb + 16}" '
                 f'text-anchor="middle" font-size="9.5" fill="{C["gray"]}">{_esc(lab)}</text>')
    g.append(f'<line x1="{pl}" y1="{y(0):.1f}" x2="{W - pr}" y2="{y(0):.1f}" '
             f'stroke="{C["lineStrong"]}" stroke-width="1.2"/>')
    # Legend for multi-series charts — without it "kassa vs velat" bars are
    # unreadable (which color is which?).
    if len(series) > 1:
        lx = pl
        for si, s in enumerate(series):
            nm = _esc(_flat_text(s.get("name")) or f"Sarja {si + 1}")
            color = s.get("color") or palette[si % len(palette)]
            g.append(f'<rect x="{lx:.1f}" y="3" width="8" height="8" fill="{color}"/>')
            g.append(f'<text x="{lx + 11:.1f}" y="11" font-size="8.5" '
                     f'fill="{C["gray"]}">{nm}</text>')
            lx += 11 + 5.2 * len(nm) + 16
    return _svg(W, H, "".join(g))


def _axis_vals(vals):
    """Values used for AXIS bounds: drop up to 2 extreme outliers (beyond
    median ± 6×MAD) so one freak point doesn't flatten the whole series."""
    if len(vals) < 4:
        return vals
    sv = sorted(vals)
    med = sv[len(sv) // 2]
    mad = sorted(abs(v - med) for v in vals)[len(vals) // 2] or 1e-9
    kept = [v for v in vals if abs(v - med) <= 6 * mad]
    return kept if len(kept) >= len(vals) - 2 and len(kept) >= 2 else vals


def _svg_combo(labels, bar_vals, line_vals, line_pct=True, forecast_from=None,
               bar_name=None, line_name=None):
    W, H = 600, 260
    pt, pr, pb, pl = 16, 44, 34, 42
    bv = [v for v in bar_vals if v is not None]
    lv = [v for v in line_vals if v is not None]
    if not bv or not labels:
        return _svg_bars(labels, [{"values": bar_vals}], forecast_from)
    bs = _nice_scale(min(0, *bv), max(0, *bv))
    # Axis from outlier-robust line values: one launch-year freak (-775 % EBIT)
    # otherwise stretches the right axis so far every later year reads flat.
    # Outliers stay in the plot, clamped to the axis edge as open markers.
    la = _axis_vals(lv)
    ls = _nice_scale(min(0, *la), max(0, *la)) if la else bs
    ticks = max(bs[3], ls[3])
    bs = _grow(bs, ticks)
    ls = _grow(ls, ticks)
    plotW, plotH = W - pl - pr, H - pt - pb

    def yb(v):
        return pt + plotH * (1 - (v - bs[0]) / (bs[1] - bs[0]))

    def yl(v):
        return pt + plotH * (1 - (v - ls[0]) / (ls[1] - ls[0]))
    groupW = plotW / len(labels)

    def xm(i):
        return pl + groupW * i + groupW / 2
    g = []
    if forecast_from is not None and forecast_from < len(labels):
        gx = pl + plotW * forecast_from / len(labels)
        g.append(f'<rect x="{gx:.1f}" y="{pt}" width="{pl + plotW - gx:.1f}" '
                 f'height="{plotH}" fill="{C["greenSoft"]}" opacity="0.5"/>')
        g.append(f'<line x1="{gx:.1f}" y1="{pt}" x2="{gx:.1f}" y2="{pt + plotH}" '
                 f'stroke="{C["lineStrong"]}" stroke-dasharray="3 3"/>')
        g.append(_tf('<text x="{0}" y="{1}" font-size="7.5" fill="{2}">ennuste alkaa</text>', f'{gx + 4:.1f}', f'{pt + 9}', f"{C['gray']}"))
    for i in range(ticks + 1):
        val = bs[0] + (bs[1] - bs[0]) * i / ticks
        yy = yb(val)
        g.append(f'<line x1="{pl}" y1="{yy:.1f}" x2="{W - pr}" y2="{yy:.1f}" stroke="{C["line"]}"/>')
        g.append(f'<text x="{pl - 6}" y="{yy + 3:.1f}" text-anchor="end" font-size="9" '
                 f'fill="{C["gray"]}">{_fmt(val)}</text>')
        rval = ls[0] + (ls[1] - ls[0]) * i / ticks
        g.append(f'<text x="{W - pr + 6}" y="{yy + 3:.1f}" text-anchor="start" font-size="9" '
                 f'fill="{C["limeDeep"]}">{_fmt(rval, 0)}{" %" if line_pct else ""}</text>')
    bw = groupW * 0.5
    for i, lab in enumerate(labels):
        v = bar_vals[i] if i < len(bar_vals) else None
        if v is not None:
            yy, y0 = yb(v), yb(0)
            col = C["greenLine"] if (forecast_from is not None and i >= forecast_from) else C["lime"]
            g.append(f'<rect x="{xm(i) - bw / 2:.1f}" y="{min(yy, y0):.1f}" width="{bw:.1f}" '
                     f'height="{max(abs(yy - y0), 0.5):.1f}" fill="{col}"/>')
        g.append(f'<text x="{xm(i):.1f}" y="{H - pb + 16}" text-anchor="middle" '
                 f'font-size="9.5" fill="{C["gray"]}">{_esc(lab)}</text>')
    g.append(f'<line x1="{pl}" y1="{yb(0):.1f}" x2="{W - pr}" y2="{yb(0):.1f}" '
             f'stroke="{C["lineStrong"]}" stroke-width="1.2"/>')
    def ylc(v):
        return max(pt, min(pt + plotH, yl(v)))  # clamp off-axis outliers to the edge

    pts = [f"{xm(i):.1f},{ylc(v):.1f}" for i, v in enumerate(line_vals) if v is not None]
    if pts:
        g.append(f'<polyline points="{" ".join(pts)}" fill="none" '
                 f'stroke="{C["green"]}" stroke-width="2.6"/>')
        for i, v in enumerate(line_vals):
            if v is not None:
                clamped = abs(ylc(v) - yl(v)) > 0.01
                stroke_extra = ' stroke-dasharray="2 2"' if clamped else ""
                g.append(f'<circle cx="{xm(i):.1f}" cy="{ylc(v):.1f}" r="3.2" '
                         f'fill="#fff" stroke="{C["green"]}" stroke-width="1.6"{stroke_extra}/>')
    if bar_name or line_name:
        lx = pl
        for nm_raw, color in ((bar_name, C["lime"]), (line_name, C["green"])):
            if not nm_raw:
                continue
            nm = _esc(_flat_text(nm_raw))
            g.append(f'<rect x="{lx:.1f}" y="3" width="8" height="8" fill="{color}"/>')
            g.append(f'<text x="{lx + 11:.1f}" y="11" font-size="8.5" '
                     f'fill="{C["gray"]}">{nm}</text>')
            lx += 11 + 5.2 * len(nm) + 16
    return _svg(W, H, "".join(g))


def _svg_hbars(items):
    """items: [{label, value, status, muted}]."""
    rowH, padL, padR, padT = 30, 160, 60, 8
    W = 600
    H = padT * 2 + rowH * max(1, len(items))
    vals = [it["value"] for it in items if isinstance(it.get("value"), (int, float))]
    vmax = _nice_max(max([1.0] + [v for v in vals if v > 0]))
    plotW = W - padL - padR
    g = []
    for i, it in enumerate(items):
        cy = padT + rowH * i + rowH / 2
        v = it.get("value")
        has = isinstance(v, (int, float))
        muted = it.get("muted") or not has
        g.append(f'<text x="{padL - 8}" y="{cy + 3:.1f}" text-anchor="end" font-size="9.5" '
                 f'fill="{C["gray"] if muted else C["ink"]}" font-weight="600">{_esc(it["label"])}</text>')
        if has and v > 0:
            bw = plotW * v / vmax
            g.append(f'<rect x="{padL}" y="{cy - 8:.1f}" width="{max(bw, 1):.1f}" height="16" '
                     f'fill="{C["lineStrong"] if muted else C["lime"]}"/>')
            g.append(f'<text x="{padL + bw + 6:.1f}" y="{cy + 3:.1f}" font-size="9.5" '
                     f'fill="{C["green"]}" font-family="{HEAD}" font-weight="700">{_fmt(v, 1)}</text>')
        else:
            g.append(f'''<text x="{padL + 4}" y="{cy + 3:.1f}" font-size="8.5" fill="{C['gray']}" font-style="italic">{_esc(it.get('status') or _t(_t('hylätty')))}</text>''')
    return _svg(W, H, "".join(g))


def _svg_donut(segments):
    segs = [s for s in segments if (s.get("value") or 0) > 0]
    total = sum(s["value"] for s in segs) or 1
    cx, cy, ro, ri = 100, 100, 94, 54
    a0 = -math.pi / 2
    g = []
    for i, seg in enumerate(segs):
        frac = seg["value"] / total
        a1 = a0 + frac * 2 * math.pi
        large = 1 if frac > 0.5 else 0
        xo0, yo0 = cx + ro * math.cos(a0), cy + ro * math.sin(a0)
        xo1, yo1 = cx + ro * math.cos(a1), cy + ro * math.sin(a1)
        xi0, yi0 = cx + ri * math.cos(a0), cy + ri * math.sin(a0)
        xi1, yi1 = cx + ri * math.cos(a1), cy + ri * math.sin(a1)
        color = seg.get("color", SNAP_COLORS[i % len(SNAP_COLORS)])
        g.append(f'<path d="M{xo0:.2f} {yo0:.2f} A{ro} {ro} 0 {large} 1 {xo1:.2f} {yo1:.2f} '
                 f'L{xi1:.2f} {yi1:.2f} A{ri} {ri} 0 {large} 0 {xi0:.2f} {yi0:.2f} Z" fill="{color}"/>')
        if frac > 0.06:
            am = (a0 + a1) / 2
            lx, ly = cx + (ro + ri) / 2 * math.cos(am), cy + (ro + ri) / 2 * math.sin(am)
            tc = "#fff"  # sage/green/gray fills all take white labels
            g.append(f'<text x="{lx:.2f}" y="{ly + 3.6:.2f}" fill="{tc}" font-size="11" '
                     f'text-anchor="middle" font-weight="700">{round(frac * 100)} %</text>')
        a0 = a1
    return _svg(200, 200, "".join(g))


def _heat_color(t):
    # t in [0,1]: 0 = brand red (low/neg), 0.5 = pale neutral, 1 = sage green
    # (high). Endpoints from the 2026-07 brand palette — the old lime top end
    # (#A6CF39) clashed with the #12352B primary.
    if t < 0.5:
        k = t / 0.5  # C["red"] -> pale
        r, g, b = int(192 + 40 * k), int(80 + 158 * k), int(77 + 157 * k)
    else:
        k = (t - 0.5) / 0.5  # pale -> C["lime"] (sage #4F7A6A)
        r, g, b = int(232 - 153 * k), int(238 - 116 * k), int(234 - 128 * k)
    return f"rgb({r},{g},{b})"


def _svg_heatmap(x_axis, series):
    rows = [s for s in series if s.get("values")]
    if not rows or not x_axis:
        return ""
    allv = [v for s in rows for v in _nums(s.get("values")) if v is not None]
    if not allv:
        return ""
    vmin, vmax = min(allv), max(allv)
    span = (vmax - vmin) or 1
    cw = (600 - 130) / len(x_axis)
    ch = 34
    H = 30 + ch * len(rows) + 10
    g = []
    for ci, lab in enumerate(x_axis):
        g.append(f'<text x="{130 + cw * ci + cw / 2:.1f}" y="20" text-anchor="middle" '
                 f'font-size="9" font-weight="700" fill="{C["green"]}">{_esc(lab)}</text>')
    for ri, s in enumerate(rows):
        vals = _nums(s.get("values"))
        yy = 30 + ch * ri
        g.append(f'<text x="8" y="{yy + ch / 2 + 3:.1f}" font-size="9" '
                 f'font-weight="600" fill="{C["ink"]}">{_esc(s.get("name"))}</text>')
        for ci in range(len(x_axis)):
            v = vals[ci] if ci < len(vals) else None
            x = 130 + cw * ci
            fill = "#F2F3F1" if v is None else _heat_color((v - vmin) / span)
            g.append(f'<rect x="{x:.1f}" y="{yy:.1f}" width="{cw - 2:.1f}" height="{ch - 2}" '
                     f'rx="2" fill="{fill}"/>')
            if v is not None:
                t = (v - vmin) / span
                tc = "#fff" if (t < 0.28 or t > 0.82) else C["ink"]
                dec = 0 if v == round(v) else 1
                g.append(f'<text x="{x + cw / 2:.1f}" y="{yy + ch / 2 + 3:.1f}" text-anchor="middle" '
                         f'font-size="8.5" fill="{tc}">{_fmt(v, dec)}</text>')
    return _svg(600, H, "".join(g))


def _svg_waterfall(steps):
    """Bridge/waterfall chart: a 'start' step draws full-height from zero, a
    'delta' step floats between the running total and the running total + its
    (signed) value, a 'total' step draws full-height at its own value. Used for
    the EV -> oma pääoman arvo bridge (deterministic_ev_equity_waterfall)."""
    steps = [s for s in (steps or []) if isinstance(s, dict)
             and isinstance(s.get("value"), (int, float)) and not isinstance(s.get("value"), bool)]
    if not steps:
        return ""
    W, H = 600, 250
    pt, pr, pb, pl = 16, 14, 34, 42
    running = 0.0
    tops, bottoms = [], []
    for s in steps:
        kind = s.get("kind")
        v = s["value"]
        if kind == "delta":
            lo, hi = (running, running + v) if v >= 0 else (running + v, running)
            running += v
        else:
            lo, hi = 0.0, v
            running = v
        bottoms.append(lo)
        tops.append(hi)
    allv = tops + bottoms + [0.0]
    lo_sc, hi_sc, step, count = _nice_scale(min(allv), max(allv))
    plotW, plotH = W - pl - pr, H - pt - pb

    def y(v):
        return pt + plotH * (1 - (v - lo_sc) / (hi_sc - lo_sc))

    g = []
    for i in range(count + 1):
        val = lo_sc + (hi_sc - lo_sc) * i / count
        yy = y(val)
        g.append(f'<line x1="{pl}" y1="{yy:.1f}" x2="{W - pr}" y2="{yy:.1f}" '
                 f'stroke="{C["line"]}"/>')
        g.append(f'<text x="{pl - 6}" y="{yy + 3:.1f}" text-anchor="end" '
                 f'font-size="9" fill="{C["gray"]}">{_fmt(val).replace(" ", " ")}</text>')
    n = len(steps)
    groupW = plotW / n
    bw = groupW * 0.56
    for i, s in enumerate(steps):
        kind = s.get("kind")
        v = s["value"]
        lo_v, hi_v = bottoms[i], tops[i]
        gx = pl + groupW * i + (groupW - bw) / 2
        yy, y0 = y(hi_v), y(lo_v)
        if kind == "total":
            color = C["green"]
        elif kind == "start":
            color = C["greenLine"]
        else:
            color = C["lime"] if v >= 0 else C["red"]
        g.append(f'<rect x="{gx:.1f}" y="{min(yy, y0):.1f}" width="{bw:.1f}" '
                 f'height="{max(abs(yy - y0), 1.5):.1f}" fill="{color}"/>')
        if i > 0 and kind != "start":
            px = pl + groupW * (i - 1) + (groupW - bw) / 2 + bw
            py = y(bottoms[i - 1] if steps[i - 1].get("kind") == "delta" and steps[i - 1]["value"] < 0
                   else tops[i - 1])
            g.append(f'<line x1="{px:.1f}" y1="{py:.1f}" x2="{gx:.1f}" y2="{py:.1f}" '
                     f'stroke="{C["lineStrong"]}" stroke-dasharray="3 3"/>')
        lab_y = min(yy, y0) - 6 if v >= 0 or kind != "delta" else max(yy, y0) + 14
        sign = "+" if (kind == "delta" and v > 0) else ""
        g.append(f'<text x="{gx + bw / 2:.1f}" y="{lab_y:.1f}" text-anchor="middle" '
                 f'font-size="9" font-weight="700" fill="{C["ink"]}">{sign}{_fmt(v)}</text>')
        g.append(f'<text x="{pl + groupW * i + groupW / 2:.1f}" y="{H - pb + 16}" '
                 f'text-anchor="middle" font-size="9" fill="{C["gray"]}">{_esc(s.get("label"))}</text>')
    g.append(f'<line x1="{pl}" y1="{y(0):.1f}" x2="{W - pr}" y2="{y(0):.1f}" '
             f'stroke="{C["lineStrong"]}" stroke-width="1.2"/>')
    return _svg(W, H, "".join(g))


# --------------------------------------------------------------------------- #
# range bar + confidence pills (HTML/CSS, like the original)
# --------------------------------------------------------------------------- #
def _range_bar(low, high, mid, caption="Arvostusväli", caption_right="", scale=None):
    if low is None or high is None:
        return ""
    div, unit, dec = scale or (1.0, current().unit, 0)
    span = (high - low) or 1  # ratios from raw values; only labels are scaled
    midpct = 50 if mid is None else max(0, min(100, (mid - low) / span * 100))
    mid_lab = (f'<div class="rb-lab mid" style="left:{midpct:.1f}%;">{_fmt(mid / div, dec)}'
               f'<span class="lu"> {unit}</span></div>' if mid is not None else "")
    mid_tick = (f'<div class="rb-tick mid" style="left:{midpct:.1f}%;"></div>'
                if mid is not None else "")
    return (
        '<div class="rangebar">'
        f'<div class="rb-caption"><span>{_esc(_t(caption))}</span>'
        f'<span>{_esc(caption_right)}</span></div>'
        '<div class="rb-track"><div class="rb-line"></div>'
        '<div class="rb-band" style="left:0%; right:0%;"></div>'
        '<div class="rb-tick end" style="left:0%;"></div>'
        f'<div class="rb-lab" style="left:0%;">{_fmt(low / div, dec)}</div>'
        f'{mid_tick}{mid_lab}'
        '<div class="rb-tick end" style="left:100%;"></div>'
        f'<div class="rb-lab" style="left:100%;">{_fmt(high / div, dec)}</div>'
        '</div></div>'
    )


_CONF_LEVELS = ["Matala", "Kohtalainen", "Korkea"]


def _conf_pills(level, note="", caption="Arvion luottamustaso"):
    if not level:
        return ""
    lv = str(level).strip().lower()
    lv = {"low": "matala", "moderate": "kohtalainen", "high": "korkea", "lav": "matala", "moderat": "kohtalainen",
          "høj": "korkea", "låg": "matala", "måttlig": "kohtalainen", "hög": "korkea"}.get(lv, lv)
    colors = {"matala": C["red"], "kohtalainen": C["limeDeep"], "korkea": C["green"]}
    pills = []
    for L in _CONF_LEVELS:
        on = L.lower() == lv
        style = f' style="background:{colors.get(lv, C["green"])};border-color:{colors.get(lv, C["green"])};color:#fff"' if on else ""
        pills.append(f'<span{(" class=on" + style) if on else ""}>{_t(L)}</span>')
    note_html = f'<div class="conf-note">{_esc(note)}</div>' if note else ""
    return (f'<div class="cv-conf"><h4 class="blk">{_esc(_t(caption))}</h4>'
            f'<div class="conf">{"".join(pills)}</div>{note_html}</div>')


# --------------------------------------------------------------------------- #
# derive snapshot data (range / confidence / methods / weights) from pipeline
# --------------------------------------------------------------------------- #
def _scenario_values(report):
    scen = (report.get("_scenarios") or {}).get("scenarios")
    if not isinstance(scen, list):
        # Single-writer reports have no stage-4 sidecar — their scenarios live
        # in machine_readable.scenarios (owner_value_teur/probability_pct).
        scen = (report.get("machine_readable") or {}).get("scenarios")
    if not isinstance(scen, list):
        return None
    out = []
    for s in scen:
        if isinstance(s, dict):
            out.append({"name": str(s.get("name", "")),
                        "value": _scenario_num(s),
                        "prob": _to_num(s.get("probability_pct"))})
    return out or None


def _scenario_num(s):
    """The prompt never pinned the scenario-item schema, so the model's key name
    drifts per generation (value_teur, owner_value_teur, owner_value AND
    equity_value all seen in real runs — two new spellings in one 2026-07-10
    batch silently blanked the cover chart). Known keys first, then any numeric
    *value* key that isn't a probability/weight/contribution."""
    for k in ("value_teur", "owner_value_teur", "owner_value", "equity_value",
              "equity_value_teur", "value"):
        v = _to_num(s.get(k))
        if v is not None:
            return v
    # Generic fallback must never grab an enterprise-value field — EV includes
    # debt and would overstate the owner value on the cover.
    for k in sorted(s):
        kl = k.lower()
        if "value" in kl and "prob" not in kl and "contribution" not in kl \
                and "weight" not in kl and "enterprise" not in kl:
            v = _to_num(s.get(k))
            if v is not None:
                return v
    return None


def _derive(report):
    d = {}
    sc = report.get("_scenarios") or {}
    ev = _to_num(sc.get("expected_value_teur"))
    if ev is None:  # single-writer shape: top-level expected_value object
        evf = report.get("expected_value")
        ev = _to_num(evf.get("value") if isinstance(evf, dict) else evf)
    base = _to_num(sc.get("realistic_base_case_teur"))
    if base is None:
        base = _to_num((report.get("machine_readable") or {})
                       .get("base_case_value_before_floor"))
    vals = _scenario_values(report)
    if vals:
        nums = [v["value"] for v in vals if v["value"] is not None]
        if nums and (current().language == "fi" or len(nums) >= 2 and len(nums) == len(vals)):
            lo, hi = min(nums), max(nums)
            d["range"] = {"low": lo, "high": hi, "mid": ev if ev is not None else base}
        d["weights_donut"] = [
            {"value": v["prob"] or 0, "color": SNAP_COLORS[i % len(SNAP_COLORS)],
             "label": v["name"].capitalize()}
            for i, v in enumerate(vals) if (v["prob"] or 0) > 0]
    scoring = report.get("_scoring") or {}
    ms = scoring.get("method_scoring")
    if isinstance(ms, list) and ms:
        items, donut = [], []
        for i, m in enumerate(ms):
            if not isinstance(m, dict):
                continue
            status = str(m.get("status", "")).lower()
            val = _to_num(m.get("value_teur"))
            accepted = status.startswith(("hyväks", "accepted")) or (m.get("weight_pct") or 0) > 0
            items.append({
                "label": _clean(m.get("method", "")),
                "value": val if accepted and val is not None and val > 0 else None,
                "status": _t('hylätty') if not accepted else None,
                "muted": not accepted,
            })
            w = _to_num(m.get("weight_pct"))
            if accepted and w and w > 0:
                donut.append({"value": w, "color": SNAP_COLORS[len(donut) % len(SNAP_COLORS)],
                              "label": _clean(m.get("method", ""))})
        d["methods"] = items
        if donut and "weights_donut" not in d:
            d["weights_donut"] = donut
    return d


# --------------------------------------------------------------------------- #
# blocks
# --------------------------------------------------------------------------- #
_EV_PHRASE_RE = re.compile(
    r"(odotusarvo[^.;]{0,70}?)(-?\d[\d,\s  ]*\d|\d)(?:,(\d+))?\s*(tEUR|M€)", re.I)
_RANGE_PHRASE_RE = re.compile(
    r"((?:skenaariohaarukka|arvostus(?:haarukka|väli)|arvohaarukka|"
    r"(?:omistaja[- ]?arvon|oman pääoman arvon|osakekannan arvon)\s+(?:haarukka|vaihteluväli))[^.;]{0,50}?)"
    r"(-?\d[\d,\s  ]*\d|\d)(?:,\d+)?\s*[–-]\s*(-?\d[\d,\s  ]*\d|\d)(?:,\d+)?"
    r"\s*(tEUR|M€)", re.I)


# "Odotusarvo on 25 % × 13 687 tEUR + 50 % × 78 869 tEUR + 25 % × 89 009 tEUR
#  = 65 109 tEUR" — the whole weighted sum is rebuilt from the canonical
# scenarios rather than patched term by term.
_EV_SUM_RE = re.compile(
    r"(?:\d{1,3}\s*%\s*[×x*]\s*-?\d[\d,\s  ]*(?:,\d+)?\s*(?:tEUR|M€)\s*[+]\s*){2}"
    r"\d{1,3}\s*%\s*[×x*]\s*-?\d[\d,\s  ]*(?:,\d+)?\s*(?:tEUR|M€)"
    r"\s*=\s*-?\d[\d,\s  ]*(?:,\d+)?\s*(tEUR|M€)", re.I)


def _unit_fmt(teur, unit):
    """Format a source-thousands magnitude in the sentence's monetary scale."""
    divisor, label, decimals = _unit_scale(unit)
    return f"{_fmt(teur / divisor, decimals)} {label}"


def _unit_scale(unit):
    normalized = " ".join(unit.split())
    if normalized.upper() == "M€":
        return 1000.0, _t("M€"), 1
    words = rules() or LOCALES["en"]
    if normalized.lower().startswith(("bn", "mia", "mdr", "mrd")):
        return 1_000_000.0, f"{words['bn']} {current().currency}", 2
    if normalized.upper().startswith("M"):
        return 1000.0, f"{words['m']} {current().currency}", 1
    return 1.0, current().unit, 0


def _unit_num(raw, unit):
    """Read a figure written in `unit` back into tEUR."""
    v = _to_num(raw)
    return None if v is None else v * _unit_scale(unit)[0]


def _restatement_patterns():
    if current().language == "fi":
        return _EV_PHRASE_RE, _RANGE_PHRASE_RE, _EV_SUM_RE
    words = rules()
    number = (r"[−-]?\d[\d\s\u00a0\u202f]*(?:,\d+)?" if decimal_comma()
              else r"[−-]?(?:\d{1,3}(?:,\d{3})+|\d[\d\s\u00a0\u202f]*)(?:\.\d+)?")
    unit = rf"(?:{_money_unit_alternatives()})\b"
    expected = re.compile(rf"(\b(?:{words['expected']})\b[^.;]{{0,70}}?)({number})\s*({unit})", re.I)
    value_range = re.compile(
        rf"(?P<prefix>\b(?:{words['range']})\b[^.;]{{0,50}}?)"
        rf"(?P<low>{number})\s*(?:(?P<low_unit>{unit})\s*)?[–-]\s*"
        rf"(?P<high>{number})\s*(?P<unit>{unit})", re.I)
    term = rf"\d{{1,3}}\s*%\s*[×x*]\s*{number}\s*{unit}"
    formula = re.compile(rf"(?:{term}\s*[+]\s*){{2}}{term}\s*=\s*{number}\s*({unit})", re.I)
    return expected, value_range, formula


_OTHER_FINANCIAL_MEASURE_RE = re.compile(
    r"\b(?:peers?|comparables?|competitors?|business[- ]lines?|segments?|revenue|sales|"
    r"turnover|ebit(?:da)?|cash\s+flow|capex|enterprise\s+value|liikevaih\w*|"
    r"verrok\w*|kilpailij\w*|liiketoiminta[- ]?(?:alue|linj)\w*|yritysarvo\w*|"
    r"(?:netto)?omsætning\w*|(?:netto)?omsättning\w*|konkurrent\w*|jämförelsebolag\w*|"
    r"sammenlignelige\s+selskaber|pengestrøm\w*|kassaflöde\w*|virksomhedsværdi\w*|företagsvärde\w*)\b", re.I)
_EQUITY_VALUE_LABEL_RE = re.compile(
    r"\b(?:equity(?:\s+value)?|owner[- ]?value|valuation|omistaja[- ]?arvo|"
    r"oman\s+pääoman\s+arvo|osakekannan\s+arvo|arvostus|egenkapitalværdi\w*|aktieværdi\w*|"
    r"værdiansættelse\w*|aktievärde\w*|eget\s+kapital-värde\w*|värdering\w*)\b", re.I)


def _fix_restated_figures(report, canonical):
    """Rewrite the two derived figures the model restates and sometimes gets
    wrong, in place, before anything renders.

    2026-08-11 Smartly run: one §11 table gave the optimistic scenario as
    89 009 while `machine_readable.scenarios` and the section's own
    deterministic derivation both said 81 317. The summary then computed its
    expected value from the wrong figure (65 109 instead of 63 186), so the
    cover and the summary disagreed on the report's leading number.

    Only the report's summary and scenario sections are eligible. Explicit
    expected-value/valuation-range statements and equity-value scenario cells
    may change; source, peer and operating measures stay untouched. A bare
    arithmetic expression is not treated as an expected-value restatement.
    Corrections apply only when they differ by more than rounding but
    less than 30 % (a different figure entirely is someone else's number, not
    a restatement of this one). Every rewrite is reported back to the caller.
    """
    ev = canonical.get("expected_value")
    lo, hi = canonical.get("range_low"), canonical.get("range_high")
    notes = []
    english = foreign()
    expected_pattern, range_pattern, sum_pattern = _restatement_patterns()
    block_text = ""

    def _own_value_context(match):
        # Scope the current sentence; nearby numbers alone cannot identify a measure.
        prefix = re.split(r"[.!?;]\s+", block_text[:match.start()])[-1]
        return not _OTHER_FINANCIAL_MEASURE_RE.search(prefix + match.group(0))

    def _close(v, target):
        return abs(v - target) <= max(1.0, 0.005 * abs(target))

    def _plausible(v, target):
        return not _close(v, target) and abs(v - target) <= 0.30 * abs(target)

    def _ev_sub(m):
        if not _own_value_context(m):
            return m.group(0)
        unit = m.group(3) if english else m.group(4)
        raw = m.group(2) if english else m.group(2) + ("," + m.group(3) if m.group(3) else "")
        v = _unit_num(raw, unit)
        if ev is None or v is None or not _plausible(v, ev):
            return m.group(0)
        notes.append(f"odotusarvo {raw.strip()} {unit} → {_unit_fmt(ev, unit)}")
        return f"{m.group(1)}{_unit_fmt(ev, unit)}"

    def _rng_sub(m):
        if not _own_value_context(m):
            return m.group(0)
        unit = m.group("unit") if english else m.group(4)
        a = _unit_num(m.group("low"), m.group("low_unit") or unit) if english else _unit_num(m.group(2), unit)
        b = _unit_num(m.group("high"), unit) if english else _unit_num(m.group(3), unit)
        if lo is None or a is None or b is None:
            return m.group(0)
        if not (_plausible(a, lo) or _plausible(b, hi)):
            return m.group(0)
        low_raw = m.group("low") if english else m.group(2)
        high_raw = m.group("high") if english else m.group(3)
        notes.append(f"haarukka {low_raw.strip()}–{high_raw.strip()} {unit} → "
                     f"{_unit_fmt(lo, unit)}–{_unit_fmt(hi, unit)}")
        divisor, _, decimals = _unit_scale(unit)
        lo_s = _fmt(lo / divisor, decimals)
        return f"{m.group(1)}{lo_s}–{_unit_fmt(hi, unit)}"

    scen = [s for s in (_scenario_values(report) or [])
            if s.get("value") is not None]
    names = {s["name"].strip().lower(): s["value"] for s in scen}

    def _sum_sub(m):
        prefix = re.split(r"[.!?;]\s+", block_text[:m.start()])[-1]
        if not _own_value_context(m) or not re.search(rf"\b(?:{(rules() or LOCALES['en'])['expected']}|odotusarvo)\b", prefix, re.I):
            return m.group(0)
        unit = m.group(1)
        if ev is None or len(scen) != 3 or any(s.get("prob") is None for s in scen):
            return m.group(0)
        terms = " + ".join(
            f"{_fmt(s['prob'])} % × {_unit_fmt(s['value'], unit)}" for s in scen)
        rebuilt = f"{terms} = {_unit_fmt(ev, unit)}"
        if _norm_ws(rebuilt) == _norm_ws(m.group(0)):
            return m.group(0)
        notes.append(f"odotusarvon laskukaava → {rebuilt}")
        return rebuilt

    for sec in (report or {}).get("sections") or []:
        if not isinstance(sec, dict):
            continue
        if str(sec.get("id")) not in {"1", "11"}:
            continue
        heading_context = str(sec.get("title") or "")
        for b in sec.get("blocks") or []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "heading":
                heading_context = str(b.get("text") or b.get("title") or "")
            scope_context = heading_context + " " + " ".join(str(b.get(k) or "") for k in ("title", "caption"))
            if _OTHER_FINANCIAL_MEASURE_RE.search(scope_context):
                continue
            if isinstance(b.get("text"), str):
                block_text = b["text"]
                t = sum_pattern.sub(_sum_sub, block_text)
                block_text = t
                t = expected_pattern.sub(_ev_sub, block_text)
                block_text = t
                b["text"] = range_pattern.sub(_rng_sub, block_text)
            # A row keyed by a scenario name must carry that scenario's
            # canonical equity value only when the row or column names that
            # measure. Scenario-prefixed revenue rows can have similar numbers.
            if b.get("type") == "table" and names:
                table_context = " ".join(str(b.get(k) or "") for k in ("title", "caption"))
                if _OTHER_FINANCIAL_MEASURE_RE.search(table_context):
                    continue
                columns = b.get("columns") or []
                own_scenario_table = (str(sec.get("id")) == "11" and len(columns) == 2
                                      and str(columns[0]).strip().lower() in {"scenario", "skenaario", "scenarie"}
                                      and re.fullmatch(r"(?:value|arvo|værdi|värde)(?:\s*\([^)]*\))?", str(columns[1]).strip(), re.I))
                for row in b.get("rows") or []:
                    if not isinstance(row, list) or len(row) < 2:
                        continue
                    key = _clean(row[0]).strip().lower()
                    if _OTHER_FINANCIAL_MEASURE_RE.search(key):
                        continue
                    target = names.get(key)
                    if target is None:
                        target = next((v for n, v in names.items()
                                       if key.startswith(n + " ") and _EQUITY_VALUE_LABEL_RE.search(key)), None)
                    if target is None:
                        continue
                    for i in range(1, len(row)):
                        columns = b.get("columns") or []
                        column = str(columns[i] if i < len(columns) else "")
                        if _OTHER_FINANCIAL_MEASURE_RE.search(column):
                            continue
                        if not _EQUITY_VALUE_LABEL_RE.search(key + " " + column) and not (own_scenario_table and key in names):
                            continue
                        cell = _short(row[i])
                        unit_pattern = _money_unit_alternatives()
                        money = re.search(rf"(?P<unit>{unit_pattern})\s*$", cell, re.I) if english else None
                        declared = re.search(unit_pattern, str(columns[i] if i < len(columns) else "") + " " + str(b.get("unit") or ""), re.I) if english else None
                        unit = money.group("unit") if money else declared.group(0) if declared else None
                        v = _unit_num(cell[:money.start()] if money else cell, unit) if unit else _to_num(cell)
                        if v is not None and _plausible(v, target):
                            notes.append(f"skenaario {row[0]}: {row[i]} → {_fmt(target)}")
                            row[i] = (_unit_fmt(target, unit) if money else
                                      _fmt(target / _unit_scale(unit)[0], _unit_scale(unit)[2]) if unit else _fmt(target))
                            break
    return notes


_DQ_SENTENCE_RE = re.compile(
    r"\s*Datan laatu(?:luokka)?\s*[:on][^.!?]*[.!?]\s*", re.I)


def _strip_section1_data_quality(report):
    """Data quality belongs to section 2, which renders in the appendix — the
    summary must not carry it (CEO, 2026-08-11). The prompt says so, but the
    sentence is formulaic enough to remove deterministically, which also
    cleans up reports generated before the rule existed.

    Only whole "Datan laatu: …" sentences inside section 1 are removed; a
    paragraph left empty is dropped with them. Confidence level is untouched —
    it is a property of the estimate, not a data-quality statement."""
    sec = next((s for s in (report or {}).get("sections") or []
                if isinstance(s, dict) and str(s.get("id")) == "1"), None)
    if not sec:
        return 0
    kept, removed = [], 0
    for b in sec.get("blocks") or []:
        if isinstance(b, dict) and isinstance(b.get("text"), str) \
                and _DQ_SENTENCE_RE.search(b["text"]):
            new = _DQ_SENTENCE_RE.sub(" ", b["text"]).strip()
            removed += 1
            if not new:
                continue
            b = {**b, "text": new}
        kept.append(b)
    sec["blocks"] = kept
    return removed


def _canonical_figures(report, derived):
    """The expected value and scenario range, taken from their one authoritative
    source. Expected value: `expected_value.value`, but recomputed from the
    scenario probabilities when the two disagree — the probability-weighted sum
    is what the report's own calculation string shows. Range: the smallest and
    largest scenario value."""
    out = {}
    vals = _scenario_values(report) or []
    nums = [v["value"] for v in vals if v.get("value") is not None]
    probs = [v.get("prob") for v in vals if v.get("value") is not None]
    ev_obj = (report or {}).get("expected_value")
    ev = _to_num(ev_obj.get("value") if isinstance(ev_obj, dict) else ev_obj)
    if len(nums) == 3 and all(p is not None for p in probs) and abs(sum(probs) - 100) <= 1:
        calc = sum(p * v for p, v in zip(probs, nums)) / 100.0
        ev = calc if ev is None or abs(calc - ev) > max(1.0, 0.005 * abs(ev)) else ev
    if ev is None and current().language == "fi":
        rng = derived.get("range") or {}
        ev = _to_num(rng.get("mid"))
    if ev is not None:
        out["expected_value"] = ev
    if nums and (current().language == "fi" or len(nums) >= 2 and len(nums) == len(vals)):
        out["range_low"], out["range_high"] = min(nums), max(nums)
    if foreign():
        base = _to_num((report.get("cover") or {}).get("base_case_value"))
        if base is not None:
            out["base_case_value"] = base
    return out


def _block_heading(b):
    return f'<h3 class="blk">{_esc(b.get("text"))}</h3>'


def _block_paragraph(b):
    return f'<p>{_inline(b.get("text"))}</p>'


def _callout_variant(v):
    return {"key": "reality", "warning": "kill", "info": "neutral"}.get(v, "neutral")


def _block_callout(b):
    variant = _callout_variant(b.get("variant", "info"))
    title = b.get("title")
    th = (f'<div class="co-t"><span class="co-badge"></span>{_esc(title)}</div>'
          if title else "")
    # Contract allows text OR paragraphs[] OR items[](+ordered) — render whichever
    # is present (the old renderer only read `text`, silently dropping the others).
    parts = []
    if b.get("text") not in (None, ""):
        parts.append(f'<p>{_inline(b.get("text"))}</p>')
    for p in (b.get("paragraphs") or []):
        parts.append(f'<p>{_inline(p)}</p>')
    items = b.get("items")
    if isinstance(items, list) and items:
        tag = "ol" if b.get("ordered") else "ul"
        lis = "".join(f'<li>{_inline(it)}</li>' for it in items)
        parts.append(f'<{tag} class="co-list">{lis}</{tag}>')
    if not parts:  # nothing structured — flatten whatever is there, never blank-drop
        parts.append(f'<p>{_inline(b.get("text"))}</p>')
    return f'<div class="callout {variant}">{th}{"".join(parts)}</div>'


def _as_records(coll, keys):
    """Coerce a collection into a list of dicts, whatever shape the model emits:
    a dict record ({k: v}), a list of [k, v] lists, or already a list of dicts.
    `keys` names the fields to fill from a record/pair. Prevents the 'collection
    arrived as a dict/list' drift from silently dropping cards / rows / drivers."""
    if isinstance(coll, dict):
        return [{keys[0]: k, keys[1]: v} for k, v in coll.items()]
    out = []
    for it in coll or []:
        if isinstance(it, dict):
            out.append(it)
        elif isinstance(it, list):
            out.append({k: (it[i] if i < len(it) else "") for i, k in enumerate(keys)})
    return out


def _canonical_card_value(label, current):
    """The expected value and the scenario range are computed deterministically
    elsewhere in the report; a summary card restating them must not disagree.
    Returns a corrected 'N tEUR' string, or None to keep what the model wrote.

    Only fires on an unambiguous label and a material difference — a card
    labelled something else, or already right, is left alone."""
    can = _canonical_ctx.get() or {}
    lab = _clean(label).lower()
    if _OTHER_FINANCIAL_MEASURE_RE.search(lab):
        return None
    cur = _to_num(_short(current))
    if any(word in lab for word in ("odotusarvo", "expected value")) and can.get("expected_value") is not None:
        ev = can["expected_value"]
        if cur is None or abs(cur - ev) > max(1.0, 0.005 * abs(ev)):
            return _tf('{0} tEUR', f'{_fmt(ev)}')
    if any(word in lab for word in ("haarukka", "vaihteluväli", "valuation range")) and can.get("range_low") is not None:
        lo, hi = can["range_low"], can["range_high"]
        m = _TEUR_RANGE_RE.match(_short(current) or "")
        cl = _to_num(m.group(1)) if m else None
        ch = _to_num(m.group(2)) if m else None
        off = (cl is None or ch is None
               or abs(cl - lo) > max(1.0, 0.005 * abs(lo))
               or abs(ch - hi) > max(1.0, 0.005 * abs(hi)))
        if off:
            return _tf('{0}–{1} tEUR', f'{_fmt(lo)}', f'{_fmt(hi)}')
    return None


def _block_metric_cards(b):
    cards = []
    for c in _as_records(b.get("cards"), ("label", "value")):
        label = _clean(c.get("label")).lower()
        if "luottamustaso" in label or "confidence" in label:
            continue
        if foreign() and re.search(rules()["expected"], label) and _canonical_ctx.get().get("expected_value") is None:
            if _to_num(c.get("value")) is not None:
                c = {**c, "label": _tx("Conservative base case"), "value": _unit_fmt(_canonical_ctx.get().get("base_case_value"), current().unit)} if _canonical_ctx.get().get("base_case_value") is not None else {**c, "value": _tx("Not quantified")}
        fixed = _canonical_card_value(c.get("label"), c.get("value"))
        if fixed is not None:
            c = {**c, "value": fixed}
        cards.append(c)
    if not cards:
        return ""
    if foreign() and _canonical_ctx.get().get("expected_value") is None:
        cards = [{**c, "emphasis": _tx("Conservative base case").lower() in str(c.get("label", "")).lower()} for c in cards]
        cards.sort(key=lambda c: not c["emphasis"])
    n = max(1, min(len(cards), 4))
    cells = []
    scale = _report_scale_ctx.get()
    for c in cards:
        accent = " accent" if c.get("emphasis") else ""
        val = _scaled_card_str(c.get("value"), scale)
        vcls = "mval long" if len(val) > 24 else "mval"
        cells.append(f'<div class="mcard{accent}"><div class="{vcls}">{html.escape(val)}</div>'
                     f'<div class="mlabel">{_esc(c.get("label"))}</div></div>')
    return (f'<div class="mgrid" style="grid-template-columns:repeat({n},1fr);">'
            f'{"".join(cells)}</div>')


def _block_key_value(b):
    items = _as_records(b.get("items"), ("key", "value"))
    title = b.get("title")
    rows = []
    for it in items:
        src = it.get("source")
        src_html = (
            f' <span class="muted" style="font-size:7pt">({_source_inline(src)})</span>'
            if src else ""
        )
        val = it.get("value")
        # A prose value ("Langaton suoramuuntoteknologia korvaa...") reads badly
        # right-aligned and nowrap'd — stack it under its label instead.
        long_text = isinstance(val, str) and len(val) > 60 and not _cell_numish(val)
        cls = "kv kvl" if long_text else "kv"
        rows.append(f'<div class="{cls}"><span class="k">{_esc(it.get("key"))}{src_html}</span>'
                    f'<span class="v">{_esc(val)}</span></div>')
    head = f'<h4 class="blk">{_esc(title)}</h4>' if title else ""
    return f'{head}{"".join(rows)}'


_ROW_LABEL_KEYS = ("row", "label", "name", "nimi", "rivi", "otsikko")
_ROW_VALUE_KEYS = ("values", "arvot", "vals", "cells")


def _coerce_table_rows(columns, rows):
    """Render any table shape the model emits as real cells — never a raw '{...}'
    dump. Stages emit three non-contract variants (all seen in one report):
      1. {"row"/"label": <label>, "values": [...]}  transposed metric-per-row
      2. {"<ColName>": v, ...}                       record keyed by the columns
      3. list-of-cells                               the contract shape
    plus the occasional dict-of-rows for `rows` itself. This coerces every case:
    variant 2 is aligned to the column order BY NAME (never trusting dict order);
    variant 1 becomes [label, *values] with an empty label header prepended when
    the header row lacks it; lists pass through untouched (no regression)."""
    if isinstance(rows, dict):  # rows given as {label: values-or-scalar, ...}
        rows = [{"row": k, "values": v} if isinstance(v, list) else {"row": k, "values": [v]}
                for k, v in rows.items()]
    if not isinstance(rows, list):
        return columns, rows

    col_list = list(columns) if isinstance(columns, list) else None
    col_set = {str(c) for c in col_list} if col_list else set()

    def values_of(r):
        for k in _ROW_VALUE_KEYS:
            if isinstance(r.get(k), list):
                return r[k]
        return None

    out, saw_labelled = [], False
    for r in rows:
        if isinstance(r, list):
            out.append(r)
        elif isinstance(r, dict):
            vals = values_of(r)
            keymatch = col_set and len(col_set & {str(k) for k in r}) >= max(2, len(col_set) - 1)
            if vals is None and keymatch:
                # variant 2: record keyed by column names — align by name
                out.append([r.get(c, r.get(str(c), "")) for c in col_list])
            elif vals is not None:
                # variant 1: {label, values}
                lab = next((r[k] for k in _ROW_LABEL_KEYS if k in r), None)
                out.append(([lab] if lab is not None else []) + list(vals))
                saw_labelled = saw_labelled or lab is not None
            else:
                out.append(list(r.values()))  # last resort: never dump a raw dict
        else:
            out.append(r)

    cols = columns
    if saw_labelled and col_list:
        widest = max((len(x) for x in out if isinstance(x, list)), default=0)
        if len(col_list) == widest - 1:
            cols = [""] + col_list
    # Rectangularize: pad the header and every row to one common width so a short
    # or ragged row (a model that dropped a value) never shifts later cells under
    # the wrong header.
    widths = [len(x) for x in out if isinstance(x, list)]
    width = max(([len(cols)] if isinstance(cols, list) else []) + widths, default=0)
    if width:
        if isinstance(cols, list):
            cols = list(cols) + [""] * (width - len(cols))
        out = [x + [""] * (width - len(x)) if isinstance(x, list) and len(x) < width else x
               for x in out]
    return cols, out


_LETTER_RE = re.compile(r"[A-Za-zÅÄÖåäö]")


def _cell_numish(v):
    """Does a cell read as a figure ('15 % → n. 3 000 tEUR/v') rather than
    prose? None = empty, don't vote."""
    s = str(v if v is not None else "").strip()
    if not s:
        return None
    digits = sum(ch.isdigit() for ch in s)
    letters = len(_LETTER_RE.findall(s))
    return digits > 0 and letters <= max(4, digits)


def _col_aligns(columns, rows):
    """Right-align only columns whose body cells are mostly figures. Prose
    columns (Lähde, Miten näkyy luvuissa, ...) read left-aligned; the old
    blanket text-align:right made multi-line prose cells ragged."""
    n = max([len(columns or [])]
            + [len(r) for r in rows or [] if isinstance(r, list)] or [0])
    aligns = []
    for j in range(n):
        if j == 0:
            aligns.append("left")
            continue
        votes = [_cell_numish(r[j]) for r in rows or []
                 if isinstance(r, list) and len(r) > j]
        votes = [v for v in votes if v is not None]
        numeric = bool(votes) and sum(votes) / len(votes) >= 0.6
        aligns.append("right" if numeric else "left")
    return aligns


_YEAR_COL_RE = re.compile(r"^(19|20)\d{2}\s*[eE]?$")


def _insert_year_gap_cols(columns, rows):
    """Sparse year columns (2026e | 2030e | 2035e) read as if the years were
    consecutive — insert a visible "…" column at each gap so the reader sees
    years are skipped."""
    if not isinstance(columns, list) or len(columns) < 3:
        return columns, rows

    def _yr(c):
        s = str(c).strip()
        return int(s[:4]) if _YEAR_COL_RE.match(s) else None

    yrs = [_yr(c) for c in columns]
    gaps = {j for j in range(1, len(columns))
            if yrs[j - 1] is not None and yrs[j] is not None
            and yrs[j] - yrs[j - 1] > 1}
    if not gaps:
        return columns, rows

    out_cols, out_rows = [], [[] for _ in (rows or [])]
    src_rows = [r if isinstance(r, list) else [r] for r in (rows or [])]
    for j, c in enumerate(columns):
        if j in gaps:
            out_cols.append("…")
            for row in out_rows:
                row.append("…")
        out_cols.append(c)
        for k, row in enumerate(out_rows):
            row.append(src_rows[k][j] if j < len(src_rows[k]) else "")
    return out_cols, out_rows


def _render_table(columns, rows, title=None, unit=None):
    columns, rows = _coerce_table_rows(columns, rows)
    columns, rows = _insert_year_gap_cols(columns, rows)
    cap = ""
    if title:
        u = f' <span class="muted">({_esc(unit)})</span>' if unit else ""
        cap = f'<h4 class="blk">{_esc(title)}{u}</h4>'
    elif unit:  # title deduped against the heading above: the unit is a note, not a heading
        cap = f'<p class="muted" style="font-size:7.6pt;margin:0 0 4px">({_esc(unit)})</p>'
    wide = " wide" if isinstance(columns, list) and len(columns) >= 7 else ""
    aligns = _col_aligns(columns, rows)

    def _al(j):
        a = aligns[j] if j < len(aligns) else "right"
        return f' style="text-align:{a}"' if a != "right" else ""

    ths = "".join(f"<th{_al(j)}>{_esc(c)}</th>"
                  for j, c in enumerate(columns or []))
    trs = []
    for r in rows or []:
        cells = r if isinstance(r, list) else [r]
        tds = [f"<td{_al(j)}>{_num_cell(c)}</td>" for j, c in enumerate(cells)]
        trs.append("<tr>" + "".join(tds) + "</tr>")
    return (f'{cap}<table class="tbl{wide}"><thead><tr>{ths}</tr></thead>'
            f'<tbody>{"".join(trs)}</tbody></table>')


def _block_table(b):
    if b.get("status") == "not_available":
        reason = b.get("reason") or "Tietoa ei saatavilla."
        head = f'<h4 class="blk">{_esc(b.get("title"))}</h4>' if b.get("title") else ""
        return f'{head}<p class="muted" style="font-style:italic">{_esc(reason)}</p>'
    rows, unit = b.get("rows"), b.get("unit")
    if current().country != "FI" and unit == current().unit and str(b.get("table_id", "")).startswith(("deterministic_income_statement", "deterministic_balance_sheet")):
        values = [_to_num(v) for row in rows or [] for v in row[1:]]
        div, unit, dec = _scale_from_teur(max((abs(v) for v in values if v is not None), default=0))
        rows = [[row[0]] + [_fmt(_to_num(v) / div, dec) if _to_num(v) is not None else v for v in row[1:]] for row in rows or []]
    columns, rows = _drop_leading_empty_columns(b.get("columns"), rows)
    return _render_table(columns, rows, b.get("title"), unit)


def _drop_leading_empty_columns(columns, rows):
    """Writer tables copy the model's empty leading years for a young company
    (Ville Paananen round 2: P1–P5) — drop columns empty on every row."""
    if not isinstance(columns, list) or not rows or not all(isinstance(r, list) for r in rows):
        return columns, rows

    def empty(c):
        return c is None or str(c).strip() in ("", "–", "—", "-")
    lead = 0
    while (lead + 2 < len(columns)
           and all(len(r) <= lead + 1 or empty(r[lead + 1]) for r in rows)):
        lead += 1
    if not lead:
        return columns, rows
    return ([columns[0]] + columns[lead + 1:],
            [[r[0]] + r[lead + 1:] for r in rows])


def _block_chart(b):
    if b.get("status") == "not_available":
        reason = b.get("reason") or "Kuvaajaa ei voitu muodostaa."
        head = f'<h4 class="blk">{_esc(b.get("title"))}</h4>' if b.get("title") else ""
        return f'{head}<p class="muted" style="font-style:italic">{_esc(reason)}</p>'
    title = b.get("title")
    if current().country != "FI" and b.get("chart_type") == "bar_line" and str(b.get("unit", "")).startswith(current().unit):
        bars = [v for s in b.get("series") or [] if s.get("type", "bar") == "bar" for v in _nums(s.get("values")) if v is not None]
        div, unit, _ = _scale_from_teur(max((abs(v) for v in bars), default=0))
        if div != 1:
            b = {**b, "series": [{**s, "values": [v / div if v is not None else None for v in _nums(s.get("values"))]} if s.get("type", "bar") == "bar" else s for s in b.get("series") or []]}
            title = f"{title or ''} ({unit} / %)"
    head = f'<h4 class="blk">{_esc(title)}</h4>' if title else ""
    svg = _chart_svg(b)
    return f'<div class="chart-host">{head}{svg}</div>' if svg else head


def _chart_svg(b):
    ctype = b.get("chart_type", "bar")
    x = b.get("x_axis") or []
    series = [s for s in (b.get("series") or []) if isinstance(s, dict)]
    try:
        if ctype == "heatmap_or_matrix":
            return _svg_heatmap(x, series)
        if ctype == "waterfall":
            return _svg_waterfall(b.get("steps"))
        # A company younger than the 9 model years has leading slots with no
        # value in any series (Ville Paananen: 5 of 9) — drop them, same as
        # financials._drop_empty_years does for the statement tables.
        vals = [_nums(s.get("values")) for s in series]
        lead = next((i for i in range(len(x))
                     if any(i < len(v) and v[i] is not None for v in vals)), 0)
        if lead:
            x = x[lead:]
            series = [{**s, "values": v[lead:]} for s, v in zip(series, vals)]
        # "2026e" marks the forecast start; a bare "e" + digit also matched
        # labels like "Lähdekausi puuttuu, paikka 1" and put the marker at 0.
        forecast = next((i for i, lab in enumerate(x)
                         if re.search(r"\d\s*e\b", str(lab), re.I)), None)
        if ctype == "bar_line":
            bar = next((s for s in series if s.get("type", "bar") == "bar"), None)
            line = next((s for s in series if s.get("type") == "line"), None)
            return _svg_combo(x, _nums(bar.get("values")) if bar else [],
                              _nums(line.get("values")) if line else [],
                              line_pct="%" in str(b.get("unit", "")) or True,
                              forecast_from=forecast,
                              bar_name=bar.get("name") if bar else None,
                              line_name=line.get("name") if line else None)
        return _svg_bars(x, series, forecast_from=forecast)
    except Exception:
        return ""


def _block_scenario_table(b):
    name = b.get("scenario", "")
    cls = {"optimistinen": "pos", "pessimistinen": "neg"}.get(str(name).lower(), "")
    drivers = "".join(
        f'<div class="driver"><span class="dk">{_esc(d.get("key"))}</span>'
        f'<span class="dv">{_esc(d.get("value"))}</span></div>'
        for d in _as_records(b.get("drivers"), ("key", "value")))
    peru = b.get("perusluvut") or {}
    avain = b.get("avainluvut") or {}
    return (
        _tf('<div class="scen scen-{0}"><div class="scen-h"><span class="scen-name">{1}</span><span class="scen-fig"><span class="scen-val {2}">{3}</span><span class="scen-p">p = {4} %</span></span></div><div class="drivers-strip"><div class="drivers-lab">Ajurit — näitä muuttamalla arvo muuttuu</div><div class="drivers-row">{5}</div></div><div class="scen-tables">{6}{7}</div></div>', f'{_esc(str(name).lower())}', f'{_esc(str(name).capitalize())}', f'{cls}', f"{_fmt_teur(_to_num(b.get('value_teur')))}", f"{_fmt(_to_num(b.get('probability_pct')))}", f'{drivers}', f"{_render_table(peru.get('columns'), peru.get('rows'), _t('Perusluvut'))}", f"{_render_table(avain.get('columns'), avain.get('rows'), _t('Avainluvut'))}")
    )


_BLOCKS = {
    "heading": _block_heading, "paragraph": _block_paragraph, "callout": _block_callout,
    "metric_cards": _block_metric_cards, "key_value": _block_key_value,
    "table": _block_table, "chart": _block_chart, "scenario_table": _block_scenario_table,
}


def _render_block(b):
    if not isinstance(b, dict):
        return ""
    fn = _BLOCKS.get(b.get("type"))
    return fn(b) if fn else ""


# --------------------------------------------------------------------------- #
# pages
# --------------------------------------------------------------------------- #
def _ordered_sections(report):
    secs = [s for s in (report.get("sections") or [])
            if isinstance(s, dict) and str(s.get("id")) in SECTION_ORDER]
    return sorted(secs, key=lambda s: SECTION_ORDER.index(str(s.get("id"))))


def _brand(report):
    """(display name, legal name) — defaults keep the Valuatum branding, but a
    white-label tenant can override via meta.brand_name / meta.brand_legal_name."""
    m = report.get("meta") or {}
    name = (str(m.get("brand_name") or "").strip()) or "Valuatum"
    legal = (str(m.get("brand_legal_name") or "").strip()) or "Valuatum Oy"
    return name, legal


def _brandmark(report):
    return f'<span class="brandmark"><i></i>{_esc(_brand(report)[0])}</span>'


# Running header/footer + page numbers are now CSS @page margin boxes (see
# _page_css) so they repeat on every page including continuations. The old
# baked-in HTML header/footer would only appear on a section's first page.
def _header(report):
    return ""


def _footer():
    return ""


def _cover(report, derived):
    """Cover v3 (kansisivu design 1c, 2026-07-10): plain brand band, a
    company/meta strip, ONE hero figure, a 4-column scenario bar chart
    (pessimistic / conservative base / expected value / optimistic), a
    plain-language explanation grid, and an edit-your-assumptions note.

    The hero figure is the scenario expected value (`cover.headline_value`),
    not the conservative base case — the conservative base case is shown
    alongside it in the bar chart, not as a competing cover valuation."""
    cover = report.get("cover") or {}
    meta = report.get("meta") or {}
    scale = _report_scale(report, derived)
    div, unit_lab, dec = scale or (1.0, current().unit, 0)
    hv = cover.get("headline_value")  # scenario expected value (AI-weighted)
    bcv = cover.get("base_case_value")  # conservative base case (DCF/EVA-based)
    if foreign() and _canonical_ctx.get().get("expected_value") is None:
        hv = None
    rng = derived.get("range")
    industry = _display_industry(meta)
    # DK/SE/NO/DE source classifications are already English; only label Finnish ones.
    if foreign() and industry and not meta.get("industry_display_en") \
            and current().country not in SOURCE_VERIFIED_COUNTRIES:
        industry = _tx("Source classification: ") + industry

    # Cover hierarchy (2026-08-04, CEO decision): the scenario expected value
    # is the hero. It is still labeled as resting on AI-authored, editable
    # probability assumptions; the conservative DCF base case rides along in
    # the bridge line and the scenario bar chart.
    hero_val = hv if hv not in (None, "") else bcv
    hero_label = (_t('Oman pääoman arvo · skenaarioiden odotusarvo')
                  if hv not in (None, "")
                  else (_t('Oman pääoman arvo · konservatiivinen perusskenaario')
                        if bcv not in (None, "")
                        else (cover.get("headline_label") or _t('Arvonmäärityksen tulos'))))
    base_num = _to_num(_short(bcv)) if bcv not in (None, "") else None
    exp_num = _to_num(_short(hv)) if hv not in (None, "") else None

    zero_floor = base_num is not None and base_num <= 0
    if zero_floor:
        note = (_t('Konservatiivinen perusskenaario ei tue positiivista omistaja-arvoa. Mahdollinen arvo on optio- tai strategista arvoa — arvoa, joka perustuu epävarman tulevaisuuden mahdollisuuden toteutumiseen, ei nykyiseen kassavirtaan. Se kuvataan skenaarioissa eikä esitetä yrityksen arvona.'))
    else:
        note = (_t('Skenaarioiden todennäköisyyksillä painotettu odotusarvo. Todennäköisyydet ovat AI:n muodostamia, muokattavia oletuksia. Konservatiivinen perusskenaario ja haarukan ääripäät esitetään alla.'))
    if foreign() and hv is None and bcv not in (None, ""):
        note = _tx("The conservative base case is shown. Scenario expected value and range are not quantified because the required scenario prices are unavailable.")
        if _canonical_ctx.get().get("range_low") is not None:
            note = _tx("The conservative base case is shown. Scenario expected value is not quantified because complete probability assumptions are unavailable.")
    # downside/upside bridge: show WHY the expected value differs from the base
    bridge_html = ""
    scen = _scenario_values(report)
    if (base_num is not None and exp_num is not None and scen
            and all(s.get("value") is not None and s.get("prob") is not None
                    for s in scen) and len(scen) == 3):
        pess = next((s for s in scen if "pessimis" in s["name"].lower()), None)
        opt = next((s for s in scen if "optimis" in s["name"].lower()), None)
        if pess and opt:
            down = pess["prob"] / 100.0 * (pess["value"] - base_num)
            up = opt["prob"] / 100.0 * (opt["value"] - base_num)
            bridge_html = (
                _tf('<p class="hero-desc" style="margin-top:2mm">Odotusarvo muodostuu konservatiivisesta perusskenaariosta <b>{0}</b>: perusskenaario {1} {2} {3} pessimistisen skenaarion vaikutus {4} {5} {6} optimistisen skenaarion vaikutus.</p>', f'{_esc(_scaled_cover_str(bcv, scale))}', f"{('−' if down <= 0 else '+')}", f'{_fmt(abs(down) / div, dec)}', f'{unit_lab}', f"{('+' if up >= 0 else '−')}", f'{_fmt(abs(up) / div, dec)}', f'{unit_lab}')
            )
    if not bridge_html and bcv not in (None, "") and exp_num is not None:
        bridge_html = (
            _tf('<p class="hero-desc" style="margin-top:2mm">Konservatiivinen perusskenaario <b>{0}</b>.</p>', f'{_esc(_scaled_cover_str(bcv, scale))}')
        )

    # --- band + company + meta ---------------------------------------------
    # Cover v4 (2026-08-11, Asiakastieto comparison): the company name is the
    # page's title, not a small meta cell — a buyer must see whose valuation
    # this is at arm's length. The three-column explainer grid moved off the
    # cover (its content lives in the summary and the glossary appendix).
    band = (
        _tf('<div class="band"><div class="brand">{0} · Yritysanalyysi · AI</div><div class="kicker">Arvonmääritysraportti</div></div>', f'{_esc(_brand(report)[0])}')
    )
    if meta.get("is_sample_report"):
        band += '<div style="background:var(--green-soft);padding:2mm 15mm;font-size:8pt;font-weight:700">' + _esc(_t("Esimerkkiraportti")) + '</div>'
    if foreign() and meta.get("publication_status") == "internal_review":
        band += '<div style="background:#fff2e8;padding:3mm 15mm;font-size:9pt;font-weight:700">INTERNAL REVIEW DRAFT — publication withheld.<br>Stored forecast requires economic validation; this model value is not approved for valuation use.</div>'
    meta_row = (
        _tf('<div style="margin:0 0 7mm"><div class="lab">Yhtiö</div><div class="co" style="font-size:24pt;line-height:1.15;margin:1mm 0">{0}</div><div class="sub">{1}</div></div><div class="meta" style="grid-template-columns:repeat(2,1fr)"><div><div class="lab">Y-tunnus</div><div class="val">{2}</div></div><div><div class="lab">Raportin päivä</div><div class="val">{3}</div></div></div>', f"{_esc(meta.get('company_name'))}", f'{_esc(industry)}', f"{_esc(meta.get('business_id') or meta.get('y_tunnus'))}", f"{_esc(meta.get('report_date'))}")
    )

    # --- hero ---------------------------------------------------------
    hero = (
        '<div class="hero-lab">' + _esc(hero_label) + '</div>'
        '<div class="hero-num">'
        f'<span class="big">{html.escape(_scaled_cover_str(hero_val, scale))}</span>'
        '</div>'
        f'<p class="hero-desc">{_esc(note)}</p>'
        + bridge_html
    )

    # --- 4-column scenario bar chart + explanation grid --------------------
    chart_html = expl_html = ""
    lo = rng.get("low") if rng else None
    hi = rng.get("high") if rng else None
    if (lo is not None and hi is not None and hi > lo
            and base_num is not None and exp_num is not None):

        def _lab(v):
            return f"{_fmt(v / div, dec)} {unit_lab}"

        max_val = max(hi, exp_num, base_num, lo, 1.0)

        def _h(v):
            return f"{max(0.3, min(100.0, 100 * v / max_val)):.1f}%" if v and v > 0 else "0.3%"

        # Probability weights per scenario, so the reader can see WHY the
        # expected value sits where it does, not just the three inputs to it.
        prob_by_key = {}
        for s in (scen or []):
            n = s["name"].lower()
            key = ("pess" if "pessimis" in n else
                   "opt" if "optimis" in n else
                   "base" if any(k in n for k in ("konservat", "conservat", "realistinen", "realistic", "base")) else None)
            if key and s.get("prob") is not None:
                prob_by_key[key] = s["prob"]

        def _wt(key):
            p = prob_by_key.get(key)
            if p is None:
                return ""
            return f'<br><span class="wt">{_fmt(p, 0)}&nbsp;%</span>'

        cols = [
            (lo, "#C9CFC9", "", _tf('Pessimistinen skenaario{0}', f"{_wt('pess')}")),
            (base_num, "#8FB79D", "", _tf('Konservatiivinen perusskenaario{0}', f"{_wt('base')}")),
            (exp_num, "#1B6B3F", ' style="color:#1B6B3F"',
             _t('<span style="color:#1B6B3F;font-weight:600">Skenaarioiden odotusarvo</span>')),
            (hi, "#C9CFC9", "", _tf('Optimistinen skenaario{0}', f"{_wt('opt')}")),
        ]
        col_html = "".join(
            f'<div class="col"><div class="cval"{cval_style}>{_esc(_lab(v))}</div>'
            f'<div class="bar" style="height:{_h(v)};background:{color}"></div></div>'
            for v, color, cval_style, _lbl in cols)
        label_html = "".join(f'<div>{lbl}</div>' for _v, _c, _s, lbl in cols)
        chart_html = (
            _tf('<div style="margin-top:9mm"><div class="section-lab">Arvion haarukka skenaarioittain</div><div class="chart">{0}</div><div class="chart-labels">{1}</div></div>', f'{col_html}', f'{label_html}')
        )
        # One line naming the ACTUAL accepted methods — the old hardcoded
        # "DCF ja EVA" grid claimed methods the report could contradict a page
        # later (Heeros: DCF 54,5 % + tasepohjainen 45,5 %, EVA weighted 0 %).
        used = [m["label"] for m in (derived.get("methods") or [])
                if not m.get("muted") and m.get("label")][:3]
        method_txt = (
            _t('Konservatiivinen perusskenaario on laskettu yhtiön toteutuneista luvuista ja ennusteista')
            + (f' ({" · ".join(_esc(u) for u in used)})' if used else "")
            + _t('. Menetelmät ja painot perustellaan arvonmääritysosiossa.')
        )
        expl_html = (
            f'<p class="hero-desc" style="margin-top:5mm">{method_txt}</p>'
        )

    # --- perustiedot (liikevaihto / oma pääoma / tase [/ verottajan malli]) --
    # Deterministic, from `_basics` (valuation_equivalence.normalize_report) —
    # no model involvement, so it can't drift from the source financials.
    basics_html = ""
    basics = report.get("_basics") or {}
    if basics:
        def _bfmt(v):
            return f"{_fmt(v / div, dec)} {unit_lab}"

        cards = []
        if basics.get("revenue_teur") is not None:
            cards.append((_t('Liikevaihto'), _bfmt(basics["revenue_teur"])))
        if basics.get("equity_teur") is not None:
            cards.append((_t('Oma pääoma'), _bfmt(basics["equity_teur"])))
        if basics.get("balance_sheet_total_teur") is not None:
            cards.append((_t('Tase'), _bfmt(basics["balance_sheet_total_teur"])))
        if current().country == "FI" and basics.get("verottaja_value_teur") is not None:
            cards.append((_t('Verottajan malli'), _bfmt(basics["verottaja_value_teur"])))
        if cards:
            yr = basics.get("fiscal_year")
            cap = _t('Viimeisin tilinpäätös') + (f" {_esc(yr)}" if yr else "")
            card_html = "".join(
                f'<div><div class="lab">{_esc(k)}</div><div class="val">{_esc(v)}</div></div>'
                for k, v in cards)
            basics_html = (
                '<div style="margin-top:8mm">'
                f'<div class="section-lab">{cap}</div>'
                f'<div class="basics" style="grid-template-columns:repeat({len(cards)},1fr)">'
                f'{card_html}</div></div>'
            )

    foot = (_t('<div class="footnote"><p><b>Voit muuttaa oletuksia.</b> Skenaarioiden todennäköisyydet ja ennusteparametrit ovat muokattavissa Valuatumin järjestelmässä — muutokset päivittävät arvion, ja raportin voi tuottaa uudelleen omilla odotuksilla.</p></div>'))

    return (
        '<section class="page cover">'
        + band
        + '<div class="cbody">'
        + meta_row + hero + chart_html + expl_html + basics_html + foot
        + '</div></section>'
    )


def _snapshot(report, derived):
    cover = report.get("cover") or {}
    conf = report.get("confidence") or {}
    dq = (report.get("data_quality") or {}).get("class")
    rng = derived.get("range")
    cards = [(_t('Skenaarioiden odotusarvo'), cover.get("headline_value")),
             (_t('Konservatiivinen perusskenaario'), cover.get("base_case_value"))]
    if rng:
        cards.append((_t('Arvostusväli'), _tf('{0}–{1} tEUR', f"{_fmt(rng['low'])}", f"{_fmt(rng['high'])}")))
    cards.append((_t('Arvion luottamustaso'), conf.get("level") or "–"))
    card_html = "".join(
        f'<div class="mcard"><div class="mval" style="font-size:15pt">{_esc(v)}</div>'
        f'<div class="mlabel">{_esc(k)}</div></div>' for k, v in cards)
    body = [f'<div class="mgrid" style="grid-template-columns:repeat({len(cards)},1fr)">{card_html}</div>']
    if rng:
        body.append('<div style="margin-top:18px">'
                    + _range_bar(rng["low"], rng["high"], rng["mid"],
                                 caption=_t('Arvostusväli — sama jana läpi raportin'),
                                 caption_right=_tf('Painotettu arvo {0} tEUR', f"{_fmt(rng['mid'])}")) + '</div>')
    donut = derived.get("weights_donut")
    methods = derived.get("methods")
    if donut or methods:
        left = (_tf('<div><h4 class="blk">Menetelmäpainot</h4><div style="max-width:150px">{0}</div></div>', f'{_svg_donut(donut)}')) if donut else "<div></div>"
        right = (_tf('<div><h4 class="blk">Menetelmien arvot</h4>{0}</div>', f'{_svg_hbars(methods)}')
                 if methods else "<div></div>")
        body.append(f'<div class="two-col" style="margin-top:16px;grid-template-columns:0.7fr 1.3fr">'
                    f'{left}{right}</div>')
    return (
        '<section class="page">'
        f'{_header(report)}'
        '<div class="pbody">'
        '<div class="sec-head"><span class="sec-num" style="background:var(--green);color:#fff">·</span>'
        '<div class="sh-t"><h2>Snapshot</h2><div class="sh-sub">Arvion tiivistetyt avainluvut</div></div></div>'
        '<div class="sec-rule"></div>'
        f'{"".join(body)}</div>{_footer()}</section>'
    )


_MANDATE_LABELS = [
    ("valuation_date", "Arvopäivä"),
    ("report_date", "Raportin päivä"),
    ("purpose", "Käyttötarkoitus"),
    ("intended_users", "Tarkoitetut käyttäjät"),
    ("standard_of_value", "Arvon standardi"),
    ("ownership_interest", "Arvostettava omistusosuus"),
    ("marketability", "Markkinoitavuus"),
    ("going_concern", "Jatkuvan toiminnan oletus"),
    ("currency_unit", "Valuutta / yksikkö"),
]


def _mandate(report):
    """Toimeksianto (engagement/mandate) block: valuation date, purpose,
    standard of value, etc. — shown before the ToC so a reader knows what kind
    of opinion they're holding before reaching any numbers.

    Without a mandate object (the single-writer prompt never emits one — half
    its fields aren't in the input data), fall back to a Perustiedot block
    built purely from `meta`: deterministic, no model involvement."""
    meta = report.get("meta") or {}
    mandate = meta.get("mandate")
    if isinstance(mandate, dict) and mandate:
        title = _t('Toimeksianto')
        values = dict(mandate)
        values.setdefault("report_date", meta.get("report_date"))
        values.setdefault("currency_unit", meta.get("unit"))
        pairs = [(_t(label), values.get(key)) for key, label in _MANDATE_LABELS]
    else:
        title = _t('Perustiedot')
        level = {"parent": "Yhtiötaso (virallinen tilinpäätösdata)",
                 "consolidated": "Konsernitaso (virallinen tilinpäätösdata)"
                 }.get(str(meta.get("level") or "").lower())
        level = _t(level) if level else None
        pairs = [
            (_t('Yhtiö'), meta.get("company_name")),
            (_t('Y-tunnus'), meta.get("business_id") or meta.get("y_tunnus")),
            (_t('Toimiala'), _display_industry(meta)),
            (_t('Kotipaikka'), meta.get("domicile")),
            (_t('Raportin päivä'), meta.get("report_date")),
            (_t('Lukujen taso'), level),
            (_t('Valuutta / yksikkö'), meta.get("unit")),
        ]
    rows = "".join(
        f'<div class="kv"><span class="k">{_esc(label)}</span>'
        f'<span class="v" style="white-space:normal;text-align:right;max-width:110mm">{_esc(val)}</span></div>'
        for label, val in pairs if val
    )
    if not rows:
        return ""
    return (
        '<div style="margin-bottom:20px">'
        f'<h4 class="blk" style="margin-top:0">{title}</h4>'
        f'{rows}</div>'
    )


def _title_case(title):
    """Numbered section titles render in caps by design; the model occasionally
    emits one in sentence case (SaaShop §13 'Mitkä tekijät liikuttaisivat
    arviota' among 15 all-caps siblings). Normalize at display time."""
    return _flat_text(title).upper()


def _toc(report, sections):
    # Display numbers are sequential (1..N) regardless of the internal
    # section `id` — SECTION_ORDER has no "7" by design, and showing that raw
    # id would make the ToC jump 6→8 for no reason a reader can see.
    rows = "".join(
        f'<a class="toc-row" href="#sec-{i}"><span class="tn">{i}</span>'
        f'<span class="tt">{_esc(_title_case(s.get("title")))}</span></a>'
        for i, s in enumerate(sections, start=1))
    rows += (_t('<a class="toc-row" href="#sec-glossary"><span class="tn">·</span><span class="tt">SANASTO</span></a>'))
    return (
        _tf('<section class="page">{0}<div class="pbody">{1}<div class="sec-head"><span class="sec-num" style="background:var(--green);color:#fff">·</span><div class="sh-t"><h2>Sisällys</h2><div class="sh-sub">AI-Arvonmääritysraportti</div></div></div><div class="sec-rule"></div><div class="toc">{2}</div></div>{3}</section>', f'{_header(report)}', f'{_mandate(report)}', f'{rows}', f'{_footer()}')
    )


def _method_visuals(derived):
    """Weights donut + method-value bars — the signature derived visuals. The
    standalone Snapshot page is no longer generated (per the design contract),
    so these live in the method-selection section instead."""
    donut = (derived or {}).get("weights_donut")
    methods = (derived or {}).get("methods")
    if not (donut or methods):
        return ""
    left = (_tf('<div><h4 class="blk">Menetelmäpainot</h4><div style="max-width:150px">{0}</div></div>', f'{_svg_donut(donut)}')) if donut else "<div></div>"
    right = (_tf('<div><h4 class="blk">Menetelmien arvot</h4>{0}</div>', f'{_svg_hbars(methods)}')
             if methods else "<div></div>")
    return ('<div class="two-col" style="margin-top:10px;grid-template-columns:0.7fr 1.3fr">'
            f'{left}{right}</div>')


def _norm_caption(t):
    return re.sub(r"[^a-z0-9åäö]+", " ", str(t or "").casefold()).strip()


def _dedup_captions(blocks):
    """The model often emits a heading ("Lähderekisteri") followed by a table
    whose title repeats it ("LÄHDEREKISTERI") — two stacked titles for one
    table. Drop the block title when it (nearly) repeats the heading above."""
    out, last_head = [], ""
    for b in blocks or []:
        if not isinstance(b, dict):
            out.append(b)
            continue
        if b.get("type") == "heading":
            last_head = _norm_caption(b.get("text"))
            out.append(b)
            continue
        title = _norm_caption(b.get("title"))
        if (title and last_head and b.get("type") in ("table", "key_value")
                and (title == last_head or last_head.startswith(title)
                     or title.startswith(last_head))):
            b = {**b, "title": None}
        if b.get("type") not in ("paragraph",):
            last_head = ""  # a heading only covers the block right after it
        out.append(b)
    return out


def _section(report, sec, derived=None, display_no=None):
    blist = _dedup_captions(sec.get("blocks")) or []
    parts = [_render_block(b) for b in blist]
    # The EVA waterfall goes right before the reconciliation it illustrates
    # (and before that table's intro paragraph).
    for i, b in enumerate(blist):
        if isinstance(b, dict) and b.get("table_id") == "deterministic_eva_reconciliation":
            at = i - 1 if i and (blist[i - 1] or {}).get("type") == "paragraph" else i
            parts.insert(at, _eva_waterfall_html(report))
            break
    blocks = "".join(x for x in parts if x)
    # Section 8 (arvonmääritys) already carries the model's own method table +
    # method-value chart, so we do NOT inject derived visuals here — on distressed
    # companies the derived donut/bars duplicated and contradicted them (scenario
    # weights mislabelled as method weights; negative method values shown "hylätty").
    if not blocks.strip():
        blocks = (_t('<p class="muted" style="font-style:italic">Tietoa ei ollut saatavilla tähän osioon.</p>'))
    num = display_no if display_no is not None else sec.get("id")
    anchor = f' id="sec-{display_no}"' if display_no is not None else ""
    return (
        f'<section class="page report-section"{anchor}>'
        f'{_header(report)}'
        '<div class="pbody">'
        f'<div class="sec-head"><span class="sec-num">{_esc(num)}</span>'
        f'<div class="sh-t"><h2>{_esc(_title_case(sec.get("title")))}</h2></div></div>'
        '<div class="sec-rule"></div>'
        f'{blocks}</div>{_footer()}</section>'
    )


# Plain-Finnish glossary, rendered as a static appendix page. Deterministic
# renderer content (not model output) so it costs nothing and never varies.
_GLOSSARY = [
    ("DCF eli diskontattu kassavirta",
     "Menetelmä, jossa yhtiön ennustetut tulevat kassavirrat muunnetaan "
     "nykyarvoon. Mitä kauempana tulevaisuudessa ja mitä epävarmempi "
     "kassavirta on, sitä vähemmän se painaa arvossa."),
    ("WACC eli pääoman tuottovaatimus",
     "Korko, jolla tulevat kassavirrat diskontataan nykyhetkeen. Kuvaa "
     "tuottoa, jonka sijoittaja vaatii yhtiön riskitasolla — korkeampi "
     "tuottovaatimus tarkoittaa matalampaa arvoa."),
    ("EVA eli lisäarvomenetelmä",
     "Arvottaa yhtiön sen mukaan, kuinka paljon tulos ylittää tai alittaa "
     "pääoman kustannuksen. Perustuu samaan ennusteeseen kuin DCF, joten "
     "menetelmät eivät ole toisistaan riippumattomia."),
    ("Yritysarvo (EV)",
     "Koko liiketoiminnan arvo ennen rahoitusrakennetta. Omistajien osuus "
     "saadaan, kun yritysarvosta vähennetään korolliset velat ja lisätään "
     "kassavarat."),
    ("Oman pääoman arvo eli omistaja-arvo",
     "Osakkeenomistajille kuuluva osuus yhtiön arvosta — luku, jota tämä "
     "raportti ensisijaisesti arvioi."),
    ("Perusskenaario (base case)",
     "Toteutuneisiin lukuihin ja toimitettuun ennusteeseen perustuva "
     "laskelma ilman optimistisia tai pessimistisiä lisäoletuksia."),
    ("Odotusarvo",
     "Skenaarioiden todennäköisyyksillä painotettu keskiarvo. "
     "Todennäköisyydet ovat muokattavia oletuksia, eivät ennuste."),
    ("Omistaja-arvon alaraja",
     "Osakeyhtiön omistajan vastuu on rajattu, joten omistaja-arvo ei voi "
     "olla alle 0 tEUR, vaikka laskelma antaisi negatiivisen luvun."),
    ("Terminaaliarvo",
     "Ennustejakson jälkeisten vuosien yhteenlaskettu arvo yhtenä lukuna. "
     "Muodostaa usein suuren osan DCF-arvosta."),
    ("Arvostuskertoimet ja verrokit",
     "Vertailukelpoisten yhtiöiden hinnoittelu (esim. EV/liikevaihto), jota "
     "käytetään ristiintarkistuksena omalle laskelmalle."),
    ("Käänteislaskelma",
     "Laskelma siitä, millaista tulevaa kassavirtaa esimerkiksi "
     "rahoituskierroksen valuaatio edellyttäisi ollakseen perusteltu."),
    ("Luottamustaso",
     "Raportin oma arvio siitä, kuinka vankalla pohjalla arvio on — "
     "määräytyy datan kattavuudesta ja menetelmien yhtenäisyydestä."),
]


def _glossary_page(report):
    items = "".join(
        f'<div style="break-inside:avoid"><h4 class="blk">{_esc(term)}</h4>'
        f'<p style="margin-top:2px">{_esc(text)}</p></div>'
        for term, text in ((_t(term), _t(text)) for term, text in _GLOSSARY))
    return (
        _tf('<section class="page" id="sec-glossary">{0}<div class="pbody"><div class="sec-head"><span class="sec-num" style="background:var(--green);color:#fff">·</span><div class="sh-t"><h2>Sanasto</h2><div class="sh-sub">Raportissa käytetyt keskeiset termit arkikielellä</div></div></div><div class="sec-rule"></div><div class="two-col" style="row-gap:10px">{1}</div></div>{2}</section>', f'{_header(report)}', f'{items}', f'{_footer()}')
    )


# Part structure (2026-08-11, Asiakastieto comparison): the flat 16-section
# list gets two part-divider pages so a reader always knows which part of the
# report they are in — background vs. the valuation itself. Appendix keeps
# its own existing divider.
_PART_TAUSTA_IDS = {"3", "4", "5", "6"}
_PART_VALUATION_IDS = {"8", "9", "10", "11", "12", "13", "14"}


_HIST_GRAY = "#B7C4BC"


def _hatch(pid, stripe):
    return (f'<defs><pattern id="{pid}" width="6" height="6" '
            f'patternUnits="userSpaceOnUse" patternTransform="rotate(45)">'
            f'<rect width="6" height="6" fill="#FFFFFF"/>'
            f'<rect width="2.6" height="6" fill="{stripe}"/></pattern></defs>')


def _eva_waterfall_html(report):
    """Section-10 figure: invested capital + discounted EVA (forecast years and
    terminal) = EVA enterprise value, bridged to equity; below it the per-year
    EVA with the actual years before the forecast. Every number comes from
    `_eva_waterfall` (valuation_equivalence.eva_waterfall_figures)."""
    f = (report or {}).get("_eva_waterfall") or {}
    if not f:
        return ""
    ev = f["invested_capital"] + f["explicit"] + f["terminal"]
    big = max(abs(ev), abs(f["equity"]), abs(f["invested_capital"]))
    div, unit, dec = _scale_from_teur(big) if big >= 1_000_000 else (1.0, current().unit, 0)

    def num(v, sign=False):
        s = _fmt(v / div, dec)
        return ("+" + s if sign and v >= 0 else s).replace("-", "−")

    yrs = f["years"]
    span = f"{yrs[0]}–{str(yrs[-1])[-2:]}" if len(yrs) > 1 else str(yrs[0])
    steps = [("start", _t('Sijoitettu|pääoma'), f["invested_capital"], C["green"]),
             ("delta", f"EVA {span}", f["explicit"], None),
             ("hatch", _t('Terminaali-EVA'), f["terminal"], None),
             ("total", _t('Yritysarvo|(EVA)'), ev, C["limeDeep"])]
    if f.get("debt") is not None:
        steps.append(("delta", _t('Korolliset|velat'), f["debt"], None))
    if f.get("cash") is not None:
        steps.append(("delta", _t('Kassa'), f["cash"], None))
    if f.get("other") is not None:
        steps.append(("delta", "Source bridge|adjustments" if f.get("bridge_aggregate") else _t('Muut|erät'), f["other"], None))
    steps.append(("total", _t('Oma|pääoma (EVA)'), f["equity"], C["green"]))

    # --- waterfall ---------------------------------------------------------
    W, H, pt, pb, pl, pr = 600, 262, 24, 40, 6, 6
    run, spans = 0.0, []
    for kind, _l, v, _c in steps:
        if kind in ("start", "total"):
            spans.append((0.0, v))
            run = v
        else:
            spans.append((run, run + v))
            run += v
    allv = [x for s in spans for x in s] + [0.0]
    lo, hi = min(allv), max(allv)
    y_top, y_bot = pt, H - pb - (18 if lo < 0 else 0)

    def y(v):
        return y_top + (y_bot - y_top) * (hi - v) / ((hi - lo) or 1)

    n = len(steps)
    gw = (W - pl - pr) / n
    bw = gw * 0.56
    g = [_hatch("evah", C["greenLine"]), _hatch("evahr", "#E3B9B7")]
    for i, ((kind, label, v, col), (a, b)) in enumerate(zip(steps, spans)):
        x = pl + gw * i + (gw - bw) / 2
        ya, yb = y(a), y(b)
        top, h = min(ya, yb), max(abs(yb - ya), 2.5)
        if kind == "hatch":
            fill = "url(#evah)" if v >= 0 else "url(#evahr)"
        elif kind == "delta":
            fill = C["lime"] if v >= 0 else C["red"]
        else:
            fill = col if v >= 0 else C["red"]
        rx = 2 if h > 4 else 0
        g.append(f'<rect x="{x:.1f}" y="{top:.1f}" width="{bw:.1f}" height="{h:.1f}" '
                 f'rx="{rx}" fill="{fill}"/>')
        if i + 1 < n and steps[i + 1][0] != "start":
            nx = pl + gw * (i + 1) + (gw - bw) / 2
            ly = y(b)
            if steps[i + 1][0] == "total" and abs(y(steps[i + 1][2]) - ly) > 1:
                ly = None
            if ly is not None:
                g.append(f'<line x1="{x + bw:.1f}" y1="{ly:.1f}" x2="{nx:.1f}" '
                         f'y2="{ly:.1f}" stroke="{C["gray"]}" stroke-width="0.8" '
                         f'stroke-dasharray="1.5 2.5"/>')
        is_delta = kind in ("delta", "hatch")
        neg_total = not is_delta and v < 0
        lab_y = max(ya, yb) + 14 if neg_total else top - 6
        colr = C["red"] if v < 0 else C["ink"]
        g.append(f'<text x="{x + bw / 2:.1f}" y="{lab_y:.1f}" text-anchor="middle" '
                 f'font-size="11" font-weight="700" font-family="{HEAD}" '
                 f'fill="{colr}">{_esc(num(v, sign=is_delta))}</text>')
        for k, line in enumerate(label.split("|")):
            g.append(f'<text x="{pl + gw * i + gw / 2:.1f}" y="{H - pb + 15 + k * 11}" '
                     f'text-anchor="middle" font-size="9" fill="{C["gray"]}">'
                     f'{_esc(line)}</text>')
    g.append(f'<line x1="{pl}" y1="{y(0):.1f}" x2="{W - pr}" y2="{y(0):.1f}" '
             f'stroke="{C["lineStrong"]}" stroke-width="1"/>')
    top_svg = _svg(W, H, "".join(g))

    # --- per-year EVA ------------------------------------------------------
    hy, hv = f.get("hist_years") or [], f.get("hist_eva") or []
    labels = [str(v) for v in hy] + [str(v) for v in yrs] + [_t("Jatkuva")]
    vals = list(hv) + list(f["discounted_eva"]) + [f["terminal"]]
    nh, m = len(hv), len(vals)
    W2, H2, pt2, pb2 = 600, 150, 22, 20
    lo2, hi2 = min(vals + [0.0]), max(vals + [0.0])

    y2_bot = H2 - pb2 - (13 if lo2 < 0 else 0)

    def y2(v):
        return pt2 + (y2_bot - pt2) * (hi2 - v) / ((hi2 - lo2) or 1)

    gw2 = (W2 - pl - pr) / m
    bw2 = gw2 * (0.58 if m <= 12 else 0.62)
    show = {nh, m - 2, m - 1}
    if nh:
        hi_i = max(range(nh), key=lambda i: hv[i])
        show.add(hi_i)
        lo_i = min(range(nh), key=lambda i: hv[i])
        if hv[lo_i] < 0:
            show.add(lo_i)
    step = 1 if m <= 22 else 2
    g2 = [_hatch("evah2", C["greenLine"]), _hatch("evahr2", "#E3B9B7")]
    for i, (lab, v) in enumerate(zip(labels, vals)):
        x = pl + gw2 * i + (gw2 - bw2) / 2
        a, b = y2(0), y2(v)
        top, h = min(a, b), max(abs(b - a), 1.5)
        if i == m - 1:
            fill = "url(#evah2)" if v >= 0 else "url(#evahr2)"
        elif v < 0:
            fill = C["red"]
        else:
            fill = _HIST_GRAY if i < nh else C["lime"]
        g2.append(f'<rect x="{x:.1f}" y="{top:.1f}" width="{bw2:.1f}" '
                  f'height="{h:.1f}" rx="{1.5 if h > 3 else 0}" fill="{fill}"/>')
        if i in show:
            ly = top + h + 11 if v < 0 else top - 4
            g2.append(f'<text x="{x + bw2 / 2:.1f}" y="{ly:.1f}" text-anchor="middle" '
                      f'font-size="9.5" font-weight="700" font-family="{HEAD}" '
                      f'fill="{C["red"] if v < 0 else C["ink"]}">{_esc(num(v))}</text>')
        if i == m - 1 or i >= nh and (i - nh) % step == 0 or i < nh and (nh - i) % step == 0 \
                or step == 1:
            g2.append(f'<text x="{x + bw2 / 2:.1f}" y="{H2 - 5}" text-anchor="middle" '
                      f'font-size="8.5" fill="{C["gray"]}">{_esc(lab)}</text>')
    g2.append(f'<line x1="{pl}" y1="{y2(0):.1f}" x2="{W2 - pr}" y2="{y2(0):.1f}" '
              f'stroke="{C["lineStrong"]}" stroke-width="1"/>')
    if nh:
        dx = pl + gw2 * nh
        g2.append(f'<line x1="{dx:.1f}" y1="{pt2 - 12}" x2="{dx:.1f}" y2="{H2 - pb2:.1f}" '
                  f'stroke="{C["gray"]}" stroke-width="0.8" stroke-dasharray="1.5 2.5"/>')
        g2.append(f'<text x="{dx - 5:.1f}" y="{pt2 - 13}" text-anchor="end" '
                  f'font-size="8.5" fill="{C["gray"]}">{_t("toteutunut")}</text>')
        g2.append(_tf('<text x="{0}" y="{1}" font-size="8.5" fill="{2}">ennuste</text>', f'{dx + 5:.1f}', f'{pt2 - 13}', f"{C['gray']}"))
    bot_svg = _svg(W2, H2, "".join(g2))

    meta = (report or {}).get("meta") or {}
    tag = [str(meta.get("company_name") or "").upper()]
    if f.get("wacc_pct") is not None:
        rates = f.get("wacc_pct_by_year") or []
        if foreign() and current().country != "FI":
            tag.append(_tx("Annual WACC {0}–{1} %").format(_fmt(min(rates), 2), _fmt(max(rates), 2)) if rates else _tx("Initial WACC {0} %").format(_fmt(f['wacc_pct'], 2)))
        else:
            tag.append(f"WACC {_fmt(f['wacc_pct'], 1)} %")
    tag.append(unit.upper())
    tag = " · ".join(t for t in tag if t)
    total = f["explicit"] + f["terminal"]
    summa = f"{_t('summa')} {num(total)} {unit}"
    if total and f["terminal"] * total > 0:
        summa += (f"{_t(', josta terminaali')} {num(f['terminal'])} "
                  f"({_fmt(f['terminal'] / total * 100)} %)")
    bridge = _sum_nums_r([f.get("debt"), f.get("cash"), f.get("other")])
    intro = (_t('Sijoitettuun pääomaan lisätään ennustejakson ja terminaalin diskontattu lisäarvo (EVA). ') + (_t('Nettokassa') if bridge >= 0 else _t("Nettovelka"))
             + _t(' siltaa yritysarvon oman pääoman arvoon.'))
    if foreign() and current().country != "FI":
        intro = _tx("Invested capital plus discounted source EVA produces enterprise value. Signed financing and other source adjustments bridge enterprise value to equity value.")
    note = _t('EVA = NOPLAT − WACC × sijoitettu pääoma.')
    if nh:
        note += _t(' Toteutuneet vuodet nimellisinä, ennustevuodet diskontattuina.')
    dcf = f.get("dcf_equity")
    if dcf is not None:
        if current().country != "FI":
            note += _tf(' Lähteen EVA {0} {2}; raportin DCF {1} {2}. Erilliset lähdemallien arvot; vastaavuutta ei ole vahvistettu.', num(f["equity"]), num(dcf), unit)
        elif abs(f["equity"] - dcf) > max(1.0, 0.01 * abs(dcf)):
            note += (_tf(' Raportin arvo (DCF) {0} {1}; ero EVA-menetelmään selitetään tekstissä.', f'{num(dcf)}', f'{unit}'))
        else:
            note += _t(' EVA-menetelmän arvo vastaa raportin DCF-arvoa.')
    head = f'font-family:{HEAD};font-weight:700;color:{C["green"]}'
    small = f'font-size:7.5pt;color:{C["gray"]}'
    return (
        _tf('<div class="chart-host" style="break-inside:avoid;margin:4mm 0 5mm"><div style="display:flex;justify-content:space-between;align-items:baseline;border-bottom:1.5px solid {0};padding-bottom:1.5mm"><span style="{1};font-size:11pt">Arvon muodostuminen EVA-menetelmällä</span><span style="{2};letter-spacing:.04em">{3}</span></div><p style="{4};font-size:8pt;margin:2.5mm 0 1mm;max-width:62%">{5}</p>{6}<div style="display:flex;justify-content:space-between;align-items:baseline;border-top:1px solid {7};padding-top:3mm;margin-top:2mm"><span style="{8};font-size:9.5pt">Diskontattu EVA vuosittain</span><span style="{9}">{10}</span></div>{11}<p style="{12};font-size:7pt;margin-top:3mm">{13}</p></div>', f"{C['green']}", f'{head}', f'{small}', f'{_esc(tag)}', f'{small}', f'{_esc(intro)}', f'{top_svg}', f"{C['line']}", f'{head}', f'{small}', f'{_esc(summa)}', f'{bot_svg}', f'{small}', f'{_esc(note)}')
    )


def _sum_nums_r(xs):
    return sum(x for x in xs if isinstance(x, (int, float)))


def _value_flow_html(report, derived):
    """Plain-language diagram of how the value is formed, with this run's own
    figures under each step. All numbers are deterministic reuses of data
    computed elsewhere (the DCF bridge behind `_waterfall_steps`, the cover's
    scenario weights) — never re-derived here, so they can't drift apart."""
    report = report or {}
    derived = derived or {}
    scale = _report_scale(report, derived)
    vf = report.get("_value_flow") or {}

    scen = _scenario_values(report)
    scen_num = None
    if scen and len(scen) == 3 and all(s.get("prob") is not None for s in scen):
        def _order(s):
            n = s["name"].lower()
            if "pessimis" in n:
                return 0
            if "optimis" in n:
                return 2
            return 1
        ordered = sorted(scen, key=_order)
        scen_num = " / ".join(f"{_fmt(s['prob'], 0)} %" for s in ordered)

    hv = (report.get("cover") or {}).get("headline_value")
    exp_num = _scaled_cover_str(hv, scale) if hv not in (None, "") else None

    delta = vf.get("bridge_delta_teur")
    delta_num = None
    if delta is not None:
        div, unit_lab, dec = scale
        delta_num = f"{'+' if delta >= 0 else '−'} {_fmt(abs(delta) / div, dec)} {unit_lab}"

    wacc_num = f"{_fmt(vf['wacc_pct'], 1)} %" if vf.get("wacc_pct") is not None else None
    if foreign():
        rates = vf.get("wacc_pct_by_year") or []
        if rates and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in rates):
            wacc_num = _tx("{0}–{1} % (annual)").format(_fmt(min(rates), 2), _fmt(max(rates), 2))
    ev_num = _fmt_scaled(vf.get("ev_teur"), scale) if vf.get("ev_teur") is not None else None
    equity_num = (_fmt_scaled(vf.get("equity_teur"), scale)
                  if vf.get("equity_teur") is not None else None)

    steps = [
        (_t('Ennustetut kassavirrat'), _t('yhtiön toteutuneista luvuista ja ennusteesta'),
         vf.get("forecast_years")),
        (_t("Diskonttaus nykyhetkeen"), _t('tuottovaatimuksella (WACC)'), wacc_num),
        (_t('Yritysarvo'), _t('koko liiketoiminnan arvo'), ev_num),
        (_t('− velat + kassa'), _t("rahoitusrakenteen vaikutus"), delta_num),
        (_t('Oman pääoman arvo'), _t("omistajien osuus"), equity_num),
        (_t('Skenaariopainotus'), _t('kolme skenaariota todennäköisyyksin'), scen_num),
        (_t('Odotusarvo'), _t('kannen ja tiivistelmän johtava luku'), exp_num),
    ]
    if foreign():
        if _canonical_ctx.get().get("expected_value") is None:
            steps = steps[:5]
        components = vf.get("bridge_components_teur") or {}
        if components:
            debt_cash = sum(components.get(k, 0) for k in ("interest_bearing_debt", "cash"))
            bridge_steps = [(_tx("− Debt + cash"), _tx("Signed source adjustments"), _fmt_scaled(debt_cash, scale))]
            for key, label in (("prev_year_dividends", "Dividend adjustment"),
                               ("associated_market_value", "Associated companies adjustment"),
                               ("minority_market_value", "Minority interests adjustment")):
                if components.get(key):
                    bridge_steps.append((_tx(label), _tx("Signed source adjustment"), _fmt_scaled(components[key], scale)))
            steps[3:4] = bridge_steps
        else:
            steps[3] = (_tx("Equity bridge adjustment"), _tx("May include dividends and other adjustments"), delta_num)
    box = ('<div style="background:#fff;border:1px solid #D8DED8;padding:8px 10px;'
           'border-radius:2px;break-inside:avoid">'
           '<div style="font-weight:700;font-size:9pt">{t}</div>'
           '<div class="muted" style="font-size:7.5pt">{s}</div>{n}</div>')
    num_html = ('<div style="font-family:var(--head);font-variant-numeric:tabular-nums;'
                'font-weight:700;font-size:10pt;color:#1B6B3F;margin-top:3px">{n}</div>')
    arrow = ('<div style="text-align:center;color:var(--lime-deep);'
             'font-size:10pt;line-height:1;margin:2px 0">↓</div>')
    inner = arrow.join(
        box.format(t=_esc(t), s=_esc(s), n=(num_html.format(n=_esc(n)) if n else ""))
        for t, s, n in steps)
    return (
        _tf('<div><div class="section-lab" style="margin-bottom:4mm">Miten arvo muodostuu — laskennan periaate</div>{0}<p class="muted" style="font-size:7.5pt;margin-top:4mm">Kaavio kuvaa pääperiaatteen ja tämän yhtiön luvut. Käytetyt menetelmät, niiden painot ja perustelut esitetään seuraavissa osioissa; termit selitetään sanasto-liitteessä.</p></div>', f'{inner}')
    )


def _part_divider(report, title, desc, listing, extra=""):
    rows = "".join(
        f'<a class="toc-row" href="#sec-{n}"><span class="tn">{n}</span>'
        f'<span class="tt">{_esc(_title_case(t))}</span></a>'
        for n, t in listing)
    toc = f'<div class="toc">{rows}</div>'
    # With extra content (the value-flow diagram), section list and diagram
    # sit side by side so the divider never overflows its single page.
    lower = (f'<div class="two-col" style="max-width:170mm;margin:10mm auto 0;'
             f'grid-template-columns:1.1fr 0.9fr;gap:24px">'
             f'<div>{toc}</div>{extra}</div>'
             if extra else
             f'<div style="max-width:120mm;margin:8mm auto 0">{toc}</div>')
    return (
        '<section class="page part-divider">'
        f'{_header(report)}'
        '<div class="pbody">'
        '<div style="max-width:120mm;margin:14mm auto 0;text-align:center">'
        '<div style="font-size:8pt;text-transform:uppercase;letter-spacing:.14em;'
        'color:var(--lime-deep);font-weight:700;margin-bottom:8px">' + _t("Osa") + '</div>'
        f'<h2 style="font-size:22pt;margin-bottom:10px">{_esc(title)}</h2>'
        f'<p class="muted">{_esc(desc)}</p></div>'
        f'{lower}'
        f'</div>{_footer()}</section>'
    )


def _appendix_divider(report):
    return (
        _tf('<section class="page appendix-divider">{0}<div class="pbody" style="display:flex;align-items:center;justify-content:center;flex:1 1 auto"><div style="max-width:110mm;text-align:center"><div style="font-size:8pt;text-transform:uppercase;letter-spacing:.14em;color:var(--lime-deep);font-weight:700;margin-bottom:8px">Liite</div><h2 style="font-size:22pt;margin-bottom:10px">Liitteet</h2><p class="muted">Ennusteen täydet vuositason luvut, lähderekisteri ja metodologiakuvaus. Tukiaineistoa raportin pääsisällölle, ei sen osa.</p></div></div>{1}</section>', f'{_header(report)}', f'{_footer()}')
    )


# --------------------------------------------------------------------------- #
# cover guard + assembly
# --------------------------------------------------------------------------- #
# Mandatory legal disclaimer (master spec §16, exact text). Guaranteed into the
# PDF even if the stage-6 model drops section 16 — selling an automated valuation
# with no "ei sijoitusneuvontaa" notice is real legal exposure.
def _disclaimer_text(legal="Valuatum Oy"):
    return (
        _tf('Tämä raportti on tuotettu automaattisesti yleiseen tietoon perustuvana analyysinä. Se ei ole sijoitusneuvontaa, tilintarkastusta, käyvän arvon lausunto (fairness opinion) eikä sellaisenaan sovellu vero- tai oikeusriitojen perusteeksi ilman asiantuntijan erillistä arviota. {0} ei vastaa raportin perusteella tehdyistä päätöksistä.', f'{legal}')
    )


def _disclaimer_section(legal="Valuatum Oy"):
    return {"id": "16", "title": _t('Vastuuvapaus'), "blocks": [
        {"type": "paragraph", "text": _disclaimer_text(legal)}]}


def _ensure_disclaimer(sections, legal="Valuatum Oy"):
    """Guarantee a section 16 carrying the legal disclaimer text."""
    out = list(sections)
    s16 = next((s for s in out if str(s.get("id")) == "16"), None)
    if s16 is None:
        out.append(_disclaimer_section(legal))
    elif foreign():
        if rules()["advice"] not in str(s16).lower():
            out[out.index(s16)] = {**s16, "blocks": list(s16.get("blocks") or [])
                                  + _disclaimer_section(legal)["blocks"]}
    elif "sijoitusneuvo" not in str(s16).lower():
        out[out.index(s16)] = _disclaimer_section(legal)
    return out


def _cover_guard(report, derived):
    cover = report.get("cover") or {}
    text = _norm_ws(_strip_tags(_cover(report, derived)))
    scale = _report_scale(report, derived)
    missing = []
    label = "headline_value" if "headline_value" in cover else "base_case_value"
    val = cover.get(label)
    if val is None or str(val).strip() == "":
        missing.append(f"{label} puuttuu/tyhjä")
    # a figure is intact if its raw OR its report-unit-scaled form rendered
    elif (_norm_ws(_short(val)) not in text
          and _norm_ws(_scaled_cover_str(val, scale)) not in text):
        missing.append(f"{label}={val!r}")
    if missing:
        raise CoverGuardError("Kannen pääluku ei renderöitynyt ehjänä: "
                              + "; ".join(missing) + " — kansiteksti: " + text[:300])


def _css_str(v):
    """Sanitise a value for use inside a CSS `content:"..."` string."""
    return (str(v or "").replace("\\", "").replace('"', "'")
            .replace("<", "").replace(">", ""))


def _page_css(report):
    meta = report.get("meta") or {}
    name, legal = _brand(report)
    bits = [meta.get("company_name"), meta.get("business_id") or meta.get("y_tunnus"), meta.get("report_date")]
    head_right = _css_str(" · ".join(str(x) for x in bits if x))
    head_left = _css_str(_tf('{0} · AI-Arvonmääritysraportti', f'{name}'))
    foot_left = _css_str(legal)
    # Running header/footer + page numbers live in @page margin boxes so they
    # repeat on EVERY page — including section continuations — which the baked-in
    # HTML header could not do. Suppressed on the full-bleed cover.
    return f"""
@page {{ size: A4; margin: 15mm 15mm 15mm;
  @top-left {{ content: "{head_left}"; font-family: {SANS};
    font-size: 7.4pt; color: {C['gray']}; }}
  @top-right {{ content: "{head_right}"; font-family: {SANS}; font-size: 7.4pt; color: {C['gray']}; }}
  @bottom-left {{ content: "{foot_left}"; font-family: {SANS}; font-size: 7.2pt; color: {C['gray']}; }}
  @bottom-right {{ content: counter(page); font-family: {SANS}; font-size: 8pt; color: {C['gray']}; }}
}}
@page cover {{ margin: 0;
  @top-left {{ content: none; }} @top-right {{ content: none; }}
  @bottom-left {{ content: none; }} @bottom-right {{ content: none; }}
}}
"""


def _collect_source_urls(report):
    """Walk every string in the report (table rows, key_value items, source
    registers...) and index each bare URL by domain, so prose citations that
    only name the domain can be linked back to the full URL found elsewhere."""
    domain_map = {}

    def walk(x):
        if isinstance(x, dict):
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
        elif isinstance(x, str):
            m = _URL_CELL_RE.match(x.strip())
            if m:
                domain_map.setdefault(m.group(1).lower(), x.strip())

    walk(report.get("sections"))
    return domain_map


# Matches a Finnish "osio"-stem cross-reference + a section number, capturing the
# prefix/whitespace so only the number is rewritten and case is preserved:
# "osiossa 9" / "osion 10" / "Osio 17".
_SECTION_REF_RE = re.compile(r"\b(osio\w*|section)(\s+)(\d{1,2})\b", re.IGNORECASE)
_EN_SECTION_REF_RE = re.compile(r"\b(section(?:s)?)(\s+)(\d{1,2}\b(?:\s*(?:,\s*(?:and\s+)?|and\s+|/\s*|&\s*)\d{1,2}\b)*)", re.IGNORECASE)


def _foreign_section_ref_re():
    """"see section 4 and 9" in the report language (English, Danish, Swedish)."""
    words = rules()
    if words is LOCALES["en"]:
        return _EN_SECTION_REF_RE
    conj = words["and"]
    return re.compile(rf"\b({words['section']})(\s+)(\d{{1,2}}\b(?:\s*(?:,\s*(?:{conj}\s+)?|{conj}\s+|/\s*|&\s*)\d{{1,2}}\b)*)",
                      re.IGNORECASE)


def _money_unit_alternatives():
    """Regex alternatives for the report currency at thousand, million and billion scale."""
    currency = re.escape(current().currency)
    words = rules() or LOCALES["en"]
    m, bn = re.escape(words["m"]), re.escape(words["bn"])
    return rf"t{currency}|M\s*{currency}|bn\s*{currency}|{m}\s*{currency}|{bn}\s*{currency}"


def _resolve_section_refs(sections):
    """Rewrite hard "osio N" cross-references in prose from the prompt's internal
    section-id space to the sequential display numbers the reader actually sees,
    AND wrap the corrected reference in a marker (\\x00N\\x00text\\x00) that
    _inline() later turns into a clickable `#sec-N` deep link — so a reader who
    hits a restated figure ("...256 tEUR, ks. osio 8...") can jump straight back
    to where it was first derived instead of hunting for the section by number.
    SECTION_ORDER skips id 7 and keeps 17, so every id >= 8 renders one lower —
    the LLM (which numbers by internal id) otherwise cites "osio 9" for the DCF
    section that prints as 8. One registry, resolved deterministically.

    # ponytail: single-reference only; a compound "osio 4 ja 11" fixes just the
    # first number. Under-fixing is safe (the stray number was already wrong);
    # over-matching a bare trailing number would risk corrupting a real figure.
    """
    display_by_id = {str(s.get("id")): i for i, s in enumerate(sections, start=1)
                     if isinstance(s, dict) and s.get("id") is not None}
    if foreign() and "8" in display_by_id:
        display_by_id.setdefault("7", display_by_id["8"])

    def _repl(m):
        disp = display_by_id.get(m.group(3))
        if disp is None:
            return m.group(0)
        text = f"{m.group(1)}{m.group(2)}{disp}"
        return f"\x00{disp}\x00{text}\x00"

    def _english_repl(m):
        first = True

        def number_ref(n):
            nonlocal first
            prefix = m.group(1) + m.group(2) if first else ""
            first = False
            disp = display_by_id.get(n.group(0))
            return prefix + n.group(0) if disp is None else f"\x00{disp}\x00{prefix}{disp}\x00"

        return re.sub(r"\d{1,2}", number_ref, m.group(3))

    pattern, replace = (_foreign_section_ref_re(), _english_repl) if foreign() else (_SECTION_REF_RE, _repl)

    def resolve_text(text):
        parts, start = [], 0
        for marked in _SECREF_MARKER_RE.finditer(text):
            parts.append(pattern.sub(replace, text[start:marked.start()]))
            parts.append(marked.group(0))
            start = marked.end()
        parts.append(pattern.sub(replace, text[start:]))
        return "".join(parts)

    def resolve_values(value):
        if isinstance(value, str):
            return resolve_text(value)
        if isinstance(value, list):
            return [resolve_values(v) for v in value]
        if isinstance(value, dict):
            return {k: resolve_values(v) for k, v in value.items()}
        return value

    for sec in sections:
        if not isinstance(sec, dict):
            continue
        for b in sec.get("blocks") or []:
            if isinstance(b, dict) and isinstance(b.get("text"), str):
                b["text"] = resolve_text(b["text"])
            if foreign() and isinstance(b, dict):
                for field in ("paragraphs", "items", "rows"):
                    if field in b:
                        b[field] = resolve_values(b[field])
    return sections


@localized_input()
def render_html(report):
    tokens = [(var, var.set(var.get())) for var in
              (_source_domain_map, _report_scale_ctx, _canonical_ctx)]
    try:
        return _render_html(report)
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


def _render_html(report):
    if not isinstance(report, dict):
        raise ValueError("report ei ole objekti")
    validate_report_units(report)
    from .valuation_equivalence import omit_foreign_tax_comparator
    omit_foreign_tax_comparator(report)
    _source_domain_map.set(_collect_source_urls(report))
    derived = _derive(report)
    _report_scale_ctx.set(_report_scale(report, derived))
    canonical = _canonical_figures(report, derived)
    _canonical_ctx.set(canonical)
    _fix_restated_figures(report, canonical)
    _strip_section1_data_quality(report)
    try:
        _cover_guard(report, derived)
    except CoverGuardError:
        pass  # non-fatal: render with whatever the cover carries, never 500
    sections = _resolve_section_refs(
        _ensure_disclaimer(_ordered_sections(report), _brand(report)[1]))
    # Snapshot page intentionally omitted (design contract — section 1 TIIVISTELMÄ
    # carries the key figures; its derived visuals now live in section 8).
    # Insert one "Liitteet" divider right before the first appendix section
    # (source register / methodology / full forecast detail) so the main body
    # stays a coherent read and the appendix is clearly marked as such.
    # Page order: cover → section 1 (summary) → ToC → part divider "Tausta"
    # → background sections → part divider "Arvonmääritys" (with the static
    # value-flow diagram) → valuation sections → appendix divider → appendix
    # → glossary. The buyer sees the valuation and its grounds before any
    # navigation page (2026-08-11 restructure).
    display = {i: s for i, s in enumerate(sections, start=1)}
    listing_of = lambda ids: [(i, s.get("title") or "")
                              for i, s in display.items()
                              if str(s.get("id")) in ids]
    section_html_parts = []
    appendix_shown = tausta_shown = valuation_shown = False
    toc_at = 0
    for i, s in enumerate(sections, start=1):
        sid = str(s.get("id"))
        if not tausta_shown and sid in _PART_TAUSTA_IDS:
            section_html_parts.append(_part_divider(
                report, _t('Tausta ja liiketoiminta'),
                _t('Mitä yhtiö tekee, miten se on kehittynyt ja mitä ennuste olettaa — pohja, jolle arvonmääritys rakentuu.'),
                listing_of(_PART_TAUSTA_IDS)))
            tausta_shown = True
        if not valuation_shown and sid in _PART_VALUATION_IDS:
            section_html_parts.append(_part_divider(
                report, _t('Arvonmääritys'),
                _t('Menetelmät, laskelmat, herkkyydet ja riskit — miten arvio muodostuu ja mikä sitä liikuttaisi.'),
                listing_of(_PART_VALUATION_IDS),
                extra=_value_flow_html(report, derived)))
            valuation_shown = True
        if not appendix_shown and sid in APPENDIX_SECTION_IDS:
            section_html_parts.append(_appendix_divider(report))
            appendix_shown = True
        section_html_parts.append(_section(report, s, derived, display_no=i))
        if i == 1:
            toc_at = len(section_html_parts)
    section_html_parts.append(_glossary_page(report))
    section_html_parts.insert(toc_at, _toc(report, sections))
    body = _cover(report, derived) + "".join(section_html_parts)
    meta = report.get("meta") or {}
    title = _esc(meta.get("company_name") or _t('AI-Arvonmääritysraportti'))
    # 2026-07 brand refresh: display face is Georgia; Gelasio (metric-compatible)
    # covers the PDF container where Georgia isn't installed. Body text is the
    # system sans stack — no webfont needed.
    font_block = ('<style>@import url("https://fonts.googleapis.com/css2?'
                  'family=Gelasio:wght@400;500;700;800&display=swap");</style>')
    return (f'<!doctype html><html lang="{current().language}"><head><meta charset="utf-8">'
            f"<title>{title}</title>{font_block}"
            f"<style>{_STATIC_CSS}{_page_css(report)}</style></head>"
            f"<body>{body}</body></html>")


def render_pdf(report, out_path):
    chrome = find_chrome()
    if not chrome:
        raise RuntimeError(_t('Chrome/Chromium ei löytynyt — PDF-vienti ei käytettävissä.'))
    html_str = render_html(report)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    if os.path.exists(out_path):
        os.unlink(out_path)
    with tempfile.NamedTemporaryFile("w", suffix=".html", delete=False,
                                     encoding="utf-8", dir=os.path.dirname(out_path)) as f:
        f.write(html_str)
        html_path = f.name
    try:
        # See Dockerfile: this runs Google Chrome, not Debian's `chromium`
        # package — the latter hard-crashed (SIGTRAP) on every single
        # --print-to-pdf call in this container. The noisy "Failed to
        # connect to the bus" dbus errors in the logs are unrelated — they
        # show up on successful runs too.
        cmd = [chrome, "--headless=new", f"--print-to-pdf={out_path}",
               "--no-pdf-header-footer", "--virtual-time-budget=12000",
               "--no-sandbox", "--disable-dev-shm-usage", f"file://{html_path}"]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if proc.returncode != 0 or not os.path.exists(out_path):
            raise RuntimeError(
                f"PDF-renderöinti epäonnistui (exit {proc.returncode}):\n"
                + (proc.stderr or "")[:2000]
            )
    finally:
        try:
            os.unlink(html_path)
        except OSError:
            pass
    return out_path


_STATIC_CSS = """
:root{
  --bg:#FFFFFF; --ink:#1A1D1A; --lime:#4F7A6A; --lime-deep:#33604F;
  --green:#12352B; --green-soft:#E8EEEA; --green-line:#C3D2C9; --red:#C0504D;
  --red-soft:#F6E7E6; --gray:#6B7280; --gray-soft:#F2F3F1; --line:#E1E4DE;
  --line-strong:#CBD0C9; --paper:#EDEFEA;
  --sans:-apple-system, "Segoe UI", Roboto, "Helvetica Neue", system-ui, sans-serif;
  --head:Georgia, Gelasio, "Times New Roman", serif;
}
*{ box-sizing:border-box; }
html,body{ margin:0; padding:0; }
body{ background:#fff; color:var(--ink); font-family:var(--sans); font-size:10pt; line-height:1.52; }
/* Prose fills the same measure as the tables and charts beside it. A 72ch cap
   left every paragraph 44 mm short of the table edge, which read as the text
   being pushed to the left of the page (2026-08-11). Cover and note text keep
   their own narrower measures. */
p{ max-width:none; }
.page{ position:relative; padding:0; display:flex; flex-direction:column; }
@media print{ .page{ min-height:255mm; page-break-after:always; } }
@media screen{ .page{ padding-bottom:14mm; } }
.report-section, .page{ page-break-inside:auto; }
.pbody{ flex:1 1 auto; padding-top:9px; }
/* A section that fills its page exactly must not push its last margin onto a
   new page: that empty overflow plus page-break-after printed a blank page
   (Heeros summary, 2026-09-18). */
.pbody > :last-child, .pbody > :last-child > :last-child,
.pbody > :last-child > :last-child > :last-child{ margin-bottom:0 !important; padding-bottom:0 !important; }
.phead{ display:flex; justify-content:space-between; align-items:center; font-size:8pt; color:var(--gray);
  padding-bottom:8px; border-bottom:1px solid var(--line); font-variant-numeric:tabular-nums lining-nums; }
.brandmark{ display:flex; align-items:center; gap:6px; font-weight:700; color:var(--green); letter-spacing:.04em; font-family:var(--head); }
.brandmark i{ width:9px; height:9px; background:var(--lime); display:inline-block; }
.pfoot{ display:flex; justify-content:space-between; align-items:center; font-size:7.6pt; color:var(--gray);
  padding-top:7px; border-top:1px solid var(--line); margin-top:10px; }
h1,h2,h3,h4{ font-family:var(--head); color:var(--green); margin:0; line-height:1.12; }
p{ margin:0 0 7px; }
strong{ font-weight:700; color:var(--ink); }
.muted{ color:var(--gray); } .neg{ color:var(--red); font-weight:600; } .pos{ color:var(--lime-deep); font-weight:600; }
.sec-head{ display:flex; align-items:flex-start; gap:11px; margin:0 0 11px; }
.sec-num{ font-family:var(--head); font-weight:700; font-size:11pt; color:#fff; background:var(--lime);
  width:26px; height:26px; flex:0 0 26px; display:flex; align-items:center; justify-content:center; }
.sec-head .sh-t{ flex:1 1 auto; }
.sec-head h2{ font-size:17pt; font-weight:700; letter-spacing:-.01em; }
.sec-head .sh-sub{ font-size:8pt; color:var(--gray); margin-top:3px; letter-spacing:.06em; text-transform:uppercase; font-weight:700; }
.sec-rule{ height:2px; background:var(--green); margin:0 0 13px; }
h3.blk{ font-size:10.5pt; font-weight:700; color:var(--green); margin:14px 0 6px; }
h4.blk{ font-size:8pt; font-weight:700; color:var(--gray); text-transform:uppercase; letter-spacing:.08em; margin:13px 0 6px; }
.mgrid{ display:grid; gap:8px; }
.mcard{ border:1px solid var(--line-strong); border-top:3px solid var(--green); padding:9px 11px; min-height:22mm; }
.mcard.accent{ border-top-color:var(--lime); }
.mcard .mval{ font-family:var(--head); font-weight:700; font-size:13pt; color:var(--green); line-height:1.08;
  font-variant-numeric:tabular-nums lining-nums; letter-spacing:0; overflow-wrap:break-word; }
.mcard .mval.long{ font-family:var(--sans); font-size:9.4pt; line-height:1.22; font-weight:700; color:var(--green); }
.mcard .mlabel{ font-size:7.8pt; color:var(--gray); margin-top:5px; line-height:1.25; }
.rangebar{ width:100%; }
.rb-caption{ display:flex; justify-content:space-between; font-size:7.6pt; color:var(--gray); margin-bottom:6px;
  font-weight:700; letter-spacing:.04em; text-transform:uppercase; }
.rb-track{ position:relative; height:50px; margin:20px 8px 30px; }
.rb-line{ position:absolute; top:24px; left:0; right:0; height:3px; background:var(--green-line); }
.rb-band{ position:absolute; top:23px; height:5px; background:var(--lime); opacity:.5; }
.rb-tick{ position:absolute; top:14px; width:1.5px; height:23px; background:var(--green); transform:translateX(-50%); }
.rb-tick.mid{ width:3px; height:34px; top:8px; }
.rb-tick.end{ background:var(--gray); }
.rb-lab{ position:absolute; top:40px; transform:translateX(-50%); font-size:8pt; font-weight:600; color:var(--gray);
  white-space:nowrap; font-variant-numeric:tabular-nums lining-nums; }
.rb-lab.mid{ top:-20px; font-family:var(--head); font-size:12pt; font-weight:700; color:var(--green); }
.rb-lab .lu{ font-size:7pt; color:var(--gray); font-weight:600; }
.cv-conf{ margin-top:14px; }
.conf{ display:inline-flex; border:1px solid var(--line-strong); }
.conf span{ font-size:8pt; font-weight:600; padding:4px 13px; color:var(--gray); border-right:1px solid var(--line-strong); }
.conf span:last-child{ border-right:none; }
.conf-note{ font-size:7.6pt; color:var(--gray); margin-top:6px; max-width:150mm; }
.callout{ padding:11px 14px; margin:12px 0; background:#fff; page-break-inside:avoid; }
.callout .co-t{ font-family:var(--head); font-weight:700; font-size:9.5pt; margin-bottom:5px; display:flex; align-items:center; gap:7px; }
.callout .co-badge{ width:9px; height:9px; display:inline-block; }
.callout .co-list{ margin:4px 0 0; padding-left:18px; } .callout .co-list li{ margin:2px 0; }
.callout.kill{ border-left:4px solid var(--red); background:var(--red-soft); }
.callout.kill .co-t, .callout.kill .co-badge{ color:var(--red); background:initial; } .callout.kill .co-badge{ background:var(--red); }
.callout.reality{ border:2px solid var(--green); background:var(--green-soft); }
.callout.reality .co-t{ color:var(--green); } .callout.reality .co-badge{ background:var(--green); }
.callout.neutral{ border:1px solid var(--line-strong); border-left:4px solid var(--gray); background:var(--gray-soft); }
.callout.neutral .co-badge{ background:var(--gray); }
table.tbl{ width:100%; border-collapse:collapse; font-size:8.4pt; margin:6px 0 10px; }
table.tbl th, table.tbl td{ padding:4.5px 7px; text-align:right; border-bottom:1px solid var(--line);
  font-variant-numeric:tabular-nums lining-nums; overflow-wrap:break-word; }
table.tbl td:first-child{ max-width:80mm; }
table.tbl.wide{ table-layout:fixed; font-size:7.1pt; line-height:1.15; }
table.tbl.wide th, table.tbl.wide td{ padding:3px 4px; }
table.tbl.wide th:first-child, table.tbl.wide td:first-child{ width:38mm; max-width:38mm; white-space:normal; }
table.tbl.wide th:not(:first-child), table.tbl.wide td:not(:first-child){
  white-space:nowrap; overflow-wrap:normal; word-break:normal;
}
table.tbl thead th{ color:var(--green); font-weight:700; border-bottom:1.5px solid var(--green);
  font-family:var(--head); font-size:7.8pt; text-align:right; }
table.tbl.wide thead th{ font-size:6.8pt; }
/* Long column titles in a wide table (fixed layout) must wrap, not run past
   their cell and collide with the next header ("Oma pääoma ilman pääomalainoja"
   + "Korolliset velat" overlapped into garbage). Body number cells stay nowrap. */
table.tbl.wide thead th:not(:first-child){ white-space:normal; overflow-wrap:anywhere; word-break:break-word; }
table.tbl thead th:first-child{ text-align:left; }
table.tbl tbody tr:nth-child(even) td{ background:#FAFBFA; }
a.src{ color:var(--gray); text-decoration:none; border-bottom:1px solid var(--line-strong); }
a.secref{ color:var(--lime); text-decoration:none; border-bottom:1px dotted var(--lime); }
.kv{ display:flex; justify-content:space-between; gap:10px; padding:3.5px 0; border-bottom:1px solid var(--line);
  font-size:8.6pt; align-items:baseline; }
.kv .k{ color:var(--gray); flex:1 1 auto; }
.kv .v{ font-variant-numeric:tabular-nums lining-nums; font-weight:600; white-space:nowrap; }
.kv.kvl{ flex-direction:column; align-items:flex-start; gap:1px; }
.kv.kvl .v{ white-space:normal; text-align:left; max-width:none; }
.chart-host{ width:100%; margin:8px 0 12px; page-break-inside:avoid; }
.two-col{ display:grid; grid-template-columns:1fr 1fr; gap:16px; align-items:start; }
.toc{ font-size:9.8pt; }
.toc-row{ display:flex; align-items:baseline; gap:8px; padding:7px 0; border-bottom:1px solid var(--line); text-decoration:none; color:inherit; }
.toc-row .tn{ font-family:var(--head); font-weight:700; color:var(--lime-deep); width:24px; flex:0 0 24px; }
.toc-row .tt{ color:var(--ink); font-weight:600; }
.toc-row .td{ flex:1 1 auto; border-bottom:1px dotted var(--line-strong); margin:0 4px 3px; }

/* cover */
.cover{ page:cover; padding:0; justify-content:flex-start; }
@media print{ .cover{ min-height:297mm; } }
.cover .band{ background:#12321F; color:#EAF0EA; padding:9mm 15mm;
  display:flex; justify-content:space-between; align-items:center; }
.cover .band .brand{ font-size:8pt; letter-spacing:.22em; font-weight:700; }
.cover .band .kicker{ font-size:7.6pt; letter-spacing:.1em; color:#9CB6A4; }
.cover .cbody{ padding:11mm 15mm 0; flex:1 1 auto; display:flex; flex-direction:column; }
.cover .meta{ display:grid; grid-template-columns:2fr 1fr 1fr 1fr; gap:6mm;
  padding-bottom:6mm; border-bottom:1.5px solid #12321F; }
.cover .meta .lab{ font-size:7pt; letter-spacing:.08em; color:#7C837C; text-transform:uppercase; }
.cover .meta .co{ font-size:14pt; font-weight:800; margin-top:2px; letter-spacing:-.01em; color:#1C201C; }
.cover .meta .sub{ font-size:7.6pt; color:#7C837C; margin-top:2px; }
.cover .meta .val{ font-size:9.5pt; font-weight:600; margin-top:4px; color:#1C201C; }
.cover .hero-lab{ font-size:8pt; letter-spacing:.1em; font-weight:600; color:#1B6B3F;
  text-transform:uppercase; margin-top:9mm; }
.cover .hero-num{ display:flex; align-items:baseline; gap:8px; margin-top:3px; font-family:var(--head); }
.cover .hero-num .big{ font-size:52pt; line-height:.85; letter-spacing:-.01em; color:#1C201C;
  font-variant-numeric:tabular-nums; }
.cover .hero-desc{ margin:6mm 0 0; max-width:150mm; font-size:9pt; line-height:1.55; color:#4C524C; }
.cover .section-lab{ font-size:8pt; letter-spacing:.1em; font-weight:600; color:#7C837C;
  text-transform:uppercase; margin-bottom:5mm; }
.cover .chart{ display:grid; grid-template-columns:repeat(4,1fr); gap:6mm; align-items:end; height:34mm; }
.cover .chart .col{ display:flex; flex-direction:column; justify-content:flex-end; height:100%; }
.cover .chart .cval{ font-family:var(--head); font-size:11pt; line-height:1; margin-bottom:3px; color:#1C201C;
  font-variant-numeric:tabular-nums; }
.cover .chart .bar{ border-radius:2px 2px 0 0; }
.cover .chart-labels{ display:grid; grid-template-columns:repeat(4,1fr); gap:6mm; margin-top:3px;
  padding-top:3px; border-top:1px solid #E3E7E3; }
.cover .chart-labels div{ font-size:7.4pt; color:#7C837C; line-height:1.3; }
.cover .chart-labels .wt{ display:inline-block; margin-top:3px; font-family:var(--head);
  font-variant-numeric:tabular-nums; font-weight:700; font-size:8.6pt; color:#1B6B3F;
  background:#E8F0EA; border-radius:3px; padding:1.5px 7px; }
.cover .basics{ display:grid; gap:6mm; }
.cover .basics .lab{ font-size:7pt; letter-spacing:.08em; color:#7C837C; text-transform:uppercase;
  min-height:7.6mm; }
.cover .basics .val{ font-size:11pt; font-weight:700; margin-top:2px; color:#1C201C;
  font-family:var(--head); font-variant-numeric:tabular-nums; }
.cover .expl{ margin-top:7mm; display:grid; grid-template-columns:1fr 1fr 1fr; gap:6mm; }
.cover .expl h4{ font-size:7.8pt; font-weight:700; margin:0 0 2px; color:#1C201C; }
.cover .expl p{ font-size:7.4pt; line-height:1.45; color:#5C625C; margin:0; }
.cover .footnote{ margin-top:auto; padding:6mm 0 4mm; }
.cover .footnote p{ font-size:7pt; line-height:1.5; color:#7C837C; margin:0; max-width:150mm; }
/* scenario panels */
.scen{ border:1px solid var(--line-strong); border-top:3px solid var(--green); padding:11px 13px; margin:11px 0; page-break-inside:avoid; }
.scen-optimistinen{ border-top-color:var(--lime); } .scen-pessimistinen{ border-top-color:var(--red); }
.scen-h{ display:flex; justify-content:space-between; align-items:baseline; }
.scen-name{ font-family:var(--head); font-size:12pt; font-weight:700; color:var(--green); }
.scen-fig{ display:flex; gap:12px; align-items:baseline; }
.scen-val{ font-family:var(--head); font-size:13pt; font-weight:700; color:var(--green); }
.scen-p{ font-size:9pt; color:var(--gray); }
.drivers-strip{ margin:9px 0; background:var(--green-soft); padding:9px 10px; }
.drivers-lab{ font-size:7.4pt; text-transform:uppercase; letter-spacing:.06em; color:var(--green); font-weight:700; margin-bottom:6px; }
.drivers-row{ display:flex; flex-wrap:wrap; gap:8px; }
.driver{ display:flex; flex-direction:column; background:#fff; border:1px solid var(--green-line); padding:5px 8px; min-width:26mm; }
.driver .dk{ font-size:7pt; color:var(--gray); } .driver .dv{ font-family:var(--head); font-size:10pt; font-weight:700; color:var(--green); }
.scen-tables{ display:grid; grid-template-columns:1fr; gap:2px; }
"""
