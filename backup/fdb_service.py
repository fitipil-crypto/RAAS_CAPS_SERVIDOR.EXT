"""
Restauração a partir do banco do RAAS do DATASUS (BDRAAS.FDB).

O RAAS desktop do Ministério guarda tudo num banco Firebird. Este serviço lê
esse arquivo (com ``backup.fdb_reader``, sem precisar de Firebird instalado) e
SOMA o conteúdo na unidade ativa — nunca apaga nada. O que já existe na unidade
não é cadastrado de novo:

- paciente: mesmo CNS, ou mesmo CPF, ou (sem documento) mesmo nome + nascimento;
- profissional: mesmo CNS ou mesmo CPF;
- procedimento: mesmo código SIGTAP (o catálogo é compartilhado pelas unidades);
- atendimento: mesmo paciente + procedimento + data + profissional. Repetições
  legítimas dentro do próprio arquivo são mantidas: uma linha só é descartada
  se a unidade já tiver tantos lançamentos iguais quanto o arquivo.

Tabelas do BDRAAS.FDB usadas:

- TB_PACIENTE ............ cadastro do paciente
- TB_PROFISSIONAL ........ nome, CPF e CNS do profissional
- TB_ATENDIMENTO ......... a APAC/RAAS do paciente na competência (CID,
                           origem, data inicial, autorização, CNES)
- TB_ATENDIMENTO_ACOES ... cada procedimento realizado (liga ao atendimento
                           por SQ_ATENDIMENTO_ACOES = SQ_ATENDIMENTO)

Tudo acontece numa transação só: se qualquer linha falhar, nada é gravado.
"""
from __future__ import annotations

import re
import unicodedata
import uuid as uuid_lib
from collections import Counter, defaultdict
from datetime import date, datetime

from pydantic import ValidationError
from sqlalchemy.orm import Session

from backup.fdb_reader import FdbInvalidoError, FdbReader
from paciente.paciente_model import Paciente
from paciente.paciente_schema import BRAZILIAN_STATES, PacienteBase
from procedimento.procedimento_model import Procedimento
from profissional.profissional_model import Profissional
from registro.registro_model import Registro
from sistema.reference_data import (
    CBO_NAMES, fmt_sigtap, get_municipio, get_sigtap_name, only_digits,
    tipo_atendimento_do_procedimento,
)

_TABELAS_OBRIGATORIAS = ("TB_PACIENTE", "TB_PROFISSIONAL", "TB_ATENDIMENTO", "TB_ATENDIMENTO_ACOES")
_MAX_LOG = 200


class FdbImportacaoError(ValueError):
    """Arquivo ou situação que impede a importação; nada foi gravado."""


# ── limpeza de valores ──────────────────────────────────────────────────────

def _txt(v) -> str:
    return "" if v is None else str(v).strip()


def _doc(v, tamanho: int) -> str:
    """Documento só com dígitos; vazio quando zerado ou com tamanho errado."""
    d = only_digits(_txt(v))
    if len(d) != tamanho or set(d) == {"0"}:
        return ""
    return d


def _codigo(v, tamanho: int) -> str:
    """Código numérico com zeros à esquerda ('1' → '01'); vazio se zerado."""
    d = only_digits(_txt(v))
    if not d or set(d) == {"0"}:
        return ""
    return d.zfill(tamanho)[-tamanho:]


def _data(v) -> str:
    if isinstance(v, datetime):
        v = v.date()
    if isinstance(v, date) and v.year > 1900:  # 1899-12-30 é o "vazio" do Delphi
        return v.isoformat()
    return ""


def _telefone(v) -> str:
    d = only_digits(_txt(v))
    return d if 8 <= len(d) <= 11 and set(d) != {"0"} else ""


def _cep(v) -> str:
    d = only_digits(_txt(v))
    return d if len(d) == 8 and set(d) != {"0"} else ""


def _sn(v, padrao="N") -> str:
    s = _txt(v).upper()
    return s if s in ("S", "N") else padrao


