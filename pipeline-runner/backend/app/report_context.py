"""Per-run report context; no network calls, conversions or shared mutations."""
import copy
import json
import re

from . import fiscal_periods
from valuatum_kit.config import COUNTRIES, CURRENCIES, LANGUAGES
from .report_i18n import LOCALES

# Words and phrases that make a report read as machine-written, per report language.
AI_STYLE_PHRASES = {
    "en": ("delve", "foster", "leverage", "utilize", "facilitate", "empower", "streamline", "robust",
           "cutting-edge", "paradigm shift", "game changer", "tapestry", "realm", "beacon", "multifaceted",
           "meticulous", "intricate", "paramount", "transformative", "elevate", "embark", "harness",
           "ever-evolving", "landscape", "navigate", "seamless", "holistic", "it's worth noting",
           "it is worth noting", "it is important to note", "at its core", "in today's", "in conclusion",
           "ultimately", "plays a vital role", "plays a key role", "stands as a testament",
           "pivotal", "underscores", "highlighting", "showcasing", "a testament to", "key takeaway"),
    "da": ("dykke ned i", "fremme", "facilitere", "styrke positionen", "strømline", "robust",
           "banebrydende", "paradigmeskifte", "game changer", "mangefacetteret", "omhyggelig", "afgørende",
           "transformativ", "begive sig ud på", "landskab", "navigere", "sømløs", "holistisk",
           "skræddersyet", "det er værd at bemærke", "det er vigtigt at bemærke", "i bund og grund",
           "i en verden hvor", "i dagens", "afslutningsvis", "samlet set", "alt i alt", "spiller en central rolle",
           "spiller en afgørende rolle", "vidner om", "understreger", "et vidnesbyrd om", "nøglen til"),
    "sv": ("dyka ner i", "främja", "facilitera", "stärka positionen", "robust",
           "banbrytande", "paradigmskifte", "game changer", "mångfacetterad", "noggrann", "avgörande",
           "transformativ", "ge sig ut på", "landskap", "navigera", "sömlös", "holistisk",
           "skräddarsydd", "det är värt att notera", "det är viktigt att notera", "i grund och botten",
           "i en värld där", "i dagens", "sammanfattningsvis", "sammantaget", "allt som allt",
           "spelar en central roll", "spelar en avgörande roll", "vittnar om", "understryker", "ett bevis på",
           "nyckeln till"),
}


def style_directive(language):
    """Plain analyst prose, no AI-assistant wording, formatting or rhythm."""
    name = LOCALES[language]["name"]
    return (
        f"Write the {name} prose like an experienced valuation analyst writing to a business owner, "
        "not like an AI assistant. Put the key fact or figure in the first sentence of a paragraph, "
        "written as a normal sentence with a subject; never start a sentence with a bare number or "
        "amount, and do not open consecutive paragraphs the same way. Then give the cause and the "
        "consequence for value. Put a citation and a section reference in one parenthesis "
        f"({LOCALES[language]['source']}: domain; {LOCALES[language]['see']} N). " + TERMS.get(language, "") + "Use concrete numbers, years, names and mechanisms from the input; a "
        "sentence that could be pasted into a report on another company must be cut or made specific. "
        "Use plain verbs (is, has, rose, fell) and the same term for the same thing throughout. Vary "
        "sentence length naturally; do not stack short dramatic fragments or repeat one paragraph shape. "
        "Never use: openers or closers that announce or recap (no summary paragraph at the end of a "
        "section), rhetorical questions, 'not X but Y' contrasts, colon reveals, sentences that only "
        "say something is important or notable, trailing clauses that claim significance, vague "
        "attribution (experts agree, studies show), metaphors, aphorisms, exclamation marks, emoji, "
        "em dashes (use a comma or a full stop), bold or italics inside sentences, or bullet lists where "
        "two sentences of prose read better. Write natural, idiomatic " + name + " as a native analyst "
        "would, never translated-sounding. Do not use these words or phrases: "
        + "; ".join(AI_STYLE_PHRASES[language]) + ". "
    )


TERMS = {
    "da": "Use Danish valuation terms: egenkapitalværdi, virksomhedsværdi, basisscenarie, forventet værdi. "
          "Never use Finnish words or Finnish calques such as perusscenarie or ejerværdi. ",
    "sv": "Use Swedish valuation terms: aktievärde, företagsvärde, basscenario, förväntat värde. "
          "Never use Finnish words or Finnish calques such as perusscenario or ägarvärde. ",
}

