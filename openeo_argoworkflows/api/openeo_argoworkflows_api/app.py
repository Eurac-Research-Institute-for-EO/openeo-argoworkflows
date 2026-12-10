import json
import uuid
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from openeo_argoworkflows_api.auth import ExtendedAuthenticator
from openeo_argoworkflows_api.files import ArgoFileRegister
from openeo_argoworkflows_api.jobs import ArgoJobsRegister
from openeo_argoworkflows_api.s3 import is_s3_uri, s3_download_stream
from openeo_argoworkflows_api.settings import ExtendedAppSettings
from openeo_fastapi.api.app import OpenEOApi
from openeo_fastapi.api.types import Billing, FileFormat, GisDataType, Plan
from openeo_fastapi.client.auth import User
from openeo_fastapi.client.core import OpenEOCore
from openeo_fastapi.client.psql.engine import get
from openeo_pg_parser_networkx.process_registry import Process as pgProcess
from pydantic import BaseModel
from starlette.responses import RedirectResponse

gtif = FileFormat(
    title="GTiff",
    gis_data_types=[GisDataType("raster")],
    parameters={},
)

cog = FileFormat(
    title="COG",
    gis_data_types=[GisDataType("raster")],
    parameters={},
)

netcdf = FileFormat(
    title="netCDF",
    gis_data_types=[GisDataType("raster")],
    parameters={},
)

zarr = FileFormat(
    title="Zarr",
    gis_data_types=[GisDataType("raster")],
    parameters={
        "zarr_format": {
            "type": "integer",
            "default": 3,
            "description": "Zarr format version: 2 or 3.",
        },
        "consolidated": {
            "type": "boolean",
            "default": None,
            "description": "Consolidate Zarr metadata (v2 only).",
        },
        "chunks": {
            "type": "object",
            "default": None,
            "description": "Chunk sizes per dimension, e.g. {'x': 256, 'y': 256}.",
        },
    },
)

input_formats = [gtif, netcdf]
output_formats = [gtif, cog, netcdf, zarr]

links = []

settings = ExtendedAppSettings()

client = OpenEOCore(
    settings=settings,
    files=ArgoFileRegister(settings=settings, links=links),
    jobs=ArgoJobsRegister(settings=settings, links=links),
    input_formats=input_formats,
    output_formats=output_formats,
    links=links,
    billing=Billing(
        currency="credits",
        default_plan="a-cloud",
        plans=[Plan(name="user", description="Subscription plan.", paid=True)],
    ),
)
app = FastAPI()

app.router.add_api_route(
    name="file_headers",
    path=f"/openeo/{client.settings.OPENEO_VERSION}/files" + "/{path:path}",
    response_model=None,
    response_model_exclude_unset=False,
    response_model_exclude_none=True,
    methods=["HEAD"],
    endpoint=client.files.file_header,
)

api = OpenEOApi(client=client, app=app)

# Register custom EURAC processes (not in upstream openeo-processes-dask)
_specs_dir = Path(__file__).parent / "specs"
for spec_file in _specs_dir.glob("*.json"):
    with open(spec_file) as f:
        spec = json.load(f)
    api.client.processes.process_registry[("predefined", spec["id"])] = pgProcess(spec)
# Clear the cached process list so it includes the new processes
api.client.processes.get_available_processes.cache_clear()

api.app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=[
        "Accept-Ranges",
        "Content-Encoding",
        "Content-Range",
        "Range",
        "Link",
        "Location",
        "OpenEO-Costs",
        "OpenEO-Identifier",
        "Authorization",
    ],
    expose_headers=[
        "Accept-Ranges",
        "Content-Encoding",
        "Content-Range",
        "Link",
        "Location",
        "OpenEO-Costs",
        "OpenEO-Identifier",
    ],
)


