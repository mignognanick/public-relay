from fastapi import APIRouter, Depends, HTTPException
from quant_engine.shadow.service import Cycle, ShadowService


def router(database, identity, config, history_client=None, cio_client=None):
    api = APIRouter(prefix="/api/shadow")
    service = (
        ShadowService(database, config, history_client, cio_client)
        if database
        else None
    )

    @api.get("/status")
    def status(who=Depends(identity)):
        return service.status(who)

    @api.post("/cycles")
    def cycle(body: Cycle, who=Depends(identity)):
        try:
            return service.run(who, body)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    return api
