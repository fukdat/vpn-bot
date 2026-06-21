-- Enable pgvector
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";

-- Episodic memory: full conversation log
CREATE TABLE episodic_memory (
    id              BIGSERIAL PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    message_id      BIGINT NOT NULL,
    sender_type     TEXT NOT NULL CHECK (sender_type IN ('user', 'agent')),
    sender_id       TEXT NOT NULL,
    content         TEXT NOT NULL,
    metadata        JSONB NOT NULL DEFAULT '{}',
    importance_score FLOAT NOT NULL DEFAULT 0.5 CHECK (importance_score BETWEEN 0 AND 1),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(conversation_id, message_id)
);

CREATE INDEX idx_episodic_conversation ON episodic_memory(conversation_id, created_at DESC);
CREATE INDEX idx_episodic_importance ON episodic_memory(conversation_id, importance_score DESC);
CREATE INDEX idx_episodic_sender ON episodic_memory(sender_id, created_at DESC);

-- Semantic memory: vector embeddings
CREATE TABLE semantic_memory (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    content         TEXT NOT NULL,
    embedding       vector(1536),  -- OpenAI/Anthropic embedding dim
    source          TEXT NOT NULL,
    agent_id        TEXT,
    conversation_id TEXT,
    metadata        JSONB NOT NULL DEFAULT '{}',
    content_hash    TEXT NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(content_hash)
);

-- IVFFlat index for approximate nearest neighbor search
CREATE INDEX idx_semantic_embedding ON semantic_memory
    USING ivfflat (embedding vector_cosine_ops)
    WITH (lists = 100);

CREATE INDEX idx_semantic_agent ON semantic_memory(agent_id, created_at DESC);
CREATE INDEX idx_semantic_conversation ON semantic_memory(conversation_id, created_at DESC);

-- Agent trust events
CREATE TABLE trust_events (
    id           BIGSERIAL PRIMARY KEY,
    source_agent TEXT NOT NULL,
    target_agent TEXT NOT NULL,
    delta        FLOAT NOT NULL,
    reason       TEXT NOT NULL,
    new_score    FLOAT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_trust_source ON trust_events(source_agent, created_at DESC);

-- Agent interaction history
CREATE TABLE agent_interactions (
    id               BIGSERIAL PRIMARY KEY,
    source_agent     TEXT NOT NULL,
    target_agent     TEXT NOT NULL,
    interaction_type TEXT NOT NULL,
    conversation_id  TEXT NOT NULL,
    message_id       BIGINT NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_interactions_agents ON agent_interactions(source_agent, target_agent, created_at DESC);

-- Debate sessions
CREATE TABLE debate_sessions (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    conversation_id TEXT NOT NULL,
    topic           TEXT NOT NULL,
    participants    TEXT[] NOT NULL,
    rounds          JSONB NOT NULL DEFAULT '[]',
    conclusion      TEXT,
    consensus_score FLOAT,
    status          TEXT NOT NULL DEFAULT 'active',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    concluded_at    TIMESTAMPTZ
);

-- Agent state persistence
CREATE TABLE agent_state_snapshots (
    id           BIGSERIAL PRIMARY KEY,
    agent_id     TEXT NOT NULL,
    state_data   JSONB NOT NULL,
    snapshot_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_agent_state_latest ON agent_state_snapshots(agent_id, snapshot_at DESC);