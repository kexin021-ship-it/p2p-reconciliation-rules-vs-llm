from decimal import Decimal

PERIOD = "2026-10"


def period_totals(tables, period=PERIOD):
    """Return statement-level totals for the same period across all implementations."""
    bills = sum((Decimal(row["amount_untaxed"]) for row in tables["account_move"]
                 if row["invoice_date"].startswith(period)), Decimal(0))
    receipts = sum((Decimal(row["value"]) for row in tables["stock_move"]
                    if row["date"].startswith(period)), Decimal(0))
    return {"bills": bills, "receipts": receipts, "difference": bills - receipts}


def format_totals(totals):
    return (f"bills {totals['bills']:.2f}, receipts {totals['receipts']:.2f}, "
            f"bill minus receipt {totals['difference']:.2f}")
