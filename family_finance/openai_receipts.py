from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

import httpx


@dataclass(frozen=True)
class ReceiptData:
    amount: Decimal | None
    merchant: str | None
    category: str | None


async def recognize_receipt(
    image_path: Path, *, api_key: str, model: str
) -> ReceiptData:
    encoded = base64.b64encode(image_path.read_bytes()).decode("ascii")
    mime = "image/jpeg" if image_path.suffix.lower() in {".jpg", ".jpeg"} else "image/png"
    payload = {
        "model": model,
        "input": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_text",
                        "text": (
                            "Распознай кассовый чек. Верни только JSON без markdown: "
                            '{"amount": число или null, "merchant": строка или null, '
                            '"category": одна из ["питание","спорт","одежда","образование",'
                            '"развлечения","транспорт","здоровье","дом","другое"]}.'
                        ),
                    },
                    {
                        "type": "input_image",
                        "image_url": f"data:{mime};base64,{encoded}",
                    },
                ],
            }
        ],
    }
    async with httpx.AsyncClient(timeout=90) as client:
        response = await client.post(
            "https://api.openai.com/v1/responses",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
        )
        response.raise_for_status()
        body = response.json()

    output_text = body.get("output_text")
    if not output_text:
        for item in body.get("output", []):
            for content in item.get("content", []):
                if content.get("type") == "output_text":
                    output_text = content.get("text")
                    break
    if not output_text:
        raise ValueError("OpenAI response did not contain output_text")

    parsed = json.loads(output_text)
    try:
        amount = Decimal(str(parsed["amount"])) if parsed.get("amount") is not None else None
    except (InvalidOperation, ValueError):
        amount = None
    return ReceiptData(
        amount=amount,
        merchant=parsed.get("merchant"),
        category=parsed.get("category"),
    )

