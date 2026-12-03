"""
Restauração a partir do banco do RAAS do DATASUS (BDRAAS.FDB).

O BDRAAS.FDB real tem dado de paciente e não pode entrar no repositório. Os
testes montam aqui um .FDB sintético no mesmo formato (ODS 10 do Firebird 1.x),
com só o que o leitor usa: cabeçalho, TIP, RDB$FORMATS (com os descritores em
blob), RDB$RELATIONS, RDB$RELATION_FIELDS e as tabelas do RAAS.
"""
import struct
from datetime import date

import pytest

from backup.fdb_reader import FdbInvalidoError, FdbReader

PS = 4096
MAX_REC = (PS - 28) // 17
CNES = "7201206"

# ── gerador de .FDB sintético ───────────────────────────────────────────────
# (nome, dtype, tamanho): 1 CHAR, 3 VARCHAR, 8 SMALLINT, 9 INTEGER, 14 DATE
_ALINHA = {1: 1, 3: 2, 8: 2, 9: 4, 14: 4}


def _layout(colunas):
    n = len(colunas)
    off = ((n + 32) & ~31) >> 3
    descs = []
    for _nome, dtype, tam in colunas:
        if dtype == 0:
            descs.append((0, 0, 0, 0, 0, 0))
            continue
        a = _ALINHA[dtype]
        off = (off + a - 1) // a * a
        descs.append((dtype, 0, tam, 53 if dtype in (1, 3) else 0, 0, off))
        off += tam
    return descs, off


