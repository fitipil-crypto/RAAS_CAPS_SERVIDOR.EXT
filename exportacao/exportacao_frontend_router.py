"""
Rotas frontend para exportação RAAS.
"""
from fastapi import APIRouter, Request, Depends, Query
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session
from datetime import datetime

from database import get_db
from usuario.usuario_service import UsuarioService
from exportacao.exportacao_service import ExportacaoService
from config.config_service import ConfigService
from sistema.templates import templates

router = APIRouter(tags=["Frontend - Exportação"])


@router.get("/faturamento", response_class=HTMLResponse)
def page_faturamento(request: Request, month: str = Query(None), db: Session = Depends(get_db)):
    """Exportação para o faturamento: os arquivos de todos os CAPS, por CNES.
    Só para quem tem o acesso de "Todas as unidades" (admin e gestor)."""
    from unidade.unidade_service import UnidadeService

    user_id = request.session.get("user_id")
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)
    user = UsuarioService.obter_por_id(db, user_id)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    if not UnidadeService.pode_ver_todas(user):
        return RedirectResponse(url="/", status_code=302)

    if not month:
        month = datetime.now().strftime("%Y-%m")
    return templates.TemplateResponse(request, "faturamento.html", {
        "user": user,
        "sel_month": month,
        "panorama": ExportacaoService.panorama_faturamento(db, month),
        "active_page": "faturamento",
    })


@router.get("/exportacao", response_class=HTMLResponse)
def page_exportacao(request: Request, month: str = Query(None), db: Session = Depends(get_db)):
    user_id = request.session.get("user_id")
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)
    user = UsuarioService.obter_por_id(db, user_id)
    if not user:
        return RedirectResponse(url="/login", status_code=302)


    if not month:
        month = datetime.now().strftime("%Y-%m")

    stats = ExportacaoService.get_stats(db, month)
    config = ConfigService.get_config_estabelecimento(db) or {}

    # Visão "Todas as unidades" com mais de um CAPS: o download vira um ZIP
    # com um arquivo por unidade (cada um com o cabeçalho dela).
    from unidade.unidade_service import UnidadeService
    por_unidade = []
    if not getattr(request.state, "unidade_id", None):
        ativas = UnidadeService.listar(db, apenas_ativas=True)
        if len(ativas) > 1:
            por_unidade = [{"nome": u.nome, "cnes": u.cnes} for u in ativas]

    return templates.TemplateResponse(request, "exportacao.html", {
        "user": user,
        "por_unidade": por_unidade,
        "sel_month": month,
        "stats": stats,
        "config": config,
        "active_page": "exportacao",
    })