def s3_proxy_download(
    job_id: uuid.UUID,
    filename: str,
    user: User = Depends(ExtendedAuthenticator.signed_url_or_validate),
):
    """Proxy download for S3 result files — bypasses browser CORS restrictions.

    Fetches the file from CEPH S3 internally and streams it to the client.
    The browser talks to openeo.eurac.edu (no cross-origin request needed).
    Requires a login or a signed link (get_results signs these links), and
    only serves the caller's own jobs.
    """
    from openeo_argoworkflows_api.jobs import ArgoJob
    from openeo_argoworkflows_api.settings import ExtendedAppSettings

    job = get(get_model=ArgoJob, primary_key=job_id)
    if not job or user is None or str(job.user_id) != str(user.user_id):
        raise HTTPException(status_code=404, detail="Job not found")
    if "/" in filename or "\\" in filename or filename in ("", ".", ".."):
        raise HTTPException(status_code=404, detail="Result file not found")

    settings = ExtendedAppSettings()
    import glob
    import json as _json

    stac_items_dir = (
        Path(settings.OPENEO_WORKSPACE_ROOT)
        / str(job.user_id)
        / str(job_id)
        / "STAC"
        / "items"
    )
    href = None
    for item_path in glob.glob(str(stac_items_dir / "*.json")):
        with open(item_path) as f:
            item = _json.load(f)
        for asset in item.get("assets", {}).values():
            if asset.get("href", "").endswith(filename) and is_s3_uri(
                asset.get("href", "")
            ):
                href = asset["href"]
                break
        if href:
            break

    if not href:
        raise HTTPException(
            status_code=404, detail=f"Result file '{filename}' not found or not on S3"
        )

    try:
        body, content_length, content_type = s3_download_stream(href)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to fetch from S3: {e}")

    safe_name = filename.replace('"', "").replace("\r", "").replace("\n", "")
    headers = {"Content-Disposition": f'attachment; filename="{safe_name}"'}
    if content_length:
        headers["Content-Length"] = str(content_length)

    return StreamingResponse(
        body.iter_chunks(), media_type=content_type, headers=headers
    )


class CwlInspectRequest(BaseModel):
    """Request body for the CWL input-schema endpoint (#129).

    Provide exactly one of `url` (fetched over http/https) or `cwl` (inline doc).
    """

    url: Optional[str] = None
    cwl: Optional[str] = None


def cwl_inputs_inspect(
    body: CwlInspectRequest,
    user: User = Depends(ExtendedAuthenticator.validate),
):
    """Return a CWL document's input schema for the Web Editor (#129).

    Parses the `inputs:` block and flags inputs the executor auto-fills
    (`job_id`/`user_id`/`openeo_data`, see #127) so the editor can render a
    `context` form and hide the auto-filled fields.
    """
    from openeo_argoworkflows_api import cwl_inputs as _cwl_inputs

    has_url, has_cwl = bool(body.url), bool(body.cwl)
    if has_url == has_cwl:
        raise HTTPException(
            status_code=400, detail="Provide exactly one of 'url' or 'cwl'."
        )

    try:
        text = _cwl_inputs.fetch_cwl_text(body.url) if has_url else body.cwl
        doc = _cwl_inputs.load_cwl_doc(text)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to fetch/parse CWL: {e}")

    if not doc:
        raise HTTPException(
            status_code=400, detail="CWL document is empty or not a valid mapping."
        )

    return {"inputs": _cwl_inputs.build_input_schema(doc)}


def redirect_wellknown():
    return RedirectResponse("/.well-known/openeo")


api.app.router.add_api_route(
    name="redirect_wellknown",
    path=f"/{client.settings.OPENEO_VERSION}/.well-known/openeo",
    response_model=None,
    response_model_exclude_unset=False,
    response_model_exclude_none=True,
    methods=["GET"],
    endpoint=redirect_wellknown,
)

api.app.router.add_api_route(
    name="redirect_wellknown",
    path=f"/openeo/{client.settings.OPENEO_VERSION}/.well-known/openeo",
    response_model=None,
    response_model_exclude_unset=False,
    response_model_exclude_none=True,
    methods=["GET"],
    endpoint=redirect_wellknown,
)

api.app.router.add_api_route(
    name="s3_proxy_download",
    path=f"{client.settings.OPENEO_PREFIX}/jobs/{{job_id}}/results/download/{{filename}}",
    response_model=None,
    methods=["GET", "HEAD"],
    endpoint=s3_proxy_download,
)

api.app.router.add_api_route(
    name="cwl_inputs_inspect",
    path=f"{client.settings.OPENEO_PREFIX}/cwl/inputs",
    response_model=None,
    methods=["POST"],
    endpoint=cwl_inputs_inspect,
)

app = api.app
