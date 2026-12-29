"""
Importação, exportação, backup e restauração separados por unidade (CAPS).

Quem administra a visão "Todas as unidades" exporta a produção de cada CAPS.
Os arquivos têm de pertencer a uma unidade só: o RAAS de um CAPS nunca leva a
produção de outro, um arquivo importado entra na unidade do CNES dele e o
backup devolve cada linha para a unidade de onde saiu.
"""
import io
import json
import zipfile

import pytest

from backup.backup_service import BackupInvalidoError, BackupService
from evento.evento_model import Evento, EventoPaciente, EventoRegistro
from exportacao.exportacao_service import ExportacaoService
from grupo.grupo_model import Grupo
from importacao.importacao_service import ImportacaoService
from paciente.paciente_model import Paciente
from procedimento.procedimento_model import Procedimento
from profissional.profissional_model import Profissional
from registro.registro_model import Registro
from sistema.escopo import como_unidade, sem_escopo
from unidade.unidade_model import Unidade

MES = "2026-11"


def _povoar(db, unidade, nome, cns_pac, cns_prof, proc):
    with como_unidade(unidade.id):
        pac = Paciente(name=nome, cns=cns_pac, birth_date="1990-01-01", gender="M")
        prof = Profissional(name=f"PROF {nome}", cns=cns_prof, cbo="225133")
        db.add_all([pac, prof])
        db.commit()
        db.add(Registro(service_month=MES, service_date=f"{MES}-10", patient_id=pac.id,
                        professional_id=prof.id, procedure_id=proc.id, cbo_code="225133"))
        db.commit()


@pytest.fixture
def dois_caps(db_session):
    """CAPS I (CNES 1111111) e CAPS AD (CNES 2222222), cada um com um paciente."""
    caps_i = Unidade(nome="CAPS I Centro", modalidade="CAPS_I", cnes="1111111", uf_code="35")
    caps_ad = Unidade(nome="CAPS AD Norte", modalidade="CAPS_AD", cnes="2222222", uf_code="35")
    proc = Procedimento(code="03.01.08.020-8", name="ATENDIMENTO INDIVIDUAL")
    db_session.add_all([caps_i, caps_ad, proc])
    db_session.commit()
    _povoar(db_session, caps_i, "PACIENTE DO CAPS I", "700000000000001", "700000000000011", proc)
    _povoar(db_session, caps_ad, "PACIENTE DO CAPS AD", "700000000000002", "700000000000022", proc)
    return caps_i, caps_ad, proc


def _cnes_das_linhas(conteudo: str) -> set[str]:
    """CNES gravado nas linhas 15 e 16 (posições 11-17)."""
    return {linha[10:17] for linha in conteudo.splitlines() if linha[:2] in ("15", "16")}


def _arquivo_raas_da_unidade(db, unidade) -> str:
    with como_unidade(unidade.id):
        conteudo, _, _ = ExportacaoService.exportar_raas(db, MES, "CAPSI1")
    return conteudo


# ── Exportação ──────────────────────────────────────────────────────────────

def test_exportacao_geral_gera_um_arquivo_por_unidade(db_session, dois_caps):
    caps_i, caps_ad, _ = dois_caps
    conteudo, nome, resumo = ExportacaoService.exportar_por_unidade(
        db_session, MES, lambda d, m: ExportacaoService.exportar_raas(d, m, "CAPSI1"))

    assert nome == "RAAS_202611_por_unidade.zip"
    arquivos = zipfile.ZipFile(io.BytesIO(conteudo))
    raas = {n: arquivos.read(n).decode("utf-8") for n in arquivos.namelist() if n.endswith("AACAPSI1")}
    assert set(raas) == {"1111111 - CAPS I Centro/AACAPSI1", "2222222 - CAPS AD Norte/AACAPSI1"}

    # Cada arquivo só tem a produção e o CNES da própria unidade.
    do_i, do_ad = raas["1111111 - CAPS I Centro/AACAPSI1"], raas["2222222 - CAPS AD Norte/AACAPSI1"]
    assert _cnes_das_linhas(do_i) == {"1111111"} and "PACIENTE DO CAPS I" in do_i
    assert "PACIENTE DO CAPS AD" not in do_i
    assert _cnes_das_linhas(do_ad) == {"2222222"} and "PACIENTE DO CAPS AD" in do_ad
    assert sorted(u["cnes"] for u in resumo["unidades"]) == ["1111111", "2222222"]
    assert "LEIA-ME.txt" in arquivos.namelist()


