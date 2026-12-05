#!/bin/sh
set -eu
umask 077

backup_dir=/srv/projects/data/ficbook_downloader_bot/postgres-backups
install -d -m 0700 "$backup_dir"

archive=$(mktemp "$backup_dir/ficbook_bot-$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX.dump.partial")
trap 'rm -f "$archive"' EXIT
trap 'exit 1' HUP INT TERM

docker exec ficbook-postgres pg_dump -U postgres -Fc -d ficbook_bot > "$archive"
docker exec -i ficbook-postgres pg_restore --list < "$archive" > /dev/null

backup=${archive%.partial}
mv -- "$archive" "$backup"
printf 'Created PostgreSQL backup: %s\n' "$backup"

find "$backup_dir" -maxdepth 1 -type f -name 'ficbook_bot-*.dump' -mtime +13 -delete
