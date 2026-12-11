"""猪齿鱼令牌缓存与失效刷新测试。"""

import os
import sys
from unittest import mock

import pytest
import requests

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from zhenyun_pangu_mcp import choerodon  # noqa: E402


def _response(status: int, body: bytes = b"{}") -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = body
    response.headers["Content-Type"] = "application/json"
    return response


def test_get_access_token_reuses_unexpired_cache_without_login_or_verification(monkeypatch):
    monkeypatch.setattr(choerodon, "_load_cached_token", lambda: "cached-token")
    verify = mock.Mock(side_effect=AssertionError("cached token should not be verified per call"))
    login = mock.Mock(side_effect=AssertionError("cached token should not trigger login"))
    monkeypatch.setattr(choerodon, "_verify_token", verify)
    monkeypatch.setattr(choerodon, "_login", login)

    assert choerodon.get_access_token() == "cached-token"
    verify.assert_not_called()
    login.assert_not_called()


def test_missing_cache_logs_in_verifies_and_saves_token(monkeypatch):
    monkeypatch.setattr(choerodon, "_load_cached_token", lambda: None)
    monkeypatch.setattr(choerodon, "_login", lambda: "new-token")
    verify = mock.Mock(return_value=True)
    save = mock.Mock()
    monkeypatch.setattr(choerodon, "_verify_token", verify)
    monkeypatch.setattr(choerodon, "_save_token", save)

    assert choerodon.get_access_token() == "new-token"
    verify.assert_called_once_with("new-token")
    save.assert_called_once_with("new-token")


def test_expired_cache_triggers_login_and_replaces_cached_token(monkeypatch, tmp_path):
    token_file = tmp_path / "choerodon-token.json"
    monkeypatch.setattr(choerodon, "TOKEN_CACHE", str(token_file))
    choerodon._save_token("expired-token", ttl=-1)
    assert choerodon._load_cached_token() is None

    login = mock.Mock(return_value="new-token")
    monkeypatch.setattr(choerodon, "_login", login)
    monkeypatch.setattr(choerodon, "_verify_token", lambda token: token == "new-token")

    assert choerodon.get_access_token() == "new-token"
    login.assert_called_once_with()
    assert choerodon._load_cached_token() == "new-token"


def test_request_clears_expired_token_and_reauthenticates_once_on_401(monkeypatch):
    tokens = mock.Mock(side_effect=["old-token", "new-token"])
    clear = mock.Mock()
    responses = [_response(401), _response(200)]
    request = mock.Mock(side_effect=responses)
    monkeypatch.setattr(choerodon, "get_access_token", tokens)
    monkeypatch.setattr(choerodon, "_clear_token_cache", clear)
    monkeypatch.setattr(choerodon.requests, "request", request)

    assert choerodon._request("GET", "/test") == {}
    assert tokens.call_count == 2
    assert request.call_count == 2
    clear.assert_called_once_with()
    assert request.call_args_list[0].kwargs["headers"]["Authorization"] == "bearer old-token"
    assert request.call_args_list[1].kwargs["headers"]["Authorization"] == "bearer new-token"


def test_non_retryable_401_clears_token_without_replaying_write(monkeypatch):
    token = mock.Mock(return_value="old-token")
    clear = mock.Mock()
    request = mock.Mock(return_value=_response(401))
    monkeypatch.setattr(choerodon, "get_access_token", token)
    monkeypatch.setattr(choerodon, "_clear_token_cache", clear)
    monkeypatch.setattr(choerodon.requests, "request", request)

    with pytest.raises(choerodon.ChoerodonError, match="API 请求失败 401"):
        choerodon._request("POST", "/write", json_body={}, retry_401=False)

    token.assert_called_once_with()
    request.assert_called_once()
    clear.assert_called_once_with()


def test_download_attachment_reauthenticates_once_on_401(monkeypatch):
    tokens = mock.Mock(side_effect=["old-token", "new-token"])
    clear = mock.Mock()
    responses = [
        _response(401),
        _response(200, b'{"url":"https://files.example/signed"}'),
    ]
    request = mock.Mock(side_effect=responses)
    monkeypatch.setattr(choerodon, "get_access_token", tokens)
    monkeypatch.setattr(choerodon, "_clear_token_cache", clear)
    monkeypatch.setattr(choerodon.requests, "get", request)

    result = choerodon.download_attachment("private/path")

    assert result["signed_url"] == "https://files.example/signed"
    assert tokens.call_count == 2
    assert request.call_count == 2
    clear.assert_called_once_with()
