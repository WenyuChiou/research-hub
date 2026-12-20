"""Local citation checks must preserve the quoted result and its provenance."""

import pytest

from research_hub.citation_verifier import (
    _check_quote_against_sources,
    _render_obsidian_usage_block,
    extract_manuscript_citations,
    verify_manuscript_citations,
)


@pytest.mark.parametrize(("quote", "source", "expected"), [
    ("洪水風險顯著降低", "研究指出洪水風險顯著降低。", True),
    ("洪水增加 30%", "洪水降低 30%", False),
    ("There was a significant effect on flood risk.", "There was not a significant effect on flood risk.", False),
    ("The effect increased by 15% after the intervention.", "The effect increased by 75% after the intervention.", False),
    ("p < 0.05", "p > 0.05", False),
    ("5%", "15%", False),
    ("5%", "−5%", False),
    ("5", "5\u202f%", False),
    ("5", "5 ‰", False),
    ("5 %", "5\u202f%", True),
    ("élevé", "surélevé", False),
    ("effect", "éeffect", False),
    ("effect", "effecté", False),
    ("κίνδυνος", "ακίνδυνος", False),
    ("élevé", "surélevé puis élevé", True),
    ("5%", "風險降低5%以上", True),
    ("リスク", "洪水リスク低下", True),
    ("significant effect", "insignificant effect", False),
    ("café flood depth", "The cafe\u0301\nflood   depth changed.", True),
    ("24% across coastal gauges", "Reduced error by 24% across coastal gauges.", True),
    ("24% across coastal gauges", "coastal gauges", False),
])
def test_local_quotation_preserves_the_result(quote, source, expected):
    assert _check_quote_against_sources(quote, [source]) is expected


def _audit(tmp_path, quote):
    ms = tmp_path / "paper.md"
    ms.write_text(
        "# Results\n\nFlood risk changed (Smith, 2023).\n\n# References\n\n"
        "[1] Smith, J. (2023). Urban flood models. Journal of Hydrology. 10.1000/urban\n",
        encoding="utf-8",
    )
    return verify_manuscript_citations(
        tmp_path, manuscript=ms, zotero_mode="off",
        enrichment={"assessments": [
            {"occurrence_id": "occ-1", "verdict": "supported", "evidence_quote": quote},
        ]},
    )


@pytest.mark.parametrize("quote", ["élevé", "5"])
def test_word_and_percentage_fragments_cannot_support_a_claim(tmp_path, quote):
    sources = tmp_path / "sources"
    sources.mkdir()
    (sources / "smith.md").write_text(
        "---\ndoi: 10.1000/urban\n---\nTerrain surélevé de 5\u202f%.", encoding="utf-8",
    )
    report = _audit(tmp_path, quote)
    assert report["occurrences"][0]["quote_verified"] is False
    assert report["summary"]["supported"] == 0
    assert report["summary"]["quote_warnings"] == 1


def test_prior_sync_is_not_independent_evidence(tmp_path):
    raw = tmp_path / "raw"
    raw.mkdir()
    quote = "Flood exposure fell by seventy percent"
    note = raw / "smith.md"
    block = _render_obsidian_usage_block("older-paper", [{"evidence_quote": quote}])
    content = f"---\ndoi: 10.1000/urban\n---\nIndependent note.\n{block}\n其他地區風險降低。"
    note.write_text(content, encoding="utf-8")
    report = _audit(tmp_path, quote)
    assert report["occurrences"][0]["quote_verified"] is False
    assert report["summary"]["nuance_needed"] == report["summary"]["quote_warnings"] == 1
    assert _audit(tmp_path, "其他地區風險降低")["occurrences"][0]["quote_verified"] is True
    assert note.read_text(encoding="utf-8") == content


def test_same_title_conflicting_doi_cannot_verify_quote(tmp_path):
    sources = tmp_path / "sources"
    sources.mkdir()
    (sources / "smith.md").write_text(
        "---\ntitle: Urban flood models\nyear: 2023\ndoi: 10.1000/other\n---\nResult from another paper.",
        encoding="utf-8",
    )
    result = _audit(tmp_path, "Result from another paper.")
    assert result["occurrences"][0]["quote_verified"] is None
    assert result["summary"]["unverified_no_fulltext"] == 1
    assert result["summary"]["supported"] == 0


def test_no_text_for_supplied_quote_is_unknown(tmp_path):
    result = _audit(tmp_path, "An inaccessible passage")
    assert result["occurrences"][0]["quote_verified"] is None
    assert result["summary"]["unverified_no_fulltext"] == 1
    assert result["summary"]["quote_warnings"] == 1


def test_author_year_ambiguity_does_not_select_first_paper(tmp_path):
    ms = tmp_path / "paper.md"
    ms.write_text(
        "Flood risk changed (Smith, 2023).\n\n# References\n\n"
        "[1] Smith, J. (2023). Urban flood models. Hydrology. 10.1000/urban\n"
        "[2] Smith, J. (2023). Rural flood impacts. Science. 10.1000/rural\n",
        encoding="utf-8",
    )
    result = verify_manuscript_citations(tmp_path, manuscript=ms, zotero_mode="off")
    assert result["occurrences"][0]["ref_id"] is None
    assert result["summary"]["cited_not_in_references"] == 1
    assert any("Ambiguous" in w for w in result["warnings"])


def test_stale_assessment_cannot_override_conflicting_doi(tmp_path):
    _audit(tmp_path, "Sample")
    result = verify_manuscript_citations(
        tmp_path, manuscript="paper.md", zotero_mode="off",
        enrichment={"assessments": [
            {"occurrence_id": "occ-1", "doi": "10.1000/other", "verdict": "supported"},
        ]},
    )
    assert result["summary"]["supported"] == 0
    assert result["summary"]["unverified_no_fulltext"] == 1
    assert any("conflicting" in w for w in result["warnings"])


@pytest.mark.parametrize(("quote", "source"), [
    ("5%", ".5%"), ("5%", "− 5%"), (".05", "2.05"), ("05", "0.05"),
])
def test_partial_decimal_or_signed_number_is_not_a_match(quote, source):
    assert not _check_quote_against_sources(quote, [source])


def test_synced_header_does_not_turn_missing_text_into_a_mismatch(tmp_path):
    from research_hub.citation_verifier import sync_manuscript_citations

    raw = tmp_path / "raw"
    raw.mkdir()
    quote = "The estimates are uncertain."
    assert _audit(tmp_path, quote)["summary"]["unverified_no_fulltext"] == 1
    kwargs = dict(
        manuscript="paper.md", zotero_mode="off", offline_trust_identifiers=True,
        apply=True, enrichment={"assessments": [
            {"occurrence_id": "occ-1", "verdict": "supported", "evidence_quote": quote},
        ]},
    )
    assert sync_manuscript_citations(tmp_path, **kwargs)["ok"]
    note, = raw.rglob("*.md")
    before = note.read_bytes()
    assert _audit(tmp_path, quote)["summary"]["unverified_no_fulltext"] == 1
    assert sync_manuscript_citations(tmp_path, **kwargs)["ok"]
    assert before == note.read_bytes()
    with note.open("a", encoding="utf-8") as handle:
        handle.write(f"\n## Source excerpt\n{quote}\n")
    assert _audit(tmp_path, quote)["occurrences"][0]["quote_verified"] is True


def test_version_conflict_beats_equal_doi():
    from research_hub.citation_verifier import _ref_matches_record

    ref = {"arxiv_id": "2501.12345v1", "doi": "10.1000/example"}
    assert not _ref_matches_record(ref, {**ref, "arxiv_id": "2501.12345v2"})
    assert _ref_matches_record(ref, {"doi": ref["doi"], "url": "https://example.org/2025.6789"})


@pytest.mark.parametrize("field", ["ref_key", "ref_id", "cite_key"])
def test_positional_match_cannot_override_another_reference(tmp_path, field):
    _audit(tmp_path, "Sample")
    result = verify_manuscript_citations(
        tmp_path, manuscript="paper.md", zotero_mode="off",
        enrichment={"assessments": [
            {"occurrence_id": "occ-1", field: "other2024", "verdict": "supported"},
        ]},
    )
    assert result["summary"]["supported"] == 0
    assert result["summary"]["unverified_no_fulltext"] == 1


