"""Shared deterministic extraction, reconciliation, and classification runner."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable, List, Optional

import pikepdf
from fastapi import status

from app.classification.hybrid import default_hybrid_classifier
from app.core.storage import StatementRecord
from app.errors import ErrorCode, ProcessingError
from app.pipeline.intake import cleanup_intake_file
from app.pipeline.layout.row_builder import reconstruct_transaction_rows
from app.pipeline.layout.table_detector import detect_table_header
from app.pipeline.layout.words import Word, cluster_words_into_lines
from app.pipeline.native_extract import extract_native_words_from_document
from app.pipeline.ocr.tesseract import default_ocr_engine
from app.pipeline.parse.amounts import parse_amount
from app.pipeline.parse.dates import parse_date
from app.pipeline.parse.metadata import extract_metadata_from_text
from app.pipeline.pdf_type import DocumentTypeReport, PageType, detect_document_type
from app.pipeline.validate.reconcile import validate_and_reconcile_transactions
from app.schemas.transaction import NormalizedTransaction
import uuid


class RerouteToHeavyOcr(Exception):
    """Signal raised on fast_digital lane when scanned/hybrid pages are discovered."""

    def __init__(self, doc_report: DocumentTypeReport):
        super().__init__("Scanned or hybrid pages detected; rerouting to heavy_ocr lane.")
        self.doc_report = doc_report


def run_pipeline_on_file(
    initial_path: Path,
    *,
    statement_id: str,
    original_filename: str,
    sha256: str,
    file_size_bytes: int,
    page_count: int,
    password: Optional[str] = None,
    needs_password: bool = False,
    check_ocr_reroute: bool = False,
    async_bad_key_code: bool = False,
    on_progress: Optional[Callable[[str], None]] = None,
) -> StatementRecord:
    """Execute decryption, page classification, extraction/OCR, reconciliation, and ML classification."""
    working_path = initial_path
    decrypted_path: Optional[Path] = None

    try:
        if needs_password:
            if not password:
                err_code = ErrorCode.PDF_ENCRYPTED_BAD_KEY if async_bad_key_code else ErrorCode.PDF_ENCRYPTED
                raise ProcessingError(
                    code=err_code,
                    message="This bank statement is password-protected. Please provide a valid statement password.",
                    status_code=status.HTTP_401_UNAUTHORIZED,
                )
            try:
                decrypted_path = initial_path.with_suffix(".decrypted.pdf")
                with pikepdf.Pdf.open(initial_path, password=password) as enc_pdf:
                    page_count = len(enc_pdf.pages)
                    enc_pdf.save(decrypted_path)
                working_path = decrypted_path
            except pikepdf.PasswordError:
                err_code = ErrorCode.PDF_ENCRYPTED_BAD_KEY if async_bad_key_code else ErrorCode.WRONG_PASSWORD
                raise ProcessingError(
                    code=err_code,
                    message="The password provided is incorrect or missing for this encrypted PDF.",
                    status_code=status.HTTP_401_UNAUTHORIZED,
                )

        if on_progress:
            on_progress("Detecting page types (DIGITAL / SCANNED / HYBRID)")
        doc_report = detect_document_type(working_path)

        digital_page_nums = [
            p.page_number for p in doc_report.pages if p.page_type == PageType.DIGITAL
        ]
        scanned_page_nums = [
            p.page_number for p in doc_report.pages if p.page_type != PageType.DIGITAL
        ]

        if check_ocr_reroute and scanned_page_nums:
            raise RerouteToHeavyOcr(doc_report)

        all_words: List[Word] = []
        if digital_page_nums:
            if on_progress:
                on_progress(f"Extracting native PDF text ({len(digital_page_nums)} pages)")
            native_words = extract_native_words_from_document(
                working_path, pages_to_extract=digital_page_nums
            )
            all_words.extend(native_words)

        if scanned_page_nums:
            if on_progress:
                on_progress(f"Running CLAHE + Tesseract OCR ({len(scanned_page_nums)} pages)")
            max_workers = min(4, len(scanned_page_nums))
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                future_to_page = {
                    executor.submit(default_ocr_engine.ocr_page, working_path, p_num): p_num
                    for p_num in scanned_page_nums
                }
                for future in as_completed(future_to_page):
                    all_words.extend(future.result())

        all_words.sort(key=lambda w: (w.page_number, w.y0, w.x0))

        if on_progress:
            on_progress("Reconstructing table rows & normalizing transactions")
        lines = cluster_words_into_lines(all_words)
        header = detect_table_header(lines)

        raw_rows = reconstruct_transaction_rows(lines, header) if header else []

        normalized_txns: List[NormalizedTransaction] = []
        for r in raw_rows:
            parsed_d, d_flags = parse_date(r.date_raw)
            deb_amt, curr1, deb_flags = parse_amount(r.debit_raw)
            cred_amt, curr2, cred_flags = parse_amount(r.credit_raw)
            bal_amt, curr3, bal_flags = parse_amount(r.balance_raw)
            combined_flags = list(set(d_flags + deb_flags + cred_flags + bal_flags))

            normalized_txns.append(
                NormalizedTransaction(
                    id=str(uuid.uuid4()),
                    statement_id=statement_id,
                    line_number=r.line_number,
                    page_number=r.page_number,
                    date=parsed_d,
                    date_raw=r.date_raw,
                    description=r.description_raw,
                    description_raw=r.description_raw,
                    ref_no=r.ref_raw,
                    debit=deb_amt,
                    credit=cred_amt,
                    balance=bal_amt,
                    currency=curr1 or curr2 or curr3 or "AUD",
                    raw_debit=r.debit_raw,
                    raw_credit=r.credit_raw,
                    raw_balance=r.balance_raw,
                    flags=combined_flags,
                    row_confidence=r.confidence,
                    bounding_box=r.bounding_box,
                )
            )

        full_text = "\n".join([line.text for line in lines])
        stmt_meta = extract_metadata_from_text(full_text)

        open_dec: Optional[Decimal] = None
        close_dec: Optional[Decimal] = None
        if stmt_meta.opening_balance:
            try:
                open_dec = Decimal(stmt_meta.opening_balance.replace(",", ""))
            except (InvalidOperation, TypeError):
                pass
        if stmt_meta.closing_balance:
            try:
                close_dec = Decimal(stmt_meta.closing_balance.replace(",", ""))
            except (InvalidOperation, TypeError):
                pass

        if on_progress:
            on_progress("Reconciling balances & running hybrid classifier")
        reconciled_txns, recon_summary = validate_and_reconcile_transactions(
            normalized_txns,
            opening_balance=open_dec,
            closing_balance=close_dec,
        )
        classified_txns = default_hybrid_classifier.classify_all(reconciled_txns)

        return StatementRecord(
            id=statement_id,
            filename=original_filename,
            sha256=sha256,
            file_size_bytes=file_size_bytes,
            page_count=page_count,
            doc_type_report=doc_report,
            reconciliation_summary=recon_summary,
            transactions=classified_txns,
            metadata=stmt_meta,
            created_at=datetime.now(timezone.utc).isoformat(),
        )
    finally:
        if decrypted_path:
            cleanup_intake_file(decrypted_path)
