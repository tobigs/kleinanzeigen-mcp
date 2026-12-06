"""Pure helpers: title matching, spec terms, JAXB unwrapping and categories."""

from kleinanzeigen import api, categories, matching, summaries


def test_tokens_split_fused_model_codes():
    assert matching.tokens("Gigabyte RTX4070 Windforce") == {"gigabyte", "rtx", "4070", "windforce"}
    assert matching.tokens("Grün") == {"grun"}


def test_a_number_with_its_unit_matches_however_it_is_spelled():
    forms = matching.term_forms("128 GB")
    for title in ("iPhone 13 128GB", "iPhone 13 128 GB", "iPhone 13 128gb"):
        assert matching.has_term(matching.tokens(title), forms), title
    assert not matching.has_term(matching.tokens("iPhone 13 256GB"), forms)


def test_exclude_matches_words_and_compound_tails_but_not_prefixes():
    pro = matching.term_forms("pro")
    assert matching.has_term(matching.tokens("iPhone 13 Pro"), pro)
    assert not matching.has_term(matching.tokens("Intel Prozessor"), pro)
    assert matching.has_term(matching.tokens("USB Ladekabel"), matching.term_forms("kabel"))


def test_numeric_and_short_terms_do_not_match_as_suffixes():
    # exclude=["7"] to drop older Fenix 7 must not drop "47 mm"
    assert not matching.has_term(matching.tokens("Garmin Fenix 8 47 mm"), matching.term_forms("7"))
    assert matching.has_term(matching.tokens("Garmin Fenix 7 47 mm"), matching.term_forms("7"))
    assert not matching.has_term(matching.tokens("iPhone 13 128GB"), matching.term_forms("8"))
    # "mm" inside "47mm" must not match "programm"
    assert not matching.has_term(matching.tokens("Fenix 47 Programm"), matching.term_forms("47mm"))


def test_term_forms_support_pipe_alternatives():
    sapphire = matching.term_forms("sapphire|saphir|saphire")
    for title in ("Garmin Fenix 8 Sapphire", "Garmin Fenix 8 Saphir", "Garmin Fenix 8 Saphire"):
        assert matching.has_term(matching.tokens(title), sapphire), title
    assert not matching.has_term(matching.tokens("Garmin Fenix 8 AMOLED"), sapphire)


def test_query_forms_match_number_unit_either_way():
    for query in ("Garmin Fenix 8 47mm", "Garmin Fenix 8 47 mm"):
        forms = matching.query_forms(query)
        for title in ("Garmin Fenix 8 47mm AMOLED", "Garmin fēnix® 8 – 47 mm AMOLED"):
            toks = matching.tokens(title)
            assert all(any(form <= toks for form in f) for f in forms), (query, title)
        for bad in ("Garmin Fenix 7 47mm", "Garmin Fenix 8 51mm"):
            toks = matching.tokens(bad)
            assert not all(any(form <= toks for form in f) for f in forms), (query, bad)


def test_jaxb_values_and_namespaced_collections_unwrap():
    assert api.unwrap({"value": 3}) == 3 and api.unwrap(None, "x") == "x"
    assert api.collection({"{http://x/v1}ads": {"value": {"ad": []}}}, "ads") == {"ad": []}


def test_descriptions_lose_their_html():
    assert summaries.clean_description("Zeile 1<br />Zeile 2 &amp; mehr<b></b>") == "Zeile 1\nZeile 2 & mehr"


def test_categories_resolve_by_id_or_name():
    assert categories.resolve(225) == 225
    assert categories.resolve("PC-Zubehör & Software") == 225
    assert categories.resolve("handy") == 173
