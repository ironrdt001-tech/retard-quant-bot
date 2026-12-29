"""PDF downloader, PyMuPDF text extractor, and Gemini structured catalyst parser."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Awaitable, Callable

import fitz  # PyMuPDF
import httpx
from google import genai
from google.genai import types

from src.config import Settings
from src.models import ParsedCatalyst, RawFiling

logger = logging.getLogger(__name__)

MIN_TEXT_CHARS = 250
MAX_TEXT_CHARS = 20000
MAX_OUTPUT_TOKENS = 1024
MAX_PAGES_TEXT = 12
MAX_RETRIES = 2
RATE_LIMIT_BACKOFF_SECONDS = 15.0


def _is_rate_limit_error(exc: Exception) -> bool:
    """Detect HTTP 429 / RESOURCE_EXHAUSTED rate-limit errors from Gemini SDK."""
    for attr in ("status_code", "code"):
        val = getattr(exc, attr, None)
        if val == 429 or str(val) == "429":
            return True
    resp = getattr(exc, "response", None)
    if resp is not None and getattr(resp, "status_code", None) == 429:
        return True
    msg = str(exc).lower()
    return "429" in msg or "resource_exhausted" in msg or "rate limit" in msg

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bseindia.com/",
    "Accept": "application/pdf,*/*;q=0.8",
}

SYSTEM_INSTRUCTION = """You are an institutional Indian equity event-driven analyst parsing BSE corporate announcement filings.
Extract ONLY factual information explicitly stated in the filing into the required JSON schema.

Critical rules:
1. catalyst_type: Classify accurately as ORDER_WIN, ACQUISITION, USFDA, CAPACITY_EXPANSION, JOINT_VENTURE, or NOISE.
2. Currency normalization (order_value_cr):
   - Always normalize to INR Crores.
   - 100 Lakhs = 1 Crore (divide Lakhs by 100).
   - 10 Million INR = 1 Crore (divide INR Millions by 10).
   - 1 Billion INR = 100 Crores (multiply INR Billions by 100).
   - For USD amounts, convert using ~85 INR per USD (e.g. $10M = ~₹85 Cr).
   - If NO monetary value is explicitly disclosed, return null. NEVER hallucinate or estimate a number.
3. is_binding:
   - True ONLY for firm, binding orders, contracts, Letters of Award (LoA), or confirmed work orders with committed scope.
   - MUST be False for MoUs, Expressions of Interest (EoI), non-binding Letters of Intent (LoI), empanelments, or rate/framework agreements with no guaranteed minimum quantity/value.
4. is_related_party:
   - An external third-party, government, or PSU order received BY a wholly-owned subsidiary or JV is is_related_party=False.
   - ONLY mark is_related_party=True when the awarding client/counterparty is a promoter, promoter group, holding company, subsidiary, associate, or group entity.
