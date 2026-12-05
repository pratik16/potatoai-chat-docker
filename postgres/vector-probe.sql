-- pgvector smoke test. Everything happens inside a transaction that is rolled back, so the
-- `vector` extension is NOT left installed: creating it stays the job of the backend migration.
-- The last line must print 0 if the extension did not exist beforehand.
--   docker exec -i potatoai_postgres psql -U <POSTGRES_USER> -d <db> -q < postgres/vector-probe.sql
\set ON_ERROR_STOP 1
begin;
create extension if not exists vector;
select extversion from pg_extension where extname = 'vector';
create table _rag_probe (id bigserial primary key, embedding vector(3));
insert into _rag_probe (embedding) select ('[' || random() || ',' || random() || ',' || random() || ']')::vector from generate_series(1, 500);
create index on _rag_probe using hnsw (embedding vector_cosine_ops);
set local enable_seqscan = off;
explain (costs off) select id from _rag_probe order by embedding <=> '[1,2,3]' limit 5;
select '[1,2,3]'::vector <-> '[1,2,4]'::vector as l2, '[1,2,3]'::vector <=> '[1,2,4]'::vector as cosine;
rollback;
select count(*) as vector_ext_left_behind from pg_extension where extname = 'vector';
