import pytest
from app.bncap.parser import (ParseError, parse_list_page, parse_sitemap_index,
                              parse_vehicle_page, parse_vehicle_sitemap)
from tests.conftest import FIXTURES


def test_dzire_headline_numbers(html):
    d = parse_vehicle_page(html["dzire"])
    assert d["external_id"] == "maruti-dzire-gasoline"
    assert d["title"] == "MARUTI - DZIRE - GASOLINE"
    assert (d["adult_stars"], d["child_stars"]) == (5, 5)
    assert (d["aop_score"], d["aop_max"]) == (29.46, 32.0)
    assert (d["cop_score"], d["cop_max"]) == (41.57, 49.0)
    assert d["parse_warnings"] == []


def test_dzire_breakdown_matches_official_fact_sheet(html):
    """Expected values are read off the official Dzire fact sheet PDF, not off our parser."""
    d = parse_vehicle_page(html["dzire"])
    assert (d["frontal_score"], d["frontal_max"]) == (14.17, 16.0)
    assert (d["side_score"], d["side_max"]) == (15.29, 16.0)
    assert d["pole_result"] == "OK"
    assert (d["cop_dynamic"], d["cop_dynamic_max"]) == (23.57, 24.0)
    assert (d["cop_crs_install"], d["cop_crs_install_max"]) == (12.0, 12.0)
    assert (d["cop_vehicle_assess"], d["cop_vehicle_assess_max"]) == (6.0, 13.0)
    assert d["tested_variant"] == "MARUTI - DZIRE - GASOLINE - LXI 1.2L ISS 5MT"
    assert d["body_type"] == "Sedan (2 rows)"
    assert d["crash_test_weight_kg"] == 1185
    assert d["publication_year"] == 2025
    assert d["assessed_on_text"] == "February 2025"
    assert d["revision"] is None
    assert d["fact_sheet_url"].endswith("FACT-SHEET_Dzire.pdf")


def test_nexon_matches_official_fact_sheet_and_revisions(html):
    d = parse_vehicle_page(html["nexon"])
    assert d["external_id"] == "tata-nexon"
    assert (d["aop_score"], d["cop_score"]) == (29.41, 43.83)
    assert (d["frontal_score"], d["side_score"]) == (14.65, 14.76)
    assert (d["cop_dynamic"], d["cop_vehicle_assess"]) == (22.83, 9.0)
    assert d["assessed_on_text"] == "August 2024"
    assert (d["revision"], d["revision_text"]) == (2, "Aug 2026")
    assert len(d["applicability"]) == 3          # base list + revision 1 + revision 2
    assert d["parse_warnings"] == []


def test_component_scores_add_up_to_totals(html):
    for name in ("dzire", "nexon"):
        d = parse_vehicle_page(html[name])
        assert d["frontal_score"] + d["side_score"] == pytest.approx(d["aop_score"], abs=0.011)
        assert (d["cop_dynamic"] + d["cop_crs_install"] + d["cop_vehicle_assess"]
                == pytest.approx(d["cop_score"], abs=0.011))


def test_equipment_and_child_restraint_tables(html):
    d = parse_vehicle_page(html["dzire"])
    eq = d["equipment"]
    assert list(eq) == ["FRONTAL CRASH PROTECTION", "SIDE CRASH PROTECTION",
                        "CHILD PROTECTION", "SAFETY ASSIST TECHNOLOGIES"]
    assert eq["FRONTAL CRASH PROTECTION"]["Frontal airbag"]["driver"] == "YES - STANDARD"
    assert eq["SAFETY ASSIST TECHNOLOGIES"]["Pedestrian protection (AIS-100)"] == {"all": "YES - STANDARD"}
    assert [r["child"] for r in d["child_restraints"]] == ["18-month-old child", "3 years old child"]
    assert d["child_restraints"][1]["front"] == 7.57


def test_list_page_has_all_37_vehicle_links(html):
    items = parse_list_page(html["list"])
    urls = [i["url"] for i in items]
    assert len(items) == len(set(urls)) == 37
    assert "https://www.bncap.in/vehicle/maruti-dzire-gasoline/" in urls
    assert "https://www.bncap.in/vehicle/tata-nexon/" in urls


def test_sitemap_parsers():
    idx = (FIXTURES / "sitemap_index_sample.xml").read_text()
    assert parse_sitemap_index(idx) == ["https://www.bncap.in/wp-sitemap-posts-vehicle-1.xml"]
    veh = parse_vehicle_sitemap((FIXTURES / "sitemap_vehicle_sample.xml").read_text())
    assert [u.rsplit("/", 2)[-2] for u, _ in veh] == ["maruti-dzire-gasoline", "tata-nexon", "tata-nexon-ev"]
    assert veh[0][1] == "2026-10-01T10:19:13+00:00"


# ---- the parser must fail loudly rather than guess ----

def test_list_page_is_not_a_vehicle_page(html):
    with pytest.raises(ParseError):
        parse_vehicle_page(html["list"])


def test_garbage_is_rejected():
    with pytest.raises(ParseError):
        parse_vehicle_page("<html><body>maintenance</body></html>", "https://www.bncap.in/vehicle/x/")


def test_missing_scores_rejected(html):
    broken = html["dzire"].replace("29.46 / 32.00 Adult", "n/a")
    with pytest.raises(ParseError):
        parse_vehicle_page(broken)


def test_impossible_score_rejected(html):
    broken = html["dzire"].replace("29.46 / 32.00 Adult", "35.00 / 32.00 Adult")
    with pytest.raises(ParseError):
        parse_vehicle_page(broken)


def test_star_out_of_range_rejected(html):
    import re
    pattern = r'(itemprop="ratingValue"[^>]*?content=")5(")'
    assert re.search(pattern, html["dzire"]), "fixture no longer has the markup this test edits"
    broken = re.sub(pattern, r"\g<1>7\g<2>", html["dzire"], count=1)
    assert broken != html["dzire"]
    with pytest.raises(ParseError):
        parse_vehicle_page(broken)


def test_changed_breakdown_is_flagged_not_hidden(html):
    broken = html["dzire"].replace("14.17 out of 16.00", "9.99 out of 16.00")
    d = parse_vehicle_page(broken)
    assert any("do not add up" in w for w in d["parse_warnings"])


# ---------------- real pages where adult and child stars DIFFER ----------------
# These pin down the one assumption the first two fixtures could not: the first star
# widget on a page is ADULT and the second is CHILD.

def test_aircross_adult5_child4_matches_independent_sources(html):
    """Expected values come from Citroen's own announcement and press coverage, not the parser:
    AOP 27.05/32 = 5 stars, COP 40/49 = 4 stars, child dynamic 24/24, CRS install 12/12,
    vehicle assessment 4/13."""
    d = parse_vehicle_page(html["citroen-c3-aircross-5-seater"])
    assert (d["adult_stars"], d["child_stars"]) == (5, 4)
    assert (d["aop_score"], d["cop_score"]) == (27.05, 40.0)
    assert (d["cop_dynamic"], d["cop_crs_install"], d["cop_vehicle_assess"]) == (24.0, 12.0, 4.0)
    assert d["assessed_on_text"] == "July 2025"
    assert d["parse_warnings"] == []


def test_baleno_six_airbag_adult4_child3_regression(html):
    """Regression values read from the saved page (not independently verified)."""
    d = parse_vehicle_page(html["maruti-baleno-gasoline-6-airbags"])
    assert (d["adult_stars"], d["child_stars"]) == (4, 3)
    assert (d["aop_score"], d["cop_score"]) == (26.52, 34.81)
    assert d["parse_warnings"] == []


VEHICLE_FIXTURES = ["dzire", "nexon", "citroen-c3-aircross-5-seater",
                    "maruti-baleno-gasoline-6-airbags", "tata-punch-ev", "hyundai-tucson-gasoline",
                    "mahindra-xuv-3xo", "tata-sierra"]


def test_higher_score_never_gets_fewer_stars_across_all_fixtures(html):
    parsed = [parse_vehicle_page(html[n]) for n in VEHICLE_FIXTURES]
    for a in parsed:
        for b in parsed:
            if a["aop_score"] > b["aop_score"]:
                assert a["adult_stars"] >= b["adult_stars"], (a["external_id"], b["external_id"])
            if a["cop_score"] > b["cop_score"]:
                assert a["child_stars"] >= b["child_stars"], (a["external_id"], b["external_id"])


@pytest.mark.parametrize("name", VEHICLE_FIXTURES)
def test_every_real_fixture_parses_cleanly(html, name):
    d = parse_vehicle_page(html[name])
    assert d["parse_warnings"] == []
    assert d["period_label"] and d["is_current"] is not None
    assert d["assessed_on_text"]
    assert any(len(r) > 1 for t in d["applicability"] for r in t)   # variant rows captured


# ---------------- validity period / discontinued cars ----------------

def test_current_cars_are_marked_current(html):
    for name in ("dzire", "nexon", "citroen-c3-aircross-5-seater"):
        d = parse_vehicle_page(html[name])
        assert d["is_current"] is True and d["period_label"].endswith("Onwards")
        assert d["period_note"] is None


def test_discontinued_cars_are_flagged_with_their_note(html):
    ev = parse_vehicle_page(html["tata-punch-ev"])
    assert ev["is_current"] is False
    assert ev["period_label"] == "May 2024- February 2026"
    assert "Sales discontinued" in ev["period_note"]
    tu = parse_vehicle_page(html["hyundai-tucson-gasoline"])
    assert tu["is_current"] is False and tu["period_label"] == "November 2024- September 2025"
    assert "September 2025" in tu["period_note"]


