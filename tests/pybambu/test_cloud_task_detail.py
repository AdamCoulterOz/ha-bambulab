"""Task ownership and credential-safe metadata projection."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pybambu import cloud_task_detail
from pybambu.cloud_task_detail import TaskDetailError, fetch_owned_task


class Response:
    status_code = 200

    def __init__(self, body):
        self.body = body
        self.closed = False

    def iter_content(self, _):
        yield json.dumps(self.body).encode()

    def close(self):
        self.closed = True


def test_exact_account_printer_task_and_no_url_in_repr():
    cloud = SimpleNamespace(
        _auth_token="private",
        _region="Other",
        _get_headers_with_auth_token=lambda: {"Authorization": "private"},
    )
    response = Response(
        {
            "id": 7,
            "deviceId": "printer",
            "modelId": "model",
            "profileId": 4,
            "plateIndex": 1,
            "cover": "https://private",
        }
    )
    get = Mock(return_value=response)
    task = fetch_owned_task(cloud, "printer", 7, get=get)
    assert (
        task.task_id == 7
        and task.plate == 1
        and "https://" not in repr(task)
        and response.closed
    )
    assert get.call_args.args[0] == "https://api.bambulab.com/v1/user-service/my/task/7"
    assert not get.call_args.kwargs["allow_redirects"]
    response = Response({"id": 7, "deviceId": "another", "cover": "https://private"})
    with pytest.raises(TaskDetailError, match="unavailable"):
        fetch_owned_task(cloud, "printer", 7, get=Mock(return_value=response))
    assert response.closed


def test_thumbnail_checks_ownership_dns_and_pins_tls(monkeypatch):
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (2, 2)).save(buf, format="PNG")
    content = buf.getvalue()
    cloud = SimpleNamespace(
        _auth_token="private", _region="Other", _get_headers_with_auth_token=lambda: {}
    )
    task_response = Response(
        {
            "id": 7,
            "deviceId": "printer",
            "cover": "https://cdn.bambulab.com/image?secret=private",
        }
    )
    monkeypatch.setattr(
        cloud_task_detail,
        "fetch_owned_task",
        lambda *args: fetch_owned_task(*args, get=Mock(return_value=task_response)),
    )

    async def public_dns(*a, **k):
        return [("8.8.8.8", 443)]

    monkeypatch.setattr(cloud_task_detail.dns, "resolve", public_dns)
    stream = SimpleNamespace(
        status=200, read=Mock(side_effect=[content, b""]), close=Mock()
    )
    pool = SimpleNamespace(request=Mock(return_value=stream), close=Mock())
    factory = Mock(return_value=pool)
    monkeypatch.setattr(cloud_task_detail.urllib3, "HTTPSConnectionPool", factory)
    result = cloud_task_detail.fetch_owned_thumbnail(cloud, "printer", 7)
    assert result == {"bytes": content, "content_type": "image/png"}
    assert (
        factory.call_args.args[0] == "8.8.8.8"
        and factory.call_args.kwargs["assert_hostname"] == "cdn.bambulab.com"
    )
    assert (
        pool.request.call_args.kwargs["redirect"] is False
        and pool.close.called
        and stream.close.called
    )

    async def private_dns(*a, **k):
        return [("127.0.0.1", 443)]

    monkeypatch.setattr(cloud_task_detail.dns, "resolve", private_dns)
    with pytest.raises(TaskDetailError, match="unavailable") as error:
        cloud_task_detail.fetch_owned_thumbnail(cloud, "printer", 7)
    assert "secret" not in str(error.value) and factory.call_count == 1


def test_missing_cover_uses_only_exact_owned_profile_and_plate():
    cloud = SimpleNamespace(
        _auth_token="private", _region="Other", _get_headers_with_auth_token=lambda: {}
    )
    task = cloud_task_detail.OwnedTask(7, "model", 4, 2, None)
    profile = {
        "profile_id": "4",
        "model_id": "model",
        "context": {
            "plates": [
                {"index": 1, "thumbnail": {"url": "https://x/one"}},
                {"index": 2, "thumbnail": {"url": "https://x/two"}},
            ]
        },
    }
    response = Response(profile)
    get = Mock(return_value=response)
    assert (
        cloud_task_detail._profile_thumbnail_url(cloud, task, get=get)
        == "https://x/two"
    )
    assert get.call_args.kwargs["params"] == {"model_id": "model"} and response.closed
    profile["model_id"] = "other"
    with pytest.raises(TaskDetailError):
        cloud_task_detail._profile_thumbnail_url(
            cloud, task, get=Mock(return_value=Response(profile))
        )
