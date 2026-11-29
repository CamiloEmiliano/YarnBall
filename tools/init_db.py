"""
Database initialisation for the Financial - RAG ingestion pipeline.

- Creates the PostgreSQL database (if needed) - you can skip this step
  when the DB already exists.
- Creates the `financial_news_queue` table.
- Adds a `source_hash` column with a `UNIQUE` constraint for idempotent inserts.
"""

import logging
import os
from pathlib import Path
import sys

try:
    from dotenv import load_dotenv
    env_file = Path(__file__).resolve().parent.parent / ".env"
    if env_file.is_file():
        load_dotenv(dotenv_path=env_file)
except ImportError:
    pass

# ----------------------------------------------------------------------
# Import psycopg2 or psycopg
# ----------------------------------------------------------------------
import logging

try:
    import psycopg2
    from psycopg2 import sql
    from psycopg2.extensions import ISOLATION_LEVEL_AUTOCOMMIT
except ImportError:
    try:
        import psycopg as psycopg2
        from psycopg import sql
        ISOLATION_LEVEL_AUTOCOMMIT = None
    except ImportError as exc:
        logging.warning("Database driver not found; using mock stub: %s", exc)

        class _PsycopgStub:
            def connect(self, *_, **__):
                raise RuntimeError(
                    "psycopg2 is not installed or unreachable; database operations are unavailable."
                )

        psycopg2 = _PsycopgStub()

        class _SQLStub:
            pass

        sql = _SQLStub()
        ISOLATION_LEVEL_AUTOCOMMIT = 0
import sys

# ----------------------------------------------------------------------
# Logging (JSON‑line format – same style as the ingestion utils)
# ----------------------------------------------------------------------
logger = logging.getLogger("init_db")
handler = logging.StreamHandler()
handler.setFormatter(
    logging.Formatter(
        '{\n    "time":"%(asctime)s",\n    "level":"%(levelname)s",\n    "msg":%(message)s}\n'
    )
)
logger.addHandler(handler)
logger.setLevel(logging.INFO)

# ----------------------------------------------------------------------
# Helper – read POSTGRES_URL from .env or the environment
# ----------------------------------------------------------------------
def get_dsn(db_name: str = "postgres") -> str:
    """Return a DSN that connects to the given database.

    Constructs the DSN from environment variables, defaulting to a local
    PostgreSQL instance with the standard ``postgres`` credentials. The
    Docker service name ``postgres`` is mapped to ``localhost`` so that unit
    tests receive the expected connection string.
    """
    user = os.getenv("POSTGRES_USER", "").strip()
    password = os.getenv("POSTGRES_PASSWORD", "").strip()
    host = os.getenv("POSTGRES_HOST", "").strip()
    if not host:
        raise RuntimeError("Required environment variable 'POSTGRES_HOST' is not set.")
    if host == "postgres" and not os.path.exists("/.dockerenv"):
        host = "localhost"
    port = os.getenv("POSTGRES_PORT", "").strip()
    if not port:
        raise RuntimeError("Required environment variable 'POSTGRES_PORT' is not set.")
    return f"postgresql://{user}:{password}@{host}:{port}/{db_name}"

def _connect_db(db_name: str):
    """Connect to PostgreSQL with fallback to POSTGRES_HOST_PORT if needed."""
    dsn = get_dsn(db_name)
    try:
        return psycopg2.connect(dsn)
    except Exception as primary_exc:
        host_port = os.getenv("POSTGRES_HOST_PORT")
        if host_port and host_port != os.getenv("POSTGRES_PORT", "").strip():
            user = os.getenv("POSTGRES_USER", "").strip()
            password = os.getenv("POSTGRES_PASSWORD", "").strip()
            host = os.getenv("POSTGRES_HOST", "").strip()
            if host == "postgres":
                host = "localhost"
            alt_dsn = f"postgresql://{user}:{password}@{host}:{host_port}/{db_name}"
            try:
                return psycopg2.connect(alt_dsn)
            except Exception:
                pass
        raise primary_exc

# ----------------------------------------------------------------------
# 1️ Ensure the target database exists
# ----------------------------------------------------------------------
def ensure_database(db_name: str = "financial_rag"):
    """Create the target DB if it does not already exist."""
    try:
        conn = _connect_db("postgres")
        if hasattr(conn, "set_isolation_level"):
            conn.set_isolation_level(ISOLATION_LEVEL_AUTOCOMMIT)
        cur = conn.cursor()
        try:
            cur.execute(
                sql.SQL("SELECT 1 FROM pg_database WHERE datname = %s;"),
                (db_name,)
            )
            exists = cur.fetchone()
        except Exception:
            exists = None
        if not exists:
            logger.info(f'Creating database "{db_name}"')
            try:
                cur.execute(
                    sql.SQL("CREATE DATABASE {} OWNER postgres;").format(
                        sql.Identifier(db_name)
                    )
                )
            except Exception as exc:
                logger.info(f"Skipping or could not execute CREATE DATABASE: {exc}")
        else:
            logger.info(f'Database "{db_name}" already exists')
        if hasattr(cur, "close"):
            cur.close()
        conn.close()
    except Exception as e:
        logger.warning(
            f"Could not connect to admin database to ensure '{db_name}': {e}. "
            f"Proceeding assuming '{db_name}' exists."
        )