def test_exportacao_geral_avisa_registros_sem_unidade(db_session, dois_caps):
    _, _, proc = dois_caps
    with sem_escopo():
        db_session.add(Registro(service_month=MES, service_date=f"{MES}-11", patient_id="x",
                                procedure_id=proc.id, unidade_id=None))
        db_session.commit()
    conteudo, _, resumo = ExportacaoService.exportar_por_unidade(
        db_session, MES, ExportacaoService.exportar_csv)
    assert resumo["registros_sem_unidade"] == 1
    leia_me = zipfile.ZipFile(io.BytesIO(conteudo)).read("LEIA-ME.txt").decode("utf-8")
    assert "1 registro(s)" in leia_me and "sem unidade" in leia_me


def test_exportacao_pela_api_na_visao_geral_baixa_zip(dois_caps, auth_client):
    resp = auth_client.get(f"/api/exportacao/raas?month={MES}&suffix=CAPSI1")
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == "application/zip"
    assert len([n for n in zipfile.ZipFile(io.BytesIO(resp.content)).namelist() if n.endswith("AACAPSI1")]) == 2

    csv = auth_client.get(f"/api/exportacao/csv?month={MES}")
    assert csv.headers["content-type"] == "application/zip"


def test_exportacao_pela_api_com_unidade_selecionada_baixa_so_ela(dois_caps, auth_client):
    caps_i, _, _ = dois_caps
    assert auth_client.post(f"/api/unidades/ativa/{caps_i.id}").status_code == 200
    resp = auth_client.get(f"/api/exportacao/raas?month={MES}&suffix=CAPSI1")
    assert resp.headers["content-type"].startswith("text/plain")
    assert _cnes_das_linhas(resp.text) == {"1111111"}
    assert "PACIENTE DO CAPS AD" not in resp.text


# ── Importação ──────────────────────────────────────────────────────────────

def _destino(db, conteudo):
    unidade, erro = ImportacaoService.destino_do_arquivo(db, ImportacaoService.parse_file(conteudo, db))
    return (unidade.nome if unidade else None), erro


def test_importacao_geral_vai_para_a_unidade_do_cnes(db_session, dois_caps):
    caps_i, caps_ad, _ = dois_caps
    assert _destino(db_session, _arquivo_raas_da_unidade(db_session, caps_ad)) == ("CAPS AD Norte", None)
    assert _destino(db_session, _arquivo_raas_da_unidade(db_session, caps_i)) == ("CAPS I Centro", None)


def test_importacao_recusa_arquivo_de_outro_caps_na_unidade_selecionada(db_session, dois_caps):
    caps_i, caps_ad, _ = dois_caps
    do_ad = _arquivo_raas_da_unidade(db_session, caps_ad)
    with como_unidade(caps_i.id):
        unidade, erro = _destino(db_session, do_ad)
    assert unidade is None
    assert "2222222" in erro and "CAPS AD Norte" in erro


def _trocar_cnes(conteudo: str, cnes: str) -> str:
    """Grava outro CNES nas posições 11-17 das linhas 15 e 16."""
    return "\r\n".join(
        linha[:10] + cnes + linha[17:] if linha[:2] in ("15", "16") else linha
        for linha in conteudo.splitlines())


def test_importacao_recusa_cnes_desconhecido_na_visao_geral(db_session, dois_caps):
    caps_i, _, _ = dois_caps
    conteudo = _trocar_cnes(_arquivo_raas_da_unidade(db_session, caps_i), "9999999")
    unidade, erro = _destino(db_session, conteudo)
    assert unidade is None and "9999999" in erro and "nenhuma unidade" in erro


def test_importacao_recusa_arquivo_com_dois_cnes(db_session, dois_caps):
    caps_i, caps_ad, _ = dois_caps
    misturado = _arquivo_raas_da_unidade(db_session, caps_i) + _arquivo_raas_da_unidade(db_session, caps_ad)
    unidade, erro = _destino(db_session, misturado)
    assert unidade is None and "mais de um CNES" in erro


