# Histórico de mudanças

Todas as mudanças relevantes do RAAS-CAPS ficam registradas aqui. O formato
segue o [Keep a Changelog](https://keepachangelog.com/pt-BR/1.1.0/) e as
versões seguem o [Versionamento Semântico](https://semver.org/lang/pt-BR/):
`MAIOR.MENOR.CORREÇÃO`.

Como usar: cada PR acrescenta uma linha em **Não lançado**. Ao publicar uma
versão, renomeie essa seção para o número e a data, e marque o commit com
`git tag -a vX.Y.Z -m "vX.Y.Z"`.

## [Não lançado]

### Adicionado
- **Backup e restauração** (`.json`) agora levam os grupos e os eventos, com os
  participantes e a ligação de cada atendimento com o seu grupo ou evento.
  Backups antigos continuam valendo e mantêm os grupos e eventos do sistema.
- Tutorial **Restaurar do RAAS do DATASUS (.FDB)**, e a "Dica fundamental" dos
  Tutoriais passou a indicar essa restauração como o primeiro caminho para
  trazer os dados do RAAS3 para a unidade.
- Tela **Faturamento (todas as unidades)** (menu RAAS), só para admin e gestor:
  mostra a produção de cada CAPS na competência e baixa de uma vez os arquivos
  RAAS de todos os CAPS, separados por CNES, num `.zip`. Vale qualquer que seja
  a unidade selecionada. O `LEIA-ME.txt` lista as unidades sem produção.
- Arquivos separados por unidade (CAPS), para o administrador da visão
  "Todas as unidades":
  - **Exportação:** um ZIP com um arquivo RAAS (e um CSV) por CAPS, cada um com
    a produção e o cabeçalho (CNES, órgão, CNPJ) da própria unidade. Antes saía
    um arquivo só, misturando todos os CAPS, com o CNES geral.
  - **Importação:** cada arquivo entra na unidade do CNES gravado nele. Arquivo
    de outro CNES é recusado numa unidade, e CNES desconhecido é recusado na
    visão geral. A tela mostra para qual unidade cada arquivo vai.
  - **Backup e restauração:** o backup leva a unidade e o CNES de cada linha, e
    a restauração devolve cada uma à sua unidade, inclusive em outro servidor.
    Restaurar um backup geral dentro de um CAPS traz só os dados dele.
- Restauração de backup por unidade: com um CAPS selecionado, a restauração
  substitui só os dados dele. As outras unidades, o catálogo de procedimentos
  e as configurações gerais não mudam. Antes, ela exigia "Todas as unidades" e
  apagava os dados de todos os CAPS.
- Ao fazer login, o usuário entra direto na unidade em que está lotado. Antes,
  admin e gestor sempre começavam em "Todas as unidades", mesmo com lotação.
- Migrações versionadas do banco com **Alembic** (`migrations/`). As migrações
  pendentes são aplicadas na inicialização. No PostgreSQL, uma trava impede
  que os workers do gunicorn migrem ao mesmo tempo.
- Testes das regras de lançamento (`tests/test_registro_validacao.py`), da
  retenção de competências (`tests/test_retencao.py`), dos utilitários de CSV
  (`tests/test_csv_import_export.py`) e das migrações (`tests/test_migracoes.py`).
  Este último falha se um modelo mudar sem migração.
- CI: a suíte roda também no **PostgreSQL**, com cobertura mínima obrigatória.
- `docs/REQUISITOS.md`: requisitos funcionais, regras de negócio e requisitos
  não funcionais, cada um ligado ao código e ao teste.
- `ruff.toml`: lint ampliado para pyflakes completo e bugbear.

### Alterado
- **Tutoriais** revistos: entraram Competência, Relatórios, Faturamento, Unidades,
  LGPD, Logs, Aniversariantes e o perfil Gestor; a Digitação RAAS foi dividida em
  avulsa e em grupo; corrigidos os campos obrigatórios do paciente e as regras de
  backup e restauração.
- **Digitação RAAS:** a tela se limpa sozinha depois de cada lançamento (o botão
  "Limpar tela" saiu); o quadro da direita segue a ordem de lançamento, e não a
  data, enquanto a janela está aberta; num grupo já criado, os profissionais e
  procedimentos já lançados se repetem para o próximo paciente. O cursor começa
  em Profissionais; [Enter] segue para os procedimentos, o dia do primeiro
  lançamento (que pisca em azul claro), o paciente e, dele, para o dia da linha
  seguinte. Clicar na data seleciona o dia, e dia fora do mês da competência é recusado na hora.
- **Grupos:** só data e horário são obrigatórios; descrição e quantidade de
  pessoas passaram a ser opcionais.
- **Quantidade** sempre 1 em tudo o que se digita (lote, correção de registro e
  eventos). Importação e restauração mantêm a quantidade do arquivo.
- Os índices de consulta por unidade passaram da lista `_INDICES` do
  `database.py` para os próprios modelos (`__table_args__`).
- Cores da lista de Registros RAAS: uma sequência da mesma ação com
  profissionais diferentes fica vermelho/azul; uma do mesmo profissional com
  ações diferentes, rosa/amarelo. Uma linha isolada fica branca. Cada dia forma
  as suas próprias sequências, e as cores alternam de um dia para o outro.

### Corrigido
- Com uma única unidade cadastrada, a restauração em "Todas as unidades" grava
  os dados nessa unidade. Antes eles ficavam sem unidade e, quando o backup era
  restaurado de novo já na unidade, os pacientes apareciam duplicados.
- A inicialização do banco agora é serializada entre threads. Antes,
  `test_salvamentos_simultaneos_nao_duplicam` (8 clientes subindo a aplicação
  ao mesmo tempo) podia travar a suíte inteira no Windows.

### Removido
- Lista `_MIGRATIONS` (`ALTER TABLE ADD COLUMN` na inicialização). Um banco
  antigo de qualquer versão é completado pela migração de base `0001_base`.
- Variáveis e import sem uso (`exportacao_service`, `aniversariantes_service`).

## [1.0.0] — edição servidor

### Adicionado
- Servidor multiunidade com as 7 modalidades de CAPS, isolamento por unidade,
  PostgreSQL, Docker, nginx com HTTPS e backup por `pg_dump`.
