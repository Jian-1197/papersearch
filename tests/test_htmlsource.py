"""HTML projection regression tests: tables, headers, subtables, and captions."""

from __future__ import annotations

from paperx import htmlsource


def _wrap(body: str) -> str:
    return f'<article class="ltx_document"><section class="ltx_section"><h2>1 Results</h2>{body}</section></article>'


class TestCssTabular:
    def test_resizebox_span_tabular_extracted(self):
        """LaTeXML emits <span class='ltx_tabular'> inside \\resizebox/\\adjustbox;
        it holds full cell data and must not be misclassified as an image table."""
        markup = _wrap(
            '<figure class="ltx_table" id="S4.T1">'
            '<figcaption class="ltx_caption">Table 1: Main results.</figcaption>'
            '<div class="ltx_inline-block ltx_transformed_outer">'
            '<span class="ltx_transformed_inner">'
            '<span class="ltx_tabular">'
            '<span class="ltx_tbody">'
            '<span class="ltx_tr">'
            '<span class="ltx_td ltx_rowspan ltx_rowspan_2">Method</span>'
            '<span class="ltx_td ltx_colspan ltx_colspan_2">Polyp</span>'
            '</span>'
            '<span class="ltx_tr">'
            '<span class="ltx_td">Clinic</span>'
            '<span class="ltx_td">Colon</span>'
            '</span>'
            '<span class="ltx_tr">'
            '<span class="ltx_td">UNet</span>'
            '<span class="ltx_td">92.11</span>'
            '<span class="ltx_td">83.95</span>'
            '</span>'
            '</span></span></span></div></figure>'
        )
        doc = htmlsource.project(markup)
        assert len(doc.tables) == 1
        tbl = doc.tables[0]
        assert tbl.extractable is True
        assert tbl.id == "S4.T1"
        assert tbl.rows == 2
        assert tbl.columns == 3
        lines = tbl.markdown.splitlines()
        assert lines[0] == "| Method | Polyp / Clinic | Polyp / Colon |"
        assert lines[2] == "| UNet | 92.11 | 83.95 |"

    def test_true_image_table_stays_unextractable(self):
        markup = _wrap(
            '<figure class="ltx_table" id="S1.T9">'
            '<img src="2401.00001v1/table9.png"/>'
            '</figure>'
        )
        doc = htmlsource.project(markup)
        assert len(doc.tables) == 1
        assert doc.tables[0].extractable is False
        assert "no extractable cells" in doc.markdown