def test_unidade_com_cnes_padrao_aceita_o_arquivo(db_session, dois_caps):
    """Instalação que ainda não preencheu o CNES da unidade (0000000)."""
    caps_i, caps_ad, _ = dois_caps
    nova = Unidade(nome="CAPS Sem CNES", modalidade="CAPS_II", cnes="0000000")
    db_session.add(nova)
    db_session.commit()
    with como_unidade(nova.id):
        assert _destino(db_session, _arquivo_raas_da_unidade(db_session, caps_ad)) == ("CAPS Sem CNES", None)


def test_importacao_geral_grava_na_unidade_sem_mexer_na_outra(db_session, dois_caps):
    """O mesmo CNS de paciente existe no CAPS AD; o arquivo do CAPS I não pode
    atualizar o paciente de lá — cria (ou atualiza) o do CAPS I."""
    caps_i, caps_ad, _ = dois_caps
    arquivo = _arquivo_raas_da_unidade(db_session, caps_i)
    with sem_escopo():
        db_session.query(Registro).filter(Registro.unidade_id == caps_i.id).delete()
        db_session.query(Paciente).filter(Paciente.unidade_id == caps_i.id).delete()
        # Paciente com o mesmo CNS, mas do outro CAPS.
        db_session.add(Paciente(name="HOMONIMO NO AD", cns="700000000000001", unidade_id=caps_ad.id))
        db_session.commit()

    resultado = ImportacaoService.do_import_arquivos(db_session, [("AACAPSI1", arquivo)])

    assert resultado["arquivos"][0]["unidade_destino"]["cnes"] == "1111111"
    assert resultado["stats_geral"]["pacientes_novos"] == 1
    with sem_escopo():
        do_i = db_session.query(Paciente).filter(Paciente.unidade_id == caps_i.id).all()
        homonimo = db_session.query(Paciente).filter(Paciente.name == "HOMONIMO NO AD").one()
        regs_i = db_session.query(Registro).filter(Registro.unidade_id == caps_i.id).count()
    assert [p.name for p in do_i] == ["PACIENTE DO CAPS I"]
    assert homonimo.unidade_id == caps_ad.id  # intocado
    assert regs_i == 1


def test_importacao_nao_grava_arquivo_recusado(db_session, dois_caps):
    caps_i, caps_ad, _ = dois_caps
    do_ad = _arquivo_raas_da_unidade(db_session, caps_ad)
    with sem_escopo():
        antes = db_session.query(Registro).count()
    with como_unidade(caps_i.id):
        resultado = ImportacaoService.do_import_arquivos(db_session, [("AACAPSAD", do_ad)])
    assert resultado["arquivos"][0]["erro_unidade"]
    assert resultado["stats_geral"]["registros_novos"] == 0
    with sem_escopo():
        assert db_session.query(Registro).count() == antes


# ── Backup e restauração ────────────────────────────────────────────────────

def _por_unidade(db):
    with sem_escopo():
        return sorted((p.name, p.unidade_id) for p in db.query(Paciente).all())


def test_backup_geral_restaurado_devolve_cada_linha_a_sua_unidade(db_session, dois_caps):
    caps_i, caps_ad, _ = dois_caps
    backup = BackupService.criar_backup(db_session)
    assert {u["cnes"] for u in backup["unidades"]} == {"1111111", "2222222"}

    BackupService.restaurar_backup(db_session, backup)

    assert _por_unidade(db_session) == sorted([
        ("PACIENTE DO CAPS I", caps_i.id), ("PACIENTE DO CAPS AD", caps_ad.id)])
    with sem_escopo():
        assert sorted(r.unidade_id for r in db_session.query(Registro).all()) == sorted([caps_i.id, caps_ad.id])


def test_backup_geral_restaurado_num_caps_traz_so_as_linhas_dele(db_session, dois_caps):
    caps_i, caps_ad, _ = dois_caps
    backup = BackupService.criar_backup(db_session)
    with sem_escopo():
        db_session.query(Paciente).filter(Paciente.unidade_id == caps_ad.id).update({"name": "AD EDITADO"})
        db_session.commit()

    with como_unidade(caps_i.id):
        BackupService.restaurar_backup(db_session, backup)

    # O CAPS AD não foi tocado (nem voltou ao estado do backup).
    assert _por_unidade(db_session) == sorted([("PACIENTE DO CAPS I", caps_i.id), ("AD EDITADO", caps_ad.id)])


