-- Read-only integrity snapshot. Run it before and after any change to the postgres image and
-- diff the two outputs; they must be identical. Prints no row data, only counts and hashes.
--   docker exec -i potatoai_postgres psql -U <POSTGRES_USER> -d <db> -q -v ON_ERROR_STOP=1 < postgres/snapshot.sql
-- Lines: database collation (datcollversion is null on musl: Postgres CANNOT warn about a libc
-- change, which is why this image must stay Alpine); users count + hash; exact row counts of
-- every table; bt_index_check over every public btree index (fails loudly on index/collation
-- mismatch). amcheck is created inside a transaction that is rolled back, so nothing persists.
\pset footer off
\a
\t
select 'collation', datcollate, datctype, datlocprovider::text, coalesce(datcollversion,'null') from pg_database where datname = current_database();
select 'users', count(*), md5(string_agg(u::text, '|' order by id)) from users u;
create temp table _c(t text, n bigint);
do $$ declare r record; n bigint; begin
  for r in select schemaname, relname from pg_stat_user_tables order by 1,2 loop
    execute format('select count(*) from %I.%I', r.schemaname, r.relname) into n;
    insert into _c values (r.schemaname||'.'||r.relname, n);
  end loop; end $$;
select 'tables', count(*), sum(n), md5(string_agg(t||'='||n, ',' order by t)) from _c;
begin;
create extension if not exists amcheck;
select 'amcheck_btree_ok', count(*) from (
  select bt_index_check(c.oid, true) from pg_index i join pg_class c on c.oid = i.indexrelid
  join pg_am a on a.oid = c.relam join pg_namespace n on n.oid = c.relnamespace
  where a.amname = 'btree' and n.nspname = 'public' and c.relpersistence <> 't') x;
rollback;
