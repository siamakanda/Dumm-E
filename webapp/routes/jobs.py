"""Minimal job detail page (D1; expanded by D2-D5)."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

import db
import directory
import jobs
from webapp.deps import render

router = APIRouter()


@router.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_detail(request: Request, job_id: int) -> HTMLResponse:
    conn = db.connect()
    try:
        job = jobs.get_job(job_id, conn=conn)
        if job is None:
            raise HTTPException(status_code=404, detail="Job not found")
        files = jobs.list_files(job_id, conn=conn)
        events = jobs.events_for(job_id, conn=conn)
        trunk = (directory.get_trunk(job["trunk_id"], conn=conn)
                 if job.get("trunk_id") is not None else None)
    finally:
        conn.close()
    return render(request, "jobs/detail.html", {
        "job": job, "files": files, "events": events, "trunk": trunk})
