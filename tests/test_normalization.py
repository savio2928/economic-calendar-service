from econ_calendar.normalize import extract_period, gdp_release_type, make_event_id, parse_month_year


def test_event_ids_match_prd_examples(catalog):
    assert catalog.event_id("cpi", "2026-11") == "BLS:CPI:2026-11"
    assert catalog.event_id("employment_situation", "2026-11") == "BLS:EMPLOYMENT_SITUATION:2026-11"
    assert catalog.event_id("gdp", "2026-Q3", "SECOND") == "BEA:GDP:2026-Q3:SECOND"
    assert catalog.event_id("fomc_decision", "2026-12-09") == "FED:FOMC_DECISION:2026-12-09"
    assert catalog.event_id("fomc_minutes", "2026-10-28") == "FED:FOMC_MINUTES:2026-10-28"
    assert catalog.event_id("retail_sales", "2026-11") == "CENSUS:RETAIL_SALES:2026-11"
    assert make_event_id("bls", "cpi", "2026-11") == "BLS:CPI:2026-11"


def test_period_extraction():
    assert extract_period("Personal Income and Outlays, October 2026", "month")[0] == "2026-10"
    p, notes = extract_period("Personal Income and Outlays, September and October 2026", "month")
    assert p == "2026-10" and notes["combined_months"] == ["2026-09", "2026-10"]
    p, notes = extract_period("Personal Income and Outlays, December 2026 and January 2027", "month")
    assert p == "2027-01" and notes["combined_months"] == ["2026-12", "2027-01"]
    assert extract_period("GDP (Advance Estimate), 4th Quarter and Year 2026", "quarter")[0] == "2026-Q4"
    assert extract_period("GDP (Second Estimate) and Corporate Profits, 3rd Quarter 2026", "quarter")[0] == "2026-Q3"
    assert extract_period("Employment Cost Index for the third quarter of 2026", "quarter")[0] == "2026-Q3"
    assert extract_period("Employment Cost Index", "quarter")[0] is None
    assert parse_month_year("October 2025") == "2025-10"


def test_gdp_release_types():
    assert gdp_release_type("GDP (Advance Estimate), 2nd Quarter 2026") == "ADVANCE"
    assert gdp_release_type("GDP (Second Estimate) and Corporate Profits, 3rd Quarter 2026") == "SECOND"
    assert gdp_release_type("GDP (Third Estimate), Industries, Corporate Profits") == "THIRD"
    assert gdp_release_type("Gross Domestic Product, 2nd Quarter 2026 (Updated Estimate), GDP by Industry") == "UPDATED"


def test_importance_from_config(catalog):
    assert catalog.importance("cpi") == 5
    assert catalog.importance("gdp", "ADVANCE") == 5
    assert catalog.importance("gdp", "SECOND") == 4
    assert catalog.importance("ppi") == 4
    assert catalog.importance("fomc_minutes") == 4


def test_title_matching(catalog):
    assert catalog.match("bls", "Consumer Price Index for October 2026") == "cpi"
    assert catalog.match("bls", "Employment Situation for November 2026") == "employment_situation"
    assert catalog.match("bls", "The Employment Situation for November 2026") == "employment_situation"
    assert catalog.match("bea", "GDP by County and Personal Income by County, 2025") is None
    assert catalog.match("bea", "Gross Domestic Product by County and Personal Income by County, 2024") is None
    assert catalog.match("bea", "GDP (Third Estimate), Industries, Corporate Profits, State GDP, and State Personal Income, 3rd Quarter 2026") == "gdp"
    assert catalog.match("bea", "U.S. International Trade in Goods and Services, Annual Update") is None
    assert catalog.match("census", "U.S. International Trade in Goods and Services") == "international_trade"
    assert catalog.match("census", "New Residential Construction (Building Permits, Housing Starts, and Housing Completions)") == "housing_starts"


def test_parser_trust_gating(ppi_unvalidated, catalog):
    assert catalog.parser_for("cpi") == "bls_cpi"
    assert catalog.parser_for("ppi") is None              # synthetic fixture only (downgraded here)
    assert catalog.parser_status("ppi") == "implemented_unvalidated"
    assert catalog.parser_for("employment_cost_index") is None
    assert catalog.parser_status("employment_cost_index") == "unsupported"
