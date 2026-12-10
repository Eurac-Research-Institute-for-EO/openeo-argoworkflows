"""Path traversal tests for /files (SEC-05).

A user may only read, write or delete inside their own workspace. Every
attempt to leave it must look like a missing file (404) and touch nothing.
"""

import uuid
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from openeo_argoworkflows_api.app import app as app_api
from openeo_argoworkflows_api.files import safe_join
from openeo_argoworkflows_api.jobs import UserWorkspace
from openeo_fastapi.client.auth import User
from openeo_fastapi.client.psql.engine import create

HEADERS = {"Authorization": "Bearer oidc/egi/token"}


@pytest.fixture
def two_users(mock_settings):
    alice = User(user_id=uuid.uuid4(), oidc_sub="alice@testing.eu")
    bob = User(user_id=uuid.uuid4(), oidc_sub="bob@testing.eu")
    create(create_object=alice)
    create(create_object=bob)
    bob_ws = UserWorkspace(root_dir=mock_settings.OPENEO_WORKSPACE_ROOT, user_id=str(bob.user_id))
    secret = bob_ws.files_directory / "secret.txt"
    secret.write_text("bob-secret")
    return alice, bob, secret


def _client_as(user):
    p = patch("openeo_argoworkflows_api.auth.ExtendedAuthenticator.validate", return_value=user)
    p.start()
    return TestClient(app_api), p


@pytest.mark.parametrize(
    "attack",
    [
        "%2E%2E/{bob}/FILES/secret.txt",  # ../<other user>
        "..%2F{bob}%2FFILES%2Fsecret.txt",  # encoded slashes
        "%2E%2E",  # workspace root = every user's data
        "%2E%2E/%2E%2E/%2E%2E/%2E%2E/%2E%2E/%2E%2E/etc/passwd",
        "/etc/passwd",  # absolute path (pathlib override)
        "%2Fetc%2Fpasswd",
    ],
)
def test_download_cannot_leave_workspace(mock_settings, two_users, attack):
    alice, bob, _ = two_users
    client, p = _client_as(alice)
    try:
        url = f"{mock_settings.OPENEO_PREFIX}/files/" + attack.format(bob=bob.user_id)
        resp = client.get(url, headers=HEADERS)
    finally:
        p.stop()
    assert resp.status_code == 404
    assert b"bob-secret" not in resp.content
    assert b"root:" not in resp.content


def test_head_cannot_leave_workspace(mock_settings, two_users):
    alice, bob, _ = two_users
    client, p = _client_as(alice)
    try:
        resp = client.head(
            f"{mock_settings.OPENEO_PREFIX}/files/%2E%2E/{bob.user_id}/FILES/secret.txt",
            headers=HEADERS,
        )
    finally:
        p.stop()
    assert resp.status_code == 404


def test_upload_cannot_write_outside_files_dir(mock_settings, two_users):
    alice, bob, secret = two_users
    client, p = _client_as(alice)
    try:
        resp = client.put(
            f"{mock_settings.OPENEO_PREFIX}/files/%2E%2E/%2E%2E/{bob.user_id}/FILES/secret.txt",
            content=b"overwritten",
            headers=HEADERS,
        )
    finally:
        p.stop()
    assert resp.status_code == 404
    assert secret.read_text() == "bob-secret"


def test_delete_cannot_remove_outside_files_dir(mock_settings, two_users):
    alice, bob, secret = two_users
    client, p = _client_as(alice)
    try:
        resp = client.delete(
            f"{mock_settings.OPENEO_PREFIX}/files/%2E%2E/%2E%2E/{bob.user_id}/FILES/secret.txt",
            headers=HEADERS,
        )
    finally:
        p.stop()
    assert resp.status_code == 404
    assert secret.exists()


def test_symlink_out_of_workspace_is_refused(mock_settings, two_users):
    alice, bob, secret = two_users
    alice_ws = UserWorkspace(root_dir=mock_settings.OPENEO_WORKSPACE_ROOT, user_id=str(alice.user_id))
    (alice_ws.files_directory / "link.txt").symlink_to(secret)
    client, p = _client_as(alice)
    try:
        resp = client.get(f"{mock_settings.OPENEO_PREFIX}/files/FILES/link.txt", headers=HEADERS)
    finally:
        p.stop()
    assert resp.status_code == 404


def test_nested_upload_inside_own_workspace_still_works(mock_settings, two_users):
    alice, _, _ = two_users
    client, p = _client_as(alice)
    try:
        resp = client.put(
            f"{mock_settings.OPENEO_PREFIX}/files/sub/dir/data.txt",
            content=b"hello",
            headers=HEADERS,
        )
    finally:
        p.stop()
    assert resp.status_code == 200
    ws = UserWorkspace(root_dir=mock_settings.OPENEO_WORKSPACE_ROOT, user_id=str(alice.user_id))
    assert (ws.files_directory / "sub" / "dir" / "data.txt").read_bytes() == b"hello"


def test_safe_join_unit(tmp_path):
    assert safe_join(tmp_path, "a/b.txt") == (tmp_path / "a" / "b.txt").resolve()
    assert safe_join(tmp_path, "/a.txt") == (tmp_path / "a.txt").resolve()
    for bad in ["../x", "a/../../x", "..", "a/\x00b"]:
        with pytest.raises(Exception):
            safe_join(tmp_path, bad)
