"""
research-mcp / server.py
Servidor MCP que expõe a biblioteca de conhecimento e a memória de pesquisa
para uso por LLMs (Claude Desktop, Claude.ai remote MCP, etc.).

Tools implementadas:
  search_library        – busca semântica nos chunks de documentos
  get_passage           – recupera trecho por document_id + chunk_index
  save_hypothesis       – salva hipótese nova
  save_conclusion       – salva conclusão nova
  save_question         – salva dúvida em aberto
  save_session_summary  – salva resumo de sessão de pesquisa
  get_project_memory    – busca semântica nas memórias (só vigentes por padrão)
  get_memory            – lê uma memória por id, com histórico e vínculos
  update_memory         – edita uma memória, guardando a versão anterior
  delete_memory         – apaga uma memória (soft por padrão)
  list_open_questions   – lista todas as dúvidas em aberto
  update_memory_status  – atualiza status de uma memória
  list_documents        – lista documentos na biblioteca (com filtros)
"""

import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import psycopg2
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP
from openai import OpenAI
from tenacity import retry, stop_after_attempt, wait_exponential

load_dotenv()
log = logging.getLogger(__name__)

# ── Config ────────────────────────────────────────────────────────────────────
DATABASE_URL    = os.environ["DATABASE_URL"]
OPENAI_API_KEY  = os.environ["OPENAI_API_KEY"]
EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "text-embedding-3-small")
EMBEDDING_DIM   = int(os.getenv("EMBEDDING_DIM", "1536"))
MCP_PORT        = int(os.getenv("MCP_PORT", "8080"))
MCP_TRANSPORT   = os.getenv("MCP_TRANSPORT", "sse")   # "sse" | "stdio"

openai_client = OpenAI(api_key=OPENAI_API_KEY)
mcp = FastMCP("Research OS", host="0.0.0.0", port=MCP_PORT)


# ── Helpers ───────────────────────────────────────────────────────────────────

def get_conn():
    return psycopg2.connect(DATABASE_URL)


@retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
def embed(text: str) -> list[float]:
    resp = openai_client.embeddings.create(
        model=EMBEDDING_MODEL,
        input=[text],
        dimensions=EMBEDDING_DIM,
    )
    return resp.data[0].embedding


def vec_literal(embedding: list[float]) -> str:
    """Converte lista para literal de vetor do pgvector."""
    return "[" + ",".join(str(x) for x in embedding) + "]"


# ══════════════════════════════════════════════════════════════════════════════
# TOOLS – BIBLIOTECA
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def search_library(
    query: str,
    match_count: int = 8,
    min_similarity: float = 0.45,
    doc_type: str | None = None,
) -> list[dict]:
    """
    Busca semântica nos documentos da biblioteca de conhecimento.
    Retorna chunks relevantes com título, autores, ano e trecho de texto.

    Args:
        query:          Texto ou pergunta para busca semântica.
        match_count:    Número máximo de resultados (default 8).
        min_similarity: Limiar de similaridade cosseno (0–1, default 0.45).
        doc_type:       Filtrar por tipo: 'paper','book','thesis','norm','note'.
    """
    emb = embed(query)

    with get_conn() as conn, conn.cursor() as cur:
        if doc_type:
            cur.execute(
                """
                SELECT chunk_id, document_id, document_title, document_type,
                       authors, year, chunk_text, page_number, section, similarity
                FROM search_library(%s::vector, %s, %s)
                WHERE document_type = %s
                ORDER BY similarity DESC
                """,
                (vec_literal(emb), match_count, min_similarity, doc_type),
            )
        else:
            cur.execute(
                """
                SELECT chunk_id, document_id, document_title, document_type,
                       authors, year, chunk_text, page_number, section, similarity
                FROM search_library(%s::vector, %s, %s)
                ORDER BY similarity DESC
                """,
                (vec_literal(emb), match_count, min_similarity),
            )

        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, row)) for row in cur.fetchall()]

    # Converte UUIDs para string
    for r in rows:
        r["chunk_id"]    = str(r["chunk_id"])
        r["document_id"] = str(r["document_id"])
        r["similarity"]  = round(float(r["similarity"]), 4)

    return rows


