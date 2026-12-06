import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

from github_rest_api.scripts.container.build_container_images import (
    _ENSURED_QUAY_REPOS,
    _QUAY_AUTH_FAILED_NAMESPACES,
    _build_image,
    ensure_quay_repo,
    has_relevant_changes,
)

RELEVANT_FILE = Path("base/Dockerfile")
IRRELEVANT_FILE = Path("docs/readme.md")
COMMIT1 = "abc1234"
COMMIT2 = "def5678"
IMAGE_DIRS = ["base"]


def test_has_relevant_changes_empty_commits():
    # Empty commit identifiers should always signal relevant changes.
    assert has_relevant_changes("", "", IMAGE_DIRS)
    assert has_relevant_changes("", COMMIT2, IMAGE_DIRS)
    assert has_relevant_changes(COMMIT1, "", IMAGE_DIRS)


@patch(
    "github_rest_api.scripts.container.build_container_images.changed_files_between",
    return_value=[],
)
def test_has_relevant_changes_no_changes(mock_changed):
    assert not has_relevant_changes(COMMIT1, COMMIT2, IMAGE_DIRS)
    mock_changed.assert_called_once()


@patch(
    "github_rest_api.scripts.container.build_container_images.changed_files_between",
    return_value=[IRRELEVANT_FILE],
)
def test_has_relevant_changes_only_irrelevant_files(mock_changed):
    assert not has_relevant_changes(COMMIT1, COMMIT2, IMAGE_DIRS)
    mock_changed.assert_called_once()


@patch(
    "github_rest_api.scripts.container.build_container_images.changed_files_between",
    return_value=[RELEVANT_FILE],
)
def test_has_relevant_changes_with_relevant_file(mock_changed):
    assert has_relevant_changes(COMMIT1, COMMIT2, IMAGE_DIRS)
    mock_changed.assert_called_once()


@patch(
    "github_rest_api.scripts.container.build_container_images.changed_files_between",
    return_value=[IRRELEVANT_FILE, RELEVANT_FILE],
)
def test_has_relevant_changes_mixed_files(mock_changed):
    assert has_relevant_changes(COMMIT1, COMMIT2, IMAGE_DIRS)
    mock_changed.assert_called_once()


@patch(
    "github_rest_api.scripts.container.build_container_images.changed_files_between",
    return_value=[RELEVANT_FILE],
)
def test_has_relevant_changes_bytes_commits(mock_changed):
    # Bytes commit identifiers should work the same as strings.
    assert has_relevant_changes(b"abc1234", b"def5678", IMAGE_DIRS)
    mock_changed.assert_called_once()


def _mock_response(status_code: int, text: str = "") -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    return resp


@pytest.fixture(autouse=True)
def _clear_ensured_quay_repos():
    _ENSURED_QUAY_REPOS.clear()
    _QUAY_AUTH_FAILED_NAMESPACES.clear()
    yield
    _ENSURED_QUAY_REPOS.clear()
    _QUAY_AUTH_FAILED_NAMESPACES.clear()


@patch("github_rest_api.scripts.container.build_container_images.requests")
def test_ensure_quay_repo_skips_non_quay_image(mock_requests, monkeypatch):
    monkeypatch.setenv("QUAY_API_TOKEN", "oauth-token")
    ensure_quay_repo("ghcr.io/legendu/base:next")
    ensure_quay_repo("docker.io/legendu/base:latest")
    mock_requests.get.assert_not_called()
    mock_requests.post.assert_not_called()


@patch("github_rest_api.scripts.container.build_container_images.requests")
def test_ensure_quay_repo_skips_when_no_token(mock_requests, monkeypatch):
    monkeypatch.delenv("QUAY_API_TOKEN", raising=False)
    monkeypatch.delenv("QUAY_TOKEN", raising=False)
    ensure_quay_repo("quay.io/legendu/base:next")
    mock_requests.get.assert_not_called()
    mock_requests.post.assert_not_called()


@patch("github_rest_api.scripts.container.build_container_images.requests")
def test_ensure_quay_repo_token_precedence(mock_requests, monkeypatch):
    mock_requests.get.return_value = _mock_response(200)

    monkeypatch.setenv("QUAY_TOKEN", "fallback-token")
    monkeypatch.setenv("QUAY_API_TOKEN", "preferred-token")
    ensure_quay_repo("quay.io/legendu/repo1:next")
    assert mock_requests.get.call_args.kwargs["headers"] == {
        "Authorization": "Bearer preferred-token"
    }

    monkeypatch.delenv("QUAY_API_TOKEN")
    ensure_quay_repo("quay.io/legendu/repo2:next")
    assert mock_requests.get.call_args.kwargs["headers"] == {
        "Authorization": "Bearer fallback-token"
    }

    ensure_quay_repo("quay.io/legendu/repo3:next", token="cli-token")
    assert mock_requests.get.call_args.kwargs["headers"] == {
        "Authorization": "Bearer cli-token"
    }