def test_backup_de_outro_servidor_e_reconhecido_pelo_cnes(db_session, dois_caps):
    """Noutro servidor os ids das unidades são outros; o CNES as identifica."""
    caps_i, caps_ad, _ = dois_caps
    backup = BackupService.criar_backup(db_session)
    trocar = {caps_i.id: "id-de-outro-servidor-1", caps_ad.id: "id-de-outro-servidor-2"}
    for u in backup["unidades"]:
        u["id"] = trocar[u["id"]]
    for secao in ("patients", "professionals", "records"):
        for linha in backup[secao]:
            linha["unidade_id"] = trocar[linha["unidade_id"]]

    BackupService.restaurar_backup(db_session, backup)
    assert _por_unidade(db_session) == sorted([
        ("PACIENTE DO CAPS I", caps_i.id), ("PACIENTE DO CAPS AD", caps_ad.id)])


def test_backup_com_unidade_nao_cadastrada_e_recusado(db_session, dois_caps):
    backup = BackupService.criar_backup(db_session)
    backup["unidades"].append({"id": "u-x", "nome": "CAPS Inexistente", "cnes": "5555555"})
    backup["patients"][0]["unidade_id"] = "u-x"
    with pytest.raises(BackupInvalidoError, match="CAPS Inexistente"):
        BackupService.restaurar_backup(db_session, backup)
    with sem_escopo():
        assert db_session.query(Paciente).count() == 2  # nada foi apagado


def test_backup_geral_sem_dados_da_unidade_e_recusado_nela(db_session, dois_caps):
    caps_i, _, _ = dois_caps
    vazia = Unidade(nome="CAPS Vazio", modalidade="CAPS_II", cnes="3333333")
    db_session.add(vazia)
    db_session.commit()
    backup = BackupService.criar_backup(db_session)
    with como_unidade(vazia.id):
        with pytest.raises(BackupInvalidoError, match="não tem dados da unidade"):
            BackupService.restaurar_backup(db_session, backup)


def test_tela_de_exportacao_avisa_o_zip_na_visao_geral(dois_caps, auth_client):
    caps_i, _, _ = dois_caps
    html = auth_client.get(f"/exportacao?month={MES}").text
    assert "um arquivo para cada CAPS" in html and "CAPS AD Norte" in html
    assert "(.zip, um por unidade)" in html

    assert auth_client.post(f"/api/unidades/ativa/{caps_i.id}").status_code == 200
    html = auth_client.get(f"/exportacao?month={MES}").text
    assert "um arquivo para cada CAPS" not in html
    assert "Baixar RAAS (.txt)" in html


# ── Faturamento: todos os CAPS de uma vez (só o acesso de todas as unidades) ──

def _cliente_com_perfil(auth_client, db_session, perfil, unidade_id):
    from fastapi.testclient import TestClient
    from main import app
    from usuario.usuario_service import UsuarioService

    criado = auth_client.post("/api/usuarios/", json={
        "username": f"fat_{perfil}", "name": f"Usuario {perfil}", "role": perfil,
        "password": "senha123", "unidade_id": unidade_id,
    })
    assert criado.status_code == 200, criado.text
    usuario = UsuarioService.obter_por_username(db_session, f"fat_{perfil}")
    usuario.must_change_password = False
    db_session.commit()
    cliente = TestClient(app)
    cliente.__enter__()
    cliente.post("/login", data={"username": f"fat_{perfil}", "password": "senha123"})
    return cliente


def test_faturamento_baixa_todos_os_caps_mesmo_com_um_selecionado(dois_caps, auth_client):
    caps_i, _, _ = dois_caps
    assert auth_client.post(f"/api/unidades/ativa/{caps_i.id}").status_code == 200

    resp = auth_client.get(f"/api/exportacao/faturamento?month={MES}&suffix=CAPSI1")
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == "application/zip"
    nomes = zipfile.ZipFile(io.BytesIO(resp.content)).namelist()
    assert {"1111111 - CAPS I Centro/AACAPSI1", "2222222 - CAPS AD Norte/AACAPSI1"} <= set(nomes)