def _municipio(v) -> str:
    """Código IBGE. O RAAS às vezes grava '035414' no lugar de '354140'."""
    d = only_digits(_txt(v))
    if not d or set(d) == {"0"}:
        return ""
    if get_municipio(d)[0]:
        return d
    if d.startswith("0") and get_municipio(d[1:] + "0")[0]:
        return d[1:] + "0"
    return d


def _chave_nome(nome: str, nascimento: str) -> str:
    sem_acento = unicodedata.normalize("NFKD", nome or "").encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", sem_acento).strip().upper() + "|" + (nascimento or "")


def _competencia(v) -> str:
    d = only_digits(_txt(v))
    return f"{d[:4]}-{d[4:6]}" if len(d) == 6 else ""


# ── leitura do arquivo ──────────────────────────────────────────────────────

def _ler(conteudo: bytes) -> dict[str, list[dict]]:
    try:
        leitor = FdbReader(conteudo)
    except FdbInvalidoError as e:
        raise FdbImportacaoError(str(e)) from e
    except Exception as e:  # arquivo corrompido de um jeito não previsto
        raise FdbImportacaoError(f"não foi possível ler o arquivo .FDB ({e.__class__.__name__})") from e
    faltando = [t for t in _TABELAS_OBRIGATORIAS if t not in leitor.tabelas()]
    if faltando:
        raise FdbImportacaoError(
            "o arquivo não parece o banco do RAAS do DATASUS (BDRAAS.FDB): faltam as tabelas "
            + ", ".join(faltando)
        )
    try:
        dados = {t: leitor.ler_tabela(t) for t in _TABELAS_OBRIGATORIAS}
        dados["TB_GESTOR"] = leitor.ler_tabela("TB_GESTOR") if "TB_GESTOR" in leitor.tabelas() else []
    except Exception as e:
        raise FdbImportacaoError(f"não foi possível ler os dados do .FDB ({e.__class__.__name__})") from e
    return dados


