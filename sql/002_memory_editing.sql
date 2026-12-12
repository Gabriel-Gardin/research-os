-- =============================================================================
-- Research OS – Edição, exclusão e substituição de memórias
-- Reaplicável: o start.sh roda todos os sql/*.sql a cada subida.
-- =============================================================================

-- Soft delete: separado do status, para preservar o status que o registro tinha
ALTER TABLE memories ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ;

-- Vínculo de substituição. Fica no registro antigo e aponta para o que o
-- substituiu; "supersedes" é a consulta inversa.
ALTER TABLE memories ADD COLUMN IF NOT EXISTS superseded_by UUID
    REFERENCES memories(id) ON DELETE SET NULL;

ALTER TABLE memories DROP CONSTRAINT IF EXISTS memories_not_self_superseded;
ALTER TABLE memories ADD CONSTRAINT memories_not_self_superseded
    CHECK (superseded_by IS NULL OR superseded_by <> id);

CREATE INDEX IF NOT EXISTS idx_memories_superseded_by
    ON memories(superseded_by) WHERE superseded_by IS NOT NULL;

-- Histórico de edições: guarda a versão anterior a cada update_memory
CREATE TABLE IF NOT EXISTS memory_revisions (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    memory_id       UUID NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    old_title       TEXT,
    old_text        TEXT NOT NULL,
    old_tags        TEXT[],
    old_confidence  TEXT,
    reason          TEXT,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_memory_revisions_memory
    ON memory_revisions(memory_id, created_at DESC);

-- =============================================================================
-- Busca na memória de pesquisa
-- Padrão: só registros vigentes (não apagados, não arquivados, não substituídos).
--   filter_status informado  -> filtra exatamente por ele (inclusive 'archived')
--   include_superseded = TRUE -> traz também os substituídos, depois dos vigentes
-- =============================================================================
DROP FUNCTION IF EXISTS search_memories(vector, integer, float, text, text);
DROP FUNCTION IF EXISTS search_memories(vector, integer, float, text, text, boolean);

CREATE FUNCTION search_memories(
    query_embedding    VECTOR(1536),
    match_count        INTEGER DEFAULT 10,
    min_similarity     FLOAT   DEFAULT 0.5,
    filter_type        TEXT    DEFAULT NULL,
    filter_status      TEXT    DEFAULT NULL,
    include_superseded BOOLEAN DEFAULT FALSE
)
RETURNS TABLE (
    memory_id     UUID,
    type          TEXT,
    title         TEXT,
    text          TEXT,
    status        TEXT,
    confidence    TEXT,
    tags          TEXT[],
    similarity    FLOAT,
    superseded_by UUID,
    created_at    TIMESTAMPTZ,
    updated_at    TIMESTAMPTZ
)
LANGUAGE sql STABLE AS $$
    SELECT t.id, t.type, t.title, t.text, t.status, t.confidence, t.tags,
           t.similarity, t.superseded_by, t.created_at, t.updated_at
    FROM (
        SELECT m.id, m.type, m.title, m.text, m.status, m.confidence, m.tags,
               1 - (m.embedding <=> query_embedding) AS similarity,
               m.superseded_by, m.created_at, m.updated_at
        FROM memories m
        WHERE m.embedding IS NOT NULL
          AND m.deleted_at IS NULL
          AND (filter_type IS NULL OR m.type = filter_type)
          AND (CASE WHEN filter_status IS NULL
                    THEN m.status <> 'archived'
                    ELSE m.status = filter_status END)
          AND (include_superseded OR m.superseded_by IS NULL)
          AND 1 - (m.embedding <=> query_embedding) >= min_similarity
        ORDER BY m.embedding <=> query_embedding
        LIMIT match_count
    ) t
    ORDER BY (t.superseded_by IS NOT NULL), t.similarity DESC;
$$;