class TestMultiRowHeadersAndSpans:
    def test_thead_multirow_folding_propagates_colspan_and_dedups_rowspan(self):
        """_own_rows(thead) used to return [] so head_rows was always 0."""
        markup = _wrap(
            '<figure class="ltx_table" id="S4.T3">'
            '<figcaption class="ltx_caption">Table 3: Ablation.</figcaption>'
            '<table><thead>'
            '<tr><th rowspan="2">Init. Weight</th><th colspan="2">ISIC17</th><th colspan="2">ISIC18</th></tr>'
            '<tr><th>mIoU</th><th>DSC</th><th>mIoU</th><th>DSC</th></tr>'
            '</thead><tbody>'
            '<tr><td>VMamba-S</td><td>80.23</td><td>89.03</td><td>81.35</td><td>89.71</td></tr>'
            '</tbody></table></figure>'
        )
        doc = htmlsource.project(markup)
        tbl = doc.tables[0]
        lines = tbl.markdown.splitlines()
        assert lines[0] == "| Init. Weight | ISIC17 / mIoU | ISIC17 / DSC | ISIC18 / mIoU | ISIC18 / DSC |"
        assert lines[2] == "| VMamba-S | 80.23 | 89.03 | 81.35 | 89.71 |"
        assert tbl.rows == 2

    def test_guessed_thead_does_not_swallow_numeric_data_row(self):
        """LaTeXML ltx_guessed_headers sometimes puts the first numeric data row in thead."""
        markup = _wrap(
            '<figure class="ltx_table" id="S4.T2">'
            '<figcaption class="ltx_caption">Table 2: Scores.</figcaption>'
            '<span class="ltx_tabular"><span class="ltx_thead">'
            '<span class="ltx_tr"><span class="ltx_td ltx_th_column">Methods</span>'
            '<span class="ltx_td ltx_th_column">Spleen</span>'
            '<span class="ltx_td ltx_th_column">Liver</span></span>'
            '<span class="ltx_tr"><span class="ltx_td ltx_th_column">nn-UNet</span>'
            '<span class="ltx_td ltx_th_column">0.965</span>'
            '<span class="ltx_td ltx_th_column">0.959</span></span>'
            '</span><span class="ltx_tbody">'
            '<span class="ltx_tr"><span class="ltx_td">SwinUNETR</span>'
            '<span class="ltx_td">0.952</span><span class="ltx_td">0.950</span></span>'
            '</span></span></figure>'
        )
        doc = htmlsource.project(markup)
        lines = doc.tables[0].markdown.splitlines()
        assert lines[0] == "| Methods | Spleen | Liver |"
        assert lines[2] == "| nn-UNet | 0.965 | 0.959 |"
        assert lines[3] == "| SwinUNETR | 0.952 | 0.950 |"

    def test_tbody_rowspan_header_and_three_row_header(self):
        markup = _wrap(
            '<figure class="ltx_table" id="S4.T1">'
            '<figcaption class="ltx_caption">Table 1: 3-row header.</figcaption>'
            '<table><tbody>'
            '<tr><td rowspan="3">Model</td><td colspan="2">Partially-labeled</td></tr>'
            '<tr><td colspan="2">dataset</td></tr>'
            '<tr><td>Sub1</td><td>Sub2</td></tr>'
            '<tr><td>PaNN</td><td>85.1</td><td>88.2</td></tr>'
            '</tbody></table></figure>'
        )
        doc = htmlsource.project(markup)
        lines = doc.tables[0].markdown.splitlines()
        assert lines[0] == "| Model | Partially-labeled / dataset / Sub1 | Partially-labeled / dataset / Sub2 |"
        assert lines[2] == "| PaNN | 85.1 | 88.2 |"

    def test_tbody_ltx_th_column_continuation_after_thead(self):
        """Matches 1706.03762 S4.T1 ('Sequential' in thead, 'Operations' in tbody)."""
        markup = _wrap(
            '<figure class="ltx_table" id="S4.T1">'
            '<figcaption class="ltx_caption">Table 1.</figcaption>'
            '<table><thead>'
            '<tr><th class="ltx_th_column">Layer Type</th><th class="ltx_th_column">Sequential</th></tr>'
            '</thead><tbody>'
            '<tr><th class="ltx_th_row"></th><th class="ltx_th_column">Operations</th></tr>'
            '<tr><th class="ltx_th_row">Self-Attention</th><td>$O(1)$</td></tr>'
            '</tbody></table></figure>'
        )
        doc = htmlsource.project(markup)
        lines = doc.tables[0].markdown.splitlines()
        assert lines[0] == "| Layer Type | Sequential / Operations |"
        assert lines[2] == "| Self-Attention | $O(1)$ |"

    def test_section_divider_row_in_tbody_not_folded_into_header(self):
        markup = _wrap(
            '<figure class="ltx_table" id="A1.T7">'
            '<figcaption class="ltx_caption">Table 7.</figcaption>'
            '<table><tbody>'
            '<tr><td>Road</td><td>Sidewalk</td><td>Building</td></tr>'
            '<tr><td colspan="3">Validation set</td></tr>'
            '<tr><td>97.1</td><td>78.2</td><td>89.0</td></tr>'
            '</tbody></table></figure>'
        )
        doc = htmlsource.project(markup)
        lines = doc.tables[0].markdown.splitlines()
        assert lines[0] == "| Road | Sidewalk | Building |"
        assert lines[2] == "| Validation set |  |  |"

    def test_compound_rowspan_and_colspan_in_body_is_consistent(self):
        """A body cell with both rowspan=2 and colspan=2 must keep the trailing
        spanned column empty on every row rather than repeating text across cols."""
        markup = _wrap(
            '<figure class="ltx_table" id="T1">'
            '<figcaption class="ltx_caption">Table 1.</figcaption>'
            '<table><thead><tr><th>A</th><th>B</th><th>Score</th></tr></thead><tbody>'
            '<tr><td rowspan="2" colspan="2">Merged</td><td>1.0</td></tr>'
            '<tr><td>2.0</td></tr>'
            '</tbody></table></figure>'
        )
        doc = htmlsource.project(markup)
        lines = doc.tables[0].markdown.splitlines()
        assert lines[2] == "| Merged |  | 1.0 |"
        assert lines[3] == "| Merged |  | 2.0 |"