def _montar(dados: dict[str, list[dict]]) -> dict:
    """Converte as tabelas do RAAS no formato do sistema (sem tocar no banco)."""
    acoes = dados["TB_ATENDIMENTO_ACOES"]
    atendimentos = {a.get("SQ_ATENDIMENTO"): a for a in dados["TB_ATENDIMENTO"]}

    # O atendimento (APAC) mais recente de cada paciente traz os dados clínicos.
    ultimo_atend: dict = {}
    for a in dados["TB_ATENDIMENTO"]:
        sq = a.get("SQ_PACIENTE")
        chave = (_txt(a.get("NU_CMPT_MOVIMENTO")), _data(a.get("DT_INICIAL")), a.get("SQ_ATENDIMENTO") or 0)
        if sq not in ultimo_atend or chave > ultimo_atend[sq][0]:
            ultimo_atend[sq] = (chave, a)

    pacientes = []
    avisos: list[str] = []
    for p in dados["TB_PACIENTE"]:
        nome = _txt(p.get("NO_PACIENTE"))
        if not nome:
            continue
        a = ultimo_atend.get(p.get("SQ_PACIENTE"), (None, {}))[1]
        droga = _txt(a.get("TP_DROGA")).upper()
        uf = _txt(p.get("SG_UF")).upper()
        campos = {
            "name": nome[:200],
            "prontuario": only_digits(_txt(p.get("NU_PRONTUARIO")) or _txt(a.get("NU_PRONTUARIO"))) or None,
            "cns": _doc(p.get("NU_CNS"), 15) or None,
            "cpf": _doc(p.get("NU_CPF"), 11) or None,
            "birth_date": _data(p.get("DT_NASCIMENTO")) or None,
            "nationality": _codigo(p.get("CO_NACIONALIDADE"), 3) or "010",
            "gender": _txt(p.get("TP_SEXO")).upper()[:1] or None,
            "race": _codigo(p.get("CO_RACA_COR"), 2) or None,
            "ethnicity": _codigo(p.get("CO_ETNIA"), 4) or None,
            "street_code": _codigo(p.get("CO_TIPO_LOGRADOURO"), 3) or None,
            "mother_name": _txt(p.get("NO_PACIENTE_MAE"))[:200] or None,
            "guardian_name": _txt(p.get("NO_PACIENTE_RESPONSAVEL"))[:200] or None,
            "phone": _telefone(p.get("NU_TELEFONE")) or None,
            "cell_phone": _telefone(p.get("NU_CELULAR")) or None,
            "email": _txt(p.get("DS_EMAIL"))[:100] or None,
            "cep": _cep(p.get("CO_CEP")) or None,
            "address": _txt(p.get("DS_LOGRADOURO"))[:200] or None,
            "street_number": _txt(p.get("NU_LOGRADOURO"))[:10] or None,
            "address_complement": _txt(p.get("DS_COMPLEMENTO"))[:50] or None,
            "neighborhood": _txt(p.get("DS_BAIRRO"))[:100] or None,
            "state": uf if uf in BRAZILIAN_STATES else None,
            "municipality_code": _municipio(p.get("CO_MUNICIPIO")) or None,
            "street_situation": _sn(p.get("ST_SITUACAO_RUA")),
        }
        if a:
            campos.update({
                "admission_date": _data(a.get("DT_INICIAL")) or None,
                "user_origin": _codigo(a.get("CO_PACIENTE_ORIGEM"), 2) or "01",
                "user_destination": _codigo(a.get("CO_PACIENTE_DESTINO"), 2) or "00",
                "carate": _codigo(a.get("CO_CARATER_ATENDIMENTO"), 2) or None,
                "mot_saida": _codigo(a.get("CO_ENCERRAMENTO"), 2) or None,
                "conclusion_date": _data(a.get("DT_ENCERRAMENTO")) or None,
                "cid_main": _txt(a.get("CO_CID_PRINCIPAL")).replace(".", "").upper() or None,
                "cid_causes": _txt(a.get("CO_CID_CAUSAS")).replace(".", "").upper() or None,
                "esf_coverage": _sn(a.get("ST_COB_EST_SAUDE_FAMILIA")),
                "cnes_usf": _doc(a.get("CO_CNES_ESF"), 7) or None,
                "drug_user": _sn(a.get("ST_PACIENTE_USUARIO_DROGA")),
                "alcohol_user": "A" in droga,
                "crack_user": "C" in droga,
                "other_drugs_user": "O" in droga,
                "authorization_number": only_digits(_txt(a.get("NU_AUTORIZACAO"))) or None,
            })
        try:
            pacientes.append({"sq": p.get("SQ_PACIENTE"), "campos": PacienteBase(**campos).model_dump()})
        except ValidationError as e:
            erro = e.errors()[0]
            avisos.append(f"Paciente {nome}: {'.'.join(map(str, erro['loc']))}: {erro['msg']} — não importado")

    # CBO de cada profissional = o mais usado nas ações dele.
    cbos_por_cns: dict[str, Counter] = defaultdict(Counter)
    for ac in acoes:
        cns = _doc(ac.get("NU_CNS_PROFISSIONAL"), 15)
        cbo = only_digits(_txt(ac.get("CO_CBO")))
        if cns and cbo:
            cbos_por_cns[cns][cbo] += 1

    profissionais = []
    vistos = set()
    for p in dados["TB_PROFISSIONAL"]:
        cns = _doc(p.get("NU_CNS"), 15)
        nome = _txt(p.get("NO_PROFISSIONAL"))
        if not nome and not cns:
            continue
        cbo = cbos_por_cns[cns].most_common(1)[0][0] if cbos_por_cns.get(cns) else ""
        profissionais.append({
            "name": (nome or "Nome do profissional")[:200],
            "cns": cns or None,
            "cpf": _doc(p.get("NU_CPF"), 11) or None,
            "cbo": cbo or None,
            "specialty": CBO_NAMES.get(cbo) or None,
        })
        if cns:
            vistos.add(cns)
    # Profissional que aparece nas ações mas não está em TB_PROFISSIONAL.
    for cns, cbos in cbos_por_cns.items():
        if cns not in vistos:
            cbo = cbos.most_common(1)[0][0]
            profissionais.append({
                "name": "Nome do profissional", "cns": cns, "cpf": None,
                "cbo": cbo, "specialty": CBO_NAMES.get(cbo) or None,
            })

    registros = []
    sem_atendimento = 0
    for ac in acoes:
        atend = atendimentos.get(ac.get("SQ_ATENDIMENTO_ACOES"))
        codigo = only_digits(_txt(ac.get("CO_PROCEDIMENTO"))).zfill(10)
        if not atend or set(codigo) == {"0"}:
            sem_atendimento += 1
            continue
        data_exec = _data(ac.get("DT_REALIZACAO"))
        competencia = (_competencia(ac.get("NU_CMPT_MOVIMENTO_ACOES"))
                       or _competencia(atend.get("NU_CMPT_MOVIMENTO"))
                       or data_exec[:7])
        if not data_exec and competencia:
            data_exec = competencia + "-01"
        if not data_exec:
            sem_atendimento += 1
            continue
        qtd = ac.get("NU_QUANTIDADE")
        registros.append({
            "sq_paciente": atend.get("SQ_PACIENTE"),
            "procedimento": codigo,
            "cns_profissional": _doc(ac.get("NU_CNS_PROFISSIONAL"), 15),
            "service_month": competencia,
            "service_date": data_exec,
            "cbo_code": only_digits(_txt(ac.get("CO_CBO"))) or None,
            "local_realizacao": "T" if _txt(ac.get("CO_LOCAL_REALIZACAO")).upper() == "T" else "C",
            "srv": _codigo(ac.get("CO_SERVICO"), 3) or "115",
            "cls": _codigo(ac.get("CO_CLASSIFICACAO"), 3) or "002",
            "authorization": only_digits(_txt(atend.get("NU_AUTORIZACAO"))) or None,
            "quantity": qtd if isinstance(qtd, int) and qtd > 0 else 1,
        })

    cnes = Counter(_doc(a.get("CO_CNES"), 7) for a in dados["TB_ATENDIMENTO"] if _doc(a.get("CO_CNES"), 7))
    competencias = sorted({r["service_month"] for r in registros if r["service_month"]})
    gestor = dados["TB_GESTOR"][0] if dados["TB_GESTOR"] else {}
    return {
        "pacientes": pacientes,
        "profissionais": profissionais,
        "procedimentos": sorted({r["procedimento"] for r in registros}),
        "registros": registros,
        "ignorados_sem_atendimento": sem_atendimento,
        "cnes": cnes.most_common(1)[0][0] if cnes else "",
        "sigla": _txt(gestor.get("CO_SIGLA")),
        "competencias": competencias,
        "avisos": avisos,
    }


