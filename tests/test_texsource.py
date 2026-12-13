"""LaTeX source regression tests: figure label/caption alignment and subfigures."""

from __future__ import annotations

from pathlib import Path

from paperx import texsource


def _touch_images(root: Path, names: list[str]) -> None:
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF-1.4\n" if name.endswith(".pdf") else b"\x89PNG\r\n\x1a\n")


class TestFigureAnnotations:
    def test_source_groups_keep_flat_render_numbers_even_when_images_are_missing(self, tmp_path: Path):
        import io

        from paperx.cli.output import Output
        from paperx.cli.renderers import _render_tex_files

        _touch_images(tmp_path, ["logo.png", "plot.pdf"])
        text = r"""
        \includegraphics{logo.png}
        \begin{table}\includegraphics{logo.png}\caption{Table}\end{table}
        \begin{figure}\caption{No external file}\end{figure}
        \begin{figure*}\includegraphics{missing}\includegraphics{plot}
        \caption{Pair}\label{fig:pair}\end{figure*}
        \includegraphics{logo.png}
        \begin{figure}\includegraphics{plot}\caption{Again}\label{fig:pair}\end{figure}
        """
        figs = texsource.resolve_figures(text, tmp_path)
        data = texsource.TexDocument("main.tex", text, figures=figs).to_dict()
        assert [f["render_index"] for f in data["figures"]] == [1, 2, 3, 4, 5, 6]
        assert [f["group_index"] for f in data["figures"]] == [None, None, 1, 1, None, 2]
        assert [f.panel_index for f in figs] == [None, None, 1, 2, None, 1]
        assert not figs[2].resolved and figs[3].resolved
        assert data["figure_groups"] == [
            {"index": 1, "label": "fig:pair", "caption": "Pair", "render_indices": [3, 4]},
            {"index": 2, "label": "fig:pair", "caption": "Again", "render_indices": [6]},
        ]
        stream = io.StringIO()
        _render_tex_files(data, Output(stream=stream, colour=False))
        assert "group 1  fig:pair  [render #: 3, 4]" in stream.getvalue()
        assert "MISSING" in stream.getvalue()

    def test_panel_commands_and_multi_file_subfigures(self, tmp_path: Path):
        text = r"""
        \begin{figure}
          \subfloat[Short][Left\label{fig:left}]{\includegraphics{a}}
          \subfigure[Right]{\includegraphics{b}\label{fig:right}}
          \begin{subfigure}{.5\linewidth}
            \includegraphics{c}\includegraphics{d}\caption{Two files}
          \end{subfigure}
          \subfloat{\includegraphics{e}}
          \caption{Overall}\label{fig:main}
        \end{figure}
        """
        figs = texsource.resolve_figures(text, tmp_path)
        assert [f.panel_index for f in figs] == [1, 2, 3, 3, 4]
        assert [f.sub_caption for f in figs] == ["Left", "Right", "Two files", "Two files", None]
        assert [f.sub_label for f in figs] == ["fig:left", "fig:right", None, None, None]
        assert figs[0].caption == "[Left] Overall"
        assert figs[1].label == "fig:right"
        assert figs[2].label == "fig:main"
        assert all(f.group.label == "fig:main" and f.group.caption == "Overall" for f in figs)

    def test_no_outer_caption_never_inherits_a_panel_caption(self, tmp_path: Path):
        text = r"""
        \begin{figure}
          \begin{subfigure}{.5\linewidth}\includegraphics{a}\caption{A}\end{subfigure}
          \begin{subfigure}{.5\linewidth}\includegraphics{b}\caption{B}\end{subfigure}
        \end{figure}
        """
        a, b = texsource.resolve_figures(text, tmp_path)
        assert a.group is b.group and a.group.caption is None
        assert (a.caption, b.caption) == ("A", "B")

    def test_duplicate_extension_recovery_obeys_paths_and_exact_matches(self, tmp_path: Path):
        _touch_images(tmp_path, ["LaTeX/result_ACDC.png.png", "elsewhere/result_ACDC.png.png"])
        ref = r"\includegraphics{LaTeX/result_ACDC.png}"
        fig = texsource.resolve_figures(ref, tmp_path)[0]
        assert fig.path == "LaTeX/result_ACDC.png.png" and fig.kind == "raster"
        assert fig.ref == "LaTeX/result_ACDC.png"
        _touch_images(tmp_path, ["LaTeX/result_ACDC.png"])
        assert texsource.resolve_figures(ref, tmp_path)[0].path == "LaTeX/result_ACDC.png"

    def test_duplicate_extensions_in_graphicspath_must_be_unique(self, tmp_path: Path):
        _touch_images(tmp_path, ["a/result.png.png", "b/chart.pdf"])
        text = r"\graphicspath{{a/}{b/}}\includegraphics{result.PNG}\includegraphics{chart.pdf.pdf}"
        first, second = texsource.resolve_figures(text, tmp_path)
        assert first.path == "a/result.png.png" and second.path == "b/chart.pdf"
        _touch_images(tmp_path, ["b/result.png.png"])
        assert not texsource.resolve_figures(text, tmp_path)[0].resolved
        assert not texsource.resolve_figures(r"\includegraphics{result.png}", tmp_path)[0].resolved

    def test_includegraphics_outside_figure_does_not_shift_later_labels(self, tmp_path: Path):
        """Matches 2506.21546: logo/teaser outside \\begin{figure} used to shift
        every subsequent figure's label and caption by +2."""
        _touch_images(tmp_path, ["logo.pdf", "teaser.pdf", "arch.pdf", "results.pdf"])
        tex = r"""
\documentclass{article}
\begin{document}
\includegraphics{logo.pdf}
\includegraphics{teaser.pdf}
\begin{figure}
  \includegraphics{arch.pdf}
  \caption{Model architecture overview.}
  \label{fig:arch}
\end{figure}
\begin{figure*}
  \includegraphics{results.pdf}
  \caption{Quantitative results.}
  \label{fig:results}
\end{figure*}
\end{document}
"""
        figs = texsource.resolve_figures(tex, tmp_path)
        assert [f.path for f in figs] == ["logo.pdf", "teaser.pdf", "arch.pdf", "results.pdf"]
        assert figs[0].label is None and figs[0].caption is None
        assert figs[1].label is None and figs[1].caption is None
        assert figs[2].label == "fig:arch"
        assert figs[2].caption == "Model architecture overview."
        assert figs[3].label == "fig:results"
        assert figs[3].caption == "Quantitative results."

    def test_subfigure_preserves_main_caption_and_subcaption(self, tmp_path: Path):
        """Matches 2506.21546 & 2504.06921: subfigure captions must not hide the
        enclosing figure's main caption."""
        _touch_images(tmp_path, ["a.pdf", "b.pdf"])
        tex = r"""
\begin{figure*}
  \begin{subfigure}{0.45\linewidth}
    \includegraphics{a.pdf}
    \caption{Mask Area}
    \label{fig:sub_a}
  \end{subfigure}
  \begin{subfigure}{0.45\linewidth}
    \includegraphics{b.pdf}
    \caption{Class Balance}
  \end{subfigure}
  \caption{Dataset overview across all benchmarks.}
  \label{fig:overview}
\end{figure*}
"""
        figs = texsource.resolve_figures(tex, tmp_path)
        assert len(figs) == 2
        assert figs[0].label == "fig:sub_a"
        assert figs[0].caption == "[Mask Area] Dataset overview across all benchmarks."
        # Subfigure without its own \label inherits the outer figure label.
        assert figs[1].label == "fig:overview"
        assert figs[1].caption == "[Class Balance] Dataset overview across all benchmarks."

    def test_empty_subfigure_caption_uses_main_caption(self, tmp_path: Path):
        """Matches 1511.07122: \\begin{subfigure}...\\caption{}\\end{subfigure}."""
        _touch_images(tmp_path, ["d1.pdf", "d2.pdf"])
        tex = r"""
\begin{figure}
  \begin{subfigure}{0.3\linewidth}
    \includegraphics{d1.pdf}
    \caption{}
  \end{subfigure}
  \begin{subfigure}{0.3\linewidth}
    \includegraphics{d2.pdf}
    \caption{}
  \end{subfigure}
  \caption{Systematic dilation supports exponential expansion.}
  \label{fig:exp}
\end{figure}
"""
        figs = texsource.resolve_figures(tex, tmp_path)
        assert all(f.label == "fig:exp" for f in figs)
        assert all(f.caption == "Systematic dilation supports exponential expansion." for f in figs)

    def test_figure_with_captionof_table_picks_figure_label(self, tmp_path: Path):
        """Matches 1511.07122: \\caption{...}\\label{fig:unary} followed by
        \\captionof{table}{...}\\label{tab:unary} in the same figure env."""
        _touch_images(tmp_path, ["p1.png"])
        tex = r"""
\begin{figure}
  \begin{subfigure}{0.2\linewidth}
    \includegraphics{p1.png}
    \caption{Image}
  \end{subfigure}
  \caption{Semantic segmentations.}
  \label{fig:unary}
  \captionof{table}{Accuracy on VOC-2012.}
  \label{tab:unary}
\end{figure}
"""
        figs = texsource.resolve_figures(tex, tmp_path)
        assert figs[0].label == "fig:unary"
        assert figs[0].caption == "[Image] Semantic segmentations."

    def test_wrapfigure_annotated(self, tmp_path: Path):
        _touch_images(tmp_path, ["wrap.png"])
        tex = r"""
\begin{wrapfigure}{r}{0.4\textwidth}
  \includegraphics{wrap.png}
  \caption{Side note plot.}
  \label{fig:wrap}
\end{wrapfigure}
"""
        figs = texsource.resolve_figures(tex, tmp_path)
        assert figs[0].label == "fig:wrap"
        assert figs[0].caption == "Side note plot."


