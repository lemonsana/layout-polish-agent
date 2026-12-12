"""Stage 2 of the onsite constraint-sheet pipeline: locate and download datasheets.

Given an MPN and/or an LCSC number, resolve a datasheet PDF URL and download
it. Only extracted structured constraints (with citations) are ever kept --
PDFs are never hosted in the repo and are cached only under the caller's
work directory, never under the repo.

Feasibility, measured 2026-12-11 (see CONSTRAINT-SHEET-ONSITE.md):

* LCSC product page (``https://www.lcsc.com/product-detail/<C-number>.html``)
  is server-rendered and DOES contain datasheet links, including the
  canonical ``https://www.lcsc.com/datasheet/<C-number>.pdf``. Feasible.
* LCSC search by MPN is NOT feasible: the search page is JS-rendered (same
  76,983-byte shell for every query, no part numbers in the HTML) and the
  ``wmsc`` search API returns 404. MPN -> LCSC resolution is therefore a
  documented dead end; the pipeline records it and moves on.
* Vendor direct-PDF patterns verified: ST
  (``https://www.st.com/resource/en/datasheet/<mpn-lower>.pdf``, with an
  STM32 family fallback -- ST names STM32 datasheets by line + pin count +
  flash size, so STM32F405RGT6W resolves to ``stm32f405rg.pdf``) and TI
  (``https://www.ti.com/lit/ds/symlink/<mpn-lower>.pdf``, with a
  package-suffix fallback -- TPS5430DDA resolves to ``tps5430.pdf``).
  Each candidate is verified with a HEAD request before download; other
  vendors are not yet covered. A wrong family hit is caught at extraction:
  the SOP requires the agent to confirm the datasheet title matches the MPN.
* alldatasheet.com returns 403 to automated access -- not used.

A part with no resolvable datasheet returns ``status="not_found"`` with a
per-attempt log and a work-order note. It is never guessed.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

MAX_PDF_BYTES = 50 * 1024 * 1024  # 50 MB: a datasheet larger than this is suspect
HTTP_TIMEOUT_S = 60
USER_AGENT = "LayoutPolish/onsite-datasheet-fetch (project: lemonsana/layout-polish-agent)"

# (status, headers, body) for a GET or HEAD request.
HttpGetter = Callable[[str, str], tuple[int, dict, bytes]]

_LCSC_PDF_RE = re.compile(
    r"https://datasheet\.lcsc\.com/datasheet/pdf/[0-9a-f]+\.pdf"
    r"|https://www\.lcsc\.com/datasheet/C[0-9]+\.pdf"
)


def default_http_get(url: str, method: str = "GET") -> tuple[int, dict, bytes]:
    """Stdlib HTTP GET/HEAD with a browser UA and a size cap on GET."""
    req = urllib.request.Request(url, method=method, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
            headers = dict(resp.headers.items())
            if method == "HEAD":
                return resp.status, headers, b""
            body = resp.read(MAX_PDF_BYTES + 1)
            if len(body) > MAX_PDF_BYTES:
                raise ValueError(f"{url}: PDF larger than {MAX_PDF_BYTES} bytes")
            return resp.status, headers, body
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), b""


@dataclass
class FetchAttempt:
    source: str  # e.g. "lcsc-product", "st-direct", "lcsc-search"
    detail: str
    ok: bool

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class FetchResult:
    """The outcome of one datasheet fetch (success or honest failure)."""

    mpn: str
    lcsc: str | None
    # "downloaded" | "not_found" | "egress_unconfirmed" (zero requests)
    status: str
    pdf_url: str | None = None
    pdf_path: str | None = None
    text_path: str | None = None
    attempts: list[FetchAttempt] = field(default_factory=list)
    note: str = ""
    egress_manifest: dict | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def resolve_lcsc_product(lcsc: str, http_get: HttpGetter) -> tuple[str | None, list[str]]:
    """Datasheet URL for an LCSC part number, or (None, tried).

    Prefers the canonical ``/datasheet/<C-number>.pdf`` URL (verified with
    HEAD); falls back to the first ``datasheet.lcsc.com`` link scraped from
    the product page.
    """
    tried: list[str] = []
    canonical = f"https://www.lcsc.com/datasheet/{lcsc}.pdf"
    tried.append(canonical)
    status, _, _ = http_get(canonical, "HEAD")
    if status == 200:
        return canonical, tried
    page_url = f"https://www.lcsc.com/product-detail/{lcsc}.html"
    tried.append(page_url)
    status, _, body = http_get(page_url, "GET")
    if status != 200:
        return None, tried
    found = _LCSC_PDF_RE.findall(body.decode("utf-8", "ignore"))
    return (found[0] if found else None), tried


_STM32_RE = re.compile(r"^STM32([A-Z]\d{3})([A-Z])([A-Z0-9])", re.IGNORECASE)

# TI package suffixes stripped to reach the family datasheet symlink
# (TI names datasheets by family, e.g. TPS5430DDA -> tps5430.pdf).
# Each candidate is HEAD-verified; a wrong hit is caught at extraction
# because the SOP requires the agent to confirm the datasheet title.
_TI_PACKAGE_SUFFIXES = ("DDA", "DBV", "DGN", "PWP", "PW", "D", "P")


def _st_candidates(mpn: str) -> list[str]:
    """ST datasheet URL candidates for an MPN (full, then STM32 family).

    ST names STM32 datasheets by line + pin count + flash size, not by the
    full order code: STM32F405RGT6W's datasheet is ``stm32f405rg.pdf``.
    """
    candidates = [f"https://www.st.com/resource/en/datasheet/{mpn.lower()}.pdf"]
    m = _STM32_RE.match(mpn)
    if m:
        family = "stm32" + "".join(m.groups()).lower()
        family_url = f"https://www.st.com/resource/en/datasheet/{family}.pdf"
        if family_url not in candidates:
            candidates.append(family_url)
    return candidates


def _ti_candidates(mpn: str) -> list[str]:
    """TI datasheet URL candidates for an MPN (full, then family)."""
    lower = mpn.lower()
    candidates = [f"https://www.ti.com/lit/ds/symlink/{lower}.pdf"]
    for suffix in _TI_PACKAGE_SUFFIXES:
        if lower.endswith(suffix.lower()) and len(lower) - len(suffix) >= 4:
            stem = lower[: -len(suffix)]
            if stem[-1].isdigit():
                url = f"https://www.ti.com/lit/ds/symlink/{stem}.pdf"
                if url not in candidates:
                    candidates.append(url)
    return candidates


def _first_ok(candidates: list[str], http_get: HttpGetter) -> tuple[str | None, list[str]]:
    """Return the first candidate URL whose HEAD returns 200, plus the list tried."""
    tried: list[str] = []
    for url in candidates:
        tried.append(url)
        status, _, _ = http_get(url, "HEAD")
        if status == 200:
            return url, tried
    return None, tried


def resolve_st_direct(mpn: str, http_get: HttpGetter) -> tuple[str | None, list[str]]:
    """ST datasheet URL for an MPN, or (None, tried). HEAD-verified."""
    return _first_ok(_st_candidates(mpn), http_get)


def resolve_ti_direct(mpn: str, http_get: HttpGetter) -> tuple[str | None, list[str]]:
    """TI datasheet URL for an MPN, or (None, tried). HEAD-verified."""
    return _first_ok(_ti_candidates(mpn), http_get)


def extract_text(pdf_path: Path, text_path: Path) -> bool:
    """Extract a PDF's text with ``pdftotext -layout`` when available.

    Returns True when the text file was written. A missing ``pdftotext``
    binary is not an error -- the agent can still read the PDF -- but the
    caller should record it.
    """
    if shutil.which("pdftotext") is None:
        return False
    proc = subprocess.run(
        ["pdftotext", "-layout", str(pdf_path), str(text_path)],
        capture_output=True,
        timeout=300,
    )
    return proc.returncode == 0 and text_path.is_file()


def outbound_destinations(mpn: str, lcsc: str | None = None) -> list[str]:
    """Origins a fetch would contact (identifiers only in paths)."""
    dests = ["https://www.st.com", "https://www.ti.com"]
    if lcsc:
        dests.insert(0, "https://www.lcsc.com")
    return dests


def onsite_egress_manifest(items: list[str], *,
                           destinations: list[str],
                           project_fingerprint: str = "no-project") -> dict:
    """User-visible manifest: exact identifiers locally, audit-safe."""
    from layout_polish.egress import build_manifest
    return build_manifest(
        purpose="onsite_datasheet_fetch",
        destination_origin=destinations[0] if destinations else "",
        destinations=destinations,
        vendor="LCSC/ST/TI",
        model="datasheet",
        project_fingerprint=project_fingerprint,
        counts={"parts": len(items)},
        items=items,
    )


def fetch_datasheet(
    mpn: str,
    *,
    lcsc: str | None = None,
    work_dir: str | Path,
    http_get: HttpGetter | None = None,
    allow_outbound: bool = False,
    egress_confirmation_ids=None,
    audit_log=None,
    entrypoint: str = "onsite",
    project_fingerprint: str = "no-project",
) -> FetchResult:
    """Locate and download one chip's datasheet PDF (+ extracted text).

    Tries, in order: LCSC product page (when an LCSC number is known),
    ST direct, TI direct. LCSC search by MPN is recorded as not feasible
    (see module docstring) rather than attempted. Returns a FetchResult;
    on failure ``status == "not_found"`` and no sheet is ever produced.
    """
    injected = http_get is not None
    http_get = http_get or default_http_get
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    result = FetchResult(mpn=mpn, lcsc=lcsc, status="not_found")
    # Local cache first: a previously downloaded datasheet needs no egress.
    cached_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", mpn.lower()) + ".pdf"
    cached_pdf = work_dir / cached_name
    if cached_pdf.is_file() and cached_pdf.stat().st_size > 0:
        text_path = work_dir / (cached_name + ".txt")
        result.status = "downloaded"
        result.pdf_path = str(cached_pdf)
        result.text_path = str(text_path) if text_path.is_file() else None
        result.attempts.append(FetchAttempt(
            source="local-cache", detail="cached datasheet reused; zero requests",
            ok=True))
        result.note = "Local cache hit; no outbound query was made."
        return result
    if not injected:
        # P1-14: real outbound queries need confirmation / explicit
        # authorization.  Only the part identifier leaves; never project
        # name, designators, quantities or BOM combination.
        from layout_polish.egress import authorize_egress
        items = [mpn] + ([lcsc] if lcsc else [])
        manifest = onsite_egress_manifest(
            items, destinations=outbound_destinations(mpn, lcsc),
            project_fingerprint=project_fingerprint)
        result.egress_manifest = manifest
        decision = authorize_egress(
            manifest, explicit=bool(allow_outbound),
            confirmation_ids=egress_confirmation_ids,
            entrypoint=entrypoint, audit_log=audit_log)
        if not decision["allowed"]:
            result.status = "egress_unconfirmed"
            result.note = (
                "Outbound datasheet query not confirmed: zero requests sent. "
                "Review the egress manifest (identifiers + domains), then "
                "confirm or pass explicit authorization.")
            return result
    pdf_url: str | None = None

    if lcsc:
        pdf_url, tried = resolve_lcsc_product(lcsc, http_get)
        result.attempts.append(
            FetchAttempt(
                source="lcsc-product",
                detail=f"tried {', '.join(tried)}",
                ok=pdf_url is not None,
            )
        )
    if pdf_url is None:
        pdf_url, tried = resolve_st_direct(mpn, http_get)
        result.attempts.append(
            FetchAttempt(
                source="st-direct",
                detail=f"tried {', '.join(tried)}",
                ok=pdf_url is not None,
            )
        )
    if pdf_url is None:
        pdf_url, tried = resolve_ti_direct(mpn, http_get)
        result.attempts.append(
            FetchAttempt(
                source="ti-direct",
                detail=f"tried {', '.join(tried)}",
                ok=pdf_url is not None,
            )
        )
    result.attempts.append(
        FetchAttempt(
            source="lcsc-search",
            detail=(
                "not feasible: LCSC search page is JS-rendered and the wmsc "
                "search API returns 404 (probed 2026-12-11); MPN -> LCSC "
                "resolution needs the BOM's LCSC number or a manual lookup"
            ),
            ok=False,
        )
    )

    if pdf_url is None:
        result.note = (
            f"No public datasheet located for {mpn}. Do not guess one: "
            f"search the web for '{mpn} datasheet pdf', or take the LCSC "
            "number from the BOM and retry with --lcsc."
        )
        return result

    pdf_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", mpn.lower()) + ".pdf"
    pdf_path = work_dir / pdf_name
    status, _, body = http_get(pdf_url, "GET")
    if status != 200 or not body:
        result.attempts.append(
            FetchAttempt(source="download", detail=f"GET {pdf_url} -> {status}", ok=False)
        )
        result.note = f"Datasheet URL resolved ({pdf_url}) but download failed (HTTP {status})."
        return result
    pdf_path.write_bytes(body)
    text_path = work_dir / (pdf_name + ".txt")
    text_ok = extract_text(pdf_path, text_path)
    result.status = "downloaded"
    result.pdf_url = pdf_url
    result.pdf_path = str(pdf_path)
    result.text_path = str(text_path) if text_ok else None
    result.attempts.append(
        FetchAttempt(source="download", detail=f"GET {pdf_url} -> {len(body)} bytes", ok=True)
    )
    if not text_ok:
        result.note = "PDF downloaded; text extraction unavailable (pdftotext missing)."
    return result
