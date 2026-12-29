"""
Rotas frontend para backup.
"""
from fastapi import APIRouter, Request, Depends
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from database import get_db
from usuario.usuario_service import UsuarioService
from paciente.paciente_service import PacienteService
from profissional.profissional_service import ProfissionalService
from procedimento.procedimento_service import ProcedimentoService
from registro.registro_service import RegistroService
from grupo.grupo_model import Grupo
from evento.evento_model import Evento
from sistema.templates import templates

router = APIRouter(tags=["Frontend - Backup"])


@router.get("/backup", response_class=HTMLResponse)
def page_backup(request: Request, db: Session = Depends(get_db)):
    user_id = request.session.get("user_id")
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)
    user = UsuarioService.obter_por_id(db, user_id)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    if user.role == "operador":
        return RedirectResponse(url="/", status_code=302)


    stats = {
        "pacientes": len(PacienteService.listar_todos(db)),
        "profissionais": len(ProfissionalService.listar_todos(db)),
        "procedimentos": len(ProcedimentoService.listar_todos(db)),
        "registros": len(RegistroService.listar_todos(db)),
        "grupos": db.query(Grupo).count(),
        "eventos": db.query(Evento).count(),
    }
    # A restauração age só na unidade selecionada (ou em todas, na visão geral):
    # a tela diz qual antes de o usuário confirmar.
    from unidade.unidade_service import UnidadeService
    unidade = UnidadeService.obter_por_id(db, getattr(request.state, "unidade_id", None))

    return templates.TemplateResponse(request, "backup.html", {
        "user": user,
        "stats": stats,
        "unidade_restauro": unidade.nome if unidade else None,
        "active_page": "backup",
    })
