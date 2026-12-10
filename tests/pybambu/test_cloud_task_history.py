"""Account-scoped on-demand task-page request budget and safe projection."""

import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pybambu import cloud_task_history
from pybambu.cloud_task_history import get_task_page


@pytest.fixture(autouse=True)
def clear_accounts():
    cloud_task_history._accounts.clear()
    yield
    cloud_task_history._accounts.clear()


def cloud(username="account"):
    return SimpleNamespace(
        _username=username,
        _email="mail",
        _region="Global",
        _auth_token="test-token",
        _get_headers=lambda: {"X-BBL-Client-Name": "ha-bambulab"},
    )


class Response:
    def __init__(self, status=200, chunks=None):
        self.status_code = status
        self.chunks = (
            chunks
            if chunks is not None
            else [
                json.dumps(
                    {"total": 1, "hits": [{"id": 1, "deviceId": "device"}]}
                ).encode()
            ]
        )
        self.closed = False

    def iter_content(self, _):
        yield from self.chunks

    def close(self):
        self.closed = True


def test_shared_account_single_flight_and_interval(monkeypatch):
    request = Mock(side_effect=lambda *args, **kwargs: Response())
    monkeypatch.setattr(cloud_task_history.requests, "get", request)
    first, second = cloud(), cloud()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(get_task_page, (first, second)))
    assert request.call_count == 1
    assert sum(item[3] for item in results) == 1
    assert all(item[0]["hits"][0]["id"] == 1 for item in results)
    assert request.call_args.kwargs["headers"]["X-BBL-Client-Name"] == "ha-bambulab"
    assert request.call_args.kwargs["headers"]["Authorization"] == "Bearer test-token"
    assert (
        request.call_args.kwargs["stream"]
        and not request.call_args.kwargs["allow_redirects"]
    )
    results[0][0]["hits"].clear()
    assert get_task_page(first)[0]["hits"]


def test_denial_is_budgeted_and_not_retried(monkeypatch):
    response = Response(status=403)
    request = Mock(return_value=response)
    monkeypatch.setattr(cloud_task_history.requests, "get", request)
    owner = cloud()
    page, date, error, cached = get_task_page(owner)
    assert page is None and date is None and error == "ValueError" and not cached
    assert get_task_page(owner)[2:] == ("ValueError", True)
    assert request.call_count == 1 and response.closed


def test_rejects_oversize_during_stream_and_closes(monkeypatch):
    response = Response(chunks=[b"x" * (1024 * 1024), b"y" * (1024 * 1024 + 1)])
    monkeypatch.setattr(cloud_task_history.requests, "get", Mock(return_value=response))
    assert get_task_page(cloud())[2] == "ValueError"
    assert response.closed


def test_cache_retains_only_allowlisted_fields(monkeypatch):
    payload = {
        "total": 1,
        "hits": [
            {
                "id": 1,
                "deviceId": "device",
                "title": "job",
                "cover": "https://private",
                "url": "https://private",
                "bedType": "https://untrusted",
                "weight": 3.5,
            }
        ],
    }
    response = Response(chunks=[json.dumps(payload).encode()])
    monkeypatch.setattr(cloud_task_history.requests, "get", Mock(return_value=response))
    page, _, error, _ = get_task_page(cloud())
    assert error is None
    assert page["hits"] == [
        {"id": 1, "deviceId": "device", "title": "job", "weight": 3.5}
    ]
    assert list(cloud_task_history._accounts.values())[0].payload == page
    assert response.closed


def test_invalid_rows_rejected(monkeypatch):
    response = Response(chunks=[json.dumps({"hits": [None]}).encode()])
    monkeypatch.setattr(cloud_task_history.requests, "get", Mock(return_value=response))
    assert get_task_page(cloud())[2] == "ValueError"


def test_page_bounds_and_account_budget_never_return_wrong_cached_page(monkeypatch):
    request = Mock(
        side_effect=[
            Response(),
            Response(
                chunks=[
                    json.dumps(
                        {"total": 26, "hits": [{"id": 2, "deviceId": "device"}]}
                    ).encode()
                ]
            ),
        ]
    )
    monkeypatch.setattr(cloud_task_history.requests, "get", request)
    owner = cloud()
    page, _, error, _ = get_task_page(owner, 0, 25)
    assert error is None and page["hits"][0]["id"] == 1
    assert request.call_args.kwargs["params"] == {"offset": 0, "limit": 25}
    assert get_task_page(owner, 25, 25)[2] is None and request.call_count == 2
    with pytest.raises(ValueError):
        get_task_page(owner, 0, 101)


def test_server_rate_limit_blocks_other_pages_without_replay(monkeypatch):
    response = Response(status=429)
    response.headers = {"Retry-After": "90"}
    request = Mock(return_value=response)
    monkeypatch.setattr(cloud_task_history.requests, "get", request)
    owner = cloud()
    assert get_task_page(owner, 0, 50)[2] == "RateLimited"
    assert (
        get_task_page(owner, 50, 50)[2] == "RateLimited"
        and request.call_count == 1
        and response.closed
    )