def _registro(colunas, valores: dict) -> bytes:
    descs, tamanho = _layout(colunas)
    buf = bytearray(tamanho)
    for i, ((nome, dtype, tam), (_t, _s, _l, _st, _f, off)) in enumerate(zip(colunas, descs)):
        if dtype == 0:
            continue
        v = valores.get(nome)
        if v is None:
            buf[i // 8] |= 1 << (i % 8)
            continue
        if dtype == 1:
            buf[off:off + tam] = str(v).encode("cp1252").ljust(tam)[:tam]
        elif dtype == 3:
            b = str(v).encode("cp1252")[:tam - 2]
            struct.pack_into("<H", buf, off, len(b))
            buf[off + 2:off + 2 + len(b)] = b
        elif dtype == 8:
            struct.pack_into("<h", buf, off, v)
        elif dtype == 9:
            struct.pack_into("<i", buf, off, v)
        elif dtype == 14:
            struct.pack_into("<i", buf, off, (v - date(1858, 11, 17)).days)
    return bytes(buf)


def _comprimir(d: bytes) -> bytes:
    out = bytearray()
    for i in range(0, len(d), 127):
        bloco = d[i:i + 127]
        out.append(len(bloco))
        out += bloco
    return bytes(out)


def _rhd(dados, transacao=1, flags=0, formato=1, b_page=0, b_line=0):
    return struct.pack("<iiHHB", transacao, b_page, b_line, flags, formato) + _comprimir(dados)


_COLS_RF = [("FIELD", 1, 31), ("REL", 1, 31)] + [("", 0, 0)] * 7 + [("ID", 8, 2)]
_COLS_REL = [("", 0, 0)] * 3 + [("ID", 8, 2)] + [("", 0, 0)] * 4 + [("NOME", 1, 31)]

TABELAS = {
    "TB_PACIENTE": (128, [
        ("SQ_PACIENTE", 9, 4), ("NO_PACIENTE", 3, 72), ("NU_CNS", 1, 15), ("NU_CPF", 1, 11),
        ("DT_NASCIMENTO", 14, 4), ("TP_SEXO", 1, 1), ("CO_RACA_COR", 1, 2),
        ("CO_NACIONALIDADE", 1, 3), ("CO_MUNICIPIO", 1, 6), ("SG_UF", 1, 2),
        ("NO_PACIENTE_MAE", 3, 72), ("CO_CEP", 1, 8), ("NU_CELULAR", 3, 22),
    ]),
    "TB_PROFISSIONAL": (129, [
        ("SQ_PROFISSIONAL", 9, 4), ("NO_PROFISSIONAL", 3, 72), ("NU_CPF", 1, 11), ("NU_CNS", 1, 15),
    ]),
    "TB_ATENDIMENTO": (130, [
        ("SQ_ATENDIMENTO", 9, 4), ("SQ_PACIENTE", 9, 4), ("CO_CNES", 1, 7),
        ("CO_CID_PRINCIPAL", 1, 4), ("DT_INICIAL", 14, 4), ("CO_PACIENTE_ORIGEM", 1, 2),
        ("NU_CMPT_MOVIMENTO", 1, 6), ("NU_AUTORIZACAO", 3, 15),
    ]),
    "TB_ATENDIMENTO_ACOES": (131, [
        ("SQ_ATENDIMENTO_ACOES", 9, 4), ("NU_LINHA", 9, 4), ("CO_PROCEDIMENTO", 1, 10),
        ("CO_CBO", 1, 6), ("NU_CNS_PROFISSIONAL", 1, 15), ("DT_REALIZACAO", 14, 4),
        ("NU_QUANTIDADE", 9, 4), ("NU_CMPT_MOVIMENTO_ACOES", 1, 6), ("CO_LOCAL_REALIZACAO", 1, 1),
        ("CO_CLASSIFICACAO", 1, 3),
    ]),
    "TB_GESTOR": (132, [("SQ_GESTOR", 9, 4), ("CO_SIGLA", 1, 10)]),
}


def montar_fdb(linhas: dict[str, list], extras: dict[int, list[bytes]] | None = None,
               transacoes_ativas=()) -> bytes:
    """Monta o .FDB. `linhas[tabela]` = lista de dicts (ou bytes de registro pronto)."""
    paginas: dict[int, list[bytes]] = {}  # relação → registros (slots)

    def add(rel, raw):
        paginas.setdefault(rel, []).append(raw)
        return len(paginas[rel]) - 1

    formatos = {5: _COLS_RF, 6: _COLS_REL, **{rel: cols for rel, cols in TABELAS.values()}}
    for rel, cols in formatos.items():
        descs, _ = _layout(cols)
        conteudo = b"".join(struct.pack("<BbHhHI", *d) for d in descs)
        segmento = struct.pack("<H", len(conteudo)) + conteudo
        blh = struct.pack("<iiHHBxxxIIHH", 0, 0, len(conteudo), 16, 0, 1, len(conteudo), 0, 0)
        num_blob = add(8, blh + segmento)
        add(8, _rhd(struct.pack("<4xhhII", rel, 1, 8, num_blob), formato=0))
    for nome, (rel, cols) in TABELAS.items():
        add(6, _rhd(_registro(_COLS_REL, {"ID": rel, "NOME": nome})))
        for i, (col, _t, _l) in enumerate(cols):
            add(5, _rhd(_registro(_COLS_RF, {"FIELD": col, "REL": nome, "ID": i})))
        for linha in linhas.get(nome, []):
            add(rel, linha if isinstance(linha, bytes) else _rhd(_registro(cols, linha)))
    for rel, raws in (extras or {}).items():
        for raw in raws:
            add(rel, raw)

    # páginas: 0 cabeçalho, 1 TIP, depois uma página de dados por relação
    ordem = sorted(paginas)
    arquivo = [bytearray(PS) for _ in range(2 + len(ordem))]
    hdr = arquivo[0]
    hdr[0] = 1
    struct.pack_into("<HH", hdr, 16, PS, 0x800A)
    struct.pack_into("<i", hdr, 36, 100)
    tip = arquivo[1]
    tip[0] = 3
    tip[20:PS] = b"\xff" * (PS - 20)  # todas confirmadas…
    for t in transacoes_ativas:      # …menos estas
        tip[20 + t // 4] &= ~(3 << ((t % 4) * 2)) & 0xFF
    for n, rel in enumerate(ordem, start=2):
        pg = arquivo[n]
        pg[0] = 5
        slots = paginas[rel]
        struct.pack_into("<iHH", pg, 16, 0, rel, len(slots))
        fim = PS
        for s, raw in enumerate(slots):
            fim -= len(raw) + (-len(raw)) % 4
            pg[fim:fim + len(raw)] = raw
            struct.pack_into("<HH", pg, 24 + 4 * s, fim, len(raw))
        assert 24 + 4 * len(slots) < fim, "página cheia no .FDB de teste"
    return b"".join(arquivo)


# ── dados de exemplo ────────────────────────────────────────────────────────
PAC_CNS = "700000000000001"
PROF_CNS = "700000000000002"


def _base():
    return {
        "TB_PACIENTE": [
            {"SQ_PACIENTE": 1, "NO_PACIENTE": "JOÃO DA SILVA", "NU_CNS": PAC_CNS, "NU_CPF": "00000000000",
             "DT_NASCIMENTO": date(2010, 5, 4), "TP_SEXO": "M", "CO_RACA_COR": "1",
             "CO_NACIONALIDADE": "10", "CO_MUNICIPIO": "035414", "SG_UF": "SP",
             "NO_PACIENTE_MAE": "MARIA DA SILVA", "CO_CEP": "13500000", "NU_CELULAR": "(19) 99999-0000"},
            {"SQ_PACIENTE": 2, "NO_PACIENTE": "ANA SEM DOCUMENTO", "NU_CNS": "000000000000000",
             "NU_CPF": "00000000000", "DT_NASCIMENTO": date(2012, 1, 2), "TP_SEXO": "F", "SG_UF": "XX"},
        ],
        "TB_PROFISSIONAL": [
            {"SQ_PROFISSIONAL": 1, "NO_PROFISSIONAL": "DRA. PSICÓLOGA", "NU_CPF": "00000000000", "NU_CNS": PROF_CNS},
        ],
        "TB_ATENDIMENTO": [
            {"SQ_ATENDIMENTO": 10, "SQ_PACIENTE": 1, "CO_CNES": CNES, "CO_CID_PRINCIPAL": "F840",
             "DT_INICIAL": date(2025, 3, 18), "CO_PACIENTE_ORIGEM": "02", "NU_CMPT_MOVIMENTO": "202610"},
            {"SQ_ATENDIMENTO": 11, "SQ_PACIENTE": 2, "CO_CNES": CNES, "CO_CID_PRINCIPAL": "Z032",
             "DT_INICIAL": date(2026, 10, 1), "NU_CMPT_MOVIMENTO": "202610"},
        ],
        "TB_ATENDIMENTO_ACOES": [
            {"SQ_ATENDIMENTO_ACOES": 10, "NU_LINHA": 1, "CO_PROCEDIMENTO": "0301080208", "CO_CBO": "251510",
             "NU_CNS_PROFISSIONAL": PROF_CNS, "DT_REALIZACAO": date(2026, 10, 20), "NU_QUANTIDADE": 1,
             "NU_CMPT_MOVIMENTO_ACOES": "202610", "CO_LOCAL_REALIZACAO": "C", "CO_CLASSIFICACAO": "002"},
            # Mesma ação repetida no mesmo dia: repetição legítima, entra duas vezes.
            {"SQ_ATENDIMENTO_ACOES": 10, "NU_LINHA": 2, "CO_PROCEDIMENTO": "0301080208", "CO_CBO": "251510",
             "NU_CNS_PROFISSIONAL": PROF_CNS, "DT_REALIZACAO": date(2026, 10, 20), "NU_QUANTIDADE": 1,
             "NU_CMPT_MOVIMENTO_ACOES": "202610", "CO_LOCAL_REALIZACAO": "C", "CO_CLASSIFICACAO": "002"},
            {"SQ_ATENDIMENTO_ACOES": 11, "NU_LINHA": 1, "CO_PROCEDIMENTO": "0301080216", "CO_CBO": "251510",
             "NU_CNS_PROFISSIONAL": PROF_CNS, "DT_REALIZACAO": date(2026, 10, 21), "NU_QUANTIDADE": 2,
             "NU_CMPT_MOVIMENTO_ACOES": "202610", "CO_LOCAL_REALIZACAO": "T", "CO_CLASSIFICACAO": "002"},
        ],
        "TB_GESTOR": [{"SQ_GESTOR": 1, "CO_SIGLA": "CAPSi"}],
    }


# ── leitor ──────────────────────────────────────────────────────────────────

def test_leitor_le_tabelas_colunas_e_tipos():
    r = FdbReader(montar_fdb(_base()))
    assert r.ods == 10
    assert "TB_PACIENTE" in r.tabelas() and not any(t.startswith("RDB$") for t in r.tabelas())
    assert r.colunas("TB_PROFISSIONAL") == ["SQ_PROFISSIONAL", "NO_PROFISSIONAL", "NU_CPF", "NU_CNS"]
    pacientes = r.ler_tabela("TB_PACIENTE")
    assert len(pacientes) == 2
    joao = pacientes[0]
    assert joao["NO_PACIENTE"] == "JOÃO DA SILVA"  # WIN1252
    assert joao["DT_NASCIMENTO"] == date(2010, 5, 4)
    assert joao["SQ_PACIENTE"] == 1
    assert pacientes[1]["CO_CEP"] is None  # campo nulo


def test_leitor_ignora_apagado_e_usa_versao_confirmada():
    cols = TABELAS["TB_PROFISSIONAL"][1]
    antigo = _rhd(_registro(cols, {"SQ_PROFISSIONAL": 7, "NO_PROFISSIONAL": "NOME CONFIRMADO"}), flags=2)
    dados = _base()
    dados["TB_PROFISSIONAL"] = [
        _rhd(_registro(cols, {"SQ_PROFISSIONAL": 5, "NO_PROFISSIONAL": "APAGADO"}), flags=1),
        # versão nova de transação não confirmada (50) → vale a anterior (slot 2)
        _rhd(_registro(cols, {"SQ_PROFISSIONAL": 7, "NO_PROFISSIONAL": "EDIÇÃO DESFEITA"}), transacao=50,
             b_page=-1, b_line=2),
        antigo,
    ]
    fdb = bytearray(montar_fdb(dados, transacoes_ativas=(50,)))
    # aponta o b_page para a página real da tabela 129
    for p in range(len(fdb) // PS):
        o = p * PS
        if fdb[o] == 5 and struct.unpack_from("<H", fdb, o + 20)[0] == 129:
            off = struct.unpack_from("<H", fdb, o + 24 + 4)[0]
            struct.pack_into("<i", fdb, o + off + 4, p)
    nomes = [x["NO_PROFISSIONAL"] for x in FdbReader(bytes(fdb)).ler_tabela("TB_PROFISSIONAL")]
    assert nomes == ["NOME CONFIRMADO"]


def test_leitor_recusa_arquivo_que_nao_e_fdb():
    with pytest.raises(FdbInvalidoError):
        FdbReader(b"isto nao e um banco" * 100)


# ── importação pela API ─────────────────────────────────────────────────────

def _enviar(cliente, rota, conteudo, nome="BDRAAS.FDB", **campos):
    return cliente.post(f"/api/backup/fdb/{rota}", files={"file": (nome, conteudo, "application/octet-stream")},
                        data={k: str(v).lower() for k, v in campos.items()})


def _unidade(cliente, cnes=CNES, nome="CAPS Infantil", selecionar=True):
    """Cria a unidade e a deixa ativa (o sistema já nasce com uma unidade padrão)."""
    resp = cliente.post("/api/unidades/", json={"nome": nome, "modalidade": "CAPS_I", "cnes": cnes})
    assert resp.status_code == 200, resp.text
    if selecionar:
        assert cliente.post(f"/api/unidades/ativa/{resp.json()['id']}").status_code == 200
    return resp.json()


def test_analisar_mostra_previa_sem_gravar(auth_client):
    _unidade(auth_client)
    resp = _enviar(auth_client, "analisar", montar_fdb(_base()))
    assert resp.status_code == 200, resp.text
    r = resp.json()
    assert r["arquivo"]["cnes"] == CNES and r["arquivo"]["sigla"] == "CAPSi"
    assert r["arquivo"]["competencias"] == ["2026-10"]
    assert r["novos"] == {"pacientes": 2, "profissionais": 1, "procedimentos": 2, "registros": 3}
    assert r["aviso_cnes"] == ""
    assert auth_client.get("/api/pacientes/").json() == []


def test_importar_cadastra_tudo_e_segunda_vez_nao_duplica(auth_client):
    _unidade(auth_client)
    fdb = montar_fdb(_base())
    resp = _enviar(auth_client, "importar", fdb)
    assert resp.status_code == 200, resp.text
    assert resp.json()["novos"] == {"pacientes": 2, "profissionais": 1, "procedimentos": 2, "registros": 3}

    pacientes = {p["name"]: p for p in auth_client.get("/api/pacientes/").json()}
    joao = pacientes["JOÃO DA SILVA"]
    assert joao["cns"] == PAC_CNS and joao["cpf"] is None  # CPF zerado = sem CPF
    assert joao["birth_date"] == "2010-05-04"
    assert joao["race"] == "01" and joao["nationality"] == "010"
    assert joao["municipality_code"] == "354140"  # '035414' corrigido
    assert joao["cid_main"] == "F840" and joao["admission_date"] == "2025-03-18"
    assert joao["cell_phone"] == "19999990000"
    assert pacientes["ANA SEM DOCUMENTO"]["cns"] is None
    assert pacientes["ANA SEM DOCUMENTO"]["state"] is None  # 'XX' não é UF

    prof = auth_client.get("/api/profissionais/").json()
    assert [(p["name"], p["cbo"]) for p in prof] == [("DRA. PSICÓLOGA", "251510")]

    # Rodar de novo não cadastra nada.
    de_novo = _enviar(auth_client, "importar", fdb).json()
    assert de_novo["novos"] == {"pacientes": 0, "profissionais": 0, "procedimentos": 0, "registros": 0}
    assert de_novo["ja_existentes"] == {"pacientes": 2, "profissionais": 1, "procedimentos": 2, "registros": 3}
    assert len(auth_client.get("/api/pacientes/").json()) == 2


def test_importar_pula_paciente_ja_cadastrado_sem_alterar(auth_client):
    _unidade(auth_client)
    criado = auth_client.post("/api/pacientes/", json={
        "name": "JOÃO (NOME EDITADO NO SISTEMA)", "cns": PAC_CNS, "birth_date": "2010-05-04", "gender": "M",
    })
    assert criado.status_code == 200, criado.text

    r = _enviar(auth_client, "importar", montar_fdb(_base())).json()
    assert r["novos"]["pacientes"] == 1 and r["ja_existentes"]["pacientes"] == 1
    nomes = sorted(p["name"] for p in auth_client.get("/api/pacientes/").json())
    assert nomes == ["ANA SEM DOCUMENTO", "JOÃO (NOME EDITADO NO SISTEMA)"]
    # os atendimentos do arquivo foram ligados ao paciente que já existia
    regs = auth_client.get("/api/registros/").json()
    regs = regs if isinstance(regs, list) else regs.get("items", regs.get("registros", []))
    assert len([g for g in regs if g["patient_id"] == criado.json()["id"]]) == 2


def test_cnes_diferente_exige_confirmacao(auth_client):
    _unidade(auth_client, cnes="1234567")
    fdb = montar_fdb(_base())
    previa = _enviar(auth_client, "analisar", fdb).json()
    assert CNES in previa["aviso_cnes"]
    recusado = _enviar(auth_client, "importar", fdb)
    assert recusado.status_code == 400
    assert auth_client.get("/api/pacientes/").json() == []
    aceito = _enviar(auth_client, "importar", fdb, aceitar_cnes_diferente=True)
    assert aceito.status_code == 200, aceito.text


def test_com_varias_unidades_exige_escolher_a_unidade(auth_client):
    _unidade(auth_client, selecionar=False)
    outra = _unidade(auth_client, cnes="7654321", nome="CAPS AD", selecionar=False)
    assert auth_client.post("/api/unidades/ativa/todas").status_code == 200
    resp = _enviar(auth_client, "importar", montar_fdb(_base()))
    assert resp.status_code == 400
    assert "selecione" in resp.json()["detail"]

    assert auth_client.post(f"/api/unidades/ativa/{outra['id']}").status_code == 200
    ok = _enviar(auth_client, "importar", montar_fdb(_base()), aceitar_cnes_diferente=True)
    assert ok.status_code == 200, ok.text
    assert ok.json()["unidade"]["id"] == outra["id"]


def test_arquivo_invalido_e_recusado(auth_client):
    assert _enviar(auth_client, "analisar", b"x" * 5000).status_code == 400
    assert _enviar(auth_client, "analisar", montar_fdb(_base()), nome="backup.json").status_code == 400