# ── cruzamento com o que já existe na unidade ──────────────────────────────

class _Indice:
    """Índices do que já está cadastrado na unidade ativa."""

    def __init__(self, db: Session):
        self.pac_cns, self.pac_cpf, self.pac_nome = {}, {}, {}
        for p in db.query(Paciente).all():
            self.add_paciente(p.id, p.cns, p.cpf, p.name, p.birth_date)
        self.prof_cns, self.prof_cpf = {}, {}
        for p in db.query(Profissional).all():
            self.add_profissional(p.id, p.cns, p.cpf)
        self.proc = {}
        self.proc_nome = {}
        for p in db.query(Procedimento).all():
            raw = only_digits(p.code or "").zfill(10)
            self.proc.setdefault(raw, p.id)
            self.proc_nome.setdefault(raw, p.name)
        self.registros = Counter(
            (r.patient_id, r.procedure_id, r.service_date, r.professional_id or "")
            for r in db.query(Registro).all()
        )

    def add_paciente(self, pid, cns, cpf, nome, nasc):
        cns, cpf = _doc(cns, 15), _doc(cpf, 11)
        if cns:
            self.pac_cns.setdefault(cns, pid)
        if cpf:
            self.pac_cpf.setdefault(cpf, pid)
        if nome:
            self.pac_nome.setdefault(_chave_nome(nome, nasc), pid)

    def paciente(self, campos) -> str | None:
        cns, cpf = campos.get("cns"), campos.get("cpf")
        if cns and cns in self.pac_cns:
            return self.pac_cns[cns]
        if cpf and cpf in self.pac_cpf:
            return self.pac_cpf[cpf]
        if not cns and not cpf:
            return self.pac_nome.get(_chave_nome(campos["name"], campos.get("birth_date")))
        return None

    def add_profissional(self, pid, cns, cpf):
        cns, cpf = _doc(cns, 15), _doc(cpf, 11)
        if cns:
            self.prof_cns.setdefault(cns, pid)
        if cpf:
            self.prof_cpf.setdefault(cpf, pid)

    def profissional(self, campos) -> str | None:
        if campos.get("cns") and campos["cns"] in self.prof_cns:
            return self.prof_cns[campos["cns"]]
        if campos.get("cpf") and campos["cpf"] in self.prof_cpf:
            return self.prof_cpf[campos["cpf"]]
        return None