# Words the legacy Finnish template prescribes verbatim, per non-Finnish report language.
TEMPLATE_WORDS = {
    "en": {"adjective": "English", "confidence": "Low | Moderate | High", "quality": "Weak | Moderate | Good",
           "summary": "SUMMARY", "equity_label": "Equity value (expected value) | Scenario expected value | (empty if unavailable)"},
    "da": {"adjective": "Danish", "confidence": "Lav | Moderat | Høj", "quality": "Svag | Moderat | God",
           "summary": "RESUMÉ", "equity_label": "Egenkapitalværdi (forventet værdi) | Scenariernes forventede værdi | (tom hvis ikke tilgængelig)"},
    "sv": {"adjective": "Swedish", "confidence": "Låg | Måttlig | Hög", "quality": "Svag | Måttlig | God",
           "summary": "SAMMANFATTNING", "equity_label": "Aktievärde (förväntat värde) | Scenariernas förväntade värde | (tomt om ej tillgängligt)"},
}


def has_report_context(input_data=None, params=None):
    if any(key in (params or {}) for key in ("report_language", "country_code", "source_currency")):
        return True
    if not isinstance(input_data, dict):
        return False
    meta = input_data.get("meta")
    return any(key in input_data for key in ("actuals", "forecast", "valuation_engine")) or (
        isinstance(meta, dict) and any(key in meta for key in ("report_language", "country_code")))


def resolve_context(input_data=None, params=None):
    if isinstance(input_data, str):
        try:
            input_data = json.loads(input_data)
        except ValueError:
            input_data = None
    if not isinstance(input_data, dict):
        input_data = None
    meta = ((input_data or {}).get("meta") or {}) if has_report_context(input_data, params) else {}
    if not isinstance(meta, dict):
        raise ValueError("input_data.meta must be an object")
    params = params or {}
    language = params.get("report_language", meta.get("report_language", "fi"))
    country = params.get("country_code", meta.get("country_code", "FI"))
    currency = params.get("source_currency", meta.get("currency"))
    if not isinstance(language, str) or language not in LANGUAGES:
        raise ValueError("report_language must be one of " + ", ".join(LANGUAGES))
    if not isinstance(country, str) or country not in COUNTRIES:
        raise ValueError("country_code must be one of " + ", ".join(COUNTRIES))
    if currency is None:
        if country != "FI":
            raise ValueError("Foreign reports require verified source_currency")
        currency = "EUR"
    if not isinstance(currency, str) or currency not in CURRENCIES:
        raise ValueError("source_currency must be one of " + ", ".join(CURRENCIES))
    for key, value in (("country_code", country), ("currency", currency)):
        if meta.get(key) is not None and meta[key] != value:
            raise ValueError(f"Conflicting input_data.meta.{key}")
    return {"report_language": language, "country_code": country,
            "currency": currency, "unit": "t" + currency}


def normalize_input(input_data, params=None):
    if not has_report_context(input_data, params):
        return copy.deepcopy(input_data)
    context = resolve_context(input_data, params)
    data = copy.deepcopy(input_data)
    def check_units(value, path):
        if isinstance(value, dict):
            unit = value.get("unit")
            if isinstance(unit, str) and any(code in unit for code in CURRENCIES) \
                    and unit != context["unit"] and not unit.startswith(context["unit"] + "/"):
                raise ValueError(f"Conflicting {path}.unit: expected {context['unit']}")
            for key, child in value.items():
                check_units(child, f"{path}.{key}")
        elif isinstance(value, list):
            for i, child in enumerate(value):
                check_units(child, f"{path}[{i}]")
    check_units(data, "input_data")
    for block_name in (None, "meta", "actuals", "forecast", "valuation_engine"):
        block = data if block_name is None else data.get(block_name)
        if isinstance(block, dict):
            if block.get("unit") is not None and block["unit"] != context["unit"]:
                raise ValueError(f"Conflicting {block_name or 'input_data'}.unit: "
                                 f"expected {context['unit']}")
            block["unit"] = context["unit"]
    if context["currency"] != "EUR" and not any(
            (input_data.get(k) or {}).get("unit") == context["unit"]
            for k in ("meta", "actuals", "forecast", "valuation_engine")) \
            and input_data.get("unit") != context["unit"]:
        raise ValueError("Foreign monetary input must explicitly use thousands of source currency")
    data.setdefault("meta", {}).update(context)
    for peer in data.get("peers") or []:
        if isinstance(peer, dict):
            peer_currency = peer.get("currency") or (peer.get("meta") or {}).get("currency")
            peer_unit = peer.get("unit") or (peer.get("meta") or {}).get("unit")
            if context["currency"] != "EUR" and (peer_currency != context["currency"]
                                                  or peer_unit != context["unit"]):
                raise ValueError("Foreign peer monetary values require matching currency and unit")
    fiscal_periods.omit_incomparable_forecast_growth(data)
    return data


