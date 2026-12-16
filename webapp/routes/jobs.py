"""Job routes facade: includes page and action routers."""
from fastapi import APIRouter

from webapp.routes import job_actions, job_pages

router = APIRouter()
router.include_router(job_pages.router)
router.include_router(job_actions.router)
