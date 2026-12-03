"""
Leitor somente-leitura de bancos Firebird (.FDB) em Python puro.

Feito para ler o BDRAAS.FDB do RAAS do DATASUS, que está no formato ODS 10
(Firebird 1.x). Esse formato não é aberto pelo Firebird 3 ou mais novo, e
exigir um Firebird 2.5 (descontinuado) instalado no servidor só para importar
um arquivo seria pior que ler as páginas diretamente — o que é o que este
módulo faz. Ele nunca escreve no arquivo.

Como o arquivo é organizado (o que importa aqui):

- O arquivo é uma sequência de páginas de tamanho fixo (dito no cabeçalho).
- Páginas de dados (tipo 5) guardam os registros de uma tabela; cada registro
  tem um cabeçalho e os dados comprimidos em RLE.
- O layout de cada versão de tabela (tipo, tamanho e posição de cada campo)
  fica em RDB$FORMATS, num blob de descritores.
- O nome de cada coluna fica em RDB$RELATION_FIELDS, ligado ao descritor pelo
  RDB$FIELD_ID.
- A versão do registro que está na página pode ser de uma transação que não
  foi confirmada; nesse caso a versão válida é a anterior, encadeada (às vezes
  gravada como diferença em relação à mais nova).

Suportado: ODS 10 e 11 (Firebird 1.x e 2.x), registros fragmentados, versões
anteriores (inclusive em diferença), blobs de nível 0 e 1. Não suportado:
arrays e blobs de nível 2 (não usados pelo RAAS).
"""
from __future__ import annotations

import datetime as _dt
import struct
from decimal import Decimal

# Tipos de página
_PAG_HEADER = 1
_PAG_TIP = 3
_PAG_DATA = 5

# Flags do cabeçalho do registro (rhd_flags)
_RHD_DELETED = 1
_RHD_CHAIN = 2        # versão antiga de um registro
_RHD_FRAGMENT = 4     # pedaço de continuação de um registro fragmentado
_RHD_INCOMPLETE = 8   # registro continua em outro pedaço
_RHD_BLOB = 16
_RHD_DELTA = 32       # versão antiga gravada como diferença

_RHD_SIZE = 13        # cabeçalho de registro comum
_RHDF_SIZE = 22       # cabeçalho de registro fragmentado
_DPG_SIZE = 28        # sizeof(data_page) com um dpg_rpt
_BLH_SIZE = 28        # cabeçalho de blob

# Estados de transação na TIP
_TRA_COMMITTED = 3

# Tabelas de sistema usadas para descobrir a estrutura
_REL_RELATION_FIELDS = 5
_REL_RELATIONS = 6
_REL_FORMATS = 8

# Tipos de dado (dsc_dtype)
_DT_TEXT, _DT_CSTRING, _DT_VARYING = 1, 2, 3
_DT_SHORT, _DT_LONG, _DT_QUAD = 8, 9, 10
_DT_REAL, _DT_DOUBLE = 11, 12
_DT_SQL_DATE, _DT_SQL_TIME, _DT_TIMESTAMP = 14, 15, 16
_DT_BLOB, _DT_INT64 = 17, 19

_EPOCA = _dt.date(1858, 11, 17)  # dia 0 das datas do Firebird

_CHARSETS = {0: "cp1252", 1: "cp1252", 2: "ascii", 3: "utf-8", 4: "utf-8",
             21: "latin-1", 51: "cp1250", 52: "cp1251", 53: "cp1252"}


class FdbInvalidoError(ValueError):
    """O arquivo não é um banco Firebird legível por este leitor."""


def _descomprimir(dados: bytes) -> bytes:
    """RLE do Firebird: n>0 copia n bytes; n<0 repete o próximo byte -n vezes."""
    out = bytearray()
    i, fim = 0, len(dados)
    while i < fim:
        n = dados[i] - 256 if dados[i] > 127 else dados[i]
        i += 1
        if n > 0:
            out += dados[i:i + n]
            i += n
        elif n < 0:
            if i < fim:
                out += dados[i:i + 1] * (-n)
            i += 1
    return bytes(out)


def _aplicar_diferenca(diff: bytes, base: bytes) -> bytes:
    """Reconstrói uma versão antiga a partir da mais nova e da diferença.

    n>0 copia n bytes da diferença; n<0 mantém -n bytes da versão base.
    """
    out = bytearray()
    i = pos = 0
    while i < len(diff):
        n = diff[i] - 256 if diff[i] > 127 else diff[i]
        i += 1
        if n > 0:
            out += diff[i:i + n]
            i += n
            pos += n
        elif n < 0:
            out += base[pos:pos - n]
            pos -= n
    if pos < len(base):
        out += base[pos:]
    return bytes(out)