class TestP1RenderAndExport:
    def _make_jpeg(self, path: Path) -> None:
        import pymupdf

        doc = pymupdf.open()
        page = doc.new_page(width=24, height=24)
        page.get_pixmap().save(str(path))
        doc.close()

    def _make_pdf(self, path: Path) -> None:
        import pymupdf

        doc = pymupdf.open()
        doc.new_page(width=100, height=80)
        doc.save(str(path))
        doc.close()

    def test_export_raster_copies_same_ext_and_converts_diff_ext(self, tmp_path: Path):
        src = tmp_path / "photo.jpg"
        self._make_jpeg(src)

        out_jpg = tmp_path / "copied.jpg"
        info_copy = texsource.export_raster(src, out_jpg)
        assert info_copy["copied"] is True
        assert out_jpg.read_bytes().startswith(b"\xff\xd8\xff")

        out_png = tmp_path / "converted.png"
        info_conv = texsource.export_raster(src, out_png)
        assert info_conv["converted_from"] == ".jpg"
        assert out_png.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")

    def test_render_eps_without_companion_raises_render_unavailable(self, tmp_path: Path):
        import pytest

        eps = tmp_path / "plot.eps"
        eps.write_text("%!PS-Adobe-3.0 EPSF-3.0\nshowpage\n", encoding="ascii")
        with pytest.raises(texsource.RenderUnavailable, match="EPS"):
            texsource.render_figure(eps, tmp_path / "plot.png")

    def test_render_eps_uses_companion_converted_pdf(self, tmp_path: Path):
        eps = tmp_path / "logo.eps"
        eps.write_text("%!PS-Adobe-3.0 EPSF-3.0\nshowpage\n", encoding="ascii")
        self._make_pdf(tmp_path / "logo-eps-converted-to.pdf")

        out = tmp_path / "logo.png"
        info = texsource.render_figure(eps, out)
        assert info["companion_pdf"] == "logo-eps-converted-to.pdf"
        assert out.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")

    def test_tikz_warning_emitted(self, tmp_path: Path):
        import tarfile

        src = tmp_path / "src"
        src.mkdir()
        (src / "main.tex").write_text(
            "\\documentclass{article}\\begin{document}"
            "\\begin{tikzpicture}\\draw (0,0)--(1,1);\\end{tikzpicture}"
            "\\end{document}",
            encoding="utf-8",
        )
        tar_path = tmp_path / "pkg.tar.gz"
        with tarfile.open(tar_path, "w:gz") as tar:
            tar.add(src / "main.tex", arcname="main.tex")

        doc = texsource.read_package(tar_path, workdir=tmp_path / "work")
        assert any("1 tikzpicture" in w for w in doc.warnings)

    def test_render_index_matches_files_when_unresolved_precedes_resolved(
        self, tmp_path: Path, monkeypatch
    ):
        """Figure #1 is MISSING and Figure #2 is a .jpg: --render 1 must report
        unresolved, and --render 2 must export Figure #2 with .jpg extension."""
        from types import SimpleNamespace

        from paperx.cli.commands import _render_tex_figure
        from paperx.cli.output import EXIT_NOT_FOUND, EXIT_OK

        wd = tmp_path / "work"
        wd.mkdir()
        self._make_jpeg(wd / "second.jpg")
        doc = texsource.TexDocument(
            entry="main.tex",
            text="",
            figures=[
                texsource.Figure(ref="missing.png", resolved=False),
                texsource.Figure(ref="second.jpg", path="second.jpg", kind="raster", resolved=True),
            ],
        )
        monkeypatch.chdir(tmp_path)

        out1 = _render_tex_figure("arxiv:0000.00000", {}, doc, wd, 1, SimpleNamespace(output=None))
        assert out1.exit_code == EXIT_NOT_FOUND
        assert "unresolved" in out1.payload["error"]

        out2 = _render_tex_figure("arxiv:0000.00000", {}, doc, wd, 2, SimpleNamespace(output=None))
        assert out2.exit_code == EXIT_OK
        dest = Path(out2.payload["rendered"]["path"])
        assert dest.name == "figure-2.jpg"
        assert dest.read_bytes().startswith(b"\xff\xd8\xff")