class TestMultiTableAndNestedTables:
    def test_sibling_tables_have_distinct_captions_in_markdown_and_json(self):
        # ResNet S4.T5: each table ends with its own caption outside the wrapper div.
        markup = _wrap(
            '<figure class="ltx_table" id="S4.T5">'
            '<div><table id="T4"><tr><td>single</td><td>4.49</td></tr></table></div>'
            '<figcaption class="ltx_caption">Table 4: Single model</figcaption>'
            '<div><table id="T5"><tr><td>ensemble</td><td>3.57</td></tr></table></div>'
            '<figcaption class="ltx_caption">Table 5: Ensembles</figcaption>'
            '</figure>'
        )
        doc = htmlsource.project(markup)
        assert [(t.id, t.caption) for t in doc.tables] == [
            ("T4", "Table 4: Single model"), ("T5", "Table 5: Ensembles")
        ]
        assert doc.markdown.index("Table 4") < doc.markdown.index("4.49")
        assert doc.markdown.index("4.49") < doc.markdown.index("Table 5") < doc.markdown.index("3.57")
        assert doc.to_dict()["tables"][1]["caption"] == "Table 5: Ensembles"
        hidden = htmlsource.project(markup, keep_captions=False)
        assert "Table 5" not in hidden.markdown and hidden.tables == doc.tables

    def test_leading_captions_do_not_leak_across_nested_tables(self):
        markup = _wrap(
            '<figure class="ltx_table"><figcaption>Parent</figcaption>'
            '<figure class="ltx_table" id="T">'
            '<figcaption><span class="ltx_caption">Left</span></figcaption>'
            '<span class="ltx_tabular"><span class="ltx_tr"><span class="ltx_td">A</span></span></span>'
            '<figcaption>Right</figcaption><table><tr><td>B</td></tr></table>'
            '</figure></figure>'
        )
        doc = htmlsource.project(markup)
        assert [t.caption for t in doc.tables] == ["Parent — Left", "Parent — Right"]

    def test_ambiguous_captions_warn_instead_of_reusing_first_title(self):
        markup = _wrap(
            '<figure class="ltx_table" id="T"><figcaption>First</figcaption><figcaption>Second</figcaption>'
            + '<table><tr><td>X</td></tr></table>' * 3 + '</figure>'
        )
        doc = htmlsource.project(markup)
        assert len(doc.tables) == 3 and all(t.caption is None for t in doc.tables)
        assert "First" in doc.markdown and "Second" in doc.markdown
        assert any("cannot pair" in warning for warning in doc.warnings)

    def test_empty_caption_does_not_shift_the_next_title(self):
        markup = _wrap(
            '<figure class="ltx_table"><table><tr><td>1</td></tr></table><figcaption></figcaption>'
            '<table><tr><td>2</td></tr></table><figcaption>Table 2</figcaption></figure>'
        )
        assert [t.caption for t in htmlsource.project(markup).tables] == [None, "Table 2"]

    def test_multiple_tables_in_one_figure_all_extracted(self):
        markup = _wrap(
            '<figure class="ltx_table" id="S3.T1">'
            '<figcaption class="ltx_caption">Table 1: Left and Right.</figcaption>'
            '<table id="S3.T1.1"><tr><th>A</th><th>Val</th></tr><tr><td>x</td><td>1</td></tr></table>'
            '<table id="S3.T1.2"><tr><th>B</th><th>Val</th></tr><tr><td>y</td><td>2</td></tr></table>'
            '</figure>'
        )
        doc = htmlsource.project(markup)
        assert len(doc.tables) == 2
        assert [t.id for t in doc.tables] == ["S3.T1.1", "S3.T1.2"]
        assert all(t.caption == "Table 1: Left and Right." for t in doc.tables)
        assert doc.markdown.count("Left and Right.") == 1
        assert "1" in doc.tables[0].markdown
        assert "2" in doc.tables[1].markdown

    def test_nested_subtables_keep_individual_ids_and_captions(self):
        markup = _wrap(
            '<figure class="ltx_table" id="S3.T2">'
            '<figcaption class="ltx_caption">Table 2: Overall.</figcaption>'
            '<figure class="ltx_table" id="S3.T2a">'
            '<figcaption class="ltx_caption">(a) Dataset A</figcaption>'
            '<table><tr><th>M</th><th>Acc</th></tr><tr><td>Ours</td><td>90</td></tr></table>'
            '</figure>'
            '<figure class="ltx_table" id="S3.T2b">'
            '<figcaption class="ltx_caption">(b) Dataset B</figcaption>'
            '<table><tr><th>M</th><th>Acc</th></tr><tr><td>Ours</td><td>95</td></tr></table>'
            '</figure>'
            '</figure>'
        )
        doc = htmlsource.project(markup)
        assert len(doc.tables) == 2
        assert [t.id for t in doc.tables] == ["S3.T2a", "S3.T2b"]
        assert "Overall" in doc.tables[0].caption and "Dataset A" in doc.tables[0].caption
        assert "Dataset B" in doc.tables[1].caption

    def test_table_embedded_inside_ltx_figure_recovered(self):
        """Matches 1511.07122 S3.F2 (\\captionof{table} inside \\begin{figure})."""
        markup = _wrap(
            '<figure class="ltx_figure" id="S3.F2">'
            '<figure class="ltx_figure" id="S3.F2.sf1">'
            '<img src="1511.07122v3/a.jpg"/>'
            '<figcaption class="ltx_caption">(a) Image</figcaption>'
            '</figure>'
            '<figcaption class="ltx_caption">Figure 2: Qualitative comparison.</figcaption>'
            '<table id="S3.F2.2"><thead><tr><th>Method</th><th>mIoU</th></tr></thead>'
            '<tbody><tr><td>Ours</td><td>67.6</td></tr></tbody></table>'
            '<figure class="ltx_table" id="S3.T2">'
            '<figcaption class="ltx_caption">Table 2: VOC-2012 accuracy.</figcaption>'
            '</figure>'
            '</figure>'
        )
        doc = htmlsource.project(markup)
        # Main figure gets its own outer caption, not '(a) Image'.
        assert len(doc.figures) == 1
        assert doc.figures[0].caption == "Figure 2: Qualitative comparison."
        # Embedded table is recovered with id S3.T2 and Table 2 caption.
        assert len(doc.tables) == 1
        assert doc.tables[0].id == "S3.T2"
        assert doc.tables[0].caption == "Table 2: VOC-2012 accuracy."
        assert "67.6" in doc.tables[0].markdown

    def test_image_wrapper_empty_table_inside_figure_not_added_to_tables(self):
        """Matches 2504.06921 S1.F1: 1x1 <table> wrapping only an <img>."""
        markup = _wrap(
            '<figure class="ltx_figure" id="S1.F1">'
            '<table class="ltx_tabular"><tr><td><img src="2504.06921v1/x1.jpg"/></td></tr></table>'
            '<figcaption class="ltx_caption">Figure 1: Framework.</figcaption>'
            '</figure>'
        )
        doc = htmlsource.project(markup)
        assert len(doc.figures) == 1
        assert doc.figures[0].url == "https://arxiv.org/html/2504.06921v1/x1.jpg"
        assert doc.tables == []

    def test_svg_foreignobject_legend_table_inside_figure_ignored(self):
        """Matches 2603.18616 S5.F3: TikZ SVG legend <foreignObject><table>."""
        markup = _wrap(
            '<figure class="ltx_figure" id="S5.F3">'
            '<svg class="ltx_picture"><foreignObject>'
            '<table class="ltx_tabular"><tr><td></td><td>Deconv</td></tr></table>'
            '</foreignObject></svg>'
            '<figcaption class="ltx_caption">Figure 3: Architecture.</figcaption>'
            '</figure>'
        )
        doc = htmlsource.project(markup)
        assert len(doc.figures) == 1
        assert doc.tables == []