def test_faturamento_lista_unidade_sem_producao_no_leia_me(db_session, dois_caps, auth_client):
    db_session.add(Unidade(nome="CAPS Parado", modalidade="CAPS_II", cnes="4444444"))
    db_session.commit()
    resp = auth_client.get(f"/api/exportacao/faturamento?month={MES}")
    leia_me = zipfile.ZipFile(io.BytesIO(resp.content)).read("LEIA-ME.txt").decode("utf-8")
    assert "Sem produção" in leia_me and "4444444 - CAPS Parado" in leia_me


def test_tela_de_faturamento_mostra_a_producao_de_cada_caps(dois_caps, auth_client):
    html = auth_client.get(f"/faturamento?month={MES}").text
    assert "Faturamento — todas as unidades" in html
    assert "CAPS I Centro" in html and "CAPS AD Norte" in html
    assert "2 / 2" in html  # CAPS com produção
    assert 'href="/faturamento"' in auth_client.get("/").text  # item de menu


@pytest.mark.parametrize("perfil", ["operador", "coordenador"])
def test_faturamento_e_bloqueado_para_quem_e_de_um_caps(db_session, dois_caps, auth_client, perfil):
    caps_i, _, _ = dois_caps
    cliente = _cliente_com_perfil(auth_client, db_session, perfil, caps_i.id)
    try:
        assert cliente.get(f"/api/exportacao/faturamento?month={MES}").status_code == 403
        tela = cliente.get(f"/faturamento?month={MES}", follow_redirects=False)
        assert tela.status_code == 302 and tela.headers["location"] == "/"
        assert 'href="/faturamento"' not in cliente.get("/").text
    finally:
        cliente.__exit__(None, None, None)


def test_gestor_tambem_acessa_o_faturamento(db_session, dois_caps, auth_client):
    cliente = _cliente_com_perfil(auth_client, db_session, "gestor", None)
    try:
        assert cliente.get(f"/api/exportacao/faturamento?month={MES}").status_code == 200
        assert cliente.get(f"/faturamento?month={MES}").status_code == 200
    finally:
        cliente.__exit__(None, None, None)


# ── Grupos e eventos no backup ──────────────────────────────────────────────

@pytest.fixture
def com_grupos_e_eventos(db_session, dois_caps):
    """Cada CAPS com dois grupos no mesmo horário (o atendimento está no segundo)
    e um evento com o paciente e o atendimento dele."""
    for sigla, unidade in zip(("I", "AD"), dois_caps[:2]):
        with como_unidade(unidade.id):
            pac, reg = db_session.query(Paciente).one(), db_session.query(Registro).one()
            grupos = [Grupo(service_month=MES, description=n and f"{n} {sigla}", group_date=f"{MES}-10",
                            group_time="09:00", people_count=8, created_seq=i)
                      for i, n in enumerate(("ZUMBA", ""), start=1)]
            evento = Evento(name=f"FESTA {sigla}", event_date=f"{MES}-10", service_month=MES, notes="obs")
            db_session.add_all([*grupos, evento])
            db_session.flush()
            reg.group_id = grupos[1].id
            db_session.add_all([EventoPaciente(event_id=evento.id, patient_id=pac.id),
                                EventoRegistro(event_id=evento.id, registro_id=reg.id)])
            db_session.commit()
    return dois_caps


def _retrato(db, unidade):
    """Grupos e eventos da unidade, pelos nomes (os ids mudam ao restaurar)."""
    db.expire_all()
    with sem_escopo():
        pacs = {p.id: p.name for p in db.query(Paciente).all()}
        regs = {r.id: r for r in db.query(Registro).all()}
        grupos = {g.id: g for g in db.query(Grupo).filter(Grupo.unidade_id == unidade.id)}
        return {
            "grupos": sorted((g.description, g.group_date, g.group_time, g.people_count, g.created_seq)
                             for g in grupos.values()),
            "no_grupo": sorted((pacs[r.patient_id], grupos[r.group_id].description)
                               for r in regs.values() if r.group_id in grupos),
            "eventos": sorted(
                (e.name, e.event_date, e.notes,
                 [pacs[v.patient_id] for v in db.query(EventoPaciente).filter_by(event_id=e.id)],
                 [pacs[regs[v.registro_id].patient_id] for v in db.query(EventoRegistro).filter_by(event_id=e.id)])
                for e in db.query(Evento).filter(Evento.unidade_id == unidade.id)),
        }


