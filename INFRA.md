# Research OS – Guia de Infraestrutura

## Pré-requisitos

- Docker Engine + Docker Compose plugin (`docker compose version`)
- Git
- Chave de API da OpenAI

---

## Primeira vez: setup completo

```bash
# 1. Clone este repositório
git clone <seu-repo> research-os && cd research-os

# 2. Torne os scripts executáveis
chmod +x scripts/*.sh

# 3. Bootstrap (baixa Supabase docker, gera .env com secrets)
./scripts/setup.sh

# 4. Preencha sua OpenAI API key
echo "OPENAI_API_KEY=sk-..." >> .env.research

# 5. Gere ANON_KEY e SERVICE_ROLE_KEY
#    Acesse: https://supabase.com/docs/guides/self-hosting/docker#generate-api-keys
#    Use o JWT_SECRET que está no .env gerado.
nano .env   # edite ANON_KEY e SERVICE_ROLE_KEY

# 6. Sobe tudo
./scripts/start.sh
```

Acesse o Supabase Studio: **http://localhost:8000**
(usuário: `supabase`, senha: valor de `DASHBOARD_PASSWORD` no `.env`)

---

## Uso diário

```bash
./scripts/start.sh   # sobe
./scripts/stop.sh    # para (dados persistidos)
```

O `start.sh` aplica todos os arquivos de `sql/` em ordem, cada um em uma transação (`ON_ERROR_STOP`): se um falhar, a subida para. Os arquivos precisam ser reaplicáveis.

**Backup da memória de pesquisa** (faça antes de qualquer migração):
```bash
mkdir -p backups
docker exec supabase-db pg_dump -U postgres -d postgres \
  -t memories -t evidence_links -t memory_revisions \
  > backups/memories_$(date +%Y%m%d_%H%M).sql
```

---

## Ingestão de PDFs

Coloque PDFs na pasta `imports/`. O worker detecta automaticamente e ingesta.

```
imports/
  meu-artigo.pdf
  meu-artigo.json   ← opcional: metadados
```

**Formato do `.json` de metadados:**
```json
{
  "title": "Acoustic leak detection in water pipes",
  "authors": ["Hunaidi, O.", "Chu, W.T."],
  "year": 1999,
  "type": "paper",
  "doi": "10.1016/S0963-8695(99)00009-4",
  "tags": ["correlação acústica", "detecção de vazamentos", "tubulações"],
  "language": "en"
}
```

**Extração com MinerU:**