class TestP1FiguresCellsAndCounters:
    def test_mixed_svg_and_image_keep_source_order(self):
        markup = _wrap(
            '<figure class="ltx_figure"><img src="left.png"/>'
            '<svg><svg><circle/></svg></svg><object data="right.svg"></object></figure>'
        )
        doc = htmlsource.project(markup)
        assert [p.kind for p in doc.figures[0].panels] == ["raster", "inline-svg", "vector"]
        assert doc.markdown.index("left.png") < doc.markdown.index("inline SVG") < doc.markdown.index("right.svg")

    def test_explicit_panels_group_urls_without_stealing_the_main_caption(self):
        doc = htmlsource.project(_wrap(
            '<figure class="ltx_figure" id="F1">'
            '<figure class="ltx_figure" id="F1.a"><img src="a.png"/><img src="b.png"/>'
            '<figcaption>Pair</figcaption></figure>'
            '<img src="c.png"/>'
            '<figure class="ltx_figure" id="F1.c"><img class="ltx_missing_image" src=""/>'
            '<figcaption>No image</figcaption></figure></figure>'
        ))
        fig = doc.to_dict()["figures"][0]
        assert fig["caption"] is None
        assert [p["index"] for p in fig["panels"]] == [1, 2, 3]
        assert fig["panels"][0]["id"] == "F1.a" and fig["panels"][0]["caption"] == "Pair"
        assert fig["panels"][0]["urls"] == fig["urls"][:2]
        assert fig["panels"][1]["url"] == fig["urls"][2]
        assert fig["panels"][2]["kind"] == "missing"
        assert doc.markdown.count("Pair") == doc.markdown.count("a.png") == 1
        assert "missing image" in doc.markdown

    def test_multi_image_figure_preserves_all_urls_and_cli_no_truncation(self):
        import io

        from paperx.cli.output import Output
        from paperx.cli.renderers import _render_html_files

        long_url_1 = "2504.06921v1/figures/very_long_directory_name/0069_volume_comparison_view.png"
        long_url_2 = "2504.06921v1/figures/very_long_directory_name/0377_volume_comparison_view.png"
        markup = _wrap(
            '<figure class="ltx_figure" id="S6.F3">'
            f'<img src="{long_url_1}"/>'
            f'<img src="{long_url_2}"/>'
            '<figcaption class="ltx_caption">Figure 3: Multi-panel.</figcaption>'
            '</figure>'
        )
        doc = htmlsource.project(markup)
        fig = doc.figures[0]
        expected_1 = "https://arxiv.org/html/" + long_url_1
        expected_2 = "https://arxiv.org/html/" + long_url_2
        assert fig.url == expected_1
        assert fig.urls == [expected_1, expected_2]
        assert [p.url for p in fig.panels] == fig.urls

        buf = io.StringIO()
        _render_html_files({"identifier": "arxiv:2504.06921", **doc.to_dict()}, Output(stream=buf, colour=False))
        rendered = buf.getvalue()
        assert expected_1 in rendered
        assert expected_2 in rendered

    def test_inline_svg_and_missing_image_figures_flagged(self):
        markup = _wrap(
            '<figure class="ltx_figure" id="S5.F3">'
            '<svg class="ltx_picture"><rect width="10" height="10"/></svg>'
            '<svg class="ltx_picture"><circle r="5"/></svg>'
            '<figcaption class="ltx_caption">Fig. 3: TikZ.</figcaption>'
            '</figure>'
            '<figure class="ltx_figure" id="S4.F6">'
            '<img class="ltx_graphics ltx_missing_image" src=""/>'
            '<figcaption class="ltx_caption">Fig. 6: Missing.</figcaption>'
            '</figure>'
        )
        doc = htmlsource.project(markup)
        assert doc.figures[0].kind == "inline-svg"
        assert doc.figures[0].inline_svg == 2
        assert "inline SVG figure (2 diagram(s))" in doc.markdown
        assert doc.figures[1].kind == "missing"
        assert "missing image in HTML rendering" in doc.markdown

    def test_image_table_preserves_urls(self):
        markup = _wrap(
            '<figure class="ltx_table" id="S1.T9">'
            '<figcaption class="ltx_caption">Table 9: Screenshot.</figcaption>'
            '<img src="2401.00001v1/table9.png"/>'
            '</figure>'
        )
        doc = htmlsource.project(markup)
        assert doc.tables[0].extractable is False
        assert doc.tables[0].urls == ["https://arxiv.org/html/2401.00001v1/table9.png"]
        assert "![](https://arxiv.org/html/2401.00001v1/table9.png)" in doc.markdown

    def test_nested_table_in_cell_and_br_preserved_as_br(self):
        """Matches 2010.14808 S4.T3: multi-row nested <table> inside <td>."""
        markup = _wrap(
            '<figure class="ltx_table" id="S4.T3">'
            '<figcaption class="ltx_caption">Table 3.</figcaption>'
            '<table><thead><tr><th>Task</th><th>Testing</th><th>DSC</th></tr></thead><tbody>'
            '<tr><td>Liver</td>'
            '<td><table class="ltx_tabular">'
            '<tr><td>LiTS (27)</td></tr><tr><td>KiTS (210)</td></tr>'
            '</table></td>'
            '<td>97.4<br/>94.9</td></tr>'
            '</tbody></table></figure>'
        )
        doc = htmlsource.project(markup)
        lines = doc.tables[0].markdown.splitlines()
        assert lines[2] == "| Liver | LiTS (27)<br>KiTS (210) | 97.4<br>94.9 |"

    def test_bold_preserved_in_body_not_header(self):
        """Matches 1706.03762 S6.T2 (best scores bold) & S6.T4 (bold headers)."""
        markup = _wrap(
            '<figure class="ltx_table" id="S6.T2">'
            '<figcaption class="ltx_caption">Table 2.</figcaption>'
            '<table><thead><tr>'
            '<th><span class="ltx_font_bold">Model</span></th>'
            '<th><span class="ltx_font_bold">BLEU</span></th>'
            '</tr></thead><tbody>'
            '<tr><td>Base</td><td>27.3</td></tr>'
            '<tr><td>Big</td><td><span class="ltx_text ltx_font_bold">28.4</span></td></tr>'
            '</tbody></table></figure>'
        )
        doc = htmlsource.project(markup)
        lines = doc.tables[0].markdown.splitlines()
        assert lines[0] == "| Model | BLEU |"
        assert lines[2] == "| Base | 27.3 |"
        assert lines[3] == "| Big | **28.4** |"

    def test_math_and_latex_error_counts_and_warnings(self):
        markup = _wrap(
            '<p>Value <math><semantics><mn>1</mn>'
            '<annotation encoding="application/x-tex">x^2</annotation></semantics></math> '
            'and <math><semantics><mn>2</mn>'
            '<annotation encoding="application/x-tex">y</annotation></semantics></math> '
            'plus <span class="ltx_ERROR">\\badcmd</span>.</p>'
        )
        doc = htmlsource.project(markup)
        assert doc.math_count == 2
        assert doc.error_count == 1
        assert any("1 rendering error" in w for w in doc.warnings)
        assert "[[latex-error: \\badcmd]]" in doc.markdown


