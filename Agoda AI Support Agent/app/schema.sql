-- 知識庫（Retrieval Service 讀；Ingestion worker 寫）。{dim} 由 EMBED_DIM 帶入。
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS kb_documents (
  name          text PRIMARY KEY,           -- faq.md、hotel_H001.md…（= S3 object key）
  version       integer NOT NULL,
  content_hash  text NOT NULL,
  sections      integer NOT NULL,
  updated_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS kb_chunks (
  id            text NOT NULL,              -- 引用 id：faq.md#refund-timeline
  version       integer NOT NULL,           -- write-then-delete：新版寫完才刪舊版
  doc           text NOT NULL,
  title         text NOT NULL,
  path          jsonb NOT NULL,
  type          text NOT NULL,              -- faq | policy | promo | directory | hotel_policy
  hotel_id      text,                       -- metadata filter
  policy_type   text,
  content       text NOT NULL,
  content_hash  text NOT NULL,              -- 內容沒變就沿用舊 embedding，不重算
  embedding     vector({dim}) NOT NULL,
  PRIMARY KEY (id, version)
);
CREATE INDEX IF NOT EXISTS kb_chunks_doc ON kb_chunks (doc, version);
CREATE INDEX IF NOT EXISTS kb_chunks_hotel ON kb_chunks (hotel_id);
-- 段落數百萬時才需要；這裡留著示範（cosine）
CREATE INDEX IF NOT EXISTS kb_chunks_hnsw ON kb_chunks USING hnsw (embedding vector_cosine_ops);

-- 知識庫是用哪個 embedding 模型建的（換模型 → init 會清掉重建）
CREATE TABLE IF NOT EXISTS kb_meta (
  key    text PRIMARY KEY,
  value  text NOT NULL
);

CREATE TABLE IF NOT EXISTS kb_wiki (
  id            text PRIMARY KEY,           -- wiki:pets-overview
  title         text NOT NULL,
  keywords      text NOT NULL,
  summary       text NOT NULL,
  evidence      jsonb NOT NULL,             -- 引用的原文 section id（引用權威仍是原文）
  updated_at    timestamptz NOT NULL DEFAULT now()
);

-- 訂房 / 退款（Booking Service）
CREATE TABLE IF NOT EXISTS hotels (
  id                text PRIMARY KEY,
  name              text NOT NULL,
  city              text NOT NULL,
  price             integer NOT NULL,
  free_cancel_days  integer NOT NULL,       -- Policy Engine 讀結構化欄位，不讀知識庫文字
  late_refund_pct   integer NOT NULL,
  aliases           jsonb NOT NULL DEFAULT '[]'  -- 簡稱（「晨曦」→ H001），Query Processor 認飯店用
);

CREATE TABLE IF NOT EXISTS bookings (
  id          text PRIMARY KEY,
  user_id     text NOT NULL,
  hotel_id    text NOT NULL REFERENCES hotels(id),
  check_in    date NOT NULL,
  nights      integer NOT NULL,
  total       integer NOT NULL,
  plan        text NOT NULL,                -- free_cancel | non_refundable
  status      text NOT NULL,                -- confirmed | cancelled
  paid_with   text NOT NULL
);
CREATE INDEX IF NOT EXISTS bookings_user ON bookings (user_id);

CREATE SEQUENCE IF NOT EXISTS refund_seq;
CREATE TABLE IF NOT EXISTS refunds (
  id               text PRIMARY KEY,        -- RF001
  booking_id       text NOT NULL REFERENCES bookings(id),
  user_id          text NOT NULL,
  amount           integer NOT NULL,
  pct              integer NOT NULL,
  rule             text NOT NULL,
  source           text NOT NULL,           -- 依據的政策段落（引用）
  idempotency_key  text NOT NULL UNIQUE,    -- refund:<booking_id>：同一筆訂單只會有一筆退款
  status           text NOT NULL,           -- proposed | needs_review | processing | done | expired
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now()
);

-- 假的 Payment Service：用 idempotency key 當主鍵，重送也只扣一次
CREATE TABLE IF NOT EXISTS payments (
  idempotency_key  text PRIMARY KEY,
  refund_id        text NOT NULL,
  amount           integer NOT NULL,
  created_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS tickets (
  id          text PRIMARY KEY,
  user_id     text NOT NULL,
  reason      text NOT NULL,
  summary     text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE SEQUENCE IF NOT EXISTS ticket_seq START 101;

CREATE TABLE IF NOT EXISTS audit_log (
  id       bigserial PRIMARY KEY,
  at       timestamptz NOT NULL DEFAULT now(),
  user_id  text,
  event    text NOT NULL,
  detail   text NOT NULL
);