def test_preserve_author_year_suffix_and_distinct_numbered_works(tmp_path):
    ms = tmp_path / "paper.md"
    ms.write_text(
        "Flood risk changed (Smith, 2023b).\n\n# References\n\n"
        "[1] Smith, J. (2023a). Urban flood models. Hydrology.\n"
        "[2] Smith, J. (2023c). Urban flood models in Europe. Science.\n",
        encoding="utf-8",
    )
    result = verify_manuscript_citations(tmp_path, manuscript=ms, zotero_mode="off")
    assert len(result["references"]) == 2
    assert result["occurrences"][0]["ref_id"] is None
    ms.write_text(ms.read_text(encoding="utf-8").replace("2023c", "2023b"), encoding="utf-8")
    result = verify_manuscript_citations(tmp_path, manuscript=ms, zotero_mode="off")
    assert result["occurrences"][0]["ref_id"] == "ref-2"


def test_rendered_suffix_survives_doi_merge_with_unsuffixed_bibtex(tmp_path):
    ms = tmp_path / "paper.md"
    ms.write_text(
        "Urban (Smith, 2023a). Rural (Smith, 2023b). Unknown (Smith, 2023c).\n\n# References\n\n"
        "[1] Smith, J. (2023a). Urban flood models. Hydrology. 10.1000/urban\n"
        "[2] Smith, J. (2023b). Rural flood models. Hydrology. 10.1000/rural\n",
        encoding="utf-8",
    )
    bib = tmp_path / "paper.bib"
    bib.write_text(
        "@article{rural, author={Smith, J.}, year={2023}, doi={10.1000/rural}}\n"
        "@article{urban, author={Smith, J.}, year={2023}, doi={10.1000/urban}}\n",
        encoding="utf-8",
    )
    result = verify_manuscript_citations(tmp_path, manuscript=ms, bib=bib, zotero_mode="off")
    assert [r["year"] for r in result["references"]] == ["2023", "2023"]
    assert [o["year_hint"] for o in result["occurrences"]] == ["2023a", "2023b", "2023c"]
    assert [o["ref_id"] for o in result["occurrences"]] == ["urban", "rural", None]
    assert result["summary"]["cited_not_in_references"] == 1
    assert not result["uncited_references"]


def _title_merge(tmp_path, entries, rendered):
    bib = tmp_path / "paper.bib"
    bib.write_text("\n".join(entries), encoding="utf-8")
    ms = tmp_path / "paper.md"
    ms.write_text(
        "Urban (Smith, 2023a). Rural (Smith, 2023b).\n\n# References\n\n"
        + "\n".join(f"[{n}] {text}" for n, text in enumerate(rendered, 1)),
        encoding="utf-8",
    )
    return extract_manuscript_citations(ms, bib_path=bib)


@pytest.mark.parametrize("doi_in_bib", [True, False])
def test_title_merge_reconciles_unique_compatible_labels(tmp_path, doi_in_bib):
    identifier = ", doi={10.1000/urban}" if doi_in_bib else ""
    link = "" if doi_in_bib else " 10.1000/urban"
    result = _title_merge(tmp_path, [
        "@article{long, author={Smith, J.}, year={2023}, title={Urban models in Europe}}",
        "@article{short, author={Smith, J.}, year={2023}, title={Urban Models}" + identifier + "}",
    ], [
        "Smith, J. (2023a). Urban models. Hydrology." + link,
        "Smith, J. (2023b). Urban models in Europe. Science.",
    ])
    assert [o["ref_id"] for o in result["occurrences"]] == ["short", "long"]
    assert [(r["ref_number"], r["doi"]) for r in result["references"]] == [(2, ""), (1, "10.1000/urban")]


def test_title_merge_requires_unique_compatible_identity_on_both_sides(tmp_path):
    bib = "@article{urban, author={Smith, J.}, year={2023}, title={Urban models}, doi={10.1000/urban}}"
    rendered = "Smith, J. (2023a). Urban models. Hydrology."
    for entries, texts in [
        ([bib], [rendered, rendered.replace("2023a", "2023b")]),
        ([bib, bib.replace("urban", "duplicate")], [rendered]),
        ([bib], [rendered + " 10.1000/other"]),
        ([bib], [rendered.replace("Smith", "Jones")]),
        ([bib.replace("2023", "2023b")], [rendered]),
        ([bib.replace("2023", "2022")], [rendered]),
    ]:
        result = _title_merge(tmp_path, entries, texts)
        assert len(result["references"]) == len(entries) + len(texts)