def _limpar(db, *modelos):
    with sem_escopo():
        for modelo in modelos:
            db.query(modelo).delete()
        db.commit()


def _pelo_arquivo(backup):
    """O backup como ele volta do disco."""
    return json.loads(json.dumps(backup, default=str))


def test_backup_devolve_grupos_e_eventos_com_as_ligacoes(db_session, com_grupos_e_eventos):
    caps_i, caps_ad, _ = com_grupos_e_eventos
    antes = [_retrato(db_session, u) for u in (caps_i, caps_ad)]
    assert antes[0]["no_grupo"] and antes[0]["eventos"][0][3] == antes[0]["eventos"][0][4] == ["PACIENTE DO CAPS I"]
    backup = _pelo_arquivo(BackupService.criar_backup(db_session))

    # Por cima do que existe, sem duplicar...
    BackupService.restaurar_backup(db_session, backup)
    assert [_retrato(db_session, u) for u in (caps_i, caps_ad)] == antes
    # ...e num banco sem nada (outro servidor, com as mesmas unidades).
    _limpar(db_session, Grupo, Evento, EventoPaciente, EventoRegistro, Registro, Paciente)
    BackupService.restaurar_backup(db_session, backup)
    assert [_retrato(db_session, u) for u in (caps_i, caps_ad)] == antes
    with sem_escopo():
        assert db_session.query(EventoPaciente).count() == db_session.query(EventoRegistro).count() == 2


def test_restaurar_num_caps_nao_mexe_nos_grupos_e_eventos_do_outro(db_session, com_grupos_e_eventos):
    caps_i, caps_ad, _ = com_grupos_e_eventos
    antes_i = _retrato(db_session, caps_i)
    geral = _pelo_arquivo(BackupService.criar_backup(db_session))
    with como_unidade(caps_i.id):
        so_dele = _pelo_arquivo(BackupService.criar_backup(db_session))
    assert [e["name"] for e in so_dele["events"]] == ["FESTA I"]
    assert len(so_dele["groups"]) == 2 and len(so_dele["event_patients"]) == 1
    with sem_escopo():
        db_session.query(Evento).filter(Evento.unidade_id == caps_ad.id).update({"name": "AD EDITADO"})
        db_session.query(Grupo).filter(Grupo.unidade_id == caps_i.id).update({"people_count": 3})
        db_session.commit()
    antes_ad = _retrato(db_session, caps_ad)

    for backup in (geral, so_dele):
        with como_unidade(caps_i.id):
            BackupService.restaurar_backup(db_session, backup)
        assert _retrato(db_session, caps_i) == antes_i
        assert _retrato(db_session, caps_ad) == antes_ad


def test_backup_antigo_mantem_grupos_e_eventos(db_session, com_grupos_e_eventos):
    caps_i, _, _ = com_grupos_e_eventos
    antes = _retrato(db_session, caps_i)
    backup = _pelo_arquivo(BackupService.criar_backup(db_session))
    for secao in ("groups", "events", "event_patients", "event_records"):
        del backup[secao]
    resultado = BackupService.restaurar_backup(db_session, backup)
    assert any("Backup antigo" in linha for linha in resultado["log"])
    assert _retrato(db_session, caps_i) == antes  # inclusive as listas dos eventos


def test_grupo_invalido_no_backup_nao_altera_nada(db_session, com_grupos_e_eventos):
    caps_i, _, _ = com_grupos_e_eventos
    antes = _retrato(db_session, caps_i)
    backup = _pelo_arquivo(BackupService.criar_backup(db_session))
    backup["groups"][0]["group_time"] = "99:99"
    with pytest.raises(BackupInvalidoError, match=r"groups\[1\]"):
        BackupService.restaurar_backup(db_session, backup)
    assert _retrato(db_session, caps_i) == antes