@mcp.tool()
def get_passage(document_id: str, chunk_index: int) -> dict:
    """
    Recupera um trecho específico da biblioteca pelo document_id e índice do chunk.
    Útil para expandir um resultado do search_library.
    """
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT c.text, c.page_number, c.section,
                   d.title, d.authors, d.year, d.doi
            FROM chunks c
            JOIN documents d ON d.id = c.document_id
            WHERE c.document_id = %s AND c.chunk_index = %s
            """,
            (document_id, chunk_index),
        )
        row = cur.fetchone()

    if not row:
        return {"error": "Trecho não encontrado."}

    return {
        "text":        row[0],
        "page_number": row[1],
        "section":     row[2],
        "title":       row[3],
        "authors":     row[4],
        "year":        row[5],
        "doi":         row[6],
    }


@mcp.tool()
def list_documents(
    doc_type: str | None = None,
    tag: str | None = None,
    limit: int = 50,
) -> list[dict]:
    """
    Lista documentos na biblioteca com filtros opcionais.

    Args:
        doc_type: Filtrar por tipo ('paper','book','thesis','norm','note').
        tag:      Filtrar por tag.
        limit:    Máximo de resultados (default 50).
    """
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, title, authors, year, type, tags, doi, created_at
            FROM documents
            WHERE (%s IS NULL OR type = %s)
              AND (%s IS NULL OR %s = ANY(tags))
            ORDER BY created_at DESC
            LIMIT %s
            """,
            (doc_type, doc_type, tag, tag, limit),
        )
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, row)) for row in cur.fetchall()]

    for r in rows:
        r["id"]         = str(r["id"])
        r["created_at"] = str(r["created_at"])

    return rows


# ══════════════════════════════════════════════════════════════════════════════
# TOOLS – MEMÓRIA
# ══════════════════════════════════════════════════════════════════════════════

VALID_STATUS     = {"open", "confirmed", "rejected", "archived"}
VALID_CONFIDENCE = {"low", "medium", "high"}


class MemoryOpError(Exception):
    """Erro de regra de negócio; vira {"error": ...} na resposta da tool."""


def _uuid(value: str, field: str = "memory_id") -> str:
    try:
        return str(uuid.UUID(str(value).strip()))
    except (ValueError, AttributeError, TypeError):
        raise MemoryOpError(f"{field} inválido: '{value}'. Use o UUID completo.")


def _link_superseded(cur, old_ids: list[str], new_id: str) -> list[str]:
    """
    Marca cada memória de old_ids como substituída por new_id.
    Recusa registro inexistente/apagado, vínculo já existente e ciclos.
    Deve rodar dentro da transação de quem chama: qualquer erro desfaz tudo.
    """
    cur.execute("SELECT deleted_at FROM memories WHERE id = %s", (new_id,))
    row = cur.fetchone()
    if not row or row[0]:
        raise MemoryOpError(f"Memória substituta {new_id} não encontrada ou apagada.")

    linked = []
    for old_id in dict.fromkeys(old_ids):
        if old_id == new_id:
            raise MemoryOpError("Uma memória não pode substituir a si mesma.")

        cur.execute(
            "SELECT superseded_by, deleted_at FROM memories WHERE id = %s FOR UPDATE",
            (old_id,),
        )
        row = cur.fetchone()
        if not row or row[1]:
            raise MemoryOpError(f"Memória {old_id} não encontrada ou apagada.")
        if row[0] and str(row[0]) != new_id:
            raise MemoryOpError(
                f"Memória {old_id} já foi substituída por {row[0]}. "
                "Aponte para o registro vigente ou desfaça o vínculo antes "
                "(update_memory com superseded_by='')."
            )

        # Ciclo: se, seguindo a cadeia a partir de new_id, chegamos em old_id
        cur.execute(
            """
            WITH RECURSIVE chain(id) AS (
                SELECT %s::uuid
                UNION
                SELECT m.superseded_by
                FROM memories m JOIN chain c ON m.id = c.id
                WHERE m.superseded_by IS NOT NULL
            )
            SELECT 1 FROM chain WHERE id = %s::uuid
            """,
            (new_id, old_id),
        )
        if cur.fetchone():
            raise MemoryOpError(
                f"Vínculo recusado: {new_id} já é (direta ou indiretamente) "
                f"substituída por {old_id}; isso criaria um ciclo."
            )

        cur.execute("UPDATE memories SET superseded_by = %s WHERE id = %s", (new_id, old_id))
        linked.append(old_id)

    return linked