# ── API do serviço ──────────────────────────────────────────────────────────

class FdbImportService:

    @staticmethod
    def _unidade(db: Session):
        """Unidade que recebe os dados: a ativa, ou a única que existir."""
        from sistema.escopo import unidade_ativa
        from unidade.unidade_service import UnidadeService
        from unidade.unidade_model import Unidade

        uid = unidade_ativa()
        if uid:
            return db.query(Unidade).filter(Unidade.id == uid).first()
        unica = UnidadeService.unidade_padrao(db)
        if unica:
            return unica
        if UnidadeService.contar(db) == 0:
            return None  # instalação sem unidades: os dados ficam sem unidade, como o resto
        raise FdbImportacaoError(
            "o banco do RAAS é de um CAPS só: selecione na barra superior a unidade "
            "que vai receber os dados antes de importar"
        )

    @staticmethod
    def _aviso_cnes(unidade, cnes_arquivo: str) -> str:
        if unidade is None or not cnes_arquivo or not unidade.cnes or unidade.cnes == cnes_arquivo:
            return ""
        return (f"O arquivo é do CNES {cnes_arquivo}, mas a unidade selecionada "
                f"({unidade.nome}) tem CNES {unidade.cnes}.")

    @staticmethod
    def _planejar(db: Session, montado: dict) -> dict:
        """Decide o que é novo e o que já existe, sem gravar nada."""
        idx = _Indice(db)
        plano = {"pacientes": [], "profissionais": [], "procedimentos": [], "registros": []}
        ja = Counter()

        pac_por_sq: dict = {}
        for p in montado["pacientes"]:
            existente = idx.paciente(p["campos"])
            if existente:
                pac_por_sq[p["sq"]] = existente
                ja["pacientes"] += 1
                continue
            novo_id = str(uuid_lib.uuid4())
            c = p["campos"]
            idx.add_paciente(novo_id, c.get("cns"), c.get("cpf"), c["name"], c.get("birth_date"))
            pac_por_sq[p["sq"]] = novo_id
            plano["pacientes"].append({"id": novo_id, **c})

        for p in montado["profissionais"]:
            if idx.profissional(p):
                ja["profissionais"] += 1
                continue
            novo_id = str(uuid_lib.uuid4())
            idx.add_profissional(novo_id, p.get("cns"), p.get("cpf"))
            plano["profissionais"].append({"id": novo_id, **p})

        for codigo in montado["procedimentos"]:
            if codigo in idx.proc:
                ja["procedimentos"] += 1
                continue
            novo_id = str(uuid_lib.uuid4())
            nome = get_sigtap_name(codigo) or "Nome do procedimento"
            idx.proc[codigo] = novo_id
            idx.proc_nome[codigo] = nome
            plano["procedimentos"].append({"id": novo_id, "code": fmt_sigtap(codigo), "name": nome})

        sem_paciente = 0
        for r in montado["registros"]:
            pid = pac_por_sq.get(r["sq_paciente"])
            if not pid:
                sem_paciente += 1
                continue
            proc_id = idx.proc[r["procedimento"]]
            prof_id = idx.prof_cns.get(r["cns_profissional"], "") if r["cns_profissional"] else ""
            chave = (pid, proc_id, r["service_date"], prof_id)
            if idx.registros[chave] > 0:
                idx.registros[chave] -= 1
                ja["registros"] += 1
                continue
            plano["registros"].append({
                "patient_id": pid,
                "procedure_id": proc_id,
                "professional_id": prof_id or None,
                "service_type": tipo_atendimento_do_procedimento(idx.proc_nome.get(r["procedimento"], "")),
                **{k: r[k] for k in ("service_month", "service_date", "cbo_code", "local_realizacao",
                                     "srv", "cls", "authorization", "quantity")},
            })
        plano["ja_existentes"] = {k: ja[k] for k in ("pacientes", "profissionais", "procedimentos", "registros")}
        plano["ignorados"] = montado["ignorados_sem_atendimento"] + sem_paciente
        return plano

    @staticmethod
    def _resumo(montado, plano, unidade) -> dict:
        return {
            "arquivo": {
                "cnes": montado["cnes"],
                "sigla": montado["sigla"],
                "competencias": montado["competencias"],
                "pacientes": len(montado["pacientes"]),
                "profissionais": len(montado["profissionais"]),
                "procedimentos": len(montado["procedimentos"]),
                "registros": len(montado["registros"]),
            },
            "novos": {k: len(plano[k]) for k in ("pacientes", "profissionais", "procedimentos", "registros")},
            "ja_existentes": plano["ja_existentes"],
            "ignorados": plano["ignorados"],
            "unidade": {"id": unidade.id, "nome": unidade.nome, "cnes": unidade.cnes} if unidade else None,
            "aviso_cnes": FdbImportService._aviso_cnes(unidade, montado["cnes"]),
            "avisos": montado["avisos"][:50],
        }

    @staticmethod
    def _executar(db: Session, conteudo: bytes, gravar: bool, aceitar_cnes_diferente: bool = False) -> dict:
        from sistema.escopo import como_unidade

        montado = _montar(_ler(conteudo))
        unidade = FdbImportService._unidade(db)
        with como_unidade(unidade.id if unidade else None):
            plano = FdbImportService._planejar(db, montado)
            resumo = FdbImportService._resumo(montado, plano, unidade)
            if not gravar:
                return resumo
            if resumo["aviso_cnes"] and not aceitar_cnes_diferente:
                raise FdbImportacaoError(resumo["aviso_cnes"] + " Confirme para importar mesmo assim.")
            log = []
            try:
                for p in plano["pacientes"]:
                    db.add(Paciente(**p))
                    if len(log) < _MAX_LOG:
                        log.append(f"✅ Paciente: {p['name']}")
                for p in plano["profissionais"]:
                    db.add(Profissional(active=True, **p))
                    log.append(f"✅ Profissional: {p['name']}")
                for p in plano["procedimentos"]:
                    db.add(Procedimento(category="RAAS (Atenção Psicossocial)", active=True, **p))
                    log.append(f"✅ Procedimento: {p['code']} — {p['name']}")
                for r in plano["registros"]:
                    db.add(Registro(id=str(uuid_lib.uuid4()), **r))
                db.commit()
            except Exception:
                db.rollback()
                raise
        resumo["log"] = log
        resumo["success"] = True
        return resumo

    @staticmethod
    def analisar(db: Session, conteudo: bytes) -> dict:
        """Prévia: o que o arquivo tem, o que é novo e o que já existe. Não grava."""
        return FdbImportService._executar(db, conteudo, gravar=False)

    @staticmethod
    def importar(db: Session, conteudo: bytes, aceitar_cnes_diferente: bool = False) -> dict:
        """Soma na unidade ativa só o que ainda não existe, numa transação única."""
        return FdbImportService._executar(db, conteudo, gravar=True,
                                          aceitar_cnes_diferente=aceitar_cnes_diferente)
