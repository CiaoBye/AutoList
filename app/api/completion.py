"""补全：系列与导演作品里馆里还缺的影片，可直接加入自动管理的“补全”片单并开始寻片。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query

from ..config import settings
from ..database import connect
from ..responses import CompletionAdded, CompletionCollections, DirectorFilmography, DirectorMatch, Ok
from ..schemas import CompletionAddPayload, CompletionIgnorePayload
from ..security import safe_error
from ..services import completion

router = APIRouter()


@router.get("/api/completion/collections", response_model=CompletionCollections)
async def collections() -> dict[str, Any]:
    with connect() as conn:
        return completion.collections_view(conn)


@router.get("/api/completion/directors", response_model=list[DirectorMatch])
async def directors(q: str = Query(min_length=1, max_length=80)) -> list[dict[str, Any]]:
    if not settings.tmdb_api_key:
        raise HTTPException(422, "请先在馆务中填写 TMDB API Key")
    try:
        return await completion.search_directors(q)
    except Exception as exc:
        raise HTTPException(502, f"TMDB 搜索失败：{safe_error(exc)}") from exc


@router.get("/api/completion/directors/{person_id}", response_model=DirectorFilmography)
async def director(person_id: int, min_votes: int = Query(default=100, ge=0, le=100000)) -> dict[str, Any]:
    if not settings.tmdb_api_key:
        raise HTTPException(422, "请先在馆务中填写 TMDB API Key")
    try:
        return await completion.director_view(person_id, min_votes)
    except Exception as exc:
        raise HTTPException(502, f"TMDB 读取失败：{safe_error(exc)}") from exc


@router.post("/api/completion/add", response_model=CompletionAdded)
async def add(payload: CompletionAddPayload) -> dict[str, Any]:
    return await completion.add_and_search(payload.tmdb_ids)


@router.post("/api/completion/ignore", response_model=Ok)
async def ignore(payload: CompletionIgnorePayload) -> dict[str, Any]:
    completion.set_ignored(payload.tmdb_id, payload.ignored)
    return {"ok": True}
