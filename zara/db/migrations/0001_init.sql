-- hybrid-rag-wiki schema v1.  PostgreSQL 18, pgvector >= 0.8, pg_trgm.
--
-- TWO SCHEMAS, and the split is the backup policy (ADR 0001):
--   zara    DERIVED. Every row here is rebuilt from git by an ingest. It may be
--           truncated at any time and nothing is lost.
--   ledger  DURABLE. Answers, queries, feedback, evaluations, model calls,
--           embedding-space decisions, migrations. Nothing in ledger has a
--           foreign key into zara -- it stores natural keys (path, anchor,
--           content hash) and a quote snapshot, so a rebuild cannot orphan or
--           silently re-point the history.
--
-- Extensions (vector, pg_trgm) are created by the superuser in `public` at
-- setup time -- deploy/setup-db.sql -- because the application role is not a
-- superuser and cannot. This file assumes they exist.
--
-- Every state/kind column is text + CHECK, not an ENUM: an enum value can be
-- added but never dropped, and these vocabularies will move.

-- The schemas exist already in a real deployment (setup-db.sql, as postgres),
-- and the role has no CREATE on the database -- which Postgres checks even for
-- IF NOT EXISTS. So create one only when it is missing, as in a test database.
DO $$
BEGIN
  IF to_regnamespace('zara') IS NULL THEN CREATE SCHEMA zara; END IF;
  IF to_regnamespace('ledger') IS NULL THEN CREATE SCHEMA ledger; END IF;
END $$;

-- --- sources and documents ----------------------------------------------------

CREATE TABLE zara.source (
  id              text PRIMARY KEY,
  uri             text NOT NULL,
  ref             text NOT NULL,
  web_url         text,
  watermark_sha   text,                 -- last commit FULLY indexed; advanced by compare-and-set
  watermark_at    timestamptz,
  head_sha        text,                 -- last head the watcher saw
  polled_at       timestamptz,          -- last successful poll: the watch-for-absence signal
  poll_error      text,
  updated_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE zara.doc (
  id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  source_id       text NOT NULL REFERENCES zara.source ON DELETE CASCADE,
  path            text NOT NULL,
  kind            text NOT NULL CHECK (kind IN ('markdown', 'tsv')),
  title           text NOT NULL,
  description     text,                 -- from the source's catalogue
  front_matter    jsonb NOT NULL DEFAULT '{}',
  subject_state   text NOT NULL DEFAULT 'live' CHECK (subject_state IN
                    ('live','planned','built-not-deployed','disarmed','stopped','retired','never-built','resolved')),
  subject_basis   text NOT NULL DEFAULT 'default',   -- which rule decided it
  freshness       text NOT NULL DEFAULT 'never',
  verified        date,
  max_age_days    int,
  doc_state       text NOT NULL DEFAULT 'current' CHECK (doc_state IN
                    ('current','notice','stale','superseded','unknown')),
  state_why       text,
  state_at        timestamptz,
  superseded_by   text,
  meta            boolean NOT NULL DEFAULT false,    -- about the corpus itself: searchable, never answer context
  blob_sha        text NOT NULL,
  last_commit_sha text,
  last_commit_at  timestamptz,
  indexed_sha     text,
  indexed_at      timestamptz,
  deleted_at      timestamptz,                       -- tombstone; the row stays as proof
  UNIQUE (source_id, path)
);

-- A chunk's id is DERIVED -- uuid5(source ‖ path ‖ content_sha ‖ n) -- so a
-- rebuild reproduces the same ids and every citation in ledger stays true.
CREATE TABLE zara.chunk (
  id               uuid PRIMARY KEY,
  doc_id           bigint NOT NULL REFERENCES zara.doc ON DELETE CASCADE,
  ordinal          int NOT NULL,
  kind             text NOT NULL CHECK (kind IN ('prose','row','note','card')),
  anchor           text NOT NULL DEFAULT '',
  heading          text NOT NULL DEFAULT '',        -- "Title › H2 › H3", what the tsvector weights A
  section          text,                            -- TSV section
  row_key          text,
  fields           jsonb,                           -- TSV row fields
  content          text NOT NULL,
  context          text NOT NULL,
  content_sha      text NOT NULL,                   -- identity
  embed_input_sha  text NOT NULL,                   -- what an embedding model sees (context + content)
  tokens           int NOT NULL,
  subject_state    text CHECK (subject_state IS NULL OR subject_state IN
                     ('live','planned','built-not-deployed','disarmed','stopped','retired','never-built','resolved')),
  asserted_at      date,                            -- when the statement was made
  markers          text[] NOT NULL DEFAULT '{}',
  -- PG 18 makes a bare GENERATED column VIRTUAL, and a virtual column cannot
  -- be indexed. STORED is load-bearing.
  tsv              tsvector GENERATED ALWAYS AS (
                     setweight(to_tsvector('english'::regconfig, heading), 'A')
                     || setweight(to_tsvector('english'::regconfig, content), 'B')) STORED,
  lex_len          int NOT NULL DEFAULT 0,          -- lexeme occurrences, for BM25 length normalisation
  updated_at       timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT chunk_doc_ordinal UNIQUE (doc_id, ordinal) DEFERRABLE INITIALLY DEFERRED
);
CREATE INDEX chunk_tsv  ON zara.chunk USING gin (tsv) WITH (fastupdate = off);
CREATE INDEX chunk_trgm ON zara.chunk USING gin (content gin_trgm_ops) WITH (fastupdate = off);

-- Typed literals (zara/literals.py), matched by equality -- not substring,
-- because 192.0.2.1 is a substring of every .1xx guest.
CREATE TABLE zara.chunk_literal (
  chunk_id  uuid NOT NULL REFERENCES zara.chunk ON DELETE CASCADE,
  kind      text NOT NULL,
  norm      text NOT NULL,
  PRIMARY KEY (chunk_id, kind, norm)
);
CREATE INDEX chunk_literal_norm ON zara.chunk_literal (norm text_pattern_ops);

-- --- BM25 statistics -----------------------------------------------------------

CREATE TABLE zara.lexeme_df (
  lexeme  text PRIMARY KEY,
  df      int NOT NULL
);
CREATE TABLE zara.corpus_stat (
  key    text PRIMARY KEY,           -- n_chunks, avg_len_prose, avg_len_row
  value  double precision NOT NULL,
  at     timestamptz NOT NULL DEFAULT now()
);

-- --- embeddings ------------------------------------------------------------------

-- Which spaces exist, and which one queries use, is a DECISION made with the
-- CLI after an evaluation -- so it lives in ledger, not in the rebuildable half.
CREATE TABLE ledger.embed_space (
  key           text PRIMARY KEY,
  provider      text NOT NULL,
  model         text NOT NULL,
  dims          smallint NOT NULL CHECK (dims > 0),
  query_prefix  text NOT NULL DEFAULT '',
  doc_prefix    text NOT NULL DEFAULT '',
  state         text NOT NULL DEFAULT 'building' CHECK (state IN ('building','active','retired')),
  created_at    timestamptz NOT NULL DEFAULT now(),
  activated_at  timestamptz,
  UNIQUE (key, dims)
);
CREATE UNIQUE INDEX embed_space_one_active ON ledger.embed_space (state) WHERE state = 'active';

-- Untyped `vector`, one table for every space, EXACT scan (ADR 0001): at a few
-- thousand rows an exact scan is milliseconds and 100 % recall, which is what
-- a model-vs-model evaluation needs. A partial HNSW index per space is the
-- escape hatch past ~50k rows -- docs/operations.md.
CREATE TABLE zara.chunk_embedding (
  space      text NOT NULL,
  dims       smallint NOT NULL,
  chunk_id   uuid NOT NULL REFERENCES zara.chunk ON DELETE CASCADE,
  input_sha  text NOT NULL,          -- chunk.embed_input_sha at the time it was embedded
  embedding  vector NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (space, chunk_id),
  FOREIGN KEY (space, dims) REFERENCES ledger.embed_space (key, dims) ON DELETE CASCADE,
  CHECK (vector_dims(embedding) = dims)
);

-- --- the graph -------------------------------------------------------------------

CREATE TABLE zara.entity (
  id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  kind          text NOT NULL,       -- guest route database tool mount iface config reserved access expiry policy service ip host subject fn unit issue doc
  key           text NOT NULL,
  name          text NOT NULL,
  state         text,                -- subject state, where the registry says
  attrs         jsonb NOT NULL DEFAULT '{}',
  doc_id        bigint REFERENCES zara.doc ON DELETE SET NULL,     -- the defining document
  chunk_id      uuid REFERENCES zara.chunk ON DELETE SET NULL,     -- the defining row
  service_id    bigint REFERENCES zara.entity ON DELETE SET NULL,  -- card grouping
  mention_docs  int NOT NULL DEFAULT 0,
  pagerank      real,
  UNIQUE (kind, key)
);

CREATE TABLE zara.entity_alias (
  alias      text NOT NULL,          -- lower-cased
  entity_id  bigint NOT NULL REFERENCES zara.entity ON DELETE CASCADE,
  strict     boolean NOT NULL DEFAULT false,  -- short or ambiguous: exact case or backticks only
  weight     real NOT NULL DEFAULT 1.0,
  PRIMARY KEY (alias, entity_id)
);

CREATE TABLE zara.mention (
  chunk_id   uuid NOT NULL REFERENCES zara.chunk ON DELETE CASCADE,
  entity_id  bigint NOT NULL REFERENCES zara.entity ON DELETE CASCADE,
  count      int NOT NULL DEFAULT 1,
  extractor  text NOT NULL,
  PRIMARY KEY (chunk_id, entity_id)
);
CREATE INDEX mention_entity ON zara.mention (entity_id);

CREATE TABLE zara.edge (
  src        bigint NOT NULL REFERENCES zara.entity ON DELETE CASCADE,
  dst        bigint NOT NULL REFERENCES zara.entity ON DELETE CASCADE,
  rel        text NOT NULL,
  weight     real NOT NULL DEFAULT 1.0,
  evidence   jsonb NOT NULL DEFAULT '{}',
  extractor  text NOT NULL,
  PRIMARY KEY (src, dst, rel)
);
CREATE INDEX edge_dst ON zara.edge (dst, rel);

-- --- the ledger ------------------------------------------------------------------

CREATE TABLE ledger.run (
  id              uuid PRIMARY KEY,
  kind            text NOT NULL,     -- ingest | staleness | eval | backfill | site
  source_id       text,
  from_sha        text,
  to_sha          text,
  status          text NOT NULL CHECK (status IN ('running','succeeded','failed','noop')),
  stats           jsonb NOT NULL DEFAULT '{}',
  error           text,
  hatchet_run_id  text,
  started_at      timestamptz NOT NULL DEFAULT now(),
  finished_at     timestamptz
);
CREATE INDEX run_recent ON ledger.run (kind, started_at DESC);

CREATE TABLE ledger.query_log (
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  at          timestamptz NOT NULL DEFAULT now(),
  query       text NOT NULL,
  mode        text NOT NULL CHECK (mode IN ('search','ask')),
  space       text,
  profile     text,
  latency_ms  int,
  results     jsonb NOT NULL DEFAULT '[]',  -- [{chunk_id, path, anchor, content_sha, tier, score}]
  client      text                          -- a hash, never an address
);
CREATE INDEX query_log_at ON ledger.query_log (at DESC);

CREATE TABLE ledger.answer (
  id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  query_log_id    bigint REFERENCES ledger.query_log ON DELETE SET NULL,
  at              timestamptz NOT NULL DEFAULT now(),
  query           text NOT NULL,
  model           text,
  template_sha    text,
  status          text NOT NULL CHECK (status IN
                    ('pending','streaming','grounded','partial','ungrounded','not-in-sources','extractive','failed','refused')),
  extractive      text NOT NULL,       -- always present: the floor
  text            text,                -- the generated answer, once there is one
  support_ratio   real,
  unsupported     jsonb NOT NULL DEFAULT '[]',
  sources         jsonb NOT NULL DEFAULT '[]',   -- what the model was shown, in order
  latency_ms      int,
  ttft_ms         int,
  hatchet_run_id  text,
  client          text,
  finished_at     timestamptz
);
CREATE INDEX answer_pending ON ledger.answer (status) WHERE status IN ('pending','streaming');

-- A citation: natural keys and a quote, never a foreign key into zara.
CREATE TABLE ledger.answer_source (
  answer_id    bigint NOT NULL REFERENCES ledger.answer ON DELETE CASCADE,
  n            smallint NOT NULL,
  chunk_id     uuid,
  path         text NOT NULL,
  anchor       text,
  content_sha  text NOT NULL,
  quote        text NOT NULL,
  PRIMARY KEY (answer_id, n)
);

CREATE TABLE ledger.feedback (
  id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  at            timestamptz NOT NULL DEFAULT now(),
  query_log_id  bigint REFERENCES ledger.query_log ON DELETE SET NULL,
  answer_id     bigint REFERENCES ledger.answer ON DELETE SET NULL,
  verdict       smallint NOT NULL CHECK (verdict IN (-1, 1)),
  note          text,
  client        text
);

CREATE TABLE ledger.eval_run (
  id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  at            timestamptz NOT NULL DEFAULT now(),
  space         text,
  profile       text,
  split         text,
  git_sha       text,
  config        jsonb NOT NULL,
  metrics       jsonb NOT NULL,
  per_question  jsonb NOT NULL
);

CREATE TABLE ledger.llm_call (
  id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  at             timestamptz NOT NULL DEFAULT now(),
  role           text NOT NULL,
  provider       text NOT NULL,
  model          text NOT NULL,
  template_sha   text,
  items          int,
  input_tokens   int,
  output_tokens  int,
  latency_ms     int NOT NULL,
  ok             boolean NOT NULL,
  error          text
);
CREATE INDEX llm_call_at ON ledger.llm_call (at DESC);
