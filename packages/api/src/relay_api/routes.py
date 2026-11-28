"""Every route of the API."""

from fastapi import APIRouter

from relay_api import budget, decisions, publishing, runs, uploads

router = APIRouter()
router.include_router(runs.router)
router.include_router(uploads.router)
router.include_router(budget.router)
router.include_router(decisions.router)
router.include_router(publishing.router)
