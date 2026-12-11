"""Auth and SSRF tests for the S3 result proxy and /cwl/inputs (SEC-06)."""

import datetime
import io
import json
import uuid
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from openeo_argoworkflows_api import cwl_inputs
from openeo_argoworkflows_api.app import app as app_api
from openeo_argoworkflows_api.auth import ExtendedAuthenticator
from openeo_argoworkflows_api.jobs import ArgoJob
from openeo_fastapi.client.auth import User
from openeo_fastapi.client.psql.engine import create


@pytest.fixture
def owner():
    return User(user_id=uuid.uuid4(), oidc_sub="owner@testing.eu")


def _job_with_s3_item(owner, settings):
    job = ArgoJob(
        job_id=uuid.uuid4(),
        process_graph_id="g",
        status="finished",
        user_id=owner.user_id,
        created=datetime.datetime.now(),
        description="d",
        process={"x": {}},
        workflowname="wf",
    )
    create(owner)
    create(job)
    items = settings.OPENEO_WORKSPACE_ROOT / str(owner.user_id) / str(job.job_id) / "STAC" / "items"
    items.mkdir(parents=True, exist_ok=True)
    (items / "item.json").write_text(
        json.dumps({"assets": {"data": {"href": "s3://bucket/x/result.nc"}}})
    )
    return job


def _fake_s3():
    body = MagicMock()
    body.iter_chunks.return_value = iter([b"DATA"])
    return patch(
        "openeo_argoworkflows_api.app.s3_download_stream",
        return_value=(body, 4, "application/netcdf"),
    )


def _url(settings, job):
    return f"{settings.OPENEO_PREFIX}/jobs/{job.job_id}/results/download/result.nc"


def test_s3_proxy_without_login_is_refused(mock_engine, owner, mock_settings):
    job = _job_with_s3_item(owner, mock_settings)
    with _fake_s3() as s3:
        resp = TestClient(app_api).get(_url(mock_settings, job))
    assert resp.status_code in (401, 403, 422)
    s3.assert_not_called()


def test_s3_proxy_other_users_job_is_404(mock_engine, owner, mock_settings):
    job = _job_with_s3_item(owner, mock_settings)
    intruder = User(user_id=uuid.uuid4(), oidc_sub="intruder@testing.eu")
    app_api.dependency_overrides[ExtendedAuthenticator.signed_url_or_validate] = lambda: intruder
    try:
        with _fake_s3() as s3:
            resp = TestClient(app_api).get(_url(mock_settings, job))
    finally:
        app_api.dependency_overrides.clear()
    assert resp.status_code == 404
    s3.assert_not_called()


def test_s3_proxy_signed_link_of_owner_works(mock_engine, owner, mock_settings):
    job = _job_with_s3_item(owner, mock_settings)
    signed = ExtendedAuthenticator.sign_url(
        _url(mock_settings, job),
        "OPENEO_SIGN_KEY",
        str(owner.user_id),
        datetime.datetime.now() + datetime.timedelta(hours=1),
    )
    with _fake_s3():
        resp = TestClient(app_api).get(signed)
    assert resp.status_code == 200
    assert resp.content == b"DATA"


def test_cwl_inputs_requires_login():
    resp = TestClient(app_api).post(
        "/openeo/1.1.0/cwl/inputs", json={"cwl": "class: CommandLineTool"}
    )
    assert resp.status_code in (401, 403, 422)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/x.cwl",
        "http://localhost:8000/x.cwl",
        "http://10.43.0.1/api",  # Kubernetes service range
        "http://169.254.169.254/latest/meta-data/",  # cloud metadata
        "http://[::1]/x.cwl",
        "http://192.168.1.10/x.cwl",
    ],
)
def test_fetch_cwl_blocks_internal_addresses(url):
    with patch("urllib.request.OpenerDirector.open") as opened:
        with pytest.raises(ValueError):
            cwl_inputs.fetch_cwl_text(url)
    opened.assert_not_called()


def test_fetch_cwl_refuses_redirects():
    handler = cwl_inputs._NoRedirect()
    with pytest.raises(ValueError):
        handler.redirect_request(None, None, 302, "Found", {}, "http://127.0.0.1/")
