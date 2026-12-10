"""Signed URL security tests (issue #197).

A signed URL must only be valid when signed with the server-side
OPENEO_SIGN_KEY, must expire, and must not be transferable to another user.
"""

import base64
import datetime
import hashlib
import hmac
from unittest.mock import patch

import fsspec
import pytest
from fastapi.testclient import TestClient
from openeo_argoworkflows_api.app import app as app_api
from openeo_argoworkflows_api.auth import ExtendedAuthenticator
from openeo_argoworkflows_api.jobs import UserWorkspace
from openeo_fastapi.client.auth import User
from openeo_fastapi.client.psql.engine import create

fs = fsspec.filesystem(protocol="file")


def _result_file(user, job, settings):
    workspace = UserWorkspace(
        user_id=str(user.user_id),
        job_id=str(job.job_id),
        root_dir=settings.OPENEO_WORKSPACE_ROOT,
    )
    fs.mkdir(workspace.results_directory)
    fs.copy(
        str(settings.OPENEO_WORKSPACE_ROOT.parent / "fake-process-graph.json"),
        str(workspace.results_directory / "fake-process-graph.json"),
    )
    return f"{settings.OPENEO_PREFIX}/files/{job.job_id}/RESULTS/fake-process-graph.json"


def _future(hours=1):
    return datetime.datetime.now() + datetime.timedelta(hours=hours)


def _forge(path, key_b64, key_name, user_id, expires_ts):
    """Sign a URL the way the OLD code did, with a caller-chosen key."""
    url_to_sign = f"{path}?Expires={expires_ts}&KeyName={key_name}&UserId={user_id}"
    key = base64.urlsafe_b64decode(key_b64)
    for algo in (hashlib.sha1, hashlib.sha256):
        sig = base64.urlsafe_b64encode(hmac.new(key, url_to_sign.encode(), algo).digest())
        yield f"{url_to_sign}&Signature={sig.decode()}"


def test_valid_signed_url_is_accepted(mock_engine, a_mock_user, a_mock_job, mock_settings):
    create(a_mock_user)
    create(a_mock_job)
    path = _result_file(a_mock_user, a_mock_job, mock_settings)

    signed = ExtendedAuthenticator.sign_url(
        path, "OPENEO_SIGN_KEY", str(a_mock_user.user_id), _future()
    )
    assert TestClient(app_api).get(signed).status_code == 200


@pytest.mark.parametrize(
    "key_name,key_value",
    [("REDIS_PORT", "6379"), ("OPENEO_EXECUTOR_DEADLINE", "7200")],
)
def test_url_signed_with_public_setting_is_rejected(
    mock_engine, a_mock_user, a_mock_job, mock_settings, key_name, key_value
):
    """The #197 attack: pick a setting with a known value as the HMAC key."""
    create(a_mock_user)
    create(a_mock_job)
    path = _result_file(a_mock_user, a_mock_job, mock_settings)
    expires = int(_future().timestamp())

    client = TestClient(app_api)
    for forged in _forge(path, key_value, key_name, a_mock_user.user_id, expires):
        assert client.get(forged).status_code == 401, forged


def test_expired_signed_url_is_rejected(mock_engine, a_mock_user, a_mock_job, mock_settings):
    create(a_mock_user)
    create(a_mock_job)
    path = _result_file(a_mock_user, a_mock_job, mock_settings)

    signed = ExtendedAuthenticator.sign_url(
        path,
        "OPENEO_SIGN_KEY",
        str(a_mock_user.user_id),
        datetime.datetime.now() - datetime.timedelta(minutes=1),
    )
    resp = TestClient(app_api).get(signed)
    assert resp.status_code == 401
    assert "expired" in resp.text


def test_signed_url_cannot_be_moved_to_another_user(
    mock_engine, a_mock_user, a_mock_job, mock_settings
):
    other = User(user_id=__import__("uuid").uuid4(), oidc_sub="other@testing.eu")
    create(a_mock_user)
    create(other)
    create(a_mock_job)
    path = _result_file(a_mock_user, a_mock_job, mock_settings)

    signed = ExtendedAuthenticator.sign_url(
        path, "OPENEO_SIGN_KEY", str(a_mock_user.user_id), _future()
    )
    tampered = signed.replace(str(a_mock_user.user_id), str(other.user_id))
    assert TestClient(app_api).get(tampered).status_code == 401


def test_signed_url_path_cannot_be_changed(mock_engine, a_mock_user, a_mock_job, mock_settings):
    create(a_mock_user)
    create(a_mock_job)
    path = _result_file(a_mock_user, a_mock_job, mock_settings)

    signed = ExtendedAuthenticator.sign_url(
        path, "OPENEO_SIGN_KEY", str(a_mock_user.user_id), _future()
    )
    tampered = signed.replace("fake-process-graph.json", "other.json", 1)
    assert TestClient(app_api).get(tampered).status_code == 401


def test_sign_url_rejects_other_key_names():
    with pytest.raises(ValueError):
        ExtendedAuthenticator.sign_url("/x", "REDIS_PORT", "u", _future())


def test_sign_url_refuses_without_sign_key(mock_settings):
    with patch.dict("os.environ", {"OPENEO_SIGN_KEY": ""}):
        with pytest.raises(RuntimeError):
            ExtendedAuthenticator.sign_url("/x", "OPENEO_SIGN_KEY", "u", _future())
