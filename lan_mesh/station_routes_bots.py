"""Station Bot metadata creation, listing, lookup and closure routes."""

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from .bot_registry import BotConflict, BotNotFound, BotRegistry


class BotCreateRequest(BaseModel):
    """Metadata for a new idle Bot."""

    name: str = Field(min_length=1, max_length=120)
    root_task_id: str = ""
    pm_id: str = ""
    parent_bot_id: str = ""
    approval_policy: str = "never"


class BotCloseRequest(BaseModel):
    """Optional explanation for closing a Bot."""

    reason: str = Field(default="", max_length=4000)


def build_bot_routes(controller: object) -> APIRouter:
    """Build Bot routes independently of Secretary activation."""
    router = APIRouter()

    def manager() -> BotRegistry:
        registry = getattr(controller, "bot_registry", None)
        if registry is None:
            raise HTTPException(status_code=503, detail="Bot 注册表未初始化")
        return registry

    @router.post("/api/bots", status_code=201)
    def create_bot(payload: BotCreateRequest) -> dict:
        """Create an idle Bot."""
        try:
            return {"bot": manager().create(**payload.model_dump())}
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.get("/api/bots")
    def list_bots(state: str = "", pm_id: str = "", parent_bot_id: str = "",
                  root_task_id: str = "", limit: int = Query(100, ge=1, le=500)) -> dict:
        """List Bots matching the supplied metadata filters."""
        bots = manager().list(state=state, pm_id=pm_id, parent_bot_id=parent_bot_id,
                              root_task_id=root_task_id, limit=limit)
        return {"bots": bots, "total": len(bots)}

    @router.get("/api/bots/{bot_id}")
    def get_bot(bot_id: str) -> dict:
        """Return a Bot's metadata."""
        bot = manager().get(bot_id)
        if bot is None:
            raise HTTPException(status_code=404, detail="Bot 不存在")
        return bot

    @router.post("/api/bots/{bot_id}/close")
    def close_bot(bot_id: str, payload: BotCloseRequest) -> dict:
        """Close a Bot, reporting missing identities and state conflicts."""
        try:
            return {"bot": manager().close(bot_id, payload.reason)}
        except BotNotFound as exc:
            raise HTTPException(status_code=404, detail="Bot 不存在") from exc
        except BotConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    return router