class TestP2TruncationAndAlgorithms:
    def test_table_exceeding_max_rows_is_actually_truncated(self):
        rows_html = "".join(f"<tr><td>r{i}</td><td>{i}</td></tr>" for i in range(410))
        markup = _wrap(
            '<figure class="ltx_table" id="T1">'
            '<figcaption class="ltx_caption">Table 1: Huge.</figcaption>'
            f'<table><tbody>{rows_html}</tbody></table>'
            '</figure>'
        )
        doc = htmlsource.project(markup)
        tbl = doc.tables[0]
        assert tbl.rows == 410
        table_lines = [ln for ln in tbl.markdown.splitlines() if ln.startswith("|")]
        # 1 header + 1 separator + 399 body rows = 401 pipe lines (= 400 logical rows).
        assert len(table_lines) == htmlsource.MAX_TABLE_ROWS + 1
        assert "r399" in tbl.markdown
        assert "| r405 |" not in tbl.markdown
        assert "table truncated: showing 400 of 410 rows" in tbl.markdown
        assert any("410 rows; output capped at 400" in w for w in doc.warnings)

    def test_algorithm_float_block_preserved_in_markdown(self):
        """Matches 1904.06346 algorithm1 & 2402.02491 alg1."""
        markup = _wrap(
            '<figure class="ltx_float ltx_float_algorithm ltx_framed" id="alg1">'
            '<figcaption class="ltx_caption">Algorithm 1 Pseudo-code for S6 block</figcaption>'
            '<div class="ltx_listing">'
            '<div class="ltx_listingline">0: Input <math><semantics><mi>x</mi>'
            '<annotation encoding="application/x-tex">x</annotation></semantics></math></div>'
            '<div class="ltx_listingline">1: Return <math><semantics><mi>y</mi>'
            '<annotation encoding="application/x-tex">y</annotation></semantics></math></div>'
            '</div></figure>'
        )
        doc = htmlsource.project(markup)
        assert "*Algorithm 1 Pseudo-code for S6 block*" in doc.markdown
        assert "0: Input $x$" in doc.markdown
        assert "1: Return $y$" in doc.markdown


