from __future__ import annotations

import pytest

from wb_stocks.catalog import build_catalog
from wb_stocks.exceptions import CatalogError


def test_catalog_maps_all_skus_and_keeps_sizes_without_barcodes() -> None:
    cards = [
        {
            "sizes": [
                {"chrtID": 1001, "skus": ["001", "002"]},
                {"chrtID": 1002, "skus": []},
            ]
        }
    ]

    catalog = build_catalog(cards)

    assert catalog.barcode_to_chrt == {"001": 1001, "002": 1001}
    assert catalog.chrt_ids == {1001, 1002}
    assert catalog.barcode_for(1001) == "001"
    assert catalog.barcode_for(1002) == ""


def test_duplicate_barcode_mapping_is_rejected() -> None:
    cards = [
        {"sizes": [{"chrtID": 1001, "skus": ["001"]}]},
        {"sizes": [{"chrtID": 1002, "skus": ["001"]}]},
    ]

    with pytest.raises(CatalogError, match="001"):
        build_catalog(cards)


def test_empty_barcode_mapping_is_rejected() -> None:
    with pytest.raises(CatalogError, match="Пустой баркод"):
        build_catalog([{"sizes": [{"chrtID": 1001, "skus": [" "]}]}])
