# Postgres 16 (Alpine/musl) + pgvector, for the RAG feature.
#
# Why not pgvector/pgvector:pg16? That image is Debian (glibc). Our data directories were
# initialised by the Alpine image, i.e. with musl's collation, which orders text bytewise.
# glibc's en_US.UTF-8 orders it differently, and because musl reports no collation version
# Postgres has nothing to compare and gives NO warning: every btree index on a text column
# would silently stop matching its table. Same libc = same on-disk ordering = no REINDEX.
# (Also: Alpine's postgres user is uid 70, Debian's is 999 — the data dirs are owned by 70.)
#
# Why not `apk add postgresql-pgvector`? That package is built against Alpine's own
# postgresql16 package (/usr/lib/postgresql16), not the /usr/local build in the official
# image, so its .so and SQL files land where this server never looks.
#
# FROM resolves to the postgres:16-alpine already in the local image store unless the build
# is run with --pull. Keep it that way on prod: then the new image has exactly the same
# Postgres minor, Alpine release and ICU as the container it replaces.
ARG PG_BASE_IMAGE=postgres:16-alpine
FROM ${PG_BASE_IMAGE}

# Pinned by tag AND by commit, so a moved tag fails the build instead of shipping other code.
ARG PGVECTOR_VERSION=v0.8.7
ARG PGVECTOR_COMMIT=f37c13f68b57d2c3472b2214fbcff699d6d34876

# OPTFLAGS=""   : no -march=native, so the image does not depend on the CPU it was built on
#                 (pgvector still dispatches SIMD distance functions at runtime on x86-64).
# with_llvm=no  : the official image is built --with-llvm, so PGXS would otherwise want the
#                 exact clang/llvm it was built with to emit JIT bitcode. Without it the
#                 functions are simply called rather than JIT-inlined.
RUN set -eux; \
    apk add --no-cache --virtual .pgvector-build-deps build-base git; \
    git clone --depth 1 --branch "$PGVECTOR_VERSION" https://github.com/pgvector/pgvector.git /tmp/pgvector; \
    test "$(git -C /tmp/pgvector rev-parse HEAD)" = "$PGVECTOR_COMMIT"; \
    make -C /tmp/pgvector OPTFLAGS="" with_llvm=no; \
    make -C /tmp/pgvector OPTFLAGS="" with_llvm=no install; \
    rm -rf /tmp/pgvector; \
    apk del --no-network .pgvector-build-deps; \
    test -f "$(pg_config --sharedir)/extension/vector.control"; \
    test -f "$(pg_config --pkglibdir)/vector.so"
