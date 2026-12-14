"""Every route of the API."""

from fastapi import APIRouter

from relay_api import (
    answer_links,
    budget,
    control,
    history,
    notes,
    publishing,
    questions,
    runs,
    uploads,
    worker,
)

router = APIRouter()
router.include_router(runs.router)
router.include_router(uploads.router)
router.include_router(budget.router)
router.include_router(history.router)
router.include_router(publishing.router)
router.include_router(questions.router)
router.include_router(control.router)
router.include_router(answer_links.router)
router.include_router(notes.router)
router.include_router(worker.router)
