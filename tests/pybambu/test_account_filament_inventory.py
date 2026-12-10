"""Account inventory snapshots must be complete before replacing cached data."""

from copy import deepcopy

import pytest
from pybambu.filament_inventory import canonical_rfid, fetch_snapshot, parse_reel


def row(reel_id=1, **fields):
    return {
        "id": reel_id,
        "RFID": "ab" * 16,
        "filamentId": "GFA01",
        "filamentVendor": "Bambu Lab",
        "filamentType": "PLA",
        "filamentName": "PLA Basic",
        "color": "123456FF",
        "netWeight": 0,
        "totalNetWeight": 1000,
        **fields,
    }


class Cloud:
    def __init__(self, pages):
        self.pages = pages
        self.offsets = []

    def get_filament_inventory_page(self, offset, limit, timeout=10):
        self.offsets.append((offset, limit))
        return deepcopy(self.pages[len(self.offsets) - 1])


def test_pagination_and_zero_unknown():
    cloud = Cloud(
        [
            {"total": 21, "hits": [row(i) for i in range(20)]},
            {"total": 21, "hits": [row(20, netWeight=None)]},
        ]
    )
    result = fetch_snapshot(cloud)
    assert cloud.offsets == [(0, 20), (20, 20)]
    assert len(result) == 21 and result["0"].remaining_g == 0
    assert result["20"].remaining_g is None
    assert result["0"].filament_id == "GFA01"


def test_empty_and_wrapped():
    assert fetch_snapshot(Cloud([{"total": 0, "hits": []}])) == {}
    assert len(fetch_snapshot(Cloud([{"data": {"total": 1, "hits": [row()]}}]))) == 1


@pytest.mark.parametrize(
    "pages",
    [
        [{"total": 2, "hits": [row()]}, {"total": 2, "hits": []}],
        [{"total": 2, "hits": [row(), row()]}],
        [{"total": 2001, "hits": []}],
        [
            {"total": 21, "hits": [row(i) for i in range(20)]},
            {"total": 22, "hits": [row(20)]},
        ],
        [{}],
    ],
)
def test_reject_incomplete_or_inconsistent(pages):
    with pytest.raises(ValueError):
        fetch_snapshot(Cloud(pages))


@pytest.mark.parametrize("bad", [-1, float("nan"), float("inf"), True, "wrong"])
def test_invalid_weight_is_unknown(bad):
    assert parse_reel(row(netWeight=bad)).remaining_g is None


def test_rfid_exact_nonzero_only():
    assert canonical_rfid("AB" * 16) == "ab" * 16
    for bad in (None, "0" * 32, "ab" * 8, "-" * 32):
        assert canonical_rfid(bad) is None


def test_observed_no_total_catalogue_is_single_request():
    cloud = Cloud([{"hits": [row(i) for i in range(15)]}])
    snapshot = fetch_snapshot(cloud)
    assert len(snapshot) == 15 and cloud.offsets == [(0, 20)]
    assert snapshot.retrieval_mode == "single_catalogue_response"
    assert snapshot.reported_total is None


def test_no_total_catalogue_can_exceed_requested_page_size():
    cloud = Cloud([{"hits": [row(i) for i in range(50)]}])
    assert len(fetch_snapshot(cloud)) == 50
    assert cloud.offsets == [(0, 20)]


def test_no_total_duplicate_or_oversize_rejected():
    with pytest.raises(ValueError, match="duplicate"):
        fetch_snapshot(Cloud([{"hits": [row(1), row(1)]}]))
    with pytest.raises(ValueError, match="limit"):
        fetch_snapshot(Cloud([{"hits": [row(i) for i in range(2001)]}]))


def test_total_pagination_reports_mode():
    cloud = Cloud(
        [
            {"total": 21, "hits": [row(i) for i in range(20)]},
            {"total": 21, "hits": [row(20)]},
        ]
    )
    snapshot = fetch_snapshot(cloud)
    assert snapshot.retrieval_mode == "offset_pages" and snapshot.reported_total == 21