@patch("github_rest_api.scripts.container.build_container_images.requests")
def test_ensure_quay_repo_existing_and_cached(mock_requests, monkeypatch):
    monkeypatch.setenv("QUAY_API_TOKEN", "oauth-token")
    mock_requests.get.return_value = _mock_response(200)

    ensure_quay_repo("quay.io/legendu/base:next")
    ensure_quay_repo("quay.io/legendu/base:latest")

    mock_requests.get.assert_called_once_with(
        "https://quay.io/api/v1/repository/legendu/base",
        headers={"Authorization": "Bearer oauth-token"},
        timeout=30,
    )
    mock_requests.post.assert_not_called()
    mock_requests.put.assert_not_called()


@patch("github_rest_api.scripts.container.build_container_images.requests")
def test_ensure_quay_repo_creates_public_and_grants_robot(mock_requests, monkeypatch):
    monkeypatch.setenv("QUAY_API_TOKEN", "oauth-token")
    monkeypatch.setenv("QUAY_USERNAME", "legendu+ci_robot")
    mock_requests.get.return_value = _mock_response(404)
    mock_requests.post.return_value = _mock_response(201)
    mock_requests.put.return_value = _mock_response(200)

    ensure_quay_repo("quay.io/legendu/new-img:next")
    # Second tag should be served from in-memory cache
    ensure_quay_repo("quay.io/legendu/new-img:latest")

    mock_requests.get.assert_called_once()
    mock_requests.post.assert_called_once_with(
        "https://quay.io/api/v1/repository",
        headers={"Authorization": "Bearer oauth-token"},
        json={
            "namespace": "legendu",
            "repository": "new-img",
            "visibility": "public",
            "description": "",
        },
        timeout=30,
    )
    mock_requests.put.assert_called_once_with(
        "https://quay.io/api/v1/repository/legendu/new-img/permissions/user/legendu+ci_robot",
        headers={"Authorization": "Bearer oauth-token"},
        json={"role": "write"},
        timeout=30,
    )


@pytest.mark.parametrize("quay_user", ["$oauthtoken", "", "legendu"])
@patch("github_rest_api.scripts.container.build_container_images.requests")
def test_ensure_quay_repo_no_robot_put_for_non_robot_user(
    mock_requests, monkeypatch, quay_user
):
    monkeypatch.setenv("QUAY_API_TOKEN", "oauth-token")
    if quay_user:
        monkeypatch.setenv("QUAY_USERNAME", quay_user)
    else:
        monkeypatch.delenv("QUAY_USERNAME", raising=False)
    mock_requests.get.return_value = _mock_response(404)
    mock_requests.post.return_value = _mock_response(201)

    ensure_quay_repo("quay.io/legendu/new-img:next")

    mock_requests.post.assert_called_once()
    mock_requests.put.assert_not_called()


@patch("github_rest_api.scripts.container.build_container_images.requests")
def test_ensure_quay_repo_already_exists_race(mock_requests, monkeypatch):
    monkeypatch.setenv("QUAY_API_TOKEN", "oauth-token")
    monkeypatch.setenv("QUAY_USERNAME", "legendu+ci_robot")
    mock_requests.get.return_value = _mock_response(404)
    mock_requests.post.return_value = _mock_response(
        400, '{"error_message": "Repository already exists"}'
    )

    ensure_quay_repo("quay.io/legendu/race-img:next")
    ensure_quay_repo("quay.io/legendu/race-img:latest")

    mock_requests.get.assert_called_once()
    mock_requests.post.assert_called_once()
    mock_requests.put.assert_not_called()