def adapt_template(template, context):
    """Adapt stored templates before substitution, so source text stays intact."""
    language, currency = context["report_language"], context["currency"]
    if currency != "EUR":
        template = template.replace("tEUR", context["unit"]).replace("M€", "M " + currency)
    if context["country_code"] != "FI":
        template = re.sub(r"(?m)^5b\. SUOMALAISET VERROKKIEHDOKKAAT.*?(?=^6\.)",
                          '5b. No automatic Finnish peer lookup is available for this country. '
                          'Leave `finnish_peer_candidates` empty; use only supplied comparable data.\n',
                          template, flags=re.S)
        template = template.replace("Suomen-markkinan", "yhtiön todellisen kohdemarkkinan")
        template = template.replace("sekä suomeksi että englanniksi", "in the company's local language and English")
        template = template.replace("yritykset Suomi", "companies in " + context["country_code"])
        template = re.sub(r"`finnish_peer_candidates` on eri lista.*?ulkomaisia\.",
                          "`finnish_peer_candidates` must remain empty for this foreign demo.", template)
    if language == "fi":
        return template
    words, rules = TEMPLATE_WORDS[language], LOCALES[language]
    name, decimal = words["adjective"], "9.5 %" if language == "en" else "9,5 %"
    pessimistic, conservative, optimistic = rules["scenarios"]
    replacements = {
        '"language": "fi"': f'"language": "{language}"',
        "suomenkielinen AI-arvonmääritysraportti": f"{name}-language AI valuation report",
        "suomenkielisestä AI-arvonmääritysraportista": f"{name}-language AI valuation report",
        "hyvää, ymmärrettävää suomea": f"clear, understandable {name}",
        "ymmärrettävää suomea": f"understandable {name}",
        "Käytä suomalaista lukumuotoilua: 9,5 %": f"Use {name} number formatting: {decimal}",
        "Suomalainen lukumuotoilu: 9,5 %": f"{name} number formatting: {decimal}",
        '"Matala | Kohtalainen | Korkea"': f'"{words["confidence"]}"',
        '"Heikko | Kohtalainen | Hyvä"': f'"{words["quality"]}"',
        '"Pessimistinen"': f'"{pessimistic}"',
        '"Konservatiivinen"': f'"{conservative}"',
        '"Optimistinen"': f'"{optimistic}"',
        '"TIIVISTELMÄ"': f'"{words["summary"]}"',
        '"Oman pääoman arvo (odotusarvo) | Skenaarioiden odotusarvo | (tyhjä jos ei määritettävissä)"':
            f'"{words["equity_label"]}"',
    }
    for old, new in replacements.items():
        template = template.replace(old, new)
    if language == "en":
        # Example amounts use English thousands commas, matching the rendered tables.
        template = re.sub(r"\b\d{1,3}(?: \d{3})+(?= t[A-Z]{3}\b)", lambda m: m.group(0).replace(" ", ","), template)
    template = template.replace("numerot muotoillaan suomalaisiksi automaattisesti renderöinnissä",
                                "numbers use the selected report locale when rendered")
    template = re.sub(rf'("language"\s*:\s*"{language}",\s*"meta"\s*:\s*\{{)',
                      lambda m: m.group(0) + f'\n    "report_language": "{language}",'
                      + f'\n    "country_code": "{context["country_code"]}",'
                      + f'\n    "currency": "{currency}",', template)
    # Remove the numbered instruction that forbids English financial terminology.
    template = re.sub(r"(?m)^35\. Suomenkieliset termit:.*$",
                      f"35. Use plain {name} financial terminology; explain technical terms on first use.",
                      template)
    return template


