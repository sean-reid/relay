"""Every route of the API."""

from fastapi import APIRouter

from relay_api import runs, uploads

router = APIRouter()
router.include_router(runs.router)
router.include_router(uploads.router)
