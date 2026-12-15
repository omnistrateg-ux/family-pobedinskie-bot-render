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


def test_payment_slip_total_wins_over_repeated_hourly_rate():
    receipt = parse_receipt_lines(
        [
            "АО НКО ЭЛЕКСНЕТ",
            "Внесено/авторизовано: 152 920,9 руб.",
            "Сумма перевода: 152 920,9 руб.",
            "Автомобиль: Infiniti QX80",
            "Замена ламп подсветки номера 6 500,00",
            "Проверка датчика парковки 6 500,00",
            "Итого по работам, руб. 69 070,00",
        ]
    )

    assert receipt.amount == Decimal("152920.9")
    assert receipt.category == "автотранспорт"


def test_invalid_total_does_not_fall_back_to_item_price():
    for total in ["-500", "-500,00", "−500,00", "- 1 500,00", "100.999", "0,00"]:
        for label in ["ИТОГО", "К оплате", "Сумма перевода", "TOTAL"]:
            for lines in [[f"{label} {total}"], [label, total]]:
                data = parse_receipt_lines(["Товар 49.00", *lines, "НДС 12.00"])
                assert data.amount is None, (label, total, lines)


def test_discount_and_valid_total():
    data = parse_receipt_lines(["Скидка -50.00", "ИТОГО 1 500,25"])
    assert data.amount == Decimal("1500.25")


def test_totals_in_whole_rubles_take_priority_over_items():
    assert parse_receipt_lines(["Товар 49.00", "ИТОГО: 500 ₽"]).amount == Decimal(500)


def test_dash_as_separator_is_not_a_minus():
    for dash in ("—", "–"):
        assert parse_receipt_lines([f"ИТОГО {dash} 1 570,00"]).amount == Decimal("1570")


def test_dash_after_colon_preserves_positive_total():
    assert parse_receipt_lines(["ИТОГО: — 1 570,00"]).amount == Decimal(1570)
