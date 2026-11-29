from fastapi import APIRouter, Depends, HTTPException
from quant_engine.research_queue.service import Idea, QueueService


def router(database, identity, config, history_client=None, ai_client=None):
    api = APIRouter(prefix="/api/research-queue")
    service = (
        QueueService(database, config, history_client, ai_client) if database else None
    )

    @api.get("/jobs")
    def jobs(who=Depends(identity)):
        return service.overview(who)

    @api.post("/jobs")
    def enqueue(body: Idea, who=Depends(identity)):
        try:
            return service.enqueue(who, body)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @api.get("/jobs/{id}")
    def job(id: str, who=Depends(identity)):
        try:
            return service.get(who, id)
        except LookupError:
            raise HTTPException(404, "Research job not found") from None

    @api.post("/jobs/{id}/process")
    def process(id: str, who=Depends(identity)):
        try:
            return service.process(who, id)
        except LookupError:
            raise HTTPException(404, "Research job not found") from None

    @api.post("/process-next")
    def next_job(who=Depends(identity)):
        return service.next(who)

    return api
