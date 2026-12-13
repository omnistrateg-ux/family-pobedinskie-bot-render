from decimal import Decimal

from family_finance.local_receipts import parse_receipt_lines


def test_parse_local_ocr_receipt():
    receipt = parse_receipt_lines(
        [
            'Ресторан "Золотой глобус"',
            "Кассовый чек",
            "Бутерброд с красной икрой =250.00",
            "ИТОГ =1570.00",
            "НАЛИЧНЫМИ =1570.00",
        ]
    )

    assert receipt.amount == Decimal("1570.00")
    assert receipt.merchant == "Золотой Глобус"
    assert receipt.category == "питание"


def test_parse_perspective_supermarket_receipt():
    receipt = parse_receipt_lines(
        [
            "* Перекрёсток",
            "ИТОГО",
            "НДС 10%",
            "63.99",
            "269.99",
            "333.98",
            "Сумма НДС 22%",
            "48.69",
        ]
    )

    assert receipt.amount == Decimal("333.98")
    assert receipt.merchant == "Перекрёсток"
