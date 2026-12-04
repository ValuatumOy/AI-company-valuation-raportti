import re

import pytest

from app import assemble, render, report_context as ctx
from app.report_i18n import EN, report_context
from app.report_i18n_nordic import DA, SV, LITERALS
from tests.test_report_i18n import _run

_TOKENS = re.compile(r"\{\d*\}|<[^>]+>|tEUR|M€|mrd\. €")


@pytest.mark.parametrize("table", [DA, SV])
def test_nordic_tables_cover_english_keys_and_keep_markup(table):
    assert set(table) == set(EN)
    for key, english in EN.items():
        assert sorted(_TOKENS.findall(table[key])) == sorted(_TOKENS.findall(english)), key
    assert set(LITERALS["da"]) == set(LITERALS["sv"])


@pytest.mark.parametrize("language,currency,country,table",
                         [("da", "DKK", "DK", DA), ("sv", "SEK", "SE", SV)])
def test_nordic_render_has_no_finnish_or_english_fixed_text(language, currency, country, table):
    report = assemble.assemble(_run(currency, country, language))
    text = render.render_html(report)
    assert f'<html lang="{language}">' in text
    assert table["Skenaariovertailu"] in text
    assert f"{currency}/{'medarbejder' if language == 'da' else 'anställd'}" in text
    for leak in ("Skenaarioiden", "Henkilöstö", "Arvonmääritys", "Tuloslaskelma", "Liitteet", "Sanasto",
                 "Scenario comparison", "Forecast origin", "Employee efficiency", "GLOSSARY",
                 "Where discounted FCFF comes from", "Finnish tax", "tEUR", "M€", "mrd. €"):
        assert leak not in text, leak


@pytest.mark.parametrize("language,currency,country,sentence", [
    ("da", "DKK", "DK", "Den forventede værdi er {0} {u}. Værdiintervallet er {1}–{2} {u}."),
    ("sv", "SEK", "SE", "Det förväntade värdet är {0} {u}. Värderingsintervallet är {1}–{2} {u}."),
])
def test_nordic_restated_expected_value_and_range_use_canonical_figures(language, currency, country, sentence):
    report = assemble.assemble(_run(currency, country, language))
    unit = "t" + currency
    paragraph = {"type": "paragraph", "text": sentence.format("5 200", "2 000", "8 100", u=unit)}
    report["sections"] = [{"id": "1", "blocks": [paragraph]}]
    with report_context(report):
        render._fix_restated_figures(report, {"expected_value": 5000, "range_low": 2000, "range_high": 8000})
        expected = render._unit_fmt(5000, unit)
        high = render._unit_fmt(8000, unit)
    assert expected in paragraph["text"] and "5 200" not in paragraph["text"]
    assert high in paragraph["text"] and "8 100" not in paragraph["text"]


_WORDS = {
    "da": ("Den forventede værdi er", "Værdiintervallet er", "Omsætningen var", "Forventet værdi:",
           "Scenarie", "Egenkapitalværdi", ("Pessimistisk", "Konservativ", "Optimistisk"), "omsætning"),
    "sv": ("Förväntat värde är", "Värderingsintervallet är", "Omsättningen var", "Förväntat värde:",
           "Scenario", "Aktievärde", ("Pessimistiskt", "Konservativt", "Optimistiskt"), "omsättning"),
}


@pytest.mark.parametrize("language,currency,country", [("da", "DKK", "DK"), ("sv", "SEK", "SE")])
@pytest.mark.parametrize("scale", ["t", "m"])
def test_nordic_restated_formula_and_scenario_tables_use_canonical_figures(language, currency, country, scale):
    expected_word, range_word, revenue_word, formula_word, scenario_col, equity_col, names, revenue = _WORDS[language]
    report = assemble.assemble(_run(currency, country, language))
    words = {"da": "mio.", "sv": "mn"}[language]
    unit = "t" + currency if scale == "t" else f"{words} {currency}"
    divisor = 1 if scale == "t" else 1000
    values, stale = ([2000, 5000, 8000], [5200, 8100]) if scale == "t" else ([2, 5, 8], [5.2, 8.1])
    fmt = lambda n: f"{n:,}".replace(",", " ").replace(".", ",")  # noqa: E731
    for scenario, name, value in zip(report["machine_readable"]["scenarios"], names, values):
        scenario.update(name=name, value_teur=value * divisor)
    canonical = {"expected_value": values[1] * divisor, "range_low": values[0] * divisor, "range_high": values[2] * divisor}
    paragraph = {"type": "paragraph", "text": (
        f"{expected_word} {fmt(stale[0])} {unit}. {range_word} {fmt(values[0])}–{fmt(stale[1])} {unit}. "
        f"{revenue_word} {fmt(stale[0])} {unit}. {formula_word} 25 % × {fmt(values[0])} {unit} + "
        f"50 % × {fmt(values[1])} {unit} + 25 % × {fmt(stale[1])} {unit} = {fmt(stale[0])} {unit}.")}
    explicit = {"type": "table", "columns": [scenario_col, equity_col],
                "rows": [[f"{names[2]} {equity_col.lower()}", f"{fmt(stale[1])} {unit}"],
                         [f"{names[2]} {revenue}", f"{fmt(80 * values[2])} {unit}"]]}
    declared = {"type": "table", "columns": [scenario_col, f"{equity_col} ({unit})"], "rows": [[names[2], fmt(stale[1])]]}
    report["sections"] = [{"id": "1", "title": "Resumé", "blocks": [paragraph, explicit, declared]}]
    with report_context(report):
        output_unit = render._unit_scale(unit)[1]
        expected = render._unit_fmt(canonical["expected_value"], unit)
        high = render._unit_fmt(canonical["range_high"], unit)
        low = render._unit_fmt(canonical["range_low"], unit).removesuffix(" " + output_unit)
        notes = render._fix_restated_figures(report, canonical)
    text = paragraph["text"]
    assert f"{expected_word} {expected}." in text
    assert f"{range_word} {low}–{high}." in text
    assert f"{revenue_word} {fmt(stale[0])} {unit}." in text
    assert f"25 % × {high} = {expected}." in text
    assert explicit["rows"][0][1] == high
    assert declared["rows"][0][1] == high.removesuffix(" " + output_unit)
    assert explicit["rows"][1][1] == f"{fmt(80 * values[2])} {unit}"
    assert notes


