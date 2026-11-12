from typing import List

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from core.database import get_db
from core.security import get_current_user
from models.schemas import VideoOut
from services import midia_service

router = APIRouter(prefix="/midia", tags=["midia"])


@router.get("/videos", response_model=List[VideoOut])
async def get_videos(
    request: Request,
    db: Session = Depends(get_db),
    _: str = Depends(get_current_user),
) -> List[VideoOut]:
    """Playlist do modo de espera, buscada na API da Ticketera (URLs públicas, na ordem do cadastro)."""
    return await midia_service.listar_videos(db, request)
