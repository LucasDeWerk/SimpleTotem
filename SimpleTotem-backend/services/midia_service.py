"""Vídeos do modo de espera do totem, vindos da API da Ticketera.

GET terminal/terminais/{idTerminal}/videos devolve só os vídeos ativos, já na ordem, com URL
pública (tocada direto pelo <video>, sem token). Qualquer falha (sem sessão, sem rede, 403...)
vira lista vazia: o totem simplesmente mostra a tela normal.
"""
import logging
from typing import Any, Dict, List

from fastapi import HTTPException, Request
from sqlalchemy.orm import Session

from services import api_session, ticketera

logger = logging.getLogger(__name__)


def normalizar_videos(dados: Any) -> List[Dict[str, Any]]:
    """Resposta da Ticketera -> contrato do frontend (VideoOut). Ignora itens sem URL."""
    itens = dados.get("videos") if isinstance(dados, dict) else None
    return [
        {
            "id": str(v.get("id")),
            "nome": v.get("descvideo") or "",
            "url": v["url"],
            "tamanho_bytes": None,
        }
        for v in (itens or [])
        if isinstance(v, dict) and v.get("url")
    ]


async def listar_videos(db: Session, request: Request) -> List[Dict[str, Any]]:
    sessao = api_session.get_session(db)
    if not sessao or not sessao.terminal_id:
        return []
    try:
        dados = await ticketera.call(db, request, "GET", f"terminal/terminais/{sessao.terminal_id}/videos")
    except HTTPException as exc:
        logger.warning("Vídeos do modo de espera indisponíveis: %s", exc.detail)
        return []
    return normalizar_videos(dados)