def test_nordic_number_parsing_accepts_grouped_thousands():
    with report_context(assemble.assemble(_run("DKK", "DK", "da"))):
        assert render._to_num("15,697,433 tDKK") == 15697433
        assert render._to_num("15.697.433 tDKK") == 15697433
        assert render._to_num("15 697 433 tDKK") == 15697433
        assert render._to_num("9,5 %") == 9.5


def test_nordic_section_references_and_citations_are_linked():
    report = assemble.assemble(_run("DKK", "DK", "da"))
    report["sections"][0]["blocks"] = [
        {"type": "paragraph", "text": "Se afsnit 9 (kilde: example.com, 2026-10-14)."},
        {"type": "table", "columns": ["Kilde"], "rows": [["https://example.com/report"]]},
    ]
    text = render.render_html(report)
    assert 'class="secref">afsnit 5</a>' in text
    assert '(kilde: <a class="src" href="https://example.com/report">example.com</a>' in text


def test_nordic_template_directive_and_validator():
    context = {"report_language": "da", "country_code": "DK", "currency": "DKK", "unit": "tDKK"}
    template = ctx.adapt_template('"language": "fi" "Konservatiivinen" Käytä suomalaista lukumuotoilua: 9,5 % 1 000 tEUR', context)
    assert '"language": "da"' in template and '"Konservativ"' in template
    assert "Use Danish number formatting: 9,5 %" in template and "1 000 tDKK" in template
    directive = ctx.system_directive(context)
    assert "in Danish" in directive and "(kilde: domain)" in directive and "(se afsnit N)" in directive
    assert "decimal comma" in directive and "15,697,433" not in directive
    code = ctx.adapt_validator('a = "konservatiiv" b = "sijoitusneuvo" c = r"\\(lähde:"\n_NUM_RE = re.compile(r"x")', context)
    assert '"konservativ"' in code and '"investeringsrådgivning"' in code and r"\(kilde:" in code
    assert '_NUM_RE = re.compile(r"x")' in code


@pytest.mark.parametrize("language,phrase", [("en", "delve"), ("da", "dykke ned i"), ("sv", "dyka ner i")])
def test_writer_directive_forbids_ai_style(language, phrase):
    directive = ctx.system_directive({"report_language": language, "country_code": "DK", "currency": "DKK", "unit": "tDKK"})
    assert phrase in directive and "em dashes" in directive and "AI assistant" in directive


def test_foreign_prose_drops_em_dashes():
    report = assemble.assemble(_run("DKK", "DK", "da"))
    report["sections"][0]["blocks"] = [{"type": "paragraph", "text": "Omsætningen steg 5 % — drevet af nye butikker."}]
    text = render.render_html(report)
    assert "Omsætningen steg 5 %, drevet af nye butikker." in text


def test_unspaced_em_dash_pairs_become_commas():
    report = assemble.assemble(_run())
    report["sections"][0]["blocks"] = [{"type": "paragraph", "text": "All figures in this report—forecasts and ratios—are estimates. Empty: —"}]
    text = render.render_html(report)
    assert "All figures in this report, forecasts and ratios, are estimates. Empty: —" in text


def test_finnish_calques_and_stacked_asides_are_cleaned():
    report = assemble.assemble(_run("SEK", "SE", "sv"))
    report["sections"][0]["blocks"] = [
        {"type": "paragraph", "text": "Perusscenariot ger ett ägarvärde på 302 tSEK (källa: example.com) (se avsnitt 9)."},
        {"type": "table", "columns": ["Källa"], "rows": [["https://example.com/report"]]},
    ]
    text = render.render_html(report)
    assert "Basscenariot ger ett aktievärde på" in text
    assert 'href="https://example.com/report">example.com</a>; se <a href="#sec-5" class="secref">avsnitt 5</a>)' in text
