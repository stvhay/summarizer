#!/usr/bin/env bash
# Read-only structural check. Does not prove full decode or subtitle fidelity.
set -euo pipefail

audio_only=0
no_subtitles=0
archive=""

for arg in "$@"; do
    case "$arg" in
        --no-subtitles)
            no_subtitles=1
            ;;
        --audio-only)
            audio_only=1
            ;;
        -*)
            echo 'Usage: bash scripts/verify-archive.sh ARCHIVE [--no-subtitles] [--audio-only]' >&2
            exit 2
            ;;
        *)
            if [[ -n "$archive" ]]; then
                echo 'Usage: bash scripts/verify-archive.sh ARCHIVE [--no-subtitles] [--audio-only]' >&2
                exit 2
            fi
            archive=$arg
            ;;
    esac
done

if [[ -z "$archive" ]]; then
    echo 'Usage: bash scripts/verify-archive.sh ARCHIVE [--no-subtitles] [--audio-only]' >&2
    exit 2
fi

[[ -s "$archive" ]] || { echo "Missing or empty archive: $archive" >&2; exit 1; }
format=$(ffprobe -v error -show_entries format=format_name -of default=nw=1:nk=1 "$archive")
[[ ",$format," == *,matroska,* ]] || { echo 'Archive must be Matroska' >&2; exit 1; }
streams=$(ffprobe -v error -show_entries stream=codec_type -of csv=p=0 "$archive")

if [[ $audio_only -eq 1 ]]; then
    required='audio subtitle'
    [[ $no_subtitles -eq 0 ]] || required='audio'
else
    required='video audio subtitle'
    [[ $no_subtitles -eq 0 ]] || required='video audio'
fi

for kind in $required; do
    grep -qx "$kind" <<< "$streams" || { echo "Archive missing $kind stream" >&2; exit 1; }
done
printf 'PASS: archive structure (%s): %s\n' "$required" "$archive"