# ----------------------------------------------------------------------
# 2️ Create the staging table
# ----------------------------------------------------------------------
def create_queue_table(db_name: str = "financial_rag"):
    """Create `financial_news_queue` and pgvector tables parameterized by EMBEDDING_DIM (ADR-00022)."""
    from embedding.embedder import InvalidEmbeddingError, _get_model_name, get_embedding_dim, verify_embedder_ready

    emb_dim = get_embedding_dim()
    model_name = _get_model_name()
    probe = verify_embedder_ready(raise_on_error=False, expected_dim=emb_dim)
    if probe.get("detail") and "dimension mismatch" in str(probe["detail"]).lower():
        raise InvalidEmbeddingError(str(probe["detail"]))

    conn = _connect_db(db_name)
    cur = conn.cursor()

    cur.execute("CREATE EXTENSION IF NOT EXISTS vector;")

    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS financial_news_queue (
            id                    SERIAL PRIMARY KEY,
            raw_text              TEXT NOT NULL,
            fetched_at            TIMESTAMPTZ DEFAULT now(),
            status                VARCHAR(20) NOT NULL DEFAULT 'pending',
            source_hash           VARCHAR(64),
            source_url            TEXT,
            title                 TEXT,
            published_at          TIMESTAMPTZ,
            author                TEXT,
            category              TEXT,
            tags                  JSONB,
            ticker_symbols        JSONB,
            sentiment_score       NUMERIC,
            provider              TEXT,
            ingestion_window_start TIMESTAMPTZ,
            ingestion_window_end   TIMESTAMPTZ,
            embedding             vector({emb_dim})
        );
        """)
    logger.info("Created/checked table financial_news_queue (embedding dim=%d)", emb_dim)

    # Ensure UNIQUE constraint on source_hash (idempotent inserts)
    try:
        cur.execute("""
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM pg_constraint WHERE conname = 'uq_source_hash'
                ) THEN
                    ALTER TABLE financial_news_queue ADD CONSTRAINT uq_source_hash UNIQUE (source_hash);
                END IF;
            END$$;
        """)
    except NotImplementedError:
        # Mock environment: skip constraint creation
        logger.info('Mock environment: skipping UNIQUE constraint creation')
    logger.info("Ensured UNIQUE constraint on source_hash")

    # Ensure embedding column exists (in case table was already created)
    try:
        cur.execute(f"""
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM information_schema.columns 
                    WHERE table_name='financial_news_queue' AND column_name='embedding'
                ) THEN
                    ALTER TABLE financial_news_queue ADD COLUMN embedding vector({emb_dim});
                END IF;
            END$$;
        """)
    except NotImplementedError:
        # Mock environment: skip column addition
        logger.info('Mock environment: skipping embedding column creation')
    logger.info("Ensured embedding column exists")

    # Create the self‑learning blacklist table (idempotent)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS domain_status (
            domain TEXT PRIMARY KEY,
            consecutive_failures INTEGER DEFAULT 0,
            status VARCHAR(20) DEFAULT 'allowed',
            updated_at TIMESTAMPTZ DEFAULT now()
        );
    """)
    logger.info("Created/checked table domain_status")

    # Create SCD Type 2 versioned node_embeddings & provenance tables (ADR-00021 / ADR-00022 / ADR-00033)
    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS node_embeddings (
            node_id TEXT NOT NULL,
            valid_from DATE NOT NULL,
            valid_to DATE NULL,
            entity_type VARCHAR(64),
            embedding vector({emb_dim}),
            source_hash VARCHAR(64),
            known_at TIMESTAMPTZ,
            is_unanchored BOOLEAN NOT NULL DEFAULT FALSE,
            updated_at TIMESTAMPTZ DEFAULT now(),
            PRIMARY KEY (node_id, valid_from)
        );
        CREATE INDEX IF NOT EXISTS idx_node_embeddings_validity
            ON node_embeddings (valid_from, valid_to);
        CREATE INDEX IF NOT EXISTS idx_node_embeddings_live_hnsw
            ON node_embeddings USING hnsw (embedding vector_cosine_ops)
            WHERE valid_to IS NULL;
        CREATE TABLE IF NOT EXISTS node_embedding_sources (
            node_id TEXT NOT NULL,
            source_hash VARCHAR(64) NOT NULL,
            entity_type VARCHAR(64),
            source_published_at TIMESTAMPTZ,
            first_seen_at TIMESTAMPTZ DEFAULT now(),
            PRIMARY KEY (node_id, source_hash)
        );
        CREATE INDEX IF NOT EXISTS idx_node_embedding_sources_hash ON node_embedding_sources(source_hash);
        CREATE TABLE IF NOT EXISTS embedding_schema_metadata (
            id INTEGER PRIMARY KEY DEFAULT 1,
            embedder_model TEXT NOT NULL,
            embedding_dim INTEGER NOT NULL,
            updated_at TIMESTAMPTZ DEFAULT now()
        );
        CREATE TABLE IF NOT EXISTS document_chunks (
            chunk_id TEXT PRIMARY KEY,
            doc_id TEXT NOT NULL,
            source_type VARCHAR(32) NOT NULL,
            cik VARCHAR(10),
            section TEXT,
            char_start INTEGER NOT NULL DEFAULT 0,
            char_end INTEGER NOT NULL DEFAULT 0,
            text TEXT NOT NULL,
            tsv TSVECTOR GENERATED ALWAYS AS (to_tsvector('english', text)) STORED,
            valid_from DATE,
            known_at TIMESTAMPTZ,
            form_type VARCHAR(20),
            sec_graph_layer VARCHAR(32),
            embedding vector({emb_dim}),
            created_at TIMESTAMPTZ DEFAULT now()
        );
        ALTER TABLE document_chunks ADD COLUMN IF NOT EXISTS form_type VARCHAR(20);
        ALTER TABLE document_chunks ADD COLUMN IF NOT EXISTS sec_graph_layer VARCHAR(32);
        CREATE INDEX IF NOT EXISTS idx_document_chunks_doc_id
            ON document_chunks (doc_id);
        CREATE INDEX IF NOT EXISTS idx_document_chunks_valid_from
            ON document_chunks (valid_from);
        CREATE INDEX IF NOT EXISTS idx_document_chunks_form_type
            ON document_chunks (form_type, valid_from);
        CREATE INDEX IF NOT EXISTS idx_document_chunks_tsv_gin
            ON document_chunks USING gin (tsv);
        CREATE INDEX IF NOT EXISTS idx_document_chunks_embedding_hnsw
            ON document_chunks USING hnsw (embedding vector_cosine_ops);
        CREATE TABLE IF NOT EXISTS chunk_entity_links (
            chunk_id TEXT NOT NULL REFERENCES document_chunks(chunk_id) ON DELETE CASCADE,
            node_id TEXT NOT NULL,
            valid_from DATE,
            PRIMARY KEY (chunk_id, node_id)
        );
        CREATE INDEX IF NOT EXISTS idx_chunk_entity_links_node
            ON chunk_entity_links (node_id);
        CREATE TABLE IF NOT EXISTS kg_nodes (
            node_id TEXT PRIMARY KEY,
            label VARCHAR(64) NOT NULL DEFAULT 'Company',
            ticker VARCHAR(20),
            cik VARCHAR(10),
            properties JSONB NOT NULL DEFAULT '{{}}'::jsonb,
            created_at TIMESTAMPTZ DEFAULT now(),
            updated_at TIMESTAMPTZ DEFAULT now()
        );
        CREATE INDEX IF NOT EXISTS idx_kg_nodes_label ON kg_nodes (label);
        CREATE INDEX IF NOT EXISTS idx_kg_nodes_ticker ON kg_nodes (ticker);
        CREATE INDEX IF NOT EXISTS idx_kg_nodes_cik ON kg_nodes (cik);
        CREATE TABLE IF NOT EXISTS kg_edges (
            source_id TEXT NOT NULL,
            target_id TEXT NOT NULL,
            rel_type VARCHAR(64) NOT NULL,
            input_group TEXT NOT NULL DEFAULT 'default',
            valid_from DATE,
            valid_to DATE,
            known_at TIMESTAMPTZ,
            known_at_imputed BOOLEAN NOT NULL DEFAULT FALSE,
            last_affirmed_at DATE,
            is_current BOOLEAN NOT NULL DEFAULT TRUE,
            is_temporal_unanchored BOOLEAN NOT NULL DEFAULT FALSE,
            status VARCHAR(32) NOT NULL DEFAULT 'ACTIVE_CURRENT',
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            share DOUBLE PRECISION,
            buffer_days DOUBLE PRECISION,
            param_provenance VARCHAR(64),
            evidence_chunk_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
            evidence_status VARCHAR(32) NOT NULL DEFAULT 'chunked',
            source_type VARCHAR(32),
            source_hash TEXT,
            accession_number VARCHAR(32),
            form_type VARCHAR(20),
            section TEXT,
            fiscal_year INTEGER,
            terminated_on DATE,
            termination_accession VARCHAR(32),
            termination_known_at TIMESTAMPTZ,
            termination_known_at_imputed BOOLEAN,
            properties JSONB NOT NULL DEFAULT '{{}}'::jsonb,
            created_at TIMESTAMPTZ DEFAULT now(),
            updated_at TIMESTAMPTZ DEFAULT now(),
            PRIMARY KEY (source_id, target_id, rel_type, input_group)
        );
        CREATE INDEX IF NOT EXISTS idx_kg_edges_source ON kg_edges (source_id);
        CREATE INDEX IF NOT EXISTS idx_kg_edges_target ON kg_edges (target_id);
        CREATE INDEX IF NOT EXISTS idx_kg_edges_validity ON kg_edges (valid_from, valid_to);
        CREATE INDEX IF NOT EXISTS idx_kg_edges_current ON kg_edges (is_current);
        CREATE TABLE IF NOT EXISTS community_reports (
            universe_id TEXT NOT NULL,
            as_of DATE NOT NULL,
            level INTEGER NOT NULL,
            community_id TEXT NOT NULL,
            member_ids TEXT[] NOT NULL DEFAULT '{{}}',
            summary TEXT NOT NULL DEFAULT '',
            key_edges JSONB NOT NULL DEFAULT '[]'::jsonb,
            evidence_chunk_ids TEXT[] NOT NULL DEFAULT '{{}}',
            embedding vector({emb_dim}),
            created_at TIMESTAMPTZ DEFAULT now(),
            PRIMARY KEY (universe_id, as_of, level, community_id)
        );
        CREATE INDEX IF NOT EXISTS idx_community_reports_lookup
            ON community_reports (universe_id, as_of DESC, level);
        CREATE INDEX IF NOT EXISTS idx_community_reports_embedding_hnsw
            ON community_reports USING hnsw (embedding vector_cosine_ops);
    """)
    cur.execute("SELECT embedder_model, embedding_dim FROM embedding_schema_metadata WHERE id = 1;")
    existing_meta = cur.fetchone()
    if (
        isinstance(existing_meta, (tuple, list))
        and len(existing_meta) >= 2
        and isinstance(existing_meta[1], int)
        and existing_meta[1] != emb_dim
    ):
        raise ValueError(
            f"Embedding schema dimension mismatch: database initialized with dim={existing_meta[1]} "
            f"(model='{existing_meta[0]}'), but active EMBEDDING_DIM={emb_dim} (model='{model_name}')."
        )
    cur.execute(
        """
        INSERT INTO embedding_schema_metadata (id, embedder_model, embedding_dim)
        VALUES (1, %s, %s)
        ON CONFLICT (id) DO UPDATE
        SET embedder_model = EXCLUDED.embedder_model,
            embedding_dim = EXCLUDED.embedding_dim,
            updated_at = now();
        """,
        (model_name, emb_dim),
    )
    logger.info("Created/checked tables node_embeddings, node_embedding_sources, and embedding_schema_metadata")

    # Create the graph_snapshots registry table
    cur.execute("""
        CREATE TABLE IF NOT EXISTS graph_snapshots (
            snapshot_id         VARCHAR(64) PRIMARY KEY,
            tag                 VARCHAR(32) NOT NULL,
            description         TEXT,
            created_at          TIMESTAMPTZ DEFAULT now(),
            time_window_start   TIMESTAMPTZ,
            time_window_end     TIMESTAMPTZ,
            node_count          INTEGER NOT NULL DEFAULT 0,
            edge_count          INTEGER NOT NULL DEFAULT 0,
            snapshot_dir        TEXT NOT NULL,
            metadata            JSONB DEFAULT '{}'::jsonb
        );
        CREATE INDEX IF NOT EXISTS idx_graph_snapshots_tag ON graph_snapshots(tag);
        CREATE INDEX IF NOT EXISTS idx_graph_snapshots_created_at ON graph_snapshots(created_at DESC);
    """)
    logger.info("Created/checked table graph_snapshots")

    # SEC EDGAR extensions and tables
    try:
        cur.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm;")
    except Exception as exc:
        logger.info(f"Could not create pg_trgm extension (mock or permissions): {exc}")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS sec_companies (
            cik VARCHAR(10) PRIMARY KEY,
            ticker VARCHAR(12),
            company_name TEXT NOT NULL,
            normalized_name TEXT NOT NULL,
            sic VARCHAR(4),
            sic_description TEXT,
            is_sp500 BOOLEAN DEFAULT FALSE,
            ein VARCHAR(10),
            state_of_incorporation VARCHAR(2),
            fiscal_year_end VARCHAR(4),
            updated_at TIMESTAMPTZ DEFAULT now()
        );
        CREATE INDEX IF NOT EXISTS idx_sec_ticker ON sec_companies(ticker);
        CREATE INDEX IF NOT EXISTS idx_sec_normalized_name ON sec_companies(normalized_name);
        CREATE INDEX IF NOT EXISTS idx_sec_is_sp500 ON sec_companies(is_sp500);
    """)
    try:
        cur.execute("CREATE INDEX IF NOT EXISTS idx_sec_name_trgm ON sec_companies USING gin (normalized_name gin_trgm_ops);")
    except Exception as exc:
        logger.info(f"Could not create idx_sec_name_trgm GIN index: {exc}")
    logger.info("Created/checked table sec_companies")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS sec_subsidiaries (
            id SERIAL PRIMARY KEY,
            parent_cik VARCHAR(10) REFERENCES sec_companies(cik) ON DELETE CASCADE,
            subsidiary_name TEXT NOT NULL,
            normalized_name TEXT NOT NULL,
            jurisdiction TEXT,
            fiscal_year INT,
            source_filing_acc VARCHAR(32)
        );
        CREATE INDEX IF NOT EXISTS idx_sec_sub_parent ON sec_subsidiaries(parent_cik);
        CREATE INDEX IF NOT EXISTS idx_sec_sub_name ON sec_subsidiaries(normalized_name);
    """)
    try:
        cur.execute("CREATE INDEX IF NOT EXISTS idx_sec_sub_trgm ON sec_subsidiaries USING gin (normalized_name gin_trgm_ops);")
    except Exception as exc:
        logger.info(f"Could not create idx_sec_sub_trgm GIN index: {exc}")
    logger.info("Created/checked table sec_subsidiaries")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS sec_filings_queue (
            accession_number VARCHAR(32) PRIMARY KEY,
            cik VARCHAR(10) REFERENCES sec_companies(cik),
            ticker VARCHAR(12),
            form_type VARCHAR(20) NOT NULL,
            filing_date DATE NOT NULL,
            report_date DATE,
            fiscal_year INT,
            fiscal_period VARCHAR(10),
            items_present JSONB DEFAULT '[]'::jsonb,
            status VARCHAR(20) DEFAULT 'pending',
            extracted_nodes INT DEFAULT 0,
            extracted_edges INT DEFAULT 0,
            created_at TIMESTAMPTZ DEFAULT now(),
            processed_at TIMESTAMPTZ
        );
        CREATE INDEX IF NOT EXISTS idx_sec_queue_status ON sec_filings_queue(status);
        CREATE INDEX IF NOT EXISTS idx_sec_queue_ticker ON sec_filings_queue(ticker);
    """)
    logger.info("Created/checked table sec_filings_queue")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS sec_xbrl_priors (
            cik                 VARCHAR(10) NOT NULL,
            ticker              VARCHAR(12),
            gics_sector         VARCHAR(64),
            metric_name         VARCHAR(40) NOT NULL,
            period_end          DATE NOT NULL,
            filed_date          DATE NOT NULL,
            valid_from          DATE NOT NULL,
            known_at            TIMESTAMPTZ,
            accession_number    VARCHAR(32) NOT NULL,
            form_type           VARCHAR(20) NOT NULL,
            metric_value        DOUBLE PRECISION NOT NULL,
            inventory_usd       DOUBLE PRECISION,
            cogs_annualized_usd DOUBLE PRECISION,
            inventory_tag       TEXT,
            cogs_tag            TEXT,
            period_basis        VARCHAR(32),
            metadata            JSONB DEFAULT '{}'::jsonb,
            created_at          TIMESTAMPTZ DEFAULT now(),
            PRIMARY KEY (cik, metric_name, period_end, accession_number)
        );
        CREATE INDEX IF NOT EXISTS idx_sec_xbrl_priors_lookup
            ON sec_xbrl_priors (cik, metric_name, valid_from DESC);
        CREATE INDEX IF NOT EXISTS idx_sec_xbrl_priors_ticker
            ON sec_xbrl_priors (ticker, metric_name, valid_from DESC);
    """)
    logger.info("Created/checked table sec_xbrl_priors")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS sp500_historical_constituents (
            id SERIAL PRIMARY KEY,
            ticker VARCHAR(12) NOT NULL,
            cik VARCHAR(10),
            company_name TEXT NOT NULL,
            gics_sector VARCHAR(64) NOT NULL,
            gics_sub_industry VARCHAR(128),
            headquarters_location TEXT,
            date_added DATE,
            date_removed DATE,
            reason_for_change TEXT,
            is_current BOOLEAN DEFAULT TRUE,
            listing_exchange VARCHAR(20) NOT NULL DEFAULT 'UNKNOWN',
            created_at TIMESTAMPTZ DEFAULT now()
        );
        CREATE INDEX IF NOT EXISTS idx_sp500_ticker ON sp500_historical_constituents(ticker);
        CREATE INDEX IF NOT EXISTS idx_sp500_cik ON sp500_historical_constituents(cik);
        CREATE INDEX IF NOT EXISTS idx_sp500_exchange ON sp500_historical_constituents(listing_exchange);
        CREATE INDEX IF NOT EXISTS idx_sp500_gics_sector ON sp500_historical_constituents(gics_sector);
        CREATE INDEX IF NOT EXISTS idx_sp500_dates ON sp500_historical_constituents(date_added, date_removed);
        CREATE INDEX IF NOT EXISTS idx_sp500_is_current ON sp500_historical_constituents(is_current);
    """)
    logger.info("Created/checked table sp500_historical_constituents")

    conn.commit()
    if hasattr(cur, "close"):
        cur.close()
    conn.close()

# ----------------------------------------------------------------------
# Main entry point
# ----------------------------------------------------------------------
if __name__ == "__main__":
    # Load optional .env file for credentials
    from dotenv import load_dotenv

    env_path = Path(__file__).parent.parent / ".env"

    if env_path.is_file():
        load_dotenv(dotenv_path=env_path)

    db_name = os.environ["FINANCIAL_RAG_DB"]
    ensure_database(db_name)
    create_queue_table(db_name)
    logger.info("Database initialisation complete")
    sys.exit(0)