class TestP2CommentsAndSplicing:
    def test_commented_iffalse_does_not_swallow_following_content(self):
        tex = (
            "\\section{Intro}\n"
            "% \\iffalse old draft\n"
            "\\section{Results}\n"
            "Score is 99.9.\n"
            "\\iftrue\n"
            "kept\n"
            "\\fi\n"
            "\\section{Conclusion}\n"
        )
        cleaned = texsource.strip_comments(tex)
        assert "\\section{Results}" in cleaned
        assert "Score is 99.9." in cleaned
        assert "kept" in cleaned
        assert "\\section{Conclusion}" in cleaned

    def test_nested_iffalse_and_verbatim_protection(self):
        tex = (
            "Before.\n"
            "\\iffalse\n"
            "dropped outer\n"
            "\\iftrue\n"
            "dropped inner\n"
            "\\fi\n"
            "still dropped\n"
            "\\fi\n"
            "\\begin{verbatim}\n"
            "% keep percent\n"
            "\\iffalse keep in verbatim \\fi\n"
            "\\begin{comment} keep \\end{comment}\n"
            "\\end{verbatim}\n"
            "\\let\\myflag\\iffalse\n"
            "After.\n"
        )
        cleaned = texsource.strip_comments(tex)
        assert "Before." in cleaned
        assert "dropped outer" not in cleaned
        assert "dropped inner" not in cleaned
        assert "still dropped" not in cleaned
        assert "% keep percent" in cleaned
        assert "\\iffalse keep in verbatim \\fi" in cleaned
        assert "\\begin{comment} keep \\end{comment}" in cleaned
        assert "After." in cleaned

    def test_splice_preserves_bbl_and_dotted_tex_stems(self, tmp_path: Path):
        """Matches 2206.08023 (\\input{paper.bbl}) and dotted table stems."""
        (tmp_path / "tables").mkdir()
        (tmp_path / "tables" / "tab_v1.2.tex").write_text("TableV12Data\n", encoding="utf-8")
        (tmp_path / "paper.bbl").write_text("\\bibitem{k1} RefOne\n", encoding="utf-8")
        entry = tmp_path / "paper.tex"
        entry.write_text(
            "\\documentclass{article}\\begin{document}\n"
            "\\input{tables/tab_v1.2}\n"
            "\\input{paper.bbl}\n"
            "\\end{document}\n",
            encoding="utf-8",
        )
        warnings: list[str] = []
        spliced = texsource.splice(entry, tmp_path, warnings=warnings)
        assert warnings == []
        assert "TableV12Data" in spliced
        assert "\\bibitem{k1} RefOne" in spliced
        assert set(texsource._contributors(entry, tmp_path)) == {
            "paper.tex",
            "tables/tab_v1.2.tex",
            "paper.bbl",
        }

    def test_commented_verbatim_does_not_leak_comments_or_figures(self, tmp_path: Path):
        """Matches 2209.15076: '% \\begin{verbatim}' must not enter verbatim mode."""
        tex = (
            "\\section{Intro}\n"
            "% \\begin{verbatim}\n"
            "% \\includegraphics{myfile.eps}\n"
            "% \\end{verbatim}\n"
            "% trailing comment\n"
            "\\iffalse\n"
            "abandoned draft\n"
            "\\fi\n"
            "\\section{Body}\n"
        )
        cleaned = texsource.strip_comments(tex)
        assert "myfile.eps" not in cleaned
        assert "trailing comment" not in cleaned
        assert "abandoned draft" not in cleaned
        assert "\\section{Body}" in cleaned
        assert texsource.resolve_figures(cleaned, tmp_path) == []

    def test_iff_and_etoolbox_inside_iffalse_do_not_swallow_real_sections(self):
        """Math \\iff, \\ifthenelse, \\ifdef, \\newif do not pair with \\fi."""
        tex = (
            "\\iftrue\n"
            "\\iffalse\n"
            "Old proof: $A \\iff B$, \\ifthenelse{\\equal{a}{b}}{x}{y}, "
            "\\ifdef{\\foo}{1}{2}, \\newif\\ifdraft.\n"
            "\\fi\n"
            "\\section{Main Results}\n"
            "Accuracy is 99.5\\%.\n"
            "\\fi\n"
            "\\section{Conclusion}\n"
        )
        cleaned = texsource.strip_comments(tex)
        assert "Old proof" not in cleaned
        assert "\\section{Main Results}" in cleaned
        assert "Accuracy is 99.5\\%." in cleaned
        assert "\\section{Conclusion}" in cleaned

    def test_splice_blocks_path_traversal_outside_root(self, tmp_path: Path):
        pkg = tmp_path / "pkg"
        pkg.mkdir()
        (tmp_path / "secret.txt").write_text("TOP_SECRET_DATA\n", encoding="utf-8")
        (pkg / "sections").mkdir()
        (pkg / "tables").mkdir()
        (pkg / "tables" / "t1.tex").write_text("LegitTable\n", encoding="utf-8")
        (pkg / "sections" / "s1.tex").write_text("\\input{../tables/t1}\n", encoding="utf-8")
        entry = pkg / "main.tex"
        entry.write_text(
            "\\documentclass{article}\\begin{document}\n"
            "\\input{sections/s1}\n"
            "\\input{../secret.txt}\n"
            "\\end{document}\n",
            encoding="utf-8",
        )
        warnings: list[str] = []
        spliced = texsource.splice(entry, pkg, warnings=warnings)
        assert "LegitTable" in spliced
        assert "TOP_SECRET_DATA" not in spliced
        assert any("secret.txt" in w for w in warnings)

    def test_export_raster_preserves_native_pixels_at_high_dpi_and_rgba_to_jpg(self, tmp_path: Path):
        """Converting a 300 DPI raster must keep native pixel dimensions (not 72 DPI)."""
        import pymupdf

        hi = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 300, 200), False)
        hi.set_dpi(300, 300)
        src_jpg = tmp_path / "fig300.jpg"
        hi.save(str(src_jpg))

        out_png = tmp_path / "fig300.png"
        info = texsource.export_raster(src_jpg, out_png)
        assert (info["width"], info["height"]) == (300, 200)
        assert out_png.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")

        rgba = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 120, 80), True)
        rgba.clear_with(0)
        rgba.set_alpha(bytes(120 * 80))  # true transparent (0, 0, 0, 0) background
        for x in range(40, 80):
            for y in range(20, 60):
                rgba.set_pixel(x, y, (0, 0, 0, 255))  # opaque black foreground
        src_rgba = tmp_path / "alpha.png"
        rgba.save(str(src_rgba))

        out_jpg = tmp_path / "alpha.jpg"
        info_jpg = texsource.export_raster(src_rgba, out_jpg)
        assert (info_jpg["width"], info_jpg["height"]) == (120, 80)
        assert out_jpg.read_bytes().startswith(b"\xff\xd8\xff")
        # Transparent (0,0,0,0) background must composite onto white, not black.
        out_pm = pymupdf.Pixmap(str(out_jpg))
        bg_px = out_pm.pixel(2, 2)
        fg_px = out_pm.pixel(60, 40)
        assert min(bg_px[:3]) >= 245, f"expected white background, got {bg_px}"
        assert max(fg_px[:3]) <= 15, f"expected black foreground, got {fg_px}"

        # Grayscale + alpha transparent PNG -> JPEG also composites onto white.
        gray_a = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 40, 40), True)
        gray_a.clear_with(0)
        gray_a.set_alpha(bytes(40 * 40))
        for x in range(12, 28):
            for y in range(12, 28):
                gray_a.set_pixel(x, y, (0, 255))
        src_ga = tmp_path / "gray_alpha.png"
        gray_a.save(str(src_ga))
        out_ga_jpg = tmp_path / "gray_alpha.jpg"
        texsource.export_raster(src_ga, out_ga_jpg)
        ga_pm = pymupdf.Pixmap(str(out_ga_jpg))
        assert min(ga_pm.pixel(2, 2)[:3]) >= 245
        assert max(ga_pm.pixel(20, 20)[:3]) <= 15

    def test_captionof_table_before_figure_caption_keeps_figure_label(self, tmp_path: Path):
        _touch_images(tmp_path, ["right.pdf"])
        tex = r"""
\begin{figure}
  \begin{tabular}{cc}a & b\end{tabular}
  \captionof{table}{Left table.}
  \label{tab:left}
  \includegraphics*{right.pdf}
  \caption*{Right figure.}
  \label{fig:right}
\end{figure}
"""
        figs = texsource.resolve_figures(tex, tmp_path)
        assert len(figs) == 1
        assert figs[0].label == "fig:right"
        assert figs[0].caption == "Right figure."

    def test_iffalse_else_macro_defs_escaped_backslash_and_verbatim_star(self, tmp_path: Path):
        import pytest

        # 1. \iffalse A \else B \fi must preserve the published \else branch B.
        tex_else = "Start\n\\iffalse\nOLD_DRAFT\n\\else\nPUBLISHED_BRANCH\n\\fi\nEnd\n"
        res_else = texsource.strip_comments(tex_else)
        assert "OLD_DRAFT" not in res_else
        assert "PUBLISHED_BRANCH" in res_else
        assert "Start" in res_else and "End" in res_else

        # 2. \newcommand{\myif}{\iftrue} and \def\myfalse{\iffalse} must not swallow sections.
        tex_macro = (
            "\\def\\myfalse{\\iffalse}\n"
            "\\iftrue\n"
            "\\iffalse\n"
            "\\newcommand*{\\myif}[1]{\\iftrue}\n"
            "foo \\\\if bar\n"
            "\\fi\n"
            "\\section{REAL_BODY}\n"
            "\\fi\n"
            "\\section{END}\n"
        )
        res_macro = texsource.strip_comments(tex_macro)
        assert "\\section{REAL_BODY}" in res_macro
        assert "\\section{END}" in res_macro

        # 3. verbatim* protects % inside; trailing comment after \end{verbatim} is stripped.
        tex_verb = (
            "\\begin{verbatim*}\n100% kept\n\\end{verbatim*}\n"
            "Before \\begin{verbatim}a % keep\\end{verbatim} % drop_after\n"
        )
        res_verb = texsource.strip_comments(tex_verb)
        assert "100% kept" in res_verb
        assert "a % keep" in res_verb
        assert "drop_after" not in res_verb

        # 4. find_entry rejects explicit path escaping package root.
        pkg = tmp_path / "pkg"
        pkg.mkdir()
        (pkg / "main.tex").write_text("\\documentclass{article}", encoding="utf-8")
        (tmp_path / "outside.tex").write_text("\\documentclass{article}", encoding="utf-8")
        with pytest.raises(texsource.TexSourceError, match="not found"):
            texsource.find_entry(pkg, [pkg / "main.tex"], explicit="../outside.tex")