class FdbReader:
    """Abre um .FDB (bytes ou caminho) e lê tabelas como listas de dicts."""

    def __init__(self, origem: bytes | str):
        if isinstance(origem, (bytes, bytearray)):
            self._f = bytes(origem)
        else:
            with open(origem, "rb") as fh:
                self._f = fh.read()
        f = self._f
        if len(f) < 1024 or f[0] != _PAG_HEADER:
            raise FdbInvalidoError("o arquivo não é um banco Firebird (.FDB)")
        self.page_size = struct.unpack_from("<H", f, 16)[0]
        ods = struct.unpack_from("<H", f, 18)[0]
        self.ods = ods & 0x7FFF  # o bit alto marca bancos do Firebird (vs. InterBase)
        if self.page_size not in (1024, 2048, 4096, 8192, 16384) or len(f) % self.page_size:
            raise FdbInvalidoError("cabeçalho do .FDB inválido ou arquivo incompleto")
        if self.ods not in (10, 11):
            raise FdbInvalidoError(
                f"versão do banco não suportada (ODS {self.ods}); este leitor lê "
                "bancos do Firebird 1.x e 2.x, como o do RAAS do DATASUS"
            )
        self._next_transaction = struct.unpack_from("<i", f, 36)[0]
        self._max_records = (self.page_size - _DPG_SIZE) // (4 + _RHD_SIZE)
        self._paginas_por_tabela: dict[int, list[int]] = {}
        for p in range(len(f) // self.page_size):
            o = p * self.page_size
            if f[o] == _PAG_DATA:
                rel = struct.unpack_from("<H", f, o + 20)[0]
                self._paginas_por_tabela.setdefault(rel, []).append(p)
        self._tip = self._ler_tip()
        self._formatos = self._ler_formatos()
        self._tabelas, self._colunas = self._ler_estrutura()

    # ── páginas e registros ─────────────────────────────────────────────
    def _ler_tip(self) -> bytes:
        """Concatena os bits de estado das transações de todas as páginas TIP."""
        f, ps = self._f, self.page_size
        paginas = []
        for p in range(len(f) // ps):
            o = p * ps
            if f[o] == _PAG_TIP:
                seq = struct.unpack_from("<i", f, o + 8)[0]  # pag_seqno
                paginas.append((seq, f[o + 20:o + ps]))
        paginas.sort()
        return b"".join(b for _, b in paginas)

    def _confirmada(self, transacao: int) -> bool:
        if transacao == 0:
            return True
        byte = transacao >> 2
        if byte >= len(self._tip):
            return False
        return ((self._tip[byte] >> ((transacao & 3) * 2)) & 3) == _TRA_COMMITTED

    def _slot(self, pagina: int, linha: int) -> bytes | None:
        f, o = self._f, pagina * self.page_size
        if pagina < 0 or o >= len(f) or f[o] != _PAG_DATA:
            return None
        count = struct.unpack_from("<H", f, o + 22)[0]
        if linha >= count:
            return None
        off, ln = struct.unpack_from("<HH", f, o + 24 + 4 * linha)
        if not ln or off + ln > self.page_size:
            return None
        return f[o + off:o + off + ln]

    def _dados_comprimidos(self, raw: bytes) -> bytes:
        """Junta os pedaços de um registro fragmentado (ou devolve o único)."""
        flags = struct.unpack_from("<H", raw, 10)[0]
        if not flags & _RHD_INCOMPLETE:
            return raw[_RHD_SIZE:]
        partes = [raw[_RHDF_SIZE:]]
        f_page, f_line = struct.unpack_from("<iH", raw, 16)
        for _ in range(10_000):
            frag = self._slot(f_page, f_line)
            if frag is None:
                break
            fl = struct.unpack_from("<H", frag, 10)[0]
            if fl & _RHD_INCOMPLETE:
                partes.append(frag[_RHDF_SIZE:])
                f_page, f_line = struct.unpack_from("<iH", frag, 16)
            else:
                partes.append(frag[_RHD_SIZE:])
                break
        return b"".join(partes)

    def _versao_valida(self, raw: bytes) -> tuple[int, bytes] | None:
        """Devolve (formato, dados expandidos) da versão confirmada mais nova.

        None quando o registro está apagado (por transação confirmada) ou não
        tem versão confirmada.
        """
        atual = raw
        expandido = None
        for _ in range(1000):
            transacao, b_page, b_line, flags, formato = struct.unpack_from("<iiHHB", atual, 0)
            dados = self._dados_comprimidos(atual)
            if flags & _RHD_DELTA and expandido is not None:
                expandido = _aplicar_diferenca(_descomprimir(dados), expandido)
            else:
                expandido = _descomprimir(dados)
            if self._confirmada(transacao):
                if flags & _RHD_DELETED:
                    return None
                return formato, expandido
            if not b_page:
                return None
            atual = self._slot(b_page, b_line)
            if atual is None:
                return None
        return None

    def _registros_brutos(self, rel: int):
        """(número do registro, bytes) de todas as entradas das páginas da tabela."""
        f, ps = self._f, self.page_size
        for p in self._paginas_por_tabela.get(rel, []):
            o = p * ps
            seq, _rel, count = struct.unpack_from("<iHH", f, o + 16)
            for linha in range(count):
                off, ln = struct.unpack_from("<HH", f, o + 24 + 4 * linha)
                if ln and off + ln <= ps:
                    yield seq * self._max_records + linha, f[o + off:o + off + ln]

    def _registros(self, rel: int):
        """(formato, dados expandidos) de cada registro vivo da tabela."""
        for _num, raw in self._registros_brutos(rel):
            if len(raw) < _RHD_SIZE:
                continue
            flags = struct.unpack_from("<H", raw, 10)[0]
            if flags & (_RHD_BLOB | _RHD_CHAIN | _RHD_FRAGMENT):
                continue
            versao = self._versao_valida(raw)
            if versao is not None:
                yield versao

    # ── blobs ───────────────────────────────────────────────────────────
    def _blob(self, rel: int, numero: int) -> bytes:
        seq, linha = divmod(numero, self._max_records)
        f, ps = self._f, self.page_size
        raw = None
        for p in self._paginas_por_tabela.get(rel, []):
            if struct.unpack_from("<i", f, p * ps + 16)[0] == seq:
                raw = self._slot(p, linha)
                break
        if raw is None or len(raw) < _BLH_SIZE:
            return b""
        flags, nivel = struct.unpack_from("<HB", raw, 10)
        comprimento = struct.unpack_from("<I", raw, 20)[0]
        if nivel == 0:
            dados = raw[_BLH_SIZE:]
        elif nivel == 1:
            partes = []
            for i in range((len(raw) - _BLH_SIZE) // 4):
                pg = struct.unpack_from("<i", raw, _BLH_SIZE + 4 * i)[0]
                o = pg * ps
                tam = struct.unpack_from("<H", f, o + 24)[0]
                partes.append(f[o + 28:o + 28 + tam])
            dados = b"".join(partes)
        else:
            raise FdbInvalidoError("blob de nível 2 não suportado")
        if not flags & 32:  # blob segmentado: cada segmento vem com 2 bytes de tamanho
            segs, i = [], 0
            while i + 2 <= len(dados):
                n = struct.unpack_from("<H", dados, i)[0]
                segs.append(dados[i + 2:i + 2 + n])
                i += 2 + n
            dados = b"".join(segs)
        # blh_length é o tamanho do conteúdo, sem os prefixos de segmento
        return dados[:comprimento] if comprimento else dados

    # ── decodificação de campos ─────────────────────────────────────────
    def _decodificar(self, descritores, dados: bytes, nomes: dict[int, str] | None = None) -> dict:
        n = len(descritores)
        bytes_nulos = ((n + 32) & ~31) >> 3
        nulos = dados[:bytes_nulos]
        out = {}
        for i, (dtype, scale, length, sub_type, _flags, off) in enumerate(descritores):
            nome = nomes.get(i) if nomes is not None else i
            if nome is None or dtype == 0:
                continue
            if i // 8 < len(nulos) and nulos[i // 8] & (1 << (i % 8)):
                out[nome] = None
                continue
            if off + (2 if dtype == _DT_VARYING else 0) > len(dados):
                out[nome] = None
                continue
            out[nome] = self._valor(dtype, scale, length, sub_type, dados, off)
        return out

    def _valor(self, dtype, scale, length, sub_type, d, off):
        cod = _CHARSETS.get(sub_type & 0xFF, "cp1252")
        if dtype == _DT_TEXT:
            return d[off:off + length].decode(cod, "replace").rstrip(" \x00")
        if dtype == _DT_CSTRING:
            return d[off:off + length].split(b"\x00", 1)[0].decode(cod, "replace").rstrip()
        if dtype == _DT_VARYING:
            n = struct.unpack_from("<H", d, off)[0]
            return d[off + 2:off + 2 + min(n, length - 2)].decode(cod, "replace").rstrip()
        if dtype in (_DT_SHORT, _DT_LONG, _DT_INT64, _DT_QUAD):
            fmt = {_DT_SHORT: "<h", _DT_LONG: "<i", _DT_INT64: "<q", _DT_QUAD: "<q"}[dtype]
            v = struct.unpack_from(fmt, d, off)[0]
            return Decimal(v).scaleb(scale) if scale else v
        if dtype == _DT_REAL:
            return struct.unpack_from("<f", d, off)[0]
        if dtype == _DT_DOUBLE:
            return struct.unpack_from("<d", d, off)[0]
        if dtype == _DT_SQL_DATE:
            return _EPOCA + _dt.timedelta(days=struct.unpack_from("<i", d, off)[0])
        if dtype == _DT_SQL_TIME:
            return self._hora(struct.unpack_from("<I", d, off)[0])
        if dtype == _DT_TIMESTAMP:
            dias, frac = struct.unpack_from("<iI", d, off)
            return _dt.datetime.combine(_EPOCA + _dt.timedelta(days=dias), self._hora(frac))
        if dtype == _DT_BLOB:
            rel, numero = struct.unpack_from("<II", d, off)
            if not rel and not numero:
                return None
            dados = self._blob(rel, numero)
            return dados.decode(cod, "replace") if sub_type == 1 else dados
        return None

    @staticmethod
    def _hora(frac: int) -> _dt.time:
        seg, resto = divmod(frac, 10000)
        h, seg = divmod(seg, 3600)
        m, s = divmod(seg, 60)
        return _dt.time(h % 24, m, s, resto * 100)

    # ── estrutura ───────────────────────────────────────────────────────
    def _ler_formatos(self) -> dict[tuple[int, int], list[tuple]]:
        """{(id da tabela, nº do formato): [descritores]} a partir de RDB$FORMATS.

        O layout do próprio RDB$FORMATS é fixo: RDB$RELATION_ID (smallint),
        RDB$FORMAT (smallint), RDB$DESCRIPTOR (blob), depois de 4 bytes de nulos.
        """
        formatos = {}
        for _fmt, dados in self._registros(_REL_FORMATS):
            if len(dados) < 16:
                continue
            rel_id, numero = struct.unpack_from("<hh", dados, 4)
            blob_rel, blob_num = struct.unpack_from("<II", dados, 8)
            blob = self._blob(blob_rel, blob_num)
            formatos[(rel_id, numero)] = [
                struct.unpack_from("<BbHhHI", blob, 12 * i) for i in range(len(blob) // 12)
            ]
        if (_REL_RELATION_FIELDS, 1) not in formatos and not any(k[0] == _REL_RELATION_FIELDS for k in formatos):
            raise FdbInvalidoError("não foi possível ler a estrutura do banco (RDB$FORMATS)")
        return formatos

    def _formato(self, rel: int, numero: int):
        if (rel, numero) in self._formatos:
            return self._formatos[(rel, numero)]
        candidatos = sorted(k[1] for k in self._formatos if k[0] == rel)
        if not candidatos:
            raise FdbInvalidoError(f"formato da tabela {rel} não encontrado")
        return self._formatos[(rel, candidatos[-1])]

    def _ler_estrutura(self):
        # RDB$RELATION_FIELDS: 0 FIELD_NAME, 1 RELATION_NAME, 9 FIELD_ID
        colunas: dict[str, dict[int, str]] = {}
        for fmt, dados in self._registros(_REL_RELATION_FIELDS):
            r = self._decodificar(self._formato(_REL_RELATION_FIELDS, fmt), dados, {0: "campo", 1: "tabela", 9: "id"})
            if r.get("tabela") and r.get("campo") and r.get("id") is not None:
                colunas.setdefault(r["tabela"], {})[r["id"]] = r["campo"]
        # RDB$RELATIONS: 3 RELATION_ID, 8 RELATION_NAME (layout do Firebird 1.x/2.x)
        tabelas: dict[str, int] = {}
        for fmt, dados in self._registros(_REL_RELATIONS):
            descs = self._formato(_REL_RELATIONS, fmt)
            r = self._decodificar(descs, dados, {3: "id", 8: "nome"})
            if r.get("nome") and isinstance(r.get("id"), int):
                tabelas[r["nome"]] = r["id"]
        return tabelas, colunas

    # ── API pública ─────────────────────────────────────────────────────
    def tabelas(self) -> list[str]:
        """Tabelas do usuário (sem as de sistema RDB$...)."""
        return sorted(t for t in self._tabelas if not t.startswith(("RDB$", "MON$")))

    def colunas(self, tabela: str) -> list[str]:
        cols = self._colunas.get(tabela.upper(), {})
        return [cols[i] for i in sorted(cols)]

    def ler_tabela(self, tabela: str) -> list[dict]:
        """Todas as linhas vivas (confirmadas e não apagadas) da tabela."""
        nome = tabela.upper()
        if nome not in self._tabelas:
            raise FdbInvalidoError(f"tabela {tabela} não existe no banco")
        rel = self._tabelas[nome]
        nomes = self._colunas.get(nome, {})
        linhas = []
        for fmt, dados in self._registros(rel):
            linhas.append(self._decodificar(self._formato(rel, fmt), dados, nomes))
        return linhas
