#!/bin/sh
# 由 Compose 在数据库容器内运行，空卷与已有卷走同一路径。
set -eu
umask 077
file=/run/pgmonitor/password

# 首次建库的临时 PostgreSQL 只开 Unix 套接字，等正式实例接受 TCP 连接再操作。
attempt=0
until pg_isready -q -t 1 -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"; do
    attempt=$((attempt + 1))
    if [ "$attempt" -ge 45 ]; then
        echo '监控账号初始化等待 PostgreSQL 就绪超时' >&2
        exit 1
    fi
    sleep 1
done

admin() {
    psql -X -q -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" "$@"
}

# 不接管旧卷中可能已存在的同名业务账号。
admin <<'SQL'
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'microsre_monitor') THEN
        CREATE ROLE microsre_monitor LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
            NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 5;
        COMMENT ON ROLE microsre_monitor IS 'MicroSRE postgres-exporter';
    ELSIF EXISTS (
        SELECT FROM pg_roles WHERE rolname = 'microsre_monitor'
        AND (shobj_description(oid, 'pg_authid') IS DISTINCT FROM 'MicroSRE postgres-exporter'
             OR rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
    ) THEN
        RAISE EXCEPTION 'unexpected existing monitor role';
    END IF;
    ALTER ROLE microsre_monitor SET default_transaction_read_only = on;
    GRANT pg_monitor TO microsre_monitor;
END $$;
SQL

# 独立随机口令不进 Compose 环境、命令行或 SQL 文本。psql 在客户端加密后发送。
if [ ! -s "$file" ]; then
    openssl rand -hex 32 > "$file.tmp"
    chown 65534:65534 "$file.tmp"
    chmod 0400 "$file.tmp"
    mv "$file.tmp" "$file"
fi
if ! { cat "$file"; cat "$file"; } | admin -c '\password microsre_monitor' 2>/dev/null; then
    echo '无法设置监控账号口令' >&2
    exit 1
fi
