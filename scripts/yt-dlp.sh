#!/usr/bin/env bash
# TTL-cached official GitHub nightly launcher; Python isolation prevents Nix PYTHONPATH shadowing it.
set -euo pipefail

ttl_hours="${SUMMARIZER_YTDLP_TTL_HOURS:-24}"
cache_dir="${SUMMARIZER_CACHE_DIR:-${HOME}/.cache/summarizer}"
stamp="${cache_dir}/yt-dlp-refresh.stamp"
force="${YTDLP_FORCE_REFRESH:-0}"

refresh_args=()
if [[ "$force" == "1" || "$ttl_hours" == "0" || ! -f "$stamp" ]]; then
    refresh_args=(--refresh)
else
    now=$(date +%s)
    # Try GNU stat (-c %Y) first because GNU `stat -f` inspects filesystems instead of formatting mtime.
    mtime=$(stat -c %Y "$stamp" 2>/dev/null || /usr/bin/stat -f %m "$stamp" 2>/dev/null || echo 0)
    if (( now - mtime >= ttl_hours * 3600 )); then
        refresh_args=(--refresh)
    fi
fi

if uv --no-config tool run --isolated ${refresh_args[@]+"${refresh_args[@]}"} \
    --from 'yt-dlp[default] @ https://github.com/yt-dlp/yt-dlp-nightly-builds/releases/latest/download/yt-dlp.tar.gz' \
    python -I -m yt_dlp --js-runtimes node "$@"; then
    if [[ ${#refresh_args[@]} -gt 0 ]]; then
        mkdir -p "$cache_dir"
        touch "$stamp"
    fi
else
    exit $?
fi
