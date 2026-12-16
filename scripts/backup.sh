#!/usr/bin/env bash
# Install a root-owned copy and run it through eduflow-backup.service.
set -Eeuo pipefail
umask 077
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
unset DOCKER_CONTEXT

: "${EDUFLOW_PROJECT_DIR:?Set EDUFLOW_PROJECT_DIR}"
: "${EDUFLOW_AUDIO_DIR:?Set EDUFLOW_AUDIO_DIR}"
: "${STATE_DIRECTORY:?Run with the systemd backup state directory}"
: "${RESTIC_REPOSITORY:?Set RESTIC_REPOSITORY}"
: "${RESTIC_PASSWORD:?Set RESTIC_PASSWORD}"

for tool in docker restic flock sha256sum realpath stat; do
    command -v "$tool" >/dev/null || { printf 'Missing tool: %s\n' "$tool" >&2; exit 1; }
done

checked_directory() {
    local directory="$1" canonical
    canonical="$(realpath -e -- "$directory")"
    if [[ "$directory" == / || "$directory" != "$canonical" || ! -d "$directory" ]]; then
        printf 'Use an existing, canonical directory without symlinks: %s\n' "$directory" >&2
        return 1
    fi
}

require_protected_directory() {
    local directory="$1" owner permissions
    while true; do
        read -r owner permissions < <(stat -c '%u %a' -- "$directory")
        if [[ "$owner" != 0 ]] || (( (8#$permissions & 8#022) != 0 )); then
            printf 'Backup paths need root-owned, non-writable parent directories: %s\n' "$directory" >&2
            return 1
        fi
        [[ "$directory" == / ]] && break
        directory="$(dirname -- "$directory")"
    done
}

project_dir="$EDUFLOW_PROJECT_DIR"
audio_dir="$EDUFLOW_AUDIO_DIR"
staging_dir="$STATE_DIRECTORY"
for directory in "$project_dir" "$audio_dir" "$staging_dir"; do
    checked_directory "$directory"
done
require_protected_directory "$(dirname -- "$project_dir")"
require_protected_directory "$(dirname -- "$audio_dir")"
require_protected_directory "$staging_dir"

if [[ "$staging_dir" == "$project_dir" || "$staging_dir" == "$project_dir/"* || "$project_dir" == "$staging_dir/"* ]]; then
    printf 'Keep backup staging outside the application checkout.\n' >&2
    exit 1
fi
if [[ "$audio_dir" == "$project_dir" || "$audio_dir" == "$project_dir/"* || "$project_dir" == "$audio_dir/"* ]]; then
    printf 'Keep production audio in a separate data directory.\n' >&2
    exit 1
fi
if [[ "$staging_dir" == "$audio_dir" || "$staging_dir" == "$audio_dir/"* || "$audio_dir" == "$staging_dir/"* ]]; then
    printf 'Keep backup staging outside the production audio directory.\n' >&2
    exit 1
fi

# Use only the local Docker daemon and its deployed containers. The checkout
# is a backup source, never a source of commands or Docker configuration.
docker_command=(docker --config /etc/eduflow/docker --host unix:///var/run/docker.sock)
actual_audio_dir="$("${docker_command[@]}" inspect --type container --format \
    '{{range .Mounts}}{{if and (eq .Destination "/srv/eduflow/uploads") (eq .Type "bind")}}{{println .Source}}{{end}}{{end}}' \
    eduflow-production-api-1)"
if [[ "$actual_audio_dir" != "$audio_dir" ]]; then
    printf 'EDUFLOW_AUDIO_DIR must match the running production API bind mount.\n' >&2
    exit 1
fi

require_staging_file() {
    local file="$1"
    if [[ -L "$file" || ( -e "$file" && ! -f "$file" ) ]]; then
        printf 'Expected a regular staging file: %s\n' "$file" >&2
        return 1
    fi
}

lockfile="$staging_dir/backup.lock"
require_staging_file "$lockfile"
exec 9>"$lockfile"
flock -n 9 || { printf 'A backup is already running.\n' >&2; exit 1; }

work_dir="$staging_dir/current"
mkdir -p -- "$work_dir"
checked_directory "$work_dir"
require_protected_directory "$work_dir"
for file in database.dump.partial database.dump database.dump.sha256; do
    require_staging_file "$work_dir/$file"
done
cleanup() {
    # Delete only the three known staging files, never user data or directories.
    rm -f -- "$work_dir/database.dump.partial" "$work_dir/database.dump" "$work_dir/database.dump.sha256"
}
trap cleanup EXIT

# Dump first, then read immutable audio files: later uploads may add harmless extra
# files, while every row in this DB snapshot already points to a fully saved file.
# If deletion/retention is introduced later, this ordering must be revisited.
"${docker_command[@]}" exec --user postgres eduflow-production-postgres-1 sh -c \
    'PGPASSWORD="$POSTGRES_PASSWORD" exec pg_dump --format=custom --no-owner --no-acl -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
    > "$work_dir/database.dump.partial"
test -s "$work_dir/database.dump.partial"
mv -- "$work_dir/database.dump.partial" "$work_dir/database.dump"
(cd -- "$work_dir" && sha256sum database.dump > database.dump.sha256)

restic backup --host eduflow-production --tag eduflow --one-file-system \
    --exclude "$project_dir/.git" \
    --exclude "$project_dir/.tools" \
    --exclude "$project_dir/.venv" \
    --exclude "$project_dir/.env.backup" \
    --exclude "$project_dir/backups" \
    --exclude '**/__pycache__' \
    --exclude '**/.pytest_cache' \
    --exclude '**/.mypy_cache' \
    --exclude '**/.ruff_cache' \
    -- "$work_dir" "$audio_dir" "$project_dir"

# Never prune if the repository check failed. Filters scope retention to this app.
restic check
restic forget --host eduflow-production --tag eduflow --group-by host,tags \
    --keep-daily 7 --keep-weekly 4 --keep-monthly 6 --prune
printf 'EduFlow backup and repository check completed.\n'
