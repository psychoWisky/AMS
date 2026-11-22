"""Money rules for SAP: `Decimal` only, two decimal places, a single currency (INR), half-up rounding. No floats ever reach the database."""
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

CURRENCY = "INR"
_CENT = Decimal("0.01")
_MAX = Decimal("9999999999.99")


def money(value) -> Decimal:
    """Parse an amount (str / int / Decimal; a float is routed through `str` so 0.1 stays 0.10) into a 2-dp Decimal. Raises ValueError."""
    try:
        d = value if isinstance(value, Decimal) else Decimal(str(value).strip())
        if not d.is_finite() or abs(d) > _MAX:
            raise ValueError("Invalid amount.")
        return d.quantize(_CENT, rounding=ROUND_HALF_UP)
    except (ArithmeticError, ValueError, AttributeError):      # InvalidOperation / Overflow (absurd exponents) are ArithmeticErrors
        raise ValueError("Invalid amount.")


def total(amounts) -> Decimal:
    return sum((money(a) for a in amounts), Decimal("0.00")).quantize(_CENT)


def fmt(value) -> str:
    return f"{money(value):.2f}"
