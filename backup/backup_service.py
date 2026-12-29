"""
Serviço para backup e restauração.
"""
import re
import uuid as uuid_lib

from pydantic import ValidationError
from sqlalchemy.orm import Session

from paciente.paciente_model import Paciente
from paciente.paciente_service import PacienteService
from paciente.paciente_schema import PacienteBase
from profissional.profissional_model import Profissional
from profissional.profissional_service import ProfissionalService
from profissional.profissional_schema import ProfissionalCriar
from procedimento.procedimento_model import Procedimento
from procedimento.procedimento_service import ProcedimentoService
from procedimento.procedimento_schema import ProcedimentoCriar
from registro.registro_model import Registro
from registro.registro_service import RegistroService
from registro.registro_schema import RegistroCriar
from grupo.grupo_model import Grupo
from grupo.grupo_schema import GrupoRestaurar
from evento.evento_model import Evento, EventoPaciente, EventoRegistro
from evento.evento_schema import EventoPacienteRestaurar, EventoRegistroRestaurar, EventoRestaurar
from config.config_service import ConfigService

_SECOES = ("patients", "professionals", "procedures", "records")
_MAX_ERROS_EXIBIDOS = 20


class BackupInvalidoError(ValueError):
    """Backup malformado: nada foi alterado no banco."""

    def __init__(self, erros: list[str]):
        self.erros = erros
        extra = len(erros) - _MAX_ERROS_EXIBIDOS
        resumo = "; ".join(erros[:_MAX_ERROS_EXIBIDOS])
        if extra > 0:
            resumo += f"; ... e mais {extra} erro(s)"
        super().__init__(f"Backup inválido, nada foi restaurado: {resumo}")


