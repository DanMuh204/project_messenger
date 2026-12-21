#!/bin/sh
set -eu
umask 077
cd /copies
stamp="$(date -u +%Y%m%dT%H%M%SZ)-$HOSTNAME"
tmp=".partial-$stamp"
mkdir "$tmp"
# User deletion is not supported. Capture chat first so authors already exist in auth.
for db in chat auth; do
    pg_dump -d "${db}_db" --no-owner --no-acl -Fc -f "$tmp/$db.dump"
    pg_restore --list "$tmp/$db.dump" >/dev/null
done
(
    cd "$tmp"
    printf '{"id":"%s","finished":"%s","postgres":17,"revision":"%s"}\n' \
        "$stamp" "$(date -u +%FT%TZ)" "$REVISION" > manifest.json
    sha256sum chat.dump auth.dump manifest.json > SHA256SUMS
    sha256sum -c SHA256SUMS
)
mv "$tmp" "$stamp"
echo "Completed $stamp"
# Only completed sets owned by this job. Never follow links.
find . -mindepth 1 -maxdepth 1 -type d -name '20??????T??????Z-step6-copy-*' -mmin +10080 \
    -exec sh -ec 'for d do [ ! -f "$d/SHA256SUMS" ] || rm -rf -- "$d"; done' sh {} +