@pytest.mark.parametrize("status_code", [401, 403])
@patch("github_rest_api.scripts.container.build_container_images.requests")
def test_ensure_quay_repo_auth_error_warns_without_crashing(
    mock_requests, monkeypatch, caplog, status_code
):
    monkeypatch.setenv("QUAY_API_TOKEN", "robot-password")
    mock_requests.get.return_value = _mock_response(404)
    mock_requests.post.return_value = _mock_response(status_code, "Unauthorized")

    with caplog.at_level(logging.WARNING):
        ensure_quay_repo("quay.io/legendu/new-img:next")
        # Subsequent tags and repos in the same namespace with the same token
        # should be skipped without repeating HTTP calls or warnings.
        ensure_quay_repo("quay.io/legendu/new-img:latest")
        ensure_quay_repo("quay.io/legendu/other-img:next")

    assert mock_requests.get.call_count == 1
    assert mock_requests.post.call_count == 1
    assert (
        sum(
            "repo:create" in record.message and "OAuth2" in record.message
            for record in caplog.records
        )
        == 1
    )
    mock_requests.put.assert_not_called()


@patch("github_rest_api.scripts.container.build_container_images.requests")
def test_ensure_quay_repo_get_401_then_creates(mock_requests, monkeypatch):
    monkeypatch.setenv("QUAY_API_TOKEN", "oauth-token")
    monkeypatch.delenv("QUAY_USERNAME", raising=False)
    mock_requests.get.return_value = _mock_response(401)
    mock_requests.post.return_value = _mock_response(201)

    ensure_quay_repo("quay.io/legendu/new-img:next")

    mock_requests.get.assert_called_once()
    mock_requests.post.assert_called_once()


@patch("github_rest_api.scripts.container.build_container_images.requests")
def test_ensure_quay_repo_unexpected_get_status_skips_post(
    mock_requests, monkeypatch, caplog
):
    monkeypatch.setenv("QUAY_API_TOKEN", "oauth-token")
    mock_requests.get.return_value = _mock_response(500, "Internal Server Error")

    with caplog.at_level(logging.WARNING):
        ensure_quay_repo("quay.io/legendu/new-img:next")

    mock_requests.post.assert_not_called()
    assert any("Unexpected HTTP 500" in record.message for record in caplog.records)


@patch("github_rest_api.scripts.container.build_container_images.requests")
def test_ensure_quay_repo_robot_put_failure_warns_only(
    mock_requests, monkeypatch, caplog
):
    monkeypatch.setenv("QUAY_API_TOKEN", "oauth-token")
    monkeypatch.setenv("QUAY_USERNAME", "legendu+ci_robot")
    mock_requests.get.return_value = _mock_response(404)
    mock_requests.post.return_value = _mock_response(201)
    mock_requests.put.return_value = _mock_response(403, "Forbidden")

    with caplog.at_level(logging.WARNING):
        ensure_quay_repo("quay.io/legendu/new-img:next")

    assert any("repo:admin" in record.message for record in caplog.records)
    assert ("legendu", "new-img") in _ENSURED_QUAY_REPOS


@pytest.mark.parametrize("failing_call", ["get", "post", "put"])
@patch("github_rest_api.scripts.container.build_container_images.requests")
def test_ensure_quay_repo_request_exception_warns_without_crashing(
    mock_requests, monkeypatch, caplog, failing_call
):
    monkeypatch.setenv("QUAY_API_TOKEN", "oauth-token")
    monkeypatch.setenv("QUAY_USERNAME", "legendu+ci_robot")
    mock_requests.RequestException = requests.RequestException
    mock_requests.get.return_value = _mock_response(404)
    mock_requests.post.return_value = _mock_response(201)
    mock_requests.put.return_value = _mock_response(200)
    getattr(mock_requests, failing_call).side_effect = requests.ConnectionError("boom")

    with caplog.at_level(logging.WARNING):
        ensure_quay_repo("quay.io/legendu/err-img:next")

    assert any("boom" in record.message for record in caplog.records)


@patch("github_rest_api.scripts.container.build_container_images._push_image")
@patch("github_rest_api.scripts.container.build_container_images.sp.run")
@patch("github_rest_api.scripts.container.build_container_images.requests")
def test_build_image_ensures_quay_repo_once_across_tags(
    mock_requests, mock_run, mock_push, monkeypatch
):
    monkeypatch.setenv("QUAY_API_TOKEN", "oauth-token")
    monkeypatch.delenv("QUAY_USERNAME", raising=False)
    mock_requests.get.return_value = _mock_response(404)
    mock_requests.post.return_value = _mock_response(201)

    _build_image("base", tags=["next", "latest"], tool="podman")

    mock_run.assert_called_once()
    mock_requests.get.assert_called_once()
    mock_requests.post.assert_called_once()
    assert mock_push.call_count == 2