5. confidence: 0.0 to 1.0 reflecting clarity and completeness of the filing.
6. one_line_summary: One concise factual sentence summarizing who won what, value, and timeline.
"""


def extract_pdf_text(pdf_bytes: bytes, max_pages: int = MAX_PAGES_TEXT) -> str:
    """Extract text from the first `max_pages` pages of a PDF using PyMuPDF."""
    text_parts: list[str] = []
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        page_count = min(len(doc), max_pages)
        for idx in range(page_count):
            page_text = doc.load_page(idx).get_text("text") or ""
            if page_text.strip():
                text_parts.append(page_text.strip())
    return "\n\n".join(text_parts)


def build_fallback_pdf_url(pdf_url: str) -> str | None:
    """Return AttachHis fallback URL when AttachLive returns HTTP 404."""
    if "/AttachLive/" in pdf_url:
        return pdf_url.replace("/AttachLive/", "/AttachHis/", 1)
    return None


class CatalystParser:
    """Downloads filing PDFs and extracts structured ParsedCatalyst via Gemini."""

    def __init__(
        self,
        settings: Settings,
        genai_client: Any | None = None,
        http_client: httpx.AsyncClient | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rate_limit_backoff_seconds: float = RATE_LIMIT_BACKOFF_SECONDS,
    ) -> None:
        self.settings = settings
        self._owns_http = http_client is None
        self._http = http_client or httpx.AsyncClient(
            headers=DEFAULT_HEADERS,
            timeout=30.0,
            follow_redirects=True,
        )
        self._genai = genai_client
        self._sleep = sleep_fn
        self._rate_limit_backoff_seconds = rate_limit_backoff_seconds
        self.settings.download_dir.mkdir(parents=True, exist_ok=True)

    def _get_genai_client(self) -> Any:
        if self._genai is None:
            if not self.settings.gemini_api_key:
                raise ValueError(
                    "GEMINI_API_KEY is not set. Add it to .env to enable Gemini parsing."
                )
            self._genai = genai.Client(api_key=self.settings.gemini_api_key)
        return self._genai

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def download_pdf(
        self,
        pdf_url: str,
        filename: str | None = None,
    ) -> bytes:
        """Download PDF bytes with AttachLive -> AttachHis 404 fallback and retries."""
        urls_to_try = [pdf_url]
        fallback = build_fallback_pdf_url(pdf_url)
        if fallback:
            urls_to_try.append(fallback)

        last_err: Exception | None = None
        for url in urls_to_try:
            for attempt in range(MAX_RETRIES + 1):
                try:
                    resp = await self._http.get(url)
                    if resp.status_code == 404 and url != urls_to_try[-1]:
                        logger.debug("404 on %s, trying AttachHis fallback", url)
                        break
                    resp.raise_for_status()
                    pdf_bytes = resp.content
                    if filename:
                        cache_path = self.settings.download_dir / Path(filename).name
                        cache_path.write_bytes(pdf_bytes)
                    return pdf_bytes
                except (httpx.TimeoutException, httpx.NetworkError, httpx.HTTPStatusError) as exc:
                    last_err = exc
                    if (
                        isinstance(exc, httpx.HTTPStatusError)
                        and exc.response.status_code == 404
                    ):
                        break
                    if attempt < MAX_RETRIES:
                        await asyncio.sleep(1.5 * (2**attempt))
                    else:
                        logger.warning("PDF download failed for %s: %s", url, exc)

        raise RuntimeError(f"Failed to download PDF from {pdf_url}: {last_err}")

    def _call_gemini_sync(
        self, contents: Any, model: str | None = None
    ) -> ParsedCatalyst:
        client = self._get_genai_client()
        config = types.GenerateContentConfig(
            system_instruction=SYSTEM_INSTRUCTION,
            response_mime_type="application/json",
            response_schema=ParsedCatalyst,
            temperature=0.0,
            max_output_tokens=MAX_OUTPUT_TOKENS,
        )
        response = client.models.generate_content(
            model=model or self.settings.gemini_model,
            contents=contents,
            config=config,
        )
        parsed = getattr(response, "parsed", None)
        if isinstance(parsed, ParsedCatalyst):
            return parsed
        return ParsedCatalyst.model_validate_json(response.text)

    async def _call_gemini_with_retry(self, contents: Any) -> ParsedCatalyst:
        models = self.settings.gemini_model_chain or [self.settings.gemini_model]
        last_err: Exception | None = None

        for rl_pass in range(2):
            all_rate_limited = True
            for model in models:
                attempt = 0
                while attempt <= MAX_RETRIES:
                    try:
                        return await asyncio.to_thread(
                            self._call_gemini_sync, contents, model
                        )
                    except Exception as exc:
                        last_err = exc
                        if _is_rate_limit_error(exc):
                            logger.warning(
                                "Gemini HTTP 429 on model=%s; trying next fallback model",
                                model,
                            )
                            break  # Move immediately to next model bucket (zero sleep)
                        all_rate_limited = False
                        if attempt < MAX_RETRIES:
                            await self._sleep(1.5 * (2**attempt))
                            attempt += 1
                        else:
                            # Non-429 failure after retries: try next model if any
                            logger.warning(
                                "Gemini model=%s failed (%s); trying next model if available",
                                model,
                                exc,
                            )
                            break

            if all_rate_limited:
                if rl_pass == 0:
                    logger.warning(
                        "All Gemini models rate-limited (429) across %s; backing off %.1fs (1 retry pass)",
                        models,
                        self._rate_limit_backoff_seconds,
                    )
                    await self._sleep(self._rate_limit_backoff_seconds)
                    continue
                raise RuntimeError(
                    f"Gemini rate-limited (429) across {models}: {last_err}"
                ) from last_err
            break

        raise RuntimeError(f"Gemini parsing failed: {last_err}") from last_err

    async def parse_pdf_bytes(
        self,
        filing: RawFiling,
        pdf_bytes: bytes,
    ) -> ParsedCatalyst:
        """Two-stage extraction: PyMuPDF text first, multimodal PDF bytes if scanned."""
        extracted_text = extract_pdf_text(pdf_bytes)
        header = (
            f"Company: {filing.company_name} (BSE: {filing.scrip_code})\n"
            f"Headline: {filing.headline}\n"
            f"Category: {filing.category} / {filing.subcategory}\n"
            f"Disseminated: {filing.disseminated_at.isoformat()}\n\n"
        )

        if len(extracted_text.strip()) >= MIN_TEXT_CHARS:
            truncated_text = extracted_text[:MAX_TEXT_CHARS]
            logger.debug(
                "Using text mode for %s (%d chars extracted, %d sent)",
                filing.news_id,
                len(extracted_text),
                len(truncated_text),
            )
            contents: Any = header + "Filing text:\n" + truncated_text
        else:
            logger.debug(
                "Using multimodal PDF bytes mode for %s (%d chars extracted)",
                filing.news_id,
                len(extracted_text),
            )
            contents = [
                header + "Parse the attached scanned PDF corporate announcement.",
                types.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf"),
            ]

        return await self._call_gemini_with_retry(contents)

    async def parse_filing(self, filing: RawFiling) -> ParsedCatalyst:
        """Download filing PDF (if URL available) and parse with Gemini."""
        if not filing.pdf_url:
            header = (
                f"Company: {filing.company_name} (BSE: {filing.scrip_code})\n"
                f"Headline: {filing.headline}\n"
                f"Category: {filing.category} / {filing.subcategory}\n"
                "Note: No PDF attachment was provided."
            )
            return await self._call_gemini_with_retry(header)

        pdf_bytes = await self.download_pdf(filing.pdf_url, filename=filing.pdf_filename)
        return await self.parse_pdf_bytes(filing, pdf_bytes)
