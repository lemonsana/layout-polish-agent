"""Standalone SVG/HTML visual redline diagnostic and before/after comparison reports."""

from layout_polish.report.html_report import (
    ReportGenerationResult,
    compute_before_after_diff,
    generate_html_report,
)
from layout_polish.report.svg_renderer import render_board_svg

__all__ = [
    "ReportGenerationResult",
    "compute_before_after_diff",
    "generate_html_report",
    "render_board_svg",
]
