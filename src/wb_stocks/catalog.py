from __future__ import annotations

from typing import Any

from .exceptions import CatalogError
from .models import Catalog


def build_catalog(cards: list[dict[str, Any]]) -> Catalog:
    barcode_to_chrt: dict[str, int] = {}
    chrt_barcodes: dict[int, list[str]] = {}
    errors: list[str] = []

    for card in cards:
        for size in card.get("sizes", []):
            chrt_id = size["chrtID"]
            chrt_barcodes.setdefault(chrt_id, [])
            for raw_barcode in size.get("skus", []):
                barcode = raw_barcode.strip()
                if not barcode:
                    errors.append(f"Пустой баркод у chrtId={chrt_id}")
                    continue
                if barcode in barcode_to_chrt:
                    errors.append(
                        f"Баркод {barcode!r} повторно сопоставлен с chrtId={chrt_id}; "
                        f"первый chrtId={barcode_to_chrt[barcode]}"
                    )
                    continue
                barcode_to_chrt[barcode] = chrt_id
                chrt_barcodes[chrt_id].append(barcode)

    if errors:
        raise CatalogError("Противоречивый каталог WB: " + "; ".join(errors))
    return Catalog(barcode_to_chrt=barcode_to_chrt, chrt_barcodes=chrt_barcodes)