def test_strong_identity_beats_earlier_title_candidate(tmp_path):
    result = _title_merge(tmp_path, [
        "@article{other, author={Smith, J.}, year={2023a}, title={Urban models}}",
        "@article{right, author={Smith, J.}, year={2023}, title={Urban models}, doi={10.1000/urban}}",
    ], ["Smith, J. (2023a). Urban models. Hydrology. 10.1000/urban"])
    assert [(r["ref_id"], r["ref_number"]) for r in result["references"]] == [("other", None), ("right", 1)]


@pytest.mark.parametrize("author", ["Smith", "Jones"])
def test_fuzzy_title_cannot_consume_later_exact_bibliography_match(tmp_path, author):
    result = _title_merge(tmp_path, [
        "@article{urban, author={Smith, J.}, year={2023}, title={Urban models}, doi={10.1000/urban}}",
    ], [
        f"{author}, J. (2023). Urban models in Europe. Science.",
        "Smith, J. (2023a). Urban models. Hydrology.",
    ])
    assert result["occurrences"][0]["ref_id"] == "urban"
    assert [(r["ref_number"], r["doi"]) for r in result["references"]] == [(2, "10.1000/urban"), (1, "")]


def test_title_merge_prefers_exact_title_when_another_title_is_a_superset(tmp_path):
    result = _title_merge(tmp_path, [
        "@article{long, author={Smith, J.}, year={2023}, title={Urban models in Europe}}",
        "@article{short, author={Smith, J.}, year={2023}, title={Urban models}, doi={10.1000/urban}}",
    ], ["Smith, J. (2023). Urban models. Hydrology."])
    assert [(r["ref_id"], r["ref_number"]) for r in result["references"]] == [("long", None), ("short", 1)]


@pytest.mark.parametrize("author", [
    "Smith J.", "Smith J. A.", "Smith J.A.", "Smith J.-A.", "Smith J., Jones K.",
    "Smith J. et al.", "Smith, Jane", "Jane Smith", "Jane O Smith", "J. Smith", "J. Smith, A. Chen",
])
def test_numbered_citations_keep_metadata_with_surname_first_initials(tmp_path, author):
    ms = tmp_path / "paper.md"
    ms.write_text(
        "Urban [1]. Also (Smith, 2023a).\n\n# References\n\n"
        f"[1] {author} (2023a). Urban models. Hydrology.\n", encoding="utf-8",
    )
    bib = tmp_path / "paper.bib"
    bib.write_text(
        "@article{urban, author={Smith, Jane}, year={2023}, title={Urban models}, doi={10.1000/urban}}",
        encoding="utf-8",
    )
    result = extract_manuscript_citations(ms, bib_path=bib)
    assert [o["ref_id"] for o in result["occurrences"]] == ["urban", "urban"]
    ref, = result["references"]
    assert (ref["year"], ref["doi"]) == ("2023", "10.1000/urban")
    assert not result["uncited_references"]


@pytest.mark.parametrize("name", ["Smith, Jane", "Smith J."])
def test_initials_do_not_make_different_authors_interchangeable(tmp_path, name):
    result = _title_merge(tmp_path, [
        "@article{smith, author={" + name + "}, year={2023}, title={Urban models}, doi={10.1000/urban}}",
    ], ["Jones J. (2023). Urban models. Hydrology."])
    assert len(result["references"]) == 2
    assert not result["references"][1]["doi"]


@pytest.mark.parametrize(("author", "surname"), [
    ("Smith J.", "Smith"), ("Öztürk İ.", "Öztürk"), ("Jane LI.", "Li"),
])
def test_vancouver_initials_keep_the_numbered_paper(tmp_path, author, surname):
    bib = tmp_path / "paper.bib"
    bib.write_text(
        "@article{paper, author={" + surname + ", Jane}, year={2023}, "
        "title={Urban models}, doi={10.1000/urban}}", encoding="utf-8",
    )
    ms = tmp_path / "paper.md"
    ms.write_text(f"Urban [1].\n\n# References\n\n[1] {author} Urban models. Hydrology. 2023.\n", encoding="utf-8")
    result = extract_manuscript_citations(ms, bib_path=bib)
    assert result["occurrences"][0]["ref_id"] == "paper"
    assert result["references"][0]["doi"] == "10.1000/urban"


