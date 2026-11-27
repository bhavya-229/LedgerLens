"""Excel (.xlsx) export engine with styled tables and formula defense."""

import io
from decimal import Decimal
from typing import List, Optional
import xlsxwriter

from app.schemas.transaction import NormalizedTransaction
from app.export.csv_exporter import sanitize_formula_injection


def export_transactions_to_xlsx(
    transactions: List[NormalizedTransaction],
    bank_name: str = "Bank Statement",
    account_number: Optional[str] = None,
    quality_score: float = 100.0,
) -> bytes:
    """Generate multi-sheet Excel file containing reviewed transactions and statement summary."""
    output = io.BytesIO()
    workbook = xlsxwriter.Workbook(output, {"in_memory": True})

    # Formats
    header_fmt = workbook.add_format({
        "bold": True,
        "bg_color": "#2E2C8F",
        "font_color": "#FFFFFF",
        "border": 1,
        "valign": "vcenter",
    })
    section_banner_fmt = workbook.add_format({
        "bold": True,
        "bg_color": "#1E3A8A",
        "font_color": "#FFFFFF",
        "border": 1,
        "valign": "vcenter",
        "font_size": 11,
    })
    tbl_header_fmt = workbook.add_format({
        "bold": True,
        "bg_color": "#3B82F6",
        "font_color": "#FFFFFF",
        "border": 1,
        "valign": "vcenter",
        "align": "center",
    })
    cell_fmt = workbook.add_format({"border": 1, "valign": "vcenter"})
    date_fmt = workbook.add_format({"border": 1, "num_format": "yyyy-mm-dd", "align": "center"})
    amount_fmt = workbook.add_format({"border": 1, "num_format": "#,##0.00", "align": "right"})
    percent_fmt = workbook.add_format({"border": 1, "num_format": "0.0%", "align": "right"})
    int_fmt = workbook.add_format({"border": 1, "num_format": "#,##0", "align": "center"})

    bold_row_fmt = workbook.add_format({
        "bold": True,
        "border": 1,
        "bg_color": "#F1F5F9",
        "valign": "vcenter",
    })
    bold_amount_fmt = workbook.add_format({
        "bold": True,
        "border": 1,
        "bg_color": "#F1F5F9",
        "num_format": "#,##0.00",
        "align": "right",
        "valign": "vcenter",
    })
    bold_percent_fmt = workbook.add_format({
        "bold": True,
        "border": 1,
        "bg_color": "#F1F5F9",
        "num_format": "0.0%",
        "align": "right",
        "valign": "vcenter",
    })
    bold_int_fmt = workbook.add_format({
        "bold": True,
        "border": 1,
        "bg_color": "#F1F5F9",
        "num_format": "#,##0",
        "align": "center",
        "valign": "vcenter",
    })

    warning_fmt = workbook.add_format({
        "border": 1,
        "bg_color": "#FEF3F2",
        "font_color": "#B42318",
        "valign": "vcenter",
    })

    # --- Sheet 1: Transactions ---
    ws = workbook.add_worksheet("Transactions")
    ws.freeze_panes(1, 0)

    headers = [
        ("Date", 12),
        ("Description", 35),
        ("Reference", 15),
        ("Debit", 14),
        ("Credit", 14),
        ("Balance", 14),
        ("Category", 22),
        ("Subcategory", 18),
        ("Source", 12),
        ("Confidence", 12),
        ("Flags", 20),
    ]

    for col_idx, (h_title, col_width) in enumerate(headers):
        ws.write(0, col_idx, h_title, header_fmt)
        ws.set_column(col_idx, col_idx, col_width)

    for row_idx, txn in enumerate(transactions, start=1):
        has_warning = bool(txn.flags)
        base_style = warning_fmt if has_warning else cell_fmt

        source_val = (
            txn.category_source.value
            if hasattr(txn.category_source, "value")
            else str(txn.category_source)
        )

        ws.write(row_idx, 0, sanitize_formula_injection(txn.date or txn.date_raw), date_fmt)
        ws.write(row_idx, 1, sanitize_formula_injection(txn.description), base_style)
        ws.write(row_idx, 2, sanitize_formula_injection(txn.ref_no or ""), base_style)
        if txn.debit is not None:
            ws.write_number(row_idx, 3, float(txn.debit), amount_fmt)
        else:
            ws.write_blank(row_idx, 3, None, cell_fmt)
        if txn.credit is not None:
            ws.write_number(row_idx, 4, float(txn.credit), amount_fmt)
        else:
            ws.write_blank(row_idx, 4, None, cell_fmt)
        if txn.balance is not None:
            ws.write_number(row_idx, 5, float(txn.balance), amount_fmt)
        else:
            ws.write_blank(row_idx, 5, None, cell_fmt)

        ws.write(row_idx, 6, sanitize_formula_injection(txn.category), base_style)
        ws.write(row_idx, 7, sanitize_formula_injection(txn.subcategory or ""), base_style)
        ws.write(row_idx, 8, source_val, base_style)
        ws.write(row_idx, 9, round(txn.category_confidence, 2), base_style)
        ws.write(row_idx, 10, sanitize_formula_injection("; ".join(txn.flags)), base_style)

    # --- Sheet 2: Statement Summary ---
    ws_summary = workbook.add_worksheet("Summary")
    ws_summary.set_column(0, 0, 26)  # Category / Statement Metric
    ws_summary.set_column(1, 1, 34)  # Item Description / Value / Count
    ws_summary.set_column(2, 2, 22)  # Subcategory / Total Debits
    ws_summary.set_column(3, 3, 16)  # Items Count / Total Credits
    ws_summary.set_column(4, 4, 18)  # Total Debits / Net Amount
    ws_summary.set_column(5, 5, 18)  # Total Credits / % of Total

    summary_headers = [("Statement Metric", 26), ("Value", 34)]
    for c_idx, (st, sw) in enumerate(summary_headers):
        ws_summary.write(0, c_idx, st, header_fmt)

    tot_deb = sum((t.debit for t in transactions if t.debit is not None), Decimal("0.00"))
    tot_cred = sum((t.credit for t in transactions if t.credit is not None), Decimal("0.00"))

    summary_rows = [
        ("Bank Name", sanitize_formula_injection(bank_name)),
        ("Account Number", sanitize_formula_injection(account_number or "N/A")),
        ("Total Transactions", len(transactions)),
        ("Quality Score", f"{quality_score:.1f}%"),
        ("Total Debits", float(tot_deb)),
        ("Total Credits", float(tot_cred)),
        ("Net Movement", float(tot_cred - tot_deb)),
    ]

    for s_idx, (label, val) in enumerate(summary_rows, start=1):
        ws_summary.write(s_idx, 0, label, cell_fmt)
        if isinstance(val, float):
            ws_summary.write_number(s_idx, 1, val, amount_fmt)
        elif isinstance(val, int):
            ws_summary.write_number(s_idx, 1, val, int_fmt)
        else:
            ws_summary.write(s_idx, 1, val, cell_fmt)

    # Aggregate categories and items
    category_groups = {}
    for txn in transactions:
        cat = txn.category or "Other / Unclassified"
        if cat not in category_groups:
            category_groups[cat] = {
                "count": 0,
                "debits": Decimal("0.00"),
                "credits": Decimal("0.00"),
                "items": {},
            }
        category_groups[cat]["count"] += 1
        d_val = txn.debit or Decimal("0.00")
        c_val = txn.credit or Decimal("0.00")
        category_groups[cat]["debits"] += d_val
        category_groups[cat]["credits"] += c_val

        # Track itemized transactions under each category
        desc = txn.description or "Unknown Payee"
        subcat = txn.subcategory or ""
        item_key = (desc, subcat)
        if item_key not in category_groups[cat]["items"]:
            category_groups[cat]["items"][item_key] = {
                "count": 0,
                "debits": Decimal("0.00"),
                "credits": Decimal("0.00"),
            }
        category_groups[cat]["items"][item_key]["count"] += 1
        category_groups[cat]["items"][item_key]["debits"] += d_val
        category_groups[cat]["items"][item_key]["credits"] += c_val

    # Sort categories: largest debit spend first, then credits
    sorted_categories = sorted(
        category_groups.items(),
        key=lambda item: (item[1]["debits"], item[1]["credits"]),
        reverse=True,
    )

    # --- Table 2: Category Summary & Totals ---
    row_cursor = len(summary_rows) + 2  # e.g., row 9
    ws_summary.merge_range(
        row_cursor, 0, row_cursor, 5, "CATEGORY BREAKDOWN & TOTALS", section_banner_fmt
    )
    row_cursor += 1

    cat_table_headers = [
        "Category",
        "Items (Transactions)",
        "Total Debits",
        "Total Credits",
        "Net Amount",
        "% of Total Spend",
    ]
    for c_idx, h_text in enumerate(cat_table_headers):
        ws_summary.write(row_cursor, c_idx, h_text, tbl_header_fmt)
    row_cursor += 1

    for cat_name, data in sorted_categories:
        ws_summary.write(row_cursor, 0, sanitize_formula_injection(cat_name), cell_fmt)
        ws_summary.write_number(row_cursor, 1, data["count"], int_fmt)
        ws_summary.write_number(row_cursor, 2, float(data["debits"]), amount_fmt)
        ws_summary.write_number(row_cursor, 3, float(data["credits"]), amount_fmt)
        ws_summary.write_number(row_cursor, 4, float(data["credits"] - data["debits"]), amount_fmt)
        pct = float(data["debits"] / tot_deb) if tot_deb > 0 else 0.0
        ws_summary.write_number(row_cursor, 5, pct, percent_fmt)
        row_cursor += 1

    # Total row for Category Summary
    ws_summary.write(row_cursor, 0, "Total All Categories", bold_row_fmt)
    ws_summary.write_number(row_cursor, 1, len(transactions), bold_int_fmt)
    ws_summary.write_number(row_cursor, 2, float(tot_deb), bold_amount_fmt)
    ws_summary.write_number(row_cursor, 3, float(tot_cred), bold_amount_fmt)
    ws_summary.write_number(row_cursor, 4, float(tot_cred - tot_deb), bold_amount_fmt)
    ws_summary.write_number(row_cursor, 5, 1.0 if tot_deb > 0 else 0.0, bold_percent_fmt)
    row_cursor += 1

    # --- Table 3: Detailed Category & Itemized Payee Breakdown ---
    row_cursor += 1  # 1 blank row
    ws_summary.merge_range(
        row_cursor, 0, row_cursor, 5, "CATEGORY & ITEMIZED PAYEE BREAKDOWN", section_banner_fmt
    )
    row_cursor += 1

    item_table_headers = [
        "Category",
        "Item / Payee Description",
        "Subcategory",
        "Item Count",
        "Total Debits",
        "Total Credits",
    ]
    for c_idx, h_text in enumerate(item_table_headers):
        ws_summary.write(row_cursor, c_idx, h_text, tbl_header_fmt)
    row_cursor += 1

    for cat_name, cat_data in sorted_categories:
        sorted_items = sorted(
            cat_data["items"].items(),
            key=lambda it: (it[1]["debits"], it[1]["credits"]),
            reverse=True,
        )
        for (desc, subcat), item_data in sorted_items:
            ws_summary.write(row_cursor, 0, sanitize_formula_injection(cat_name), cell_fmt)
            ws_summary.write(row_cursor, 1, sanitize_formula_injection(desc), cell_fmt)
            ws_summary.write(row_cursor, 2, sanitize_formula_injection(subcat or "-"), cell_fmt)
            ws_summary.write_number(row_cursor, 3, item_data["count"], int_fmt)
            ws_summary.write_number(row_cursor, 4, float(item_data["debits"]), amount_fmt)
            ws_summary.write_number(row_cursor, 5, float(item_data["credits"]), amount_fmt)
            row_cursor += 1

    # Total row for itemized breakdown
    ws_summary.write(row_cursor, 0, "Total All Items", bold_row_fmt)
    ws_summary.write(row_cursor, 1, f"{len(transactions)} transactions", bold_row_fmt)
    ws_summary.write(row_cursor, 2, "-", bold_row_fmt)
    ws_summary.write_number(row_cursor, 3, len(transactions), bold_int_fmt)
    ws_summary.write_number(row_cursor, 4, float(tot_deb), bold_amount_fmt)
    ws_summary.write_number(row_cursor, 5, float(tot_cred), bold_amount_fmt)

    workbook.close()
    return output.getvalue()
