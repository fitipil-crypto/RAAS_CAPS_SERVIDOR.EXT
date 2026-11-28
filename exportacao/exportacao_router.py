"""
Rotas da API para exportação RAAS.
"""
from fastapi import APIRouter, Depends, HTTPException, Request, Query
from fastapi.responses import PlainTextResponse, Response
from sqlalchemy.orm import Session

from database import get_db
from exportacao.exportacao_service import ExportacaoService
from config.config_service import ConfigService
from sistema.auth import require_auth, require_role

router = APIRouter(prefix="/api/exportacao", tags=["Exportação RAAS"])


def _unidades_da_visao_geral(request: Request, db: Session) -> list | None:
    """Na visão "Todas as unidades", as unidades ativas; com uma unidade
    selecionada, None (a exportação é só dela, como sempre foi)."""
    if getattr(request.state, "unidade_id", None):
        return None
    from unidade.unidade_service import UnidadeService
    return UnidadeService.listar(db, apenas_ativas=True)


def exigir_acesso_a_todas(request: Request, db: Session):
    """Só quem entra na visão "Todas as unidades" (admin e gestor). É o
    responsável por juntar a produção de todos os CAPS e mandar ao faturamento."""
    from unidade.unidade_service import UnidadeService
    from usuario.usuario_service import UsuarioService

    usuario = UsuarioService.obter_por_id(db, require_auth(request))
    if not UnidadeService.pode_ver_todas(usuario):
        raise HTTPException(status_code=403, detail="Disponível só para o acesso de todas as unidades")
    return usuario


@router.get("/faturamento")
def exportar_faturamento(request: Request, month: str = Query(...), suffix: str = Query("CAPSI1"),
                         db: Session = Depends(get_db)):
    """Arquivos RAAS de todos os CAPS de uma vez, um por CNES, num ZIP.

    Vale qualquer que seja a unidade selecionada na barra superior: cada CAPS
    é exportado como se estivesse selecionado, com o próprio cabeçalho."""
    exigir_acesso_a_todas(request, db)
    return _zip_por_unidade(db, month, lambda d, m: ExportacaoService.exportar_raas(d, m, suffix))


def _zip_por_unidade(db: Session, month: str, gerar):
    conteudo, nome, _ = ExportacaoService.exportar_por_unidade(db, month, gerar)
    if not conteudo:
        raise HTTPException(status_code=404, detail="Nenhum registro de nenhuma unidade encontrado para o mês")
    return Response(
        content=conteudo,
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename={nome}"},
    )


@router.get("/stats")
def stats(request: Request, month: str = Query(...), db: Session = Depends(get_db)):
    require_auth(request)
    return ExportacaoService.get_stats(db, month)


@router.get("/raas", response_class=PlainTextResponse)
def exportar_raas(
    request: Request,
    month: str = Query(...),
    suffix: str = Query("CAPSI1"),
    uf_code: str = Query(None),
    cnes_code: str = Query(None),
    organ_name: str = Query(None),
    organ_code: str = Query(None),
    cnpj: str = Query(None),
    destination_organ: str = Query(None),
    destination_indicator: str = Query(None),
    versao: str = Query(None),
    bdversao: str = Query(None),
    salvar_padrao: bool = Query(False),
    db: Session = Depends(get_db),
):
    user = require_role(request, db, "admin")

    # "Todas as unidades": um arquivo por CAPS, cada um com o cabeçalho da
    # própria unidade. Os campos do cabeçalho da tela não se aplicam aqui —
    # valeriam para todos os CAPS, e cada um tem o seu CNES. Com uma unidade
    # só cadastrada, o arquivo dela sai direto, com os campos da tela.
    unidades = _unidades_da_visao_geral(request, db)
    if unidades is not None and len(unidades) > 1:
        return _zip_por_unidade(
            db, month, lambda d, m: ExportacaoService.exportar_raas(d, m, suffix))

    header_overrides = {
        "uf_code": uf_code,
        "cnes_code": cnes_code,
        "organ_name": organ_name,
        "organ_code": organ_code,
        "cnpj": cnpj,
        "destination_organ": destination_organ,
        "destination_indicator": destination_indicator,
        "versao": versao,
        "bdversao": bdversao,
    }
    if unidades:
        from sistema.escopo import como_unidade
        with como_unidade(unidades[0].id):
            return _exportar_raas_da_unidade(db, user, month, suffix, header_overrides, salvar_padrao)
    return _exportar_raas_da_unidade(db, user, month, suffix, header_overrides, salvar_padrao)


def _exportar_raas_da_unidade(db, user, month, suffix, header_overrides, salvar_padrao):
    # Persistência: se solicitado, grava os campos do cabeçalho como padrão (somente admin)
    if salvar_padrao and user.role == "admin":
        valores = {k: v for k, v in header_overrides.items() if v is not None}
        if valores:
            ConfigService.atualizar_varios(db, valores)
    content, filename, _ = ExportacaoService.exportar_raas(
        db, month, suffix, header_overrides=header_overrides
    )
    if not content:
        raise HTTPException(status_code=404, detail="Nenhum registro encontrado para o mês")
    return Response(
        content=content,
        media_type="text/plain",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


@router.post("/cabecalho/salvar")
def salvar_cabecalho(
    request: Request,
    dados: dict,
    db: Session = Depends(get_db),
):
    """Persiste os campos do cabeçalho (Registro 01) como padrão do estabelecimento."""
    require_role(request, db, "admin")
    campos_validos = {
        "uf_code", "cnes_code", "organ_name", "organ_code", "cnpj",
        "destination_organ", "destination_indicator", "versao", "bdversao",
    }
    valores = {k: str(v) for k, v in (dados or {}).items()
               if k in campos_validos and v is not None}
    if not valores:
        raise HTTPException(status_code=400, detail="Nenhum campo válido informado")
    resultado = ConfigService.atualizar_varios(db, valores)
    return {"status": "ok", "salvos": resultado}


@router.get("/csv", response_class=PlainTextResponse)
def exportar_csv(request: Request, month: str = Query(...), db: Session = Depends(get_db)):
    require_role(request, db, "admin")
    unidades = _unidades_da_visao_geral(request, db)
    if unidades is not None and len(unidades) > 1:
        return _zip_por_unidade(db, month, ExportacaoService.exportar_csv)
    if unidades:
        from sistema.escopo import como_unidade
        with como_unidade(unidades[0].id):
            content, filename, _ = ExportacaoService.exportar_csv(db, month)
    else:
        content, filename, _ = ExportacaoService.exportar_csv(db, month)
    if not content:
        raise HTTPException(status_code=404, detail="Nenhum registro encontrado para o mês")
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )
