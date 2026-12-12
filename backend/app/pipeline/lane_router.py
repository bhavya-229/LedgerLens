"""Fast O(1) PDF lane classifier (<2 ms) for dual-lane intake routing."""

from app.config import settings

LANE_FAST_DIGITAL = "fast_digital"
LANE_HEAVY_OCR = "heavy_ocr"


def route_intake_lane(sample_bytes: bytes, size_bytes: int, filename: str) -> str:
    """Classify an incoming PDF into `fast_digital` or `heavy_ocr` without heavy parsing.

    Workers verify actual page metrics via `detect_document_type()` and automatically
    re-route scanned pages discovered on `fast_digital` to `heavy_ocr` so heavy OCR
    never blocks fast digital PDFs.
    """
    lower_name = (filename or "").lower()
    if "scanned" in lower_name or "scan" in lower_name or "ocr" in lower_name:
        return LANE_HEAVY_OCR

    has_font = b"/Font" in sample_bytes or b"/ToUnicode" in sample_bytes
    has_raster = any(
        marker in sample_bytes
        for marker in (b"/DCTDecode", b"/JPXDecode", b"/CCITTFaxDecode", b"/JBIG2Decode")
    )

    if size_bytes > settings.FAST_LANE_MAX_BYTES and (has_raster or not has_font):
        return LANE_HEAVY_OCR

    if has_raster and not has_font and size_bytes > 250_000:
        return LANE_HEAVY_OCR

    return LANE_FAST_DIGITAL