def _surname_citations(tmp_path, authors, text):
    ms, bib = tmp_path / "paper.md", tmp_path / "paper.bib"
    ms.write_text(text, encoding="utf-8")
    bib.write_text("".join(
        f"@article{{ref{i}, author={{{name}}}, year={{2023}}, title={{Study {i}}}, doi={{10.1000/example{i}}}}}\n"
        for i, name in enumerate(authors)
    ), encoding="utf-8")
    result = extract_manuscript_citations(ms, bib_path=bib)
    return [o["ref_id"] for o in result["occurrences"]]


@pytest.mark.parametrize(("author", "surname"), [("Al Gore", "Gore"), ("Van Nguyen", "Nguyen"),
                                                 ("João da Silva", "Silva"), ("da Silva, João", "Silva")])
def test_human_name_variants_keep_author_year_and_numbered_links(tmp_path, author, surname):
    assert _surname_citations(tmp_path, [author], f"See ({surname}, 2023).") == ["ref0"]
    assert _surname_citations(
        tmp_path, [author], f"See [1].\n\n# References\n\n[1] {surname}, A. (2023). Study 0. Science."
    ) == ["ref0"]


def test_short_surname_match_requires_a_unique_author_and_exact_names_win(tmp_path):
    names = ["João da Silva", "Maria de Silva"]
    text = "See (Silva, 2023). Also (da Silva, 2023). And (de Silva, 2023)."
    assert _surname_citations(tmp_path, names, text) == [None, "ref0", "ref1"]
    assert _surname_citations(tmp_path, names + ["Eva Silva"], text) == ["ref2", "ref0", "ref1"]
    assert _surname_citations(tmp_path, ["João da Silva"], "See (de Silva, 2023).") == [None]
    assert _surname_citations(
        tmp_path, ["João da Silva", "Jane Jones and Eva Silva"], "See (Silva, 2023)."
    ) == ["ref0"]


def test_omitted_particle_requires_an_unambiguous_exact_title(tmp_path):
    bib = "@article{urban, author={João da Silva}, year={2023}, title={Urban models}, doi={10.1000/urban}}"
    rendered = "Silva J. (2023a). Urban models. Hydrology."
    result = _title_merge(tmp_path, [bib], [rendered])
    assert [(r["ref_number"], r["doi"]) for r in result["references"]] == [(1, "10.1000/urban")]
    for entries, text in [
        ([bib], "de " + rendered),
        ([bib], rendered.replace("Urban models", "Urban models in Europe")),
        ([bib, bib.replace("urban", "other").replace("da Silva", "de Silva")], rendered),
    ]:
        result = _title_merge(tmp_path, entries, [text])
        assert len(result["references"]) == len(entries) + 1


def test_exact_surname_beats_an_optional_particle_in_title_matching(tmp_path):
    bib = "@article{urban, author={João da Silva}, year={2023}, title={Urban models}, doi={10.1000/urban}}"
    bare = bib.replace("urban", "bare").replace("João da", "Eva")
    result = _title_merge(tmp_path, [bib, bare], ["Silva J. (2023a). Urban models. Hydrology."])
    assert [(r["ref_id"], r["ref_number"]) for r in result["references"]] == [("urban", None), ("bare", 1)]


@pytest.mark.parametrize(("name", "display"), [("O'Connor", "O’Connor"), ("García-Ruiz", "García‑Ruiz")])
def test_typographic_name_variants_do_not_drop_numbered_dois(tmp_path, name, display):
    assert _surname_citations(
        tmp_path, [f"{name}, Alex"], f"See [1].\n\n# References\n\n[1] {display}, A. (2023). Study 0. Science."
    ) == ["ref0"]


def test_rendered_particle_matches_without_rewriting_bibtex_author(tmp_path):
    ids = _surname_citations(tmp_path, ["Silva, João"],
        "See [1]. Also (da Silva, 2023a).\n\n# References\n\n[1] da Silva, J. (2023a). Study 0. Science.")
    assert ids == ["ref0", "ref0"]


def test_compound_particle_can_start_a_sentence(tmp_path):
    assert _surname_citations(
        tmp_path, ["Joost van der Meer", "Jan Meer"], "See (Van der Meer, 2023). And (Meer, 2023).",
    ) == ["ref0", "ref1"]
    assert _surname_citations(
        tmp_path, ["Joost van der Meer", "Jan Meer"], "Van der Meer (2023) reported the outcome.",
    ) == ["ref0"]