class TestAuditHardening:
    def test_three_level_colspan_then_rowspan_header_folded(self):
        """Matches 2406.13674 S4.T5: row 0 colspan=4 -> row 1 rowspan=2+colspan=2 -> row 2 metrics."""
        markup = _wrap(
            '<figure class="ltx_table" id="S4.T5">'
            '<figcaption class="ltx_caption">Table 5.</figcaption>'
            '<table><tbody>'
            '<tr><td>Dataset</td><td colspan="4">RAOS to BTCV</td></tr>'
            '<tr><td rowspan="2">Method</td><td colspan="2">nnUNet</td><td colspan="2">3DUXNET</td></tr>'
            '<tr><td>DSC (%)</td><td>NSD (%)</td><td>DSC (%)</td><td>NSD (%)</td></tr>'
            '<tr><td>Liv</td><td>93.85</td><td>81.03</td><td>94.02</td><td>80.06</td></tr>'
            '</tbody></table></figure>'
        )
        doc = htmlsource.project(markup)
        lines = doc.tables[0].markdown.splitlines()
        assert lines[0] == (
            "| Dataset / Method | RAOS to BTCV / nnUNet / DSC (%) | "
            "RAOS to BTCV / nnUNet / NSD (%) | RAOS to BTCV / 3DUXNET / DSC (%) | "
            "RAOS to BTCV / 3DUXNET / NSD (%) |"
        )
        assert lines[2] == "| Liv | 93.85 | 81.03 | 94.02 | 80.06 |"

    def test_booktabs_border_delimited_multirow_headers_folded(self):
        """Matches 2104.01771 S4.T7, 2208.10791 S3.T2, and 2404.09556 Pt0.A0.T2."""
        markup = _wrap(
            '<figure class="ltx_table" id="T7">'
            '<figcaption class="ltx_caption">Table 7.</figcaption>'
            '<table><tbody>'
            '<tr><td class="ltx_border_tt">Model</td><td class="ltx_border_tt">VRAM</td></tr>'
            '<tr><td></td><td>(GPUs x MB)</td></tr>'
            '<tr><td class="ltx_border_t">nnU-Net</td><td class="ltx_border_t">1x6901</td></tr>'
            '</tbody></table></figure>'
        )
        doc = htmlsource.project(markup)
        lines = doc.tables[0].markdown.splitlines()
        assert lines[0] == "| Model | VRAM / (GPUs x MB) |"
        assert lines[2] == "| nnU-Net | 1x6901 |"

    def test_bold_with_br_self_bold_td_and_underline_second_best(self):
        markup = _wrap(
            '<figure class="ltx_table" id="T1">'
            '<figcaption class="ltx_caption">Table 1.</figcaption>'
            '<table><thead><tr>'
            '<th class="ltx_font_bold">Model</th>'
            '<th class="ltx_underline">Metric</th>'
            '<th>Combined</th>'
            '</tr></thead><tbody>'
            '<tr><td>A</td><td><span class="ltx_font_bold">91.2<br/>±0.3</span></td>'
            '<td><span class="ltx_text ltx_underline">89.5</span></td></tr>'
            '<tr><td>B</td><td class="ltx_td ltx_font_bold">95.0</td>'
            '<td><span class="ltx_text ltx_underline ltx_font_bold">92.0</span></td></tr>'
            '</tbody></table></figure>'
        )
        doc = htmlsource.project(markup)
        lines = doc.tables[0].markdown.splitlines()
        assert lines[0] == "| Model | Metric | Combined |"
        assert lines[2] == "| A | **91.2**<br>**±0.3** | <u>89.5</u> |"
        assert lines[3] == "| B | **95.0** | <u>**92.0**</u> |"

    def test_image_only_wrapper_tables_handled_honestly(self):
        """1x1 <table> wrapping only <img> stays unextractable in ltx_table and does not
        steal pairing from a real table in ltx_figure."""
        markup = _wrap(
            '<figure class="ltx_table" id="T_img">'
            '<figcaption class="ltx_caption">Table 1: Image table.</figcaption>'
            '<table><tr><td><img src="2401.00001v1/tbl1.png"/></td></tr></table>'
            '</figure>'
            '<figure class="ltx_figure" id="F_mix">'
            '<table class="ltx_tabular"><tr><td><img src="2401.00001v1/img1.png"/></td></tr></table>'
            '<table id="real"><tr><th>M</th><th>Acc</th></tr><tr><td>Ours</td><td>99.0</td></tr></table>'
            '<figure class="ltx_table" id="T_real"><figcaption class="ltx_caption">Table 2</figcaption></figure>'
            '<figcaption class="ltx_caption">Fig 1</figcaption>'
            '</figure>'
        )
        doc = htmlsource.project(markup)
        assert len(doc.tables) == 2
        assert doc.tables[0].id == "T_img"
        assert doc.tables[0].extractable is False
        assert doc.tables[0].urls == ["https://arxiv.org/html/2401.00001v1/tbl1.png"]
        assert doc.tables[1].id == "T_real"
        assert doc.tables[1].extractable is True
        assert "99.0" in doc.tables[1].markdown

    def test_table_footnotes_preserved_and_cli_table_prints_image_urls(self):
        import io

        from paperx.cli.output import Output
        from paperx.cli.renderers import _render_html_table

        markup = _wrap(
            '<figure class="ltx_table" id="S3.T1">'
            '<figcaption class="ltx_caption">Table 1: Main.</figcaption>'
            '<div class="ltx_flex_figure">'
            '<table><thead><tr><th>M</th><th>DSC</th></tr></thead>'
            '<tbody><tr><td>U-Net †</td><td>97.3</td></tr></tbody></table>'
            '<p class="ltx_p ltx_align_left">†: re-implemented here. ∗: p &lt; 0.01.</p>'
            '</div></figure>'
        )
        doc = htmlsource.project(markup)
        assert "†: re-implemented here." in doc.tables[0].markdown
        assert "†: re-implemented here." in doc.markdown

        buf = io.StringIO()
        _render_html_table(
            {
                "identifier": "arxiv:2401.00001",
                "table": {
                    "id": "S1.T9",
                    "caption": "Table 9",
                    "extractable": False,
                    "rows": 0,
                    "columns": 0,
                    "urls": ["https://arxiv.org/html/2401.00001v1/t9.png"],
                },
            },
            Output(stream=buf, colour=False),
        )
        assert "https://arxiv.org/html/2401.00001v1/t9.png" in buf.getvalue()

    def test_tfoot_before_tbody_ordered_at_end(self):
        markup = _wrap(
            '<figure class="ltx_table" id="T1">'
            '<figcaption class="ltx_caption">Table 1.</figcaption>'
            '<table><thead><tr><th>M</th><th>Score</th></tr></thead>'
            '<tfoot><tr><td>Average</td><td>85.0</td></tr></tfoot>'
            '<tbody><tr><td>A</td><td>80.0</td></tr><tr><td>B</td><td>90.0</td></tr></tbody>'
            '</table></figure>'
        )
        doc = htmlsource.project(markup)
        lines = doc.tables[0].markdown.splitlines()
        assert lines[0] == "| M | Score |"
        assert lines[2] == "| A | 80.0 |"
        assert lines[3] == "| B | 90.0 |"
        assert lines[4] == "| Average | 85.0 |"

    def test_bold_wrapping_underline_preserves_both_styles(self):
        """LaTeX \\textbf{\\underline{...}} emits bold outside underline; neither may be dropped."""
        markup = _wrap(
            '<figure class="ltx_table" id="T1"><figcaption class="ltx_caption">T</figcaption>'
            '<table><thead><tr><th>Case</th><th>Val</th></tr></thead><tbody>'
            '<tr><td>span</td><td><span class="ltx_font_bold"><span class="ltx_underline">92.0</span></span></td></tr>'
            '<tr><td>bu</td><td><b><u>93.1</u></b></td></tr>'
            '<tr><td>partial</td><td><span class="ltx_font_bold">score <u>94.2</u></span></td></tr>'
            '<tr><td>br</td><td><span class="ltx_font_bold">95.0<br/><u>±0.1</u></span></td></tr>'
            '</tbody></table></figure>'
        )
        doc = htmlsource.project(markup)
        lines = doc.tables[0].markdown.splitlines()
        assert lines[2] == "| span | **<u>92.0</u>** |"
        assert lines[3] == "| bu | **<u>93.1</u>** |"
        assert lines[4] == "| partial | **score <u>94.2</u>** |"
        assert lines[5] == "| br | **95.0**<br>**<u>±0.1</u>** |"

    def test_empty_or_svg_table_figure_falls_back_and_subtable_notes_preserved(self):
        import io

        from paperx.cli.output import Output
        from paperx.cli.renderers import _render_html_table

        markup = _wrap(
            # Empty layout <table> beside <img> must not make the ltx_table vanish.
            '<figure class="ltx_table" id="T_emp">'
            '<figcaption class="ltx_caption">Table E</figcaption>'
            '<table><tr><td></td></tr></table>'
            '<img src="2401.00001v1/real.png"/>'
            '<p class="ltx_p">* Image table footnote.</p>'
            '</figure>'
            # Pure <svg> inside <table> must fall back to extractable=False.
            '<figure class="ltx_table" id="T_svg">'
            '<figcaption class="ltx_caption">Table SVG</figcaption>'
            '<table><tr><td><svg><rect width="10" height="10"/></svg></td></tr></table>'
            '</figure>'
            # Outer ltx_table with subtables + shared footnote + nested div.ltx_p/ltx_note.
            '<figure class="ltx_table" id="T_sub">'
            '<figcaption class="ltx_caption">Table Sub</figcaption>'
            '<figure class="ltx_table" id="T_sub_a"><figcaption class="ltx_caption">(a)</figcaption>'
            '<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr></table></figure>'
            '<figure class="ltx_table" id="T_sub_b"><figcaption class="ltx_caption">(b)</figcaption>'
            '<table><tr><th>C</th><th>D</th></tr><tr><td>3</td><td>4</td></tr></table></figure>'
            '<div class="ltx_p">Shared note <span class="ltx_note">detail</span></div>'
            '</figure>'
        )
        doc = htmlsource.project(markup)
        by_id = {t.id: t for t in doc.tables}
        assert "T_emp" in by_id and by_id["T_emp"].extractable is False
        assert by_id["T_emp"].urls == ["https://arxiv.org/html/2401.00001v1/real.png"]
        assert "* Image table footnote." in by_id["T_emp"].markdown
        assert "T_svg" in by_id and by_id["T_svg"].extractable is False
        assert "Shared note detail" in by_id["T_sub_b"].markdown
        assert by_id["T_sub_b"].markdown.count("detail") == 1
        assert doc.markdown.count("Shared note detail") == 1

        buf = io.StringIO()
        _render_html_table(
            {"identifier": "arxiv:2401.00001", "table": by_id["T_emp"].to_dict()},
            Output(stream=buf, colour=False),
        )
        rendered = buf.getvalue()
        assert "https://arxiv.org/html/2401.00001v1/real.png" in rendered
        assert "* Image table footnote." in rendered

    def test_detect_head_rows_edge_cases_times_2col_ints_and_booktabs(self):
        # 1. Row with two \times math headers ($H \times W$, $P \times P$) is folded, not data.
        m_times = _wrap(
            '<figure class="ltx_table" id="T_times"><figcaption class="ltx_caption">T</figcaption>'
            '<table><tbody>'
            '<tr><td class="ltx_border_tt">Model</td><td class="ltx_border_tt">Input</td><td class="ltx_border_tt">Patch</td></tr>'
            '<tr><td></td><td><math><semantics><mi>x</mi><annotation encoding="application/x-tex">H \\times W</annotation></semantics></math></td>'
            '<td><math><semantics><mi>y</mi><annotation encoding="application/x-tex">P \\times P</annotation></semantics></math></td></tr>'
            '<tr><td class="ltx_border_t">ViT</td><td class="ltx_border_t">224</td><td class="ltx_border_t">16</td></tr>'
            '</tbody></table></figure>'
        )
        lines = htmlsource.project(m_times).tables[0].markdown.splitlines()
        assert lines[0] == r"| Model | Input / $H \times W$ | Patch / $P \times P$ |"
        assert lines[2] == "| ViT | 224 | 16 |"

        # 2. 2-column ltx_guessed_headers does not swallow numeric first row.
        m_2col = _wrap(
            '<figure class="ltx_table" id="T_2c"><figcaption class="ltx_caption">T</figcaption>'
            '<span class="ltx_tabular"><span class="ltx_thead">'
            '<span class="ltx_tr"><span class="ltx_td ltx_th_column">Method</span><span class="ltx_td ltx_th_column">DSC</span></span>'
            '<span class="ltx_tr"><span class="ltx_td ltx_th_column">nn-UNet</span><span class="ltx_td ltx_th_column">0.965</span></span>'
            '</span><span class="ltx_tbody">'
            '<span class="ltx_tr"><span class="ltx_td">Ours</span><span class="ltx_td">0.972</span></span>'
            '</span></span></figure>'
        )
        lines2 = htmlsource.project(m_2col).tables[0].markdown.splitlines()
        assert lines2[0] == "| Method | DSC |"
        assert lines2[2] == "| nn-UNet | 0.965 |"

        # 3. Colspan row 0 followed by repeating pure-integer data rows does not swallow row 1.
        m_int = _wrap(
            '<figure class="ltx_table" id="T_int"><figcaption class="ltx_caption">T</figcaption>'
            '<table><tbody>'
            '<tr><td>Model</td><td colspan="2">Params and FLOPs</td></tr>'
            '<tr><td>ResNet-50</td><td>25</td><td>4</td></tr>'
            '<tr><td>ResNet-101</td><td>44</td><td>8</td></tr>'
            '</tbody></table></figure>'
        )
        lines3 = htmlsource.project(m_int).tables[0].markdown.splitlines()
        assert lines3[0] == "| Model | Params and FLOPs |  |"
        assert lines3[2] == "| ResNet-50 | 25 | 4 |"

        # 4. Booktabs text table with midrule only before final 'Ours' row does not fold rows 1-2.
        m_text = _wrap(
            '<figure class="ltx_table" id="T_txt"><figcaption class="ltx_caption">T</figcaption>'
            '<table><tbody>'
            '<tr><td class="ltx_border_tt">Method</td><td class="ltx_border_tt">Backbone</td><td class="ltx_border_tt">Pretrain</td></tr>'
            '<tr><td>UNet</td><td>CNN</td><td>Scratch</td></tr>'
            '<tr><td>ViT</td><td>Transformer</td><td>ImageNet</td></tr>'
            '<tr><td class="ltx_border_t">Ours</td><td class="ltx_border_t">Hybrid</td><td class="ltx_border_t">Self-sup</td></tr>'
            '</tbody></table></figure>'
        )
        lines4 = htmlsource.project(m_text).tables[0].markdown.splitlines()
        assert lines4[0] == "| Method | Backbone | Pretrain |"
        assert lines4[2] == "| UNet | CNN | Scratch |"

        # 5. Booktabs 2-row header with partial \cmidrule (ltx_border_t on subset of cells) still folds.
        m_cmid = _wrap(
            '<figure class="ltx_table" id="T_cmid"><figcaption class="ltx_caption">T</figcaption>'
            '<table><tbody>'
            '<tr><td class="ltx_border_tt">Method</td><td class="ltx_border_tt">Dataset A</td><td class="ltx_border_tt">Dataset B</td></tr>'
            '<tr><td></td><td class="ltx_border_t">mIoU</td><td class="ltx_border_t">DSC</td></tr>'
            '<tr><td class="ltx_border_t">UNet</td><td class="ltx_border_t">80.1</td><td class="ltx_border_t">89.0</td></tr>'
            '</tbody></table></figure>'
        )
        lines5 = htmlsource.project(m_cmid).tables[0].markdown.splitlines()
        assert lines5[0] == "| Method | Dataset A / mIoU | Dataset B / DSC |"
        assert lines5[2] == "| UNet | 80.1 | 89.0 |"
