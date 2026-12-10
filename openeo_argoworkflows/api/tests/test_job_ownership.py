"""Job ownership tests (issue #200).

Every job endpoint must require a login and must treat another user's job
exactly like a job that does not exist (404), without touching it.
"""

import datetime
import uuid
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from openeo_argoworkflows_api.app import app as app_api
from openeo_argoworkflows_api.jobs import ArgoJob, ArgoJobsRegister
from openeo_fastapi.api.models import JobsRequest
from openeo_fastapi.api.types import Status
from openeo_fastapi.client.auth import User
from openeo_fastapi.client.psql.engine import create, get


def _register(settings, links):
    return ArgoJobsRegister(links=links, settings=settings)


def _job(owner, status="created", workflowname=None):
    job = ArgoJob(
        job_id=uuid.uuid4(),
        process_graph_id="testgraph",
        status=status,
        user_id=owner.user_id,
        created=datetime.datetime.now(),
        description="owned job",
        process={"process_graph": {"x": {"process_id": "load_collection", "arguments": {}}}},
        workflowname=workflowname,
    )
    create(job)
    return job


@pytest.fixture
def owner():
    return User(user_id=uuid.uuid4(), oidc_sub="owner@testing.eu")


@pytest.fixture
def intruder():
    return User(user_id=uuid.uuid4(), oidc_sub="intruder@testing.eu")


def _assert_404(call):
    with pytest.raises(HTTPException) as exc:
        call()
    assert exc.value.status_code == 404


# --- logs: the original #200 report ------------------------------------------


def test_logs_without_login_is_rejected(mock_engine, owner, mock_settings):
    job = _job(owner, status="finished", workflowname="wf-1")
    with patch("openeo_argoworkflows_api.jobs.requests.get") as argo_get:
        resp = TestClient(app_api).get(f"{mock_settings.OPENEO_PREFIX}/jobs/{job.job_id}/logs")
    assert resp.status_code in (401, 403, 422)
    argo_get.assert_not_called()


def test_logs_of_other_users_job_is_404(mock_engine, owner, intruder, mock_settings, mock_links):
    job = _job(owner, status="finished", workflowname="wf-1")
    register = _register(mock_settings, mock_links)
    with patch.object(register, "workflows_service") as ws, patch(
        "openeo_argoworkflows_api.jobs.requests.get"
    ) as argo_get:
        _assert_404(lambda: register.logs(job.job_id, intruder))
    ws.get_workflow.assert_not_called()
    argo_get.assert_not_called()


def test_logs_of_own_job_are_returned(mock_engine, owner, mock_settings, mock_links):
    job = _job(owner, status="finished", workflowname="wf-1")
    register = _register(mock_settings, mock_links)
    argo_resp = MagicMock(status_code=200, content=b'{"result": {"content": "hello"}}\n')
    with patch.object(register, "workflows_service") as ws, patch(
        "openeo_argoworkflows_api.jobs.requests.get", return_value=argo_resp
    ):
        ws.host = "http://argo/"
        ws.get_workflow.return_value.metadata.name = "wf-1"
        ws.get_workflow.return_value.metadata.namespace = "testing"
        out = register.logs(job.job_id, owner)
    assert out["logs"][0]["message"] == "hello"


# --- metadata (inherited from openeo-fastapi without an owner check) -----------


def test_get_job_of_other_user_is_404(mock_engine, owner, intruder, mock_settings, mock_links):
    job = _job(owner)
    _assert_404(lambda: _register(mock_settings, mock_links).get_job(job.job_id, intruder))


def test_get_job_of_own_job_works(mock_engine, owner, mock_settings, mock_links):
    job = _job(owner)
    out = _register(mock_settings, mock_links).get_job(job.job_id, owner)
    assert str(out.model_dump(by_alias=True)["id"]) == str(job.job_id)


def test_update_job_of_other_user_is_404_and_unchanged(
    mock_engine, owner, intruder, mock_settings, mock_links
):
    job = _job(owner)
    register = _register(mock_settings, mock_links)
    _assert_404(
        lambda: register.update_job(job.job_id, JobsRequest(description="pwned"), intruder)
    )
    assert get(get_model=ArgoJob, primary_key=job.job_id).description == "owned job"


def test_update_running_job_is_locked(mock_engine, owner, mock_settings, mock_links):
    job = _job(owner, status="running", workflowname="wf-1")
    with pytest.raises(HTTPException) as exc:
        _register(mock_settings, mock_links).update_job(
            job.job_id, JobsRequest(description="new"), owner
        )
    assert exc.value.status_code == 400


# --- state-changing endpoints ---------------------------------------------------


def test_start_other_users_job_is_404(mock_engine, owner, intruder, mock_settings, mock_links):
    job = _job(owner)
    with patch("openeo_argoworkflows_api.jobs.queue_to_submit") as q:
        _assert_404(lambda: _register(mock_settings, mock_links).start_job(job.job_id, intruder))
    q.assert_not_called()
    assert get(get_model=ArgoJob, primary_key=job.job_id).status == Status.created


def test_cancel_other_users_job_is_404(mock_engine, owner, intruder, mock_settings, mock_links):
    job = _job(owner, status="running", workflowname="wf-1")
    register = _register(mock_settings, mock_links)
    with patch.object(register, "workflows_service") as ws:
        _assert_404(lambda: register.cancel_job(job.job_id, intruder))
    ws.stop_workflow.assert_not_called()
    assert get(get_model=ArgoJob, primary_key=job.job_id).status == Status.running


def test_delete_other_users_job_is_404(mock_engine, owner, intruder, mock_settings, mock_links):
    job = _job(owner)
    _assert_404(lambda: _register(mock_settings, mock_links).delete_job(job.job_id, intruder))
    assert get(get_model=ArgoJob, primary_key=job.job_id) is not None


def test_delete_and_cancel_missing_job_is_404_not_500(mock_engine, owner, mock_settings, mock_links):
    register = _register(mock_settings, mock_links)
    _assert_404(lambda: register.delete_job(uuid.uuid4(), owner))
    _assert_404(lambda: register.cancel_job(uuid.uuid4(), owner))


def test_results_of_other_users_job_is_404(mock_engine, owner, intruder, mock_settings, mock_links):
    job = _job(owner, status="finished", workflowname="wf-1")
    _assert_404(lambda: _register(mock_settings, mock_links).get_results(job.job_id, intruder))
