"""Money arithmetic shared by the ledger, rules and backup imports."""

from decimal import Decimal, ROUND_HALF_UP

from fastapi import HTTPException

CENT = Decimal("0.01")
MAX_AMOUNT = Decimal("9999999999.99")


def validate_shares(shares):
    """Check constraints that are knowable even before a rule matches a bill."""
    seen = set()
    percentage = Decimal(0)
    fixed = Decimal(0)
    for share in shares:
        if share.person_id in seen:
            raise HTTPException(422, "Each person can have only one share")
        seen.add(share.person_id)
        value = Decimal(str(share.share_value))
        if not 0 < value <= MAX_AMOUNT or value != value.quantize(CENT):
            raise HTTPException(422, "Shares must be positive with up to two decimals")
        if share.share_type == "percentage":
            percentage += value
        elif share.share_type == "amount":
            fixed += value
        else:
            raise HTTPException(422, "Invalid share type")
    if percentage > 100 or (percentage == 100 and fixed):
        raise HTTPException(422, "Shares exceed 100% of the bill")


def allocate(total: Decimal, shares) -> list:
    """Return each person's unsigned amount in input order, rounded to paise."""
    gross = abs(Decimal(str(total)))
    if not 0 < gross <= MAX_AMOUNT or gross != gross.quantize(CENT):
        raise HTTPException(422, "Enter a non-zero bill with up to two decimals")
    validate_shares(shares)
    amounts = []
    for share in shares:
        value = Decimal(str(share.share_value))
        amount = gross * value / 100 if share.share_type == "percentage" else value
        amounts.append(amount.quantize(CENT, rounding=ROUND_HALF_UP))
    excess = sum(amounts, Decimal(0)) - gross
    if excess > 0:
        raise HTTPException(422, f"Shares are ₹{excess:.2f} over the bill")
    return amounts