class BackupService:

    @staticmethod
    def criar_backup(db: Session) -> dict:
        """Gera um dict com todos os dados do sistema para backup."""
        config = ConfigService.get_config_estabelecimento(db)

        pacientes = PacienteService.listar_todos(db)
        profissionais = ProfissionalService.listar_todos(db)
        procedimentos = ProcedimentoService.listar_todos(db)
        registros = RegistroService.listar_todos(db)
        grupos = db.query(Grupo).order_by(Grupo.created_seq).all()
        eventos = db.query(Evento).order_by(Evento.event_date).all()

        # Com uma unidade selecionada, o escopo faz o backup sair só com os dados
        # dela — o que é útil para enviar a um CAPS. O campo abaixo registra isso
        # no arquivo, para não restaurar um backup parcial achando que é completo.
        from sistema.escopo import unidade_ativa
        from unidade.unidade_service import UnidadeService

        # Cada linha leva o unidade_id dela (é uma coluna do modelo). A lista de
        # unidades, com o CNES, permite devolver cada linha à unidade certa ao
        # restaurar — inclusive noutro servidor, onde os ids são outros: lá a
        # unidade é reconhecida pelo CNES.
        ativa = unidade_ativa()
        unidades = [UnidadeService.obter_por_id(db, ativa)] if ativa else UnidadeService.listar(db)

        return {
            "version": "5.0-servidor",
            "created_at": __import__("datetime").datetime.now().isoformat(),
            "unidade_id": ativa,
            "escopo": "unidade" if ativa else "todas as unidades",
            "unidades": [
                {"id": u.id, "nome": u.nome, "cnes": u.cnes, "modalidade": u.modalidade}
                for u in unidades if u
            ],
            "config": config,
            "patients": [
                {c.name: getattr(p, c.name) for c in p.__table__.columns}
                for p in pacientes
            ],
            "professionals": [
                {c.name: getattr(p, c.name) for c in p.__table__.columns}
                for p in profissionais
            ],
            "procedures": [
                {c.name: getattr(p, c.name) for c in p.__table__.columns}
                for p in procedimentos
            ],
            "records": [
                {c.name: getattr(r, c.name) for c in r.__table__.columns}
                for r in registros
            ],
            "groups": [
                {c.name: getattr(g, c.name) for c in g.__table__.columns}
                for g in grupos
            ],
            "events": [
                {c.name: getattr(e, c.name) for c in e.__table__.columns}
                for e in eventos
            ],
            # Participantes de cada evento e os atendimentos que ele gerou.
            "event_patients": [
                {"event_id": v.event_id, "patient_id": v.patient_id}
                for v in BackupService._vinculos_de_eventos(db, EventoPaciente, eventos)
            ],
            "event_records": [
                {"event_id": v.event_id, "registro_id": v.registro_id}
                for v in BackupService._vinculos_de_eventos(db, EventoRegistro, eventos)
            ],
        }

    @staticmethod
    def _vinculos_de_eventos(db: Session, modelo, eventos: list) -> list:
        """Linhas de EventoPaciente/EventoRegistro desses eventos. Quem manda é a
        unidade do evento: o vínculo criado em "Todas as unidades" não tem a sua."""
        from sistema.escopo import sem_escopo
        ids = {e.id for e in eventos}
        if not ids:
            return []
        with sem_escopo():
            return [v for v in db.query(modelo).all() if v.event_id in ids]

    @staticmethod
    def _apagar_eventos(db: Session) -> None:
        """Apaga os eventos da unidade ativa (ou todos) com os vínculos deles."""
        eventos = db.query(Evento).all()
        for modelo in (EventoPaciente, EventoRegistro):
            for vinculo in BackupService._vinculos_de_eventos(db, modelo, eventos):
                db.delete(vinculo)
        db.flush()
        db.query(Evento).delete()

    @staticmethod
    def _validar_secao(data: dict, chave: str, schema, erros: list[str]) -> list[tuple]:
        """Valida cada item da seção; devolve (id_antigo, schema, unidade_id no
        arquivo). Não toca no banco. A unidade não faz parte dos schemas, por
        isso é guardada à parte."""
        itens = data.get(chave, [])
        if not isinstance(itens, list):
            erros.append(f"'{chave}' deve ser uma lista")
            return []
        validados = []
        for n, item in enumerate(itens, start=1):
            if not isinstance(item, dict):
                erros.append(f"{chave}[{n}]: item deve ser um objeto")
                continue
            campos = {k: v for k, v in item.items() if k not in ("id", "created_at", "updated_at") and v is not None}
            try:
                validados.append((item.get("id"), schema(**campos), item.get("unidade_id")))
            except ValidationError as e:
                campo = ".".join(str(x) for x in e.errors()[0]["loc"])
                erros.append(f"{chave}[{n}]: {campo}: {e.errors()[0]['msg']}")
        return validados

    @staticmethod
    def _associar_procedimentos(db: Session, itens) -> tuple[dict, int]:
        """Liga cada procedimento do backup ao do catálogo com o mesmo código
        SIGTAP (comparando só os dígitos) e cria os que ainda não existem.
        Devolve o mapa id_antigo -> id_atual e quantos foram criados."""
        def chave(codigo):
            return re.sub(r"\D", "", codigo or "")

        catalogo = {chave(p.code): p.id for p in db.query(Procedimento).all()}
        mapa, novos = {}, 0
        for old_id, dados, _ in itens:
            atual = catalogo.get(chave(dados.code))
            if atual is None:
                obj = Procedimento(id=str(uuid_lib.uuid4()), **dados.model_dump())
                db.add(obj)
                atual = catalogo[chave(dados.code)] = obj.id
                novos += 1
            if old_id:
                mapa[old_id] = atual
        return mapa, novos

    @staticmethod
    def _mapear_unidades(db: Session, data: dict, origens: list) -> tuple[dict, dict]:
        """De-para das unidades do arquivo para as deste servidor.

        Uma unidade do arquivo é reconhecida pelo id (mesmo servidor) ou, se o
        id não existir aqui, pelo CNES informado na lista ``unidades`` do
        backup (outro servidor). Devolve (id_no_arquivo -> id_local,
        id_no_arquivo -> "nome (CNES x)") — o segundo só para as mensagens."""
        from unidade.unidade_service import UnidadeService

        locais = {u.id for u in UnidadeService.listar(db)}
        mapa, nomes = {}, {}
        lista = data.get("unidades") if isinstance(data.get("unidades"), list) else []
        for u in lista:
            if not isinstance(u, dict) or not u.get("id"):
                continue
            nomes[u["id"]] = f"{u.get('nome') or 'sem nome'} (CNES {u.get('cnes') or '?'})"
            if u["id"] in locais:
                mapa[u["id"]] = u["id"]
            else:
                achada = UnidadeService.ativa_por_cnes(db, u.get("cnes"))
                if achada:
                    mapa[u["id"]] = achada.id
        # Backups anteriores à lista de unidades: o id ainda vale no mesmo servidor.
        for origem in set(origens) | {data.get("unidade_id")}:
            if origem and origem in locais:
                mapa.setdefault(origem, origem)
        return mapa, nomes

    @staticmethod
    def restaurar_backup(db: Session, data: dict) -> dict:
        """Restaura dados a partir de um backup, de forma atômica.

        Primeiro valida o arquivo inteiro sem tocar no banco; só então apaga e recria
        tudo numa única transação. Qualquer falha desfaz tudo (os dados atuais ficam).
        """
        erros: list[str] = []
        if not isinstance(data, dict):
            raise BackupInvalidoError(["o arquivo deve conter um objeto JSON"])
        if not any(k in data for k in _SECOES):
            raise BackupInvalidoError(["o arquivo não parece um backup do RAAS-CAPS (nenhuma seção de dados)"])
        config = data.get("config")
        if config is not None and not isinstance(config, dict):
            erros.append("'config' deve ser um objeto")

        # PacienteBase (sem os validadores de formato de CPF/CEP/telefone do
        # PacienteCriar): um backup gerado antes dessas regras pode conter dados
        # que já estiveram no sistema (ex.: CEP com 7 dígitos) e precisa continuar
        # restaurável.
        pacientes = BackupService._validar_secao(data, "patients", PacienteBase, erros)
        profissionais = BackupService._validar_secao(data, "professionals", ProfissionalCriar, erros)
        procedimentos = BackupService._validar_secao(data, "procedures", ProcedimentoCriar, erros)
        registros = BackupService._validar_secao(data, "records", RegistroCriar, erros)
        # Backups antigos não têm grupos nem eventos. Nesse caso os que estão no
        # banco ficam como estão: apagá-los perderia o que o arquivo não devolve.
        tem_grupos, tem_eventos = "groups" in data, "events" in data
        grupos = BackupService._validar_secao(data, "groups", GrupoRestaurar, erros)
        eventos = BackupService._validar_secao(data, "events", EventoRestaurar, erros)
        ev_pacientes = BackupService._validar_secao(data, "event_patients", EventoPacienteRestaurar, erros)
        ev_registros = BackupService._validar_secao(data, "event_records", EventoRegistroRestaurar, erros)
        if erros:
            raise BackupInvalidoError(erros)

        # Dois modos, conforme a unidade selecionada na barra superior:
        #
        # * uma unidade (o caso de quem trabalha num CAPS): só os pacientes,
        #   profissionais e registros DESSA unidade são apagados e recriados — o
        #   escopo filtra os DELETE. Do arquivo entram só as linhas dessa
        #   unidade (um backup de "Todas as unidades" traz as de todos os CAPS).
        #   O catálogo de procedimentos e as configurações gerais são
        #   compartilhados, então não são apagados: os procedimentos do backup
        #   são associados aos existentes pelo código SIGTAP.
        # * "Todas as unidades": o banco inteiro é substituído, e cada linha
        #   volta para a unidade de onde saiu.
        from sistema.escopo import unidade_ativa
        from unidade.unidade_service import UnidadeService

        unidade = unidade_ativa()
        mapa_unid, nomes_no_arquivo = BackupService._mapear_unidades(
            db, data, [o for secao in (pacientes, profissionais, registros, grupos, eventos) for *_, o in secao])
        origem = data.get("unidade_id")
        if unidade and origem and mapa_unid.get(origem) != unidade:
            raise BackupInvalidoError([
                f"este backup foi gerado em outra unidade ({nomes_no_arquivo.get(origem, 'desconhecida')}); "
                "selecione essa unidade na barra superior para restaurá-lo"
            ])

        # Linhas sem unidade no arquivo (backup da versão local de um CAPS só):
        # vão para a unidade selecionada ou, na visão geral, para a única
        # unidade cadastrada — senão ficariam sem unidade, invisíveis para quem
        # trabalha no CAPS e sobrando quando o backup fosse restaurado de novo.
        unica = UnidadeService.unidade_padrao(db)
        sem_origem = unidade or (unica.id if unica else None)
        por_linha = any(o for secao in (pacientes, profissionais, registros) for *_, o in secao)

        if unidade and por_linha:
            # Backup com várias unidades restaurado num CAPS: só as linhas dele.
            def da_unidade(secao):
                return [item for item in secao if mapa_unid.get(item[2]) == unidade]
            pacientes, profissionais, registros = (
                da_unidade(pacientes), da_unidade(profissionais), da_unidade(registros))
            grupos, eventos = da_unidade(grupos), da_unidade(eventos)
            if not (pacientes or registros):
                raise BackupInvalidoError(["este backup não tem dados da unidade selecionada"])
        elif not unidade:
            desconhecidas = sorted({o for secao in (pacientes, profissionais, registros, grupos, eventos)
                                    for *_, o in secao if o and o not in mapa_unid})
            if desconhecidas:
                lista = ", ".join(nomes_no_arquivo.get(o, o) for o in desconhecidas)
                raise BackupInvalidoError([
                    f"o backup tem dados de unidade(s) não cadastrada(s) aqui: {lista}; "
                    "cadastre-as em Unidades (com o mesmo CNES) antes de restaurar"
                ])

        def unidade_da_linha(origem_linha):
            if unidade:
                return unidade
            return mapa_unid.get(origem_linha) if origem_linha else sem_origem

        log = []
        try:
            # Registros primeiro (referenciam os demais). Nenhum commit até o fim.
            if tem_eventos:
                BackupService._apagar_eventos(db)
            if tem_grupos:
                db.query(Grupo).delete()
            db.query(Registro).delete()
            db.query(Paciente).delete()
            db.query(Profissional).delete()
            if unidade:
                log.append("Dados da unidade selecionada limpos (as outras unidades não foram alteradas)")
            else:
                db.query(Procedimento).delete()
                log.append("Dados existentes limpos")

            if config and not unidade:
                ConfigService.atualizar_varios(db, config, commit=False)
                log.append("Configurações restauradas")
            elif config:
                log.append("Configurações gerais mantidas (valem para todas as unidades)")

            def inserir(modelo, itens):
                mapa = {}
                for old_id, dados, origem_linha in itens:
                    obj = modelo(id=str(uuid_lib.uuid4()), **dados.model_dump())
                    if modelo is not Procedimento:  # o catálogo é compartilhado
                        obj.unidade_id = unidade_da_linha(origem_linha)
                    db.add(obj)
                    if old_id:
                        mapa[old_id] = obj.id
                return mapa

            id_map_pat = inserir(Paciente, pacientes)
            log.append(f"{len(id_map_pat)} pacientes restaurados")
            id_map_prof = inserir(Profissional, profissionais)
            log.append(f"{len(id_map_prof)} profissionais restaurados")
            if unidade:
                id_map_proc, novos = BackupService._associar_procedimentos(db, procedimentos)
                log.append(f"{len(id_map_proc)} procedimentos associados ao catálogo ({novos} novos)")
            else:
                id_map_proc = inserir(Procedimento, procedimentos)
                log.append(f"{len(id_map_proc)} procedimentos restaurados")

            id_map_grupo = inserir(Grupo, grupos)
            id_map_evento = inserir(Evento, eventos)
            id_map_reg = {}
            for old_id, r, origem_linha in registros:
                r.patient_id = id_map_pat.get(r.patient_id, r.patient_id)
                if r.professional_id:
                    r.professional_id = id_map_prof.get(r.professional_id, r.professional_id)
                r.procedure_id = id_map_proc.get(r.procedure_id, r.procedure_id)
                if r.group_id:
                    r.group_id = id_map_grupo.get(r.group_id, r.group_id)
                reg = Registro(id=str(uuid_lib.uuid4()), **r.model_dump())
                reg.unidade_id = unidade_da_linha(origem_linha)
                db.add(reg)
                if old_id:
                    id_map_reg[old_id] = reg.id
            log.append(f"{len(registros)} registros RAAS restaurados")

            if tem_grupos:
                log.append(f"{len(grupos)} grupos restaurados")
            if tem_eventos:
                unidade_do_evento = {old_id: unidade_da_linha(o) for old_id, _, o in eventos}
                for modelo, campo, vinculos, mapa in (
                    (EventoPaciente, "patient_id", ev_pacientes, id_map_pat),
                    (EventoRegistro, "registro_id", ev_registros, id_map_reg),
                ):
                    for _, v, _ in vinculos:
                        alvo = mapa.get(getattr(v, campo))
                        # Fica de fora o que aponta para outra unidade ou já não existe.
                        if v.event_id in id_map_evento and alvo:
                            db.add(modelo(
                                id=str(uuid_lib.uuid4()), event_id=id_map_evento[v.event_id],
                                unidade_id=unidade_do_evento[v.event_id], **{campo: alvo}))
                log.append(f"{len(eventos)} eventos restaurados")
            else:
                # Os eventos ficaram, mas pacientes e registros têm ids novos:
                # religa as listas para não ficarem vazias.
                mantidos = db.query(Evento).all()
                for modelo, campo, mapa in ((EventoPaciente, "patient_id", id_map_pat),
                                            (EventoRegistro, "registro_id", id_map_reg)):
                    for v in BackupService._vinculos_de_eventos(db, modelo, mantidos):
                        setattr(v, campo, mapa.get(getattr(v, campo), getattr(v, campo)))
            if not (tem_grupos and tem_eventos):
                log.append("Backup antigo, sem grupos e eventos: os que já estavam no sistema foram mantidos")

            if not unidade and por_linha:
                contagem = {}
                for _, _, origem_linha in pacientes:
                    destino_linha = unidade_da_linha(origem_linha)
                    contagem[destino_linha] = contagem.get(destino_linha, 0) + 1
                for uid, n in contagem.items():
                    u = UnidadeService.obter_por_id(db, uid)
                    log.append(f"  {u.nome if u else 'sem unidade'}: {n} paciente(s)")

            db.commit()
        except Exception:
            db.rollback()
            raise

        return {"log": log, "success": True}