def _fetch_memory(cur, memory_id: str) -> dict | None:
    """Registro completo de uma memória (inclusive apagada), com vínculos."""
    cur.execute(
        """
        SELECT id, type, title, text, status, confidence, tags, source, metadata,
               superseded_by, created_at, updated_at, deleted_at
        FROM memories WHERE id = %s
        """,
        (memory_id,),
    )
    row = cur.fetchone()
    if not row:
        return None

    cols = [d[0] for d in cur.description]
    rec = dict(zip(cols, row))
    rec["memory_id"]     = str(rec.pop("id"))
    rec["superseded_by"] = str(rec["superseded_by"]) if rec["superseded_by"] else None
    for k in ("created_at", "updated_at", "deleted_at"):
        rec[k] = str(rec[k]) if rec[k] else None

    cur.execute(
        "SELECT id FROM memories WHERE superseded_by = %s ORDER BY created_at",
        (memory_id,),
    )
    rec["supersedes"] = [str(r[0]) for r in cur.fetchall()]

    cur.execute(
        "SELECT chunk_id FROM evidence_links WHERE memory_id = %s ORDER BY created_at",
        (memory_id,),
    )
    rec["evidence_chunk_ids"] = [str(r[0]) for r in cur.fetchall()]
    return rec


def _save_memory(
    memory_type: str,
    text: str,
    title: str | None,
    tags: list[str],
    confidence: str,
    source: str,
    evidence_chunk_ids: list[str],
    supersedes: list[str] | None = None,
) -> dict:
    """Função interna que salva qualquer tipo de memória."""
    try:
        old_ids = [_uuid(s, "supersedes") for s in (supersedes or [])]
    except MemoryOpError as e:
        return {"error": str(e)}

    emb = embed(text)

    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO memories (type, title, text, confidence, tags, source, embedding)
                VALUES (%s, %s, %s, %s, %s, %s, %s::vector)
                RETURNING id, created_at
                """,
                (memory_type, title, text, confidence, tags, source, vec_literal(emb)),
            )
            row = cur.fetchone()
            memory_id = str(row[0])
            created_at = str(row[1])

            # Vínculo com evidências (savepoint: chunk_id inválido não derruba a transação)
            for chunk_id in (evidence_chunk_ids or []):
                cur.execute("SAVEPOINT ev")
                try:
                    cur.execute(
                        """
                        INSERT INTO evidence_links (memory_id, chunk_id, relevance)
                        VALUES (%s, %s, 'supports')
                        ON CONFLICT DO NOTHING
                        """,
                        (memory_id, chunk_id),
                    )
                    cur.execute("RELEASE SAVEPOINT ev")
                except psycopg2.Error:
                    cur.execute("ROLLBACK TO SAVEPOINT ev")

            linked = _link_superseded(cur, old_ids, memory_id) if old_ids else []
    except MemoryOpError as e:
        return {"error": f"{e} Nada foi salvo."}

    result = {"memory_id": memory_id, "type": memory_type, "created_at": created_at}
    if linked:
        result["supersedes"] = linked
    return result


@mcp.tool()
def save_hypothesis(
    text: str,
    title: str | None = None,
    tags: list[str] = [],
    confidence: str = "medium",
    evidence_chunk_ids: list[str] = [],
    supersedes: list[str] = [],
) -> dict:
    """
    Salva uma hipótese na memória de pesquisa.

    Args:
        text:               Texto completo da hipótese.
        title:              Título curto opcional.
        tags:               Tags para organização (ex: ['correlação','ruído']).
        confidence:         'low' | 'medium' | 'high'
        evidence_chunk_ids: IDs de chunks que evidenciam esta hipótese.
        supersedes:         IDs de memórias que esta substitui. Elas ficam
                            marcadas com superseded_by e saem da busca padrão.
    """
    return _save_memory("hypothesis", text, title, tags, confidence, "chat",
                        evidence_chunk_ids, supersedes)


@mcp.tool()
def save_conclusion(
    text: str,
    title: str | None = None,
    tags: list[str] = [],
    confidence: str = "high",
    evidence_chunk_ids: list[str] = [],
    supersedes: list[str] = [],
) -> dict:
    """
    Salva uma conclusão estabelecida na memória de pesquisa.

    Args:
        text:               Texto completo da conclusão.
        title:              Título curto opcional.
        tags:               Tags para organização.
        confidence:         'low' | 'medium' | 'high'
        evidence_chunk_ids: IDs de chunks que suportam esta conclusão.
        supersedes:         IDs de memórias que esta substitui (quando a conclusão
                            mudou e você quer manter as duas). Elas ficam marcadas
                            com superseded_by e saem da busca padrão.
    """
    return _save_memory("conclusion", text, title, tags, confidence, "chat",
                        evidence_chunk_ids, supersedes)


@mcp.tool()
def save_question(
    text: str,
    title: str | None = None,
    tags: list[str] = [],
    supersedes: list[str] = [],
) -> dict:
    """
    Salva uma dúvida ou questão em aberto na memória de pesquisa.

    Args:
        text:       Descrição completa da dúvida.
        title:      Título curto opcional.
        tags:       Tags para organização.
        supersedes: IDs de memórias que esta substitui.
    """
    return _save_memory("question", text, title, tags, "medium", "chat", [], supersedes)


@mcp.tool()
def save_session_summary(
    text: str,
    title: str | None = None,
    tags: list[str] = [],
    supersedes: list[str] = [],
) -> dict:
    """
    Salva um resumo de sessão de pesquisa/chat.
    Use ao final de conversas relevantes para preservar raciocínio.

    Args:
        text:       Resumo da sessão (principais discussões, decisões, insights).
        title:      Título descritivo (ex: 'Sessão: ruído correlacionado em hidrofones').
        tags:       Tags temáticas.
        supersedes: IDs de memórias que esta substitui (ex: versão corrigida
                    de um resumo anterior).
    """
    return _save_memory("session_summary", text, title, tags, "medium", "chat", [], supersedes)


@mcp.tool()
def get_project_memory(
    query: str,
    match_count: int = 10,
    memory_type: str | None = None,
    status: str | None = None,
    include_superseded: bool = False,
) -> list[dict]:
    """
    Busca semântica na memória de pesquisa (hipóteses, conclusões, dúvidas, etc.).

    Por padrão traz só registros vigentes: não devolve arquivados, apagados
    nem substituídos por outro registro.

    Args:
        query:              Texto ou pergunta para busca semântica.
        match_count:        Número máximo de resultados (default 10).
        memory_type:        Filtrar por tipo: 'hypothesis','conclusion','question',
                            'decision','observation','session_summary'.
        status:             Filtrar por status: 'open','confirmed','rejected','archived'.
                            Sem filtro, 'archived' fica de fora; passe
                            status='archived' para ver os arquivados.
        include_superseded: Se True, traz também registros substituídos (campo
                            superseded_by preenchido), depois dos vigentes.
    """
    emb = embed(query)

    with get_conn() as conn, conn.cursor() as cur:
        # A ordem vem da função: vigentes primeiro, depois por similaridade
        cur.execute(
            """
            SELECT memory_id, type, title, text, status, confidence, tags,
                   similarity, superseded_by, created_at, updated_at
            FROM search_memories(%s::vector, %s, 0.4, %s, %s, %s)
            """,
            (vec_literal(emb), match_count, memory_type, status, include_superseded),
        )
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, row)) for row in cur.fetchall()]

    for r in rows:
        r["memory_id"]     = str(r["memory_id"])
        r["superseded_by"] = str(r["superseded_by"]) if r["superseded_by"] else None
        r["created_at"]    = str(r["created_at"])
        r["updated_at"]    = str(r["updated_at"])
        r["similarity"]    = round(float(r["similarity"]), 4)

    return rows


@mcp.tool()
def get_memory(memory_id: str, include_revisions: bool = False) -> dict:
    """
    Lê uma memória pelo id, com texto completo, status, metadados e vínculos
    (superseded_by, supersedes, evidências). Também devolve registros apagados
    por soft delete (campo deleted_at preenchido).

    Args:
        memory_id:         UUID da memória.
        include_revisions: Se True, inclui o histórico de versões anteriores
                           (da mais recente para a mais antiga).
    """
    try:
        mid = _uuid(memory_id)
    except MemoryOpError as e:
        return {"error": str(e)}

    with get_conn() as conn, conn.cursor() as cur:
        rec = _fetch_memory(cur, mid)
        if not rec:
            return {"error": "Memória não encontrada."}

        if include_revisions:
            cur.execute(
                """
                SELECT id, old_title, old_text, old_tags, old_confidence, reason, created_at
                FROM memory_revisions
                WHERE memory_id = %s
                ORDER BY created_at DESC
                """,
                (mid,),
            )
            rec["revisions"] = [
                {
                    "revision_id":    str(r[0]),
                    "old_title":      r[1],
                    "old_text":       r[2],
                    "old_tags":       r[3],
                    "old_confidence": r[4],
                    "reason":         r[5],
                    "replaced_at":    str(r[6]),
                }
                for r in cur.fetchall()
            ]

    return rec


@mcp.tool()
def update_memory(
    memory_id: str,
    text: str | None = None,
    title: str | None = None,
    tags: list[str] | None = None,
    confidence: str | None = None,
    superseded_by: str | None = None,
    restore: bool = False,
    reason: str | None = None,
) -> dict:
    """
    Edita uma memória no próprio registro. A versão anterior de título, texto,
    tags e confiança fica guardada no histórico (veja get_memory com
    include_revisions=True). O embedding é recalculado quando o texto muda.

    Use para corrigir ou completar um registro. Quando a conclusão mudou de
    fato e as duas versões devem ser mantidas, salve um registro novo com
    'supersedes' em vez de editar.

    Args:
        memory_id:     UUID da memória.
        text:          Novo texto (omitido = não muda).
        title:         Novo título (omitido = não muda).
        tags:          Nova lista de tags, substitui a atual (omitido = não muda).
        confidence:    'low' | 'medium' | 'high' (omitido = não muda).
        superseded_by: UUID da memória que substitui esta; '' desfaz o vínculo.
        restore:       True desfaz um soft delete feito com delete_memory.
        reason:        Motivo da edição, gravado no histórico.
    """
    try:
        mid = _uuid(memory_id)
        target = None
        if superseded_by is not None and superseded_by.strip():
            target = _uuid(superseded_by, "superseded_by")
    except MemoryOpError as e:
        return {"error": str(e)}

    if confidence is not None and confidence not in VALID_CONFIDENCE:
        return {"error": f"Confiança inválida. Use: {sorted(VALID_CONFIDENCE)}"}
    if text is not None and not text.strip():
        return {"error": "O texto não pode ficar vazio."}
    if all(v is None for v in (text, title, tags, confidence, superseded_by)) and not restore:
        return {"error": "Nada para alterar: informe ao menos um campo."}

    # Embedding fora da transação, só se o texto realmente muda
    new_emb = None
    if text is not None:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT text FROM memories WHERE id = %s", (mid,))
            row = cur.fetchone()
        if not row:
            return {"error": "Memória não encontrada."}
        if row[0] != text:
            new_emb = embed(text)

    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT title, text, tags, confidence, deleted_at, metadata
                FROM memories WHERE id = %s FOR UPDATE
                """,
                (mid,),
            )
            row = cur.fetchone()
            if not row:
                raise MemoryOpError("Memória não encontrada.")
            old_title, old_text, old_tags, old_conf, deleted_at, metadata = row

            result: dict[str, Any] = {}

            if restore:
                if not deleted_at:
                    raise MemoryOpError("Memória não está apagada; nada a restaurar.")
                cur.execute(
                    """
                    UPDATE memories
                    SET deleted_at = NULL,
                        metadata = COALESCE(metadata, '{}'::jsonb) - 'unlinked_on_delete'
                    WHERE id = %s
                    """,
                    (mid,),
                )
                result["restored"] = True
                # Vínculos desfeitos no delete não são refeitos automaticamente
                result["unlinked_on_delete"] = (metadata or {}).get("unlinked_on_delete", [])
            elif deleted_at:
                raise MemoryOpError(
                    "Memória apagada. Use restore=True para restaurá-la antes de editar."
                )

            sets, params = [], []
            if title is not None and title != old_title:
                sets.append("title = %s"); params.append(title)
            if text is not None and text != old_text:
                if new_emb is None:      # texto mudou entre a leitura e o lock
                    new_emb = embed(text)
                sets.append("text = %s"); params.append(text)
                sets.append("embedding = %s::vector"); params.append(vec_literal(new_emb))
            if tags is not None and list(tags) != list(old_tags or []):
                sets.append("tags = %s"); params.append(list(tags))
            if confidence is not None and confidence != old_conf:
                sets.append("confidence = %s"); params.append(confidence)

            result["embedding_recomputed"] = any(s.startswith("embedding") for s in sets)
            result["revision_id"] = None

            if sets:
                cur.execute(
                    """
                    INSERT INTO memory_revisions
                        (memory_id, old_title, old_text, old_tags, old_confidence, reason)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (mid, old_title, old_text, old_tags, old_conf, reason),
                )
                result["revision_id"] = str(cur.fetchone()[0])
                cur.execute(
                    f"UPDATE memories SET {', '.join(sets)} WHERE id = %s",
                    (*params, mid),
                )

            if target:
                _link_superseded(cur, [mid], target)
            elif superseded_by is not None:
                cur.execute("UPDATE memories SET superseded_by = NULL WHERE id = %s", (mid,))

            result["memory"] = _fetch_memory(cur, mid)
    except MemoryOpError as e:
        return {"error": str(e)}

    return result


@mcp.tool()
def delete_memory(
    memory_id: str,
    hard: bool = False,
    confirm_title: str | None = None,
) -> dict:
    """
    Apaga uma memória.

    Por padrão é um soft delete: o registro some de todas as buscas, mas
    continua no banco e pode ser restaurado com update_memory(restore=True).
    Para registros descartados que devem continuar consultáveis, prefira
    update_memory_status(status='archived').

    hard=True remove de verdade o registro, seu histórico de revisões e seus
    vínculos de evidência. É irreversível; use só para registros criados por
    engano ou duplicados. Exige confirm_title.

    Memórias que estavam marcadas como substituídas por esta deixam de estar
    (voltam a ser vigentes); os ids delas vêm em 'unlinked'.

    Args:
        memory_id:     UUID da memória.
        hard:          True remove definitivamente (default False).
        confirm_title: Obrigatório com hard=True: o título exato da memória
                       (se ela não tem título, os primeiros 40 caracteres do texto).
    """
    try:
        mid = _uuid(memory_id)
    except MemoryOpError as e:
        return {"error": str(e)}

    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT title, text, deleted_at FROM memories WHERE id = %s FOR UPDATE",
                (mid,),
            )
            row = cur.fetchone()
            if not row:
                raise MemoryOpError("Memória não encontrada.")
            title, text, deleted_at = row

            if hard:
                expected = (title or "").strip() or text[:40].strip()
                if confirm_title is None or confirm_title.strip() != expected:
                    raise MemoryOpError(
                        "Hard delete é irreversível e apaga também o histórico. "
                        f"Para confirmar, repita a chamada com confirm_title='{expected}'."
                    )
            elif deleted_at:
                raise MemoryOpError("Memória já está apagada.")

            # Quem era substituído por este registro volta a ser vigente
            cur.execute(
                "UPDATE memories SET superseded_by = NULL WHERE superseded_by = %s RETURNING id",
                (mid,),
            )
            unlinked = [str(r[0]) for r in cur.fetchall()]

            if hard:
                cur.execute("DELETE FROM memories WHERE id = %s", (mid,))
            else:
                cur.execute(
                    """
                    UPDATE memories
                    SET deleted_at = NOW(),
                        metadata = COALESCE(metadata, '{}'::jsonb)
                                   || jsonb_build_object('unlinked_on_delete', %s::jsonb)
                    WHERE id = %s
                    """,
                    (json.dumps(unlinked), mid),
                )
    except MemoryOpError as e:
        return {"error": str(e)}

    return {"memory_id": mid, "deleted": "hard" if hard else "soft", "unlinked": unlinked}


@mcp.tool()
def list_open_questions(limit: int = 30) -> list[dict]:
    """
    Lista todas as dúvidas em aberto na memória de pesquisa,
    ordenadas da mais recente para a mais antiga.
    Não inclui dúvidas apagadas nem substituídas por outro registro.
    """
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, title, text, tags, created_at
            FROM memories
            WHERE type = 'question' AND status = 'open'
              AND deleted_at IS NULL AND superseded_by IS NULL
            ORDER BY created_at DESC
            LIMIT %s
            """,
            (limit,),
        )
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, row)) for row in cur.fetchall()]

    for r in rows:
        r["id"]         = str(r["id"])
        r["created_at"] = str(r["created_at"])

    return rows


