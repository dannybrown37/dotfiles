#!/usr/bin/env bash
# @doc Backs the git sync alias in config/.gitconfig | git sync
# Fast-forward every main clone under a root (default ~/projects) and delete local branches
# whose PR has merged. Never merges, rebases or touches uncommitted work.
set -uo pipefail

if [ "${1:-}" = "--version" ]; then
    echo "git-sync 1.0.0"
    exit 0
fi

root="${1:-$HOME/projects}"

sync_repo() {
    local repo=$1 name=${1%/}
    name=${name##*/}
    local -a notes=()
    git -C "$repo" remote get-url origin >/dev/null 2>&1 || return 0

    if ! git -C "$repo" fetch --quiet --prune origin 2>/dev/null; then
        echo "$name: fetch failed"
        return 0
    fi

    local main
    main=$(git -C "$repo" symbolic-ref --short refs/remotes/origin/HEAD 2>/dev/null)
    main=${main#origin/}
    main=${main:-main}
    git -C "$repo" show-ref --verify --quiet "refs/heads/$main" || return 0

    local merged
    merged=$(cd "$repo" && gh pr list --state merged --limit 200 \
        --json headRefName,headRefOid -q '.[] | "\(.headRefName) \(.headRefOid)"' 2>/dev/null)

    is_merged() {
        local branch=$1 tip pr_branch pr_tip
        tip=$(git -C "$repo" rev-parse "refs/heads/$branch")
        while read -r pr_branch pr_tip; do
            [ "$pr_branch" = "$branch" ] || continue
            [ "$tip" = "$pr_tip" ] && return 0
            git -C "$repo" merge-base --is-ancestor "$tip" "$pr_tip" 2>/dev/null && return 0
        done <<<"$merged"
        return 1
    }

    local dirty="" current
    [ -n "$(git -C "$repo" status --porcelain)" ] && dirty=1
    current=$(git -C "$repo" branch --show-current)

    if [ -n "$current" ] && [ "$current" != "$main" ] && [ -z "$dirty" ] && is_merged "$current"; then
        git -C "$repo" switch --quiet "$main" && current=$main
    fi

    local before after
    before=$(git -C "$repo" rev-parse "$main")
    if [ "$current" = "$main" ]; then
        if [ -n "$dirty" ]; then
            notes+=("skipped, uncommitted changes")
        elif ! git -C "$repo" merge --ff-only --quiet "origin/$main" 2>/dev/null; then
            notes+=("$main has diverged from origin")
        fi
    elif ! git -C "$repo" fetch --quiet origin "$main:$main" 2>/dev/null; then
        notes+=("$main has diverged from origin")
    fi
    after=$(git -C "$repo" rev-parse "$main")
    if [ "$before" != "$after" ]; then
        notes+=("$main +$(git -C "$repo" rev-list --count "$before..$after")")
    fi

    local branch
    while read -r branch; do
        if [ -n "$branch" ] && [ "$branch" != "$main" ] && is_merged "$branch" &&
            git -C "$repo" branch --quiet -D "$branch" 2>/dev/null; then
            notes+=("deleted $branch")
        fi
    done < <(git -C "$repo" for-each-ref --format='%(refname:short)' refs/heads)

    if [ ${#notes[@]} -eq 0 ]; then
        echo "="
    else
        local line="$name: ${notes[0]}" note
        for note in "${notes[@]:1}"; do line+="; $note"; done
        echo "$line"
    fi
}
export -f sync_repo

repos=()
for dir in "$root"/*/; do
    [ -d "$dir/.git" ] && repos+=("$dir")
done

# shellcheck disable=SC2016
out=$(printf '%s\0' "${repos[@]}" | xargs -0 -P8 -I{} bash -c 'sync_repo "$1"' _ {})
grep -v '^=$' <<<"$out" | sort
echo "$(grep -c '^=$' <<<"$out") repos up to date"