O worker extrai o PDF com o [MinerU](https://github.com/opendatalab/MinerU) rodando localmente em CPU (nenhum arquivo sai da máquina). Equações viram LaTeX, cabeçalhos e rodapés são descartados, os chunks respeitam as seções do documento (coluna `section`) e a lista de referências vai para `documents.metadata.references` em vez de ser indexada. Título, abstract e DOI são detectados quando o `.json` não os informa.

Espere alguns minutos por PDF (~12 s por página). PDFs antigos cuja camada de texto tem fontes de símbolos quebradas (`=` extraído como `¼`, letras gregas como `o`/`Z`) são detectados e passam por OCR completo, bem mais lento (~75 s por página); o comportamento é controlado por `MINERU_OCR_MODE`. Se o MinerU falhar, o worker cai para o PyMuPDF (texto puro, chunks por tokens). Para forçar o modo antigo, defina `EXTRACTOR=pymupdf` no `.env.research`.

**Reingerir um documento** (ex.: após trocar o extrator):
```bash
docker exec supabase-db psql -U postgres -d postgres \
  -c "DELETE FROM documents WHERE source_path = '/imports/meu-artigo.pdf';"
docker exec research-worker rm /imports/meu-artigo.ingested
docker restart research-worker
```

**Acompanhar ingestão:**
```bash
docker logs -f research-worker
```

---

## Conectar o MCP ao Claude

### Claude Code CLI (recomendado para uso local no Ubuntu)

Com o `research-mcp` no ar, registre o servidor uma única vez com escopo global:

```bash
claude mcp add --transport sse --scope user research-os http://localhost:8080/sse
```

Verifique se foi registrado:

```bash
claude mcp list
```

Abra o Claude Code normalmente:

```bash
claude
```

As tools aparecem listadas como `mcp__research-os__*`. O registro é persistente — não é necessário repetir o `mcp add` nas próximas sessões. Basta garantir que `./scripts/start.sh` foi rodado antes de abrir o Claude Code.

**Importante:** para lembretes via Google Calendar, sempre use a tool `create_reminder` do MCP explicitamente — nunca use `CronCreate` ou outros mecanismos nativos do Claude Code, pois eles não persistem entre sessões e não integram com o Google Calendar.

### Claude.ai (remote MCP via streamable HTTP)

O servidor expõe dois transportes na porta 8080: streamable HTTP em `/mcp` (usado pelo claude.ai) e SSE legado em `/sse` (usado pelo registro local do Claude Code).

Abra um túnel público com domínio fixo (ex: `ngrok http --url=SEU-DOMINIO.ngrok-free.dev 8080`) e adicione em Claude.ai > Settings > Connectors, sem autenticação:

```
URL: https://SEU-DOMINIO.ngrok-free.dev/mcp
```

---

## Integração com Google Calendar (lembretes)

A tool `create_reminder` cria eventos no Google Calendar com alertas. O setup requer autenticação OAuth2 feita uma única vez.

### 1. Criar credenciais no Google Cloud Console

- Acesse [console.cloud.google.com](https://console.cloud.google.com)
- APIs & Services → Enable APIs → **Google Calendar API**
- APIs & Services → Credentials → Create Credentials → **OAuth client ID** → Desktop App
- Baixe o JSON e salve em `secrets/gcal_credentials.json`

### 2. Adicionar seu email como tester

O app OAuth começa em modo de teste e só aceita usuários autorizados:

- APIs & Services → **OAuth consent screen**
- Role até **Test users** → **Add users**
- Adicione o email da sua conta Google
- Salve

### 3. Gerar o token de autenticação (uma vez)

```bash
python3 -m venv /tmp/gcal-auth-venv
/tmp/gcal-auth-venv/bin/pip install google-auth-oauthlib google-api-python-client
/tmp/gcal-auth-venv/bin/python scripts/gcal_auth.py
```

Um navegador abrirá para autorização. O token será salvo em `secrets/gcal_token.json`.

### 4. Restartar o research-mcp

```bash
docker restart research-mcp
```

### Uso no Claude Code

```
Use a tool create_reminder do research-os para me lembrar de estudar propagação de ondas
na próxima segunda às 09:00
```

Formatos de data aceitos: `amanha 10:00`, `proxima segunda 09:00`,
`semana que vem quinta 14:00` ou `2026-04-15 09:00`.

O lembrete é criado no Google Calendar **e** salvo na memória de pesquisa automaticamente.

---

## Banco de dados

| Tabela           | Conteúdo                                        |
|------------------|-------------------------------------------------|
| `documents`      | Metadados dos documentos ingeridos              |
| `chunks`         | Trechos de texto com embeddings (1536 dims)     |
| `memories`       | Hipóteses, conclusões, dúvidas, resumos         |
| `evidence_links` | Relação memória ↔ chunk de evidência            |
| `memory_revisions` | Versões anteriores das memórias editadas      |

Em `memories`, `deleted_at` marca o soft delete e `superseded_by` aponta para o registro que substituiu aquele. A busca (`search_memories`) ignora apagados sempre e, por padrão, também arquivados e substituídos.

**Busca manual no Studio:**
```sql
-- Busca semântica (substitua o vetor por um embedding real)
SELECT document_title, chunk_text, similarity
FROM search_library('[0.1, 0.2, ...]'::vector, 5, 0.5);

-- Dúvidas em aberto
SELECT title, text, created_at FROM memories
WHERE type = 'question' AND status = 'open'
  AND deleted_at IS NULL AND superseded_by IS NULL
ORDER BY created_at DESC;

-- Histórico de edições de uma memória
SELECT old_title, old_text, reason, created_at FROM memory_revisions
WHERE memory_id = '<uuid>' ORDER BY created_at DESC;
```

---

## Índices vetoriais

O schema não cria índices vetoriais: com poucas linhas, o IVFFlat perde resultados, e o sequential scan é rápido o bastante. Se o seu banco é anterior a essa mudança, confira que eles não existem:

```sql
DROP INDEX IF EXISTS idx_chunks_embedding;
DROP INDEX IF EXISTS idx_memories_embedding;
```

Quando a biblioteca crescer, criar os índices melhora a performance:

| Tamanho da coleção | Ação recomendada |
|--------------------|------------------|
| < 1.000 chunks (~30 artigos) | Sem índice (sequential scan) |
| ~10.000 chunks (~300 artigos) | Criar com `lists = 100` |
| ~100.000 chunks (~3000 artigos) | Criar com `lists = 300` |

**Comando para criar quando necessário:**
```sql
CREATE INDEX idx_chunks_embedding
  ON chunks USING ivfflat (embedding vector_cosine_ops)
  WITH (lists = 100);

CREATE INDEX idx_memories_embedding
  ON memories USING ivfflat (embedding vector_cosine_ops)
  WITH (lists = 50);
```

---

## Estrutura do repositório

```
research-os/
├─ scripts/
│  ├─ setup.sh                  ← bootstrap (roda uma vez)
│  ├─ start.sh                  ← sobe tudo
│  ├─ stop.sh                   ← para tudo
│  └─ gcal_auth.py              ← autenticação OAuth Google Calendar (roda uma vez)
├─ supabase/docker/             ← gerado pelo setup.sh (git-ignored)
├─ docker-compose.research.yml  ← worker + mcp
├─ .env.research.example        ← template de vars do research
├─ secrets/                     ← tokens OAuth e credenciais (git-ignored)
│  ├─ gcal_credentials.json     ← baixado do Google Cloud Console
│  └─ gcal_token.json           ← gerado pelo gcal_auth.py
├─ sql/
│  ├─ 001_init.sql              ← schema: tabelas, índices, funções
│  └─ 002_memory_editing.sql    ← edição, exclusão e substituição de memórias
├─ imports/                     ← coloque PDFs aqui
├─ backups/                     ← dumps da memória de pesquisa (git-ignored)
├─ research-worker/
│  ├─ Dockerfile
│  ├─ requirements.txt
│  ├─ watcher.py                ← monitora imports/
│  ├─ ingest.py                 ← pipeline de chunking/embedding
│  └─ extract_mineru.py         ← extração estruturada de PDF com MinerU
└─ research-mcp/
   ├─ Dockerfile
   ├─ requirements.txt
   ├─ server.py                 ← MCP tools
   └─ gcal.py                   ← integração Google Calendar
```

---

## MCP Tools disponíveis

| Tool                   | Descrição                                          |
|------------------------|----------------------------------------------------|
| `search_library`       | Busca semântica nos documentos                     |
| `get_passage`          | Recupera trecho específico por ID                  |
| `list_documents`       | Lista documentos com filtros                       |
| `save_hypothesis`      | Salva hipótese na memória                          |
| `save_conclusion`      | Salva conclusão na memória                         |
| `save_question`        | Salva dúvida em aberto                             |
| `save_session_summary` | Salva resumo de sessão de pesquisa                 |
| `get_project_memory`   | Busca semântica na memória (só vigentes por padrão) |
| `get_memory`           | Lê uma memória por id, com histórico e vínculos    |
| `update_memory`        | Edita memória (guarda versão anterior), vincula substituição, restaura |
| `delete_memory`        | Apaga memória (soft por padrão; hard exige `confirm_title`) |
| `list_open_questions`  | Lista dúvidas em aberto                            |
| `update_memory_status` | Atualiza status de memória (open/confirmed/etc.)   |
| `create_reminder`      | Cria lembrete no Google Calendar + memória         |