def test_baleno_variant_table_is_no_longer_dropped(html):
    """Regression: this table says 'Ratings Applicability' (not 'Sr No.'), and was silently skipped."""
    d = parse_vehicle_page(html["maruti-baleno-gasoline-6-airbags"])
    flat = " ".join(c for t in d["applicability"] for r in t for c in r)
    assert "ZETA 1.2L ISS 5MT" in flat and "ALPHA 1.2L ISS AGS" in flat
    assert d["assessed_on_text"] == "April 2024"


def test_missing_assessment_date_is_flagged_not_silent(html):
    broken = html["maruti-baleno-gasoline-6-airbags"].replace("April 2024", "TBD")
    assert "assessment date not found" in parse_vehicle_page(broken)["parse_warnings"]


# ---------------- date and revision formats seen on the live site ----------------
# Every string below was printed from a real bncap.in page by the diagnostic script.

@pytest.mark.parametrize("cell, expected", [
    ("February 2025", "February 2025"),                       # Dzire
    ("August 2024", "August 2024"),                           # Nexon
    ("Nov 2025", "November 2025"),                            # VinFast VF6 / VF7
    ("Oct 2024", "October 2024"),                             # XUV 3XO
    ("Dec 2025", "December 2025"),                            # Punch
    ("JULY 2025", "July 2025"),                               # Invicto (upper case)
    ("SEPT 2024 (Rev.1: Nov 2025)", "September 2024"),        # Curvv EV ("Sept" + note)
    ("February 2026 (Rev.2: July 2026)", "February 2026"),    # Sierra
    ("August 2025 (Rev. 2: June 2026)", "August 2025"),       # Altroz
    ("March 2026 (Rev. 2: March 2026)", "March 2026"),        # Curvv EV
])
def test_assessment_date_cells_in_every_observed_format(cell, expected):
    from app.bncap.parser import _parse_assessed_cell
    assert _parse_assessed_cell(cell) == expected


@pytest.mark.parametrize("cell", [
    "TBD", "", "Month & Year of Assessment", "Yes", "SMT LR ACFC", "2025",
    "The variants to which the model’s rating applies. (As per the provision of AIS-197 "
    "Version- September 2023 Cl. 8.0)",
    "*Revision 1: Nov 2025: List of additional variants to which the Ratings are extended.",
    "List of additional variants to which the Ratings are extended (October 2026)",
])
def test_headings_and_notes_are_never_mistaken_for_the_assessment_date(cell):
    from app.bncap.parser import _parse_assessed_cell
    assert _parse_assessed_cell(cell) is None


@pytest.mark.parametrize("text, expected", [
    ("(Revision 2- Aug 2026)", (2, "Aug 2026")),              # Nexon
    ("(Revision 01: Oct 2026)", (1, "Oct 2026")),             # XUV 3XO
    ("(Revision 02: July 2026)", (2, "July 2026")),           # Sierra
    ("(Revision 2-June 2026)", (2, "June 2026")),             # Altroz
    ("(Revision 03: June 2026)", (3, "June 2026")),           # Curvv EV
    ("(Revision 1- February 2026)", (1, "February 2026")),    # Punch
    ("(Revision 2-June 2026) *Revision 1: Nov 2025: List of additional", (2, "June 2026")),
    ("no revisions here", (None, None)),
])
def test_revision_formats(text, expected):
    from app.bncap.parser import _parse_revision
    assert _parse_revision(text) == expected


# ---------------- real pages that use the other date / revision styles ----------------

def test_xuv_3xo_abbreviated_date_and_colon_revision(html):
    """The page says 'Oct 2024' and '(Revision 01: Oct 2026)'. Before the date/revision fix this
    page produced no assessment date and no revision."""
    d = parse_vehicle_page(html["mahindra-xuv-3xo"])
    assert d["external_id"] == "mahindra-xuv-3xo"
    assert d["assessed_on_text"] == "October 2024"
    assert (d["revision"], d["revision_text"]) == (1, "Oct 2026")
    assert (d["adult_stars"], d["child_stars"]) == (5, 5)
    assert (d["aop_score"], d["cop_score"]) == (29.36, 43.0)
    assert d["is_current"] is True and d["parse_warnings"] == []


def test_sierra_date_with_revision_note_and_two_digit_revision(html):
    """The page says 'February 2026 (Rev.2: July 2026)' and '(Revision 02: July 2026)'."""
    d = parse_vehicle_page(html["tata-sierra"])
    assert d["external_id"] == "tata-sierra"
    assert d["assessed_on_text"] == "February 2026"
    assert (d["revision"], d["revision_text"]) == (2, "July 2026")
    assert (d["adult_stars"], d["child_stars"]) == (5, 5)
    assert (d["aop_score"], d["cop_score"]) == (31.14, 44.73)
    assert d["parse_warnings"] == []


def test_mapping_keys_match_the_ids_real_pages_report(html):
    """A typo in mapping.py would silently leave a car with no rating. Check the slugs we have pages for."""
    from app.bncap.mapping import BNCAP_TO_MODEL
    for name in ("dzire", "nexon", "mahindra-xuv-3xo"):
        assert parse_vehicle_page(html[name])["external_id"] in BNCAP_TO_MODEL
