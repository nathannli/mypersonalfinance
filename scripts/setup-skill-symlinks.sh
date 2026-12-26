#!/usr/bin/env bash
set -euo pipefail

repo_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
source_dir="$HOME/SyncThing/repo-specific-skills/personal/mypersonalfinance"
destinations=(
    "$repo_root/.pi/skills"
    "$repo_root/.claude/skills"
    "$repo_root/.agents/skills"
)

if [[ ! -d "$source_dir" ]]; then
    printf 'Source directory not found: %s\n' "$source_dir" >&2
    exit 1
fi

status=0
link() {
    local source=$1 destination=$2
    if [[ -L "$destination" && "$(readlink "$destination")" == "$source" ]]; then
        return
    fi
    if [[ -e "$destination" || -L "$destination" ]]; then
        printf 'Refusing to replace %s\n' "$destination" >&2
        status=1
    elif ! ln -s -n -- "$source" "$destination"; then
        status=1
    fi
}

for destination in "${destinations[@]}"; do
    mkdir -p -- "$(dirname -- "$destination")"
    if [[ -d "$destination" && ! -L "$destination" ]]; then
        # Other tools' skills live here, so add ours beside them. Rerun after
        # adding a skill to the source directory.
        for skill in "$source_dir"/*/; do
            link "${skill%/}" "$destination/$(basename -- "$skill")"
        done
    else
        link "$source_dir" "$destination"
    fi
done
exit "$status"