def system_directive(context):
    if context["report_language"] == "fi" and context["country_code"] == "FI" \
            and context["currency"] == "EUR":
        return None
    unit, country = context["unit"], context["country_code"]
    words = LOCALES.get(context["report_language"])
    language = words["name"] if words else "Finnish"
    if words:
        pessimistic, conservative, optimistic = words["scenarios"]
        style = (f"Use {language} scenario names {pessimistic}, {conservative} and {optimistic} when writing {language}. "
                 f"Use ({words['source']}: domain) citations and ({words['see']} N) references in {language}. ")
        numbers = ("Use commas for thousands grouping (15,697,433) and a decimal point for English decimals. "
                   if context["report_language"] == "en" else
                   "Use a space for thousands grouping (15 697 433) and a decimal comma (9,5 %). ")
    else:
        style = numbers = ""
    return (
        f"You are writing a valuation report in {language}. This per-run locale instruction "
        "takes precedence over conflicting language, example wording, geography and currency "
        "instructions in the legacy template. Keep its JSON keys, block types and numerical "
        "grounding rules. All natural-language values must use the report language, including "
        "metadata, headings, cover labels, confidence, data quality, scoring explanations, "
        "scenario names, source descriptions, clarifications/questions and machine_readable "
        "descriptions. Translate every prescribed verbatim phrase and example; never copy "
        f"Finnish prose into {'an' if language == 'English' else 'a'} {language} report. " + style
        + f"Country is {country}; source currency is {context['currency']}; all monetary "
        f"report inputs and values are thousands of that currency ({unit}), including legacy "
        "keys ending _teur. Preserve supplied numbers; no FX conversion or currency relabelling. "
        + numbers + "Keep the supplied country and currency in report metadata. Use the supplied company "
        "identifier (CVR for Denmark, organisation number for Norway or Sweden, register number for Germany, issuer/CIK/ISIN for US), not a fabricated Finnish business ID. "
        "Ground identity, market geography and research in this company and its actual markets. "
        "Do not assume Finnish market size or Finnish peers for foreign companies. "
        + ("Do not apply Finnish corporate tax, Finnish tax-authority valuation rules or "
           "Finnish inheritance/gift-tax comparisons. Only use an explicitly supplied source "
           "tax assumption; if absent, state the limitation without inventing tax rates. "
           if country != "FI" else "")
        + "Return one complete valid JSON object. A financial report must state in its "
        "disclaimer" + ("" if language == "English" else f", in {language},") + " that it is not investment advice. Do not invent forecasts or valuation "
        "engine values when absent. Scenario values are not engine values: always estimate "
        "all three scenario equity values and the probability-weighted expected value with the "
        "template's scenario rules (Pessimistic = higher of liquidation value and distressed "
        "going-concern sale value from the supplied balance sheet; Optimistic from explicit "
        "assumptions). Never leave machine_readable.scenarios values, expected_value.value or "
        "cover.headline_value null when a Conservative value exists. The report recomputes the "
        "Optimistic value from machine_readable.optimistic_assumptions as (continuing value − "
        "realization-year net debt) / (1 + WACC)^n with n = realization_year minus the latest "
        "actual fiscal year in the input; use that same n in your own text so the figures match. "
        + (style_directive(context["report_language"]) if words else "")
    ).strip()


def adapt_validator(code, context):
    words = LOCALES.get(context["report_language"])
    if not code or not words:
        return code
    # Stored seeded validators have language-specific display-text checks.
    code = code.replace('"konservatiiv"', f'"{words["conservative"]}"')
    code = code.replace('"sijoitusneuvo"', f'"{words["advice"]}"')
    code = code.replace(r'\(lähde:', r'\(' + words["source"] + ':')
    if context["report_language"] != "en":
        return code
    number_definition = (r'_NUM_RE = re.compile(r"[−-]?(?:\d{1,3}(?:(?:" + _SEP '
                         r'+ r"|,)\d{3})+|\d+)(?:\.\d+)?\s*%?")')
    code = re.sub(r"(?m)^_NUM_RE = re\.compile\(.*$", lambda _: number_definition, code)
    code = code.replace('replace(",", ".")', 'replace(",", "")')
    return code
