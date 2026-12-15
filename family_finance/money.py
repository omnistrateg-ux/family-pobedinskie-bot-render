from decimal import Decimal, InvalidOperation


def kopecks(value: object, *, positive: bool = True) -> int:
    """Convert without rounding, within SQLite's signed integer range."""
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError) as error:
        raise ValueError("Некорректная сумма") from error
    if not amount.is_finite() or amount.copy_abs() > Decimal("92233720368547758.07"):
        raise ValueError("Сумма вне допустимого диапазона")
    if positive and amount <= 0:
        raise ValueError("Сумма должна быть больше нуля")
    if amount != amount.quantize(Decimal("0.01")):
        raise ValueError("Укажите сумму с точностью до копейки")
    return int(amount * 100)