@mcp.tool()
def update_memory_status(memory_id: str, status: str, note: str | None = None) -> dict:
    """
    Atualiza o status de uma memória (ex: marcar hipótese como confirmada).

    Args:
        memory_id: UUID da memória.
        status:    'open' | 'confirmed' | 'rejected' | 'archived'
        note:      Observação opcional a adicionar nos metadados.
    """
    if status not in VALID_STATUS:
        return {"error": f"Status inválido. Use: {sorted(VALID_STATUS)}"}
    try:
        mid = _uuid(memory_id)
    except MemoryOpError as e:
        return {"error": str(e)}

    with get_conn() as conn, conn.cursor() as cur:
        if note:
            cur.execute(
                """
                UPDATE memories
                SET status = %s,
                    metadata = COALESCE(metadata, '{}'::jsonb)
                               || jsonb_build_object('status_note', %s)
                WHERE id = %s AND deleted_at IS NULL
                RETURNING id, type, status
                """,
                (status, note, mid),
            )
        else:
            cur.execute(
                """
                UPDATE memories SET status = %s
                WHERE id = %s AND deleted_at IS NULL
                RETURNING id, type, status
                """,
                (status, mid),
            )
        row = cur.fetchone()
        conn.commit()

    if not row:
        return {"error": "Memória não encontrada (ou apagada)."}

    return {"memory_id": str(row[0]), "type": row[1], "status": row[2]}


