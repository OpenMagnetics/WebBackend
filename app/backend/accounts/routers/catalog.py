"""Private catalogues, served only to signed-in users.

The common-mode choke catalogue (cmcs.ndjson, one MAS magnetic per line) is
private data. It is not part of the static site: the file lives on the server
at the path given by OM_CMC_CATALOG_PATH and is streamed to signed-in users
only. An anonymous request gets 401 from `current_user`.

There is no fallback: if the variable is unset or the file is missing, the
request fails loudly (500 with the cause in the server log) instead of
serving an empty catalogue.
"""
import os
import pathlib

from fastapi import APIRouter, Depends
from fastapi.responses import FileResponse

from ..models import User
from ..security import current_user

router = APIRouter(prefix="/catalog", tags=["catalog"])

CMC_CATALOG_PATH_VARIABLE = "OM_CMC_CATALOG_PATH"


class CatalogNotConfigured(RuntimeError):
    """The server has no usable catalogue file: a deployment error, never a user error."""


def cmc_catalog_path() -> pathlib.Path:
    configured = os.getenv(CMC_CATALOG_PATH_VARIABLE)
    if not configured:
        raise CatalogNotConfigured(
            f"Common-mode choke catalogue is not configured: environment variable {CMC_CATALOG_PATH_VARIABLE} is unset")
    path = pathlib.Path(configured)
    if not path.is_file():
        raise CatalogNotConfigured(
            f"Common-mode choke catalogue not found: {CMC_CATALOG_PATH_VARIABLE}={configured} is not a file")
    return path


@router.get("/cmcs")
def get_cmc_catalog(user: User = Depends(current_user)):
    return FileResponse(
        cmc_catalog_path(),
        media_type="application/x-ndjson",
        # Per-user data: browsers may keep it but must revalidate (ETag), and
        # no shared cache may store it.
        headers={"Cache-Control": "private, no-cache"},
    )