# ══════════════════════════════════════════════════════════════════════════════
# TOOLS – LEMBRETES (Google Calendar)
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def create_reminder(
    title: str,
    description: str,
    when: str,
    duration_minutes: int = 30,
    reminders_minutes: list[int] = [30, 10],
    save_to_memory: bool = True,
) -> dict:
    """
    Cria um lembrete/evento no Google Calendar.
    Opcionalmente salva também na memória de pesquisa.

    Args:
        title:              Título do lembrete (ex: 'Estudar tópico XYZ').
        description:        Descrição detalhada do que fazer.
        when:               Data e hora no formato 'YYYY-MM-DD HH:MM'
                            ou relativo como 'amanha 10:00', 'semana que vem segunda 09:00'.
        duration_minutes:   Duração do evento em minutos (default: 30).
        reminders_minutes:  Lista de antecedência dos alertas em minutos (default: [30, 10]).
        save_to_memory:     Se True, salva também como memória do tipo 'decision' (default: True).
    """
    from gcal import create_event

    TZ = ZoneInfo("America/Sao_Paulo")

    # ── Parse de data/hora ────────────────────────────────────────────────────
    now = datetime.now(TZ)

    when_lower = when.strip().lower()
    start_dt = None

    # Relativo: "amanha HH:MM"
    if when_lower.startswith("amanha") or when_lower.startswith("amanhã"):
        parts = when_lower.split()
        time_str = parts[1] if len(parts) > 1 else "09:00"
        h, m = map(int, time_str.split(":"))
        start_dt = (now + timedelta(days=1)).replace(hour=h, minute=m, second=0, microsecond=0)

    # Relativo: "semana que vem WEEKDAY HH:MM"
    elif "semana que vem" in when_lower:
        parts = when_lower.replace("semana que vem", "").strip().split()
        weekday_map = {
            "segunda": 0, "terca": 1, "terça": 1,
            "quarta": 2, "quinta": 3, "sexta": 4,
            "sabado": 5, "sábado": 5, "domingo": 6,
        }
        weekday = weekday_map.get(parts[0], 0) if parts else 0
        time_str = parts[1] if len(parts) > 1 else "09:00"
        h, m = map(int, time_str.split(":"))
        days_ahead = (weekday - now.weekday() + 7) % 7 or 7
        start_dt = (now + timedelta(days=days_ahead + 7)).replace(
            hour=h, minute=m, second=0, microsecond=0
        )

    # Relativo: "proxima segunda HH:MM" / "próxima segunda 09:00"
    elif "proxima" in when_lower or "próxima" in when_lower:
        parts = when_lower.replace("proxima", "").replace("próxima", "").strip().split()
        weekday_map = {
            "segunda": 0, "terca": 1, "terça": 1,
            "quarta": 2, "quinta": 3, "sexta": 4,
            "sabado": 5, "sábado": 5, "domingo": 6,
        }
        weekday = weekday_map.get(parts[0], 0) if parts else 0
        time_str = parts[1] if len(parts) > 1 else "09:00"
        h, m = map(int, time_str.split(":"))
        days_ahead = (weekday - now.weekday() + 7) % 7 or 7
        start_dt = (now + timedelta(days=days_ahead)).replace(
            hour=h, minute=m, second=0, microsecond=0
        )

    # Absoluto: "YYYY-MM-DD HH:MM"
    else:
        try:
            start_dt = datetime.strptime(when.strip(), "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
        except ValueError:
            return {
                "error": (
                    f"Formato de data não reconhecido: '{when}'. "
                    "Use 'YYYY-MM-DD HH:MM', 'amanha HH:MM', "
                    "'proxima segunda HH:MM' ou 'semana que vem segunda HH:MM'."
                )
            }

    end_dt = start_dt + timedelta(minutes=duration_minutes)

    # ── Cria evento no Google Calendar ────────────────────────────────────────
    try:
        event = create_event(
            title=title,
            description=description,
            start_dt=start_dt,
            end_dt=end_dt,
            reminders_minutes=reminders_minutes,
        )
    except FileNotFoundError as e:
        return {"error": str(e)}
    except Exception as e:
        return {"error": f"Erro ao criar evento: {e}"}

    result = {
        "status":   "criado",
        "title":    event["title"],
        "start":    event["start"],
        "end":      event["end"],
        "link":     event["link"],
        "event_id": event["event_id"],
    }

    # ── Salva na memória de pesquisa ──────────────────────────────────────────
    if save_to_memory:
        memory_text = (
            f"Lembrete criado: {title}\n"
            f"Agendado para: {event['start']}\n"
            f"Descrição: {description}"
        )
        _save_memory(
            memory_type="decision",
            text=memory_text,
            title=f"[Lembrete] {title}",
            tags=["lembrete", "agenda"],
            confidence="high",
            source="chat",
            evidence_chunk_ids=[],
        )
        result["saved_to_memory"] = True

    return result


# ══════════════════════════════════════════════════════════════════════════════
# Entrypoint
# ══════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    log.info(f"Research MCP iniciando — transport={MCP_TRANSPORT}, port={MCP_PORT}")

    if MCP_TRANSPORT == "stdio":
        mcp.run(transport="stdio")
    else:
        # HTTP: streamable HTTP em /mcp (claude.ai) e SSE legado em /sse (Claude Code)
        import uvicorn

        app = mcp.streamable_http_app()
        app.router.routes.extend(mcp.sse_app().routes)
        uvicorn.run(app, host="0.0.0.0", port=MCP_PORT)
