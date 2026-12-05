#!/bin/sh
# Attribution gate: the single source of the blocked patterns. Every layer
# (commit hooks, push hook, CI) runs this program. The script, LICENSE and
# README.md are exempt from the content rule because the license must name the
# party it excludes and the README states that policy. The script's exemption
# follows its running physical path, so it survives a rename. Nothing else is
# exempt.
set -eu

# Lowercase. The company name is rename-proof — domains, emails, URLs, and
# package scopes carry it — and other tools are deliberately absent.
BLOCKED_LIST='anthropic
claude code
claude-
claude.ai
claude.com
claude desktop
generated with claude'

self=$0
case "$self" in
    /*) ;;
    *) self=$(pwd -P)/$self ;;
esac
# Physical paths on both sides: this box reaches the repo through a
# symlink, and a logical self against a physical top would never match.
self=$(cd "$(dirname "$self")" && pwd -P)/$(basename "$self")
top=$(cd "$(git rev-parse --show-toplevel)" && pwd -P)
cd "$top"
self_rel=${self#"$top"/}
if [ "$self_rel" = "$self" ]; then
    self_rel=
fi

fail() {
    printf 'attribution gate: %s\n' "$*" >&2
    exit 1
}

check_text() { # $1 = label; content on stdin
    label=$1
    lc=$(cat | tr '[:upper:]' '[:lower:]')
    while IFS= read -r tok; do
        case "$lc" in
            *"$tok"*) fail "$label contains a blocked string: $tok" ;;
        esac
    done <<PATTERNS
$BLOCKED_LIST
PATTERNS
}

check_content() { # $1 = tree-ish, empty = the index
    tree=$1
    set --
    while IFS= read -r tok; do
        set -- "$@" -e "$tok"
    done <<PATTERNS
$BLOCKED_LIST
PATTERNS
    set +e
    if [ -n "$tree" ]; then
        if [ -n "$self_rel" ]; then
            matches=$(git grep -iIl -F "$@" "$tree" -- . \
                ':(exclude)LICENSE' ':(exclude)README.md' ":(exclude)$self_rel")
        else
            matches=$(git grep -iIl -F "$@" "$tree" -- . \
                ':(exclude)LICENSE' ':(exclude)README.md')
        fi
    else
        if [ -n "$self_rel" ]; then
            matches=$(git grep -iIl --cached -F "$@" -- . \
                ':(exclude)LICENSE' ':(exclude)README.md' ":(exclude)$self_rel")
        else
            matches=$(git grep -iIl --cached -F "$@" -- . \
                ':(exclude)LICENSE' ':(exclude)README.md')
        fi
    fi
    rc=$?
    set -e
    if [ "$rc" -gt 1 ]; then
        fail "content scan failed (git grep exit $rc)"
    fi
    if [ -n "$matches" ]; then
        fail "blocked string in content: $matches"
    fi
}

check_idents() {
    printf '%s\n%s\n' "$(git var GIT_AUTHOR_IDENT)" "$(git var GIT_COMMITTER_IDENT)" |
        check_text "commit identity"
}

# Only trailer lines count: message and PR prose are free expression, so the
# gate reads exactly the structure a platform would credit.
check_credits() { # $1 = label; message or PR text on stdin
    label=$1
    credits=$(
        tr '[:upper:]' '[:lower:]' | while IFS= read -r line; do
            case "$line" in
                co-authored-by:*) printf '%s\n' "$line" ;;
            esac
        done
    )
    printf '%s\n' "$credits" | check_text "$label credit trailer"
}

check_commit() {
    sha=$1
    idents=$(git log -1 --format='%an <%ae>%n%cn <%ce>' "$sha")
    printf '%s\n' "$idents" | check_text "commit $sha identity"
    git log -1 --format='%s%n%b' "$sha" | check_credits "commit $sha"
    check_content "$sha"
}

check_range() {
    old=$1
    new=$2
    case "$old" in
        *[!0]*) ;;
        *) old= ;;
    esac
    if [ -n "$old" ] && ! git cat-file -e "$old^{commit}" 2>/dev/null; then
        old=
    fi
    if [ -n "$old" ]; then
        list=$(git rev-list "$old..$new")
    else
        list=$(git rev-list "$new")
    fi
    for sha in $list; do
        check_commit "$sha"
    done
}

mode=${1:-}
if [ -z "$mode" ]; then
    fail "usage: check-attribution.sh staged|commit|range|push|text|credits|tree"
fi
shift

case "$mode" in
    staged)
        check_idents
        check_content ""
        ;;
    commit)
        for sha in "$@"; do
            check_commit "$sha"
        done
        ;;
    range)
        check_range "$1" "$2"
        ;;
    push)
        while read -r lref lsha rref rsha; do
            printf '%s\n' "$lref" | check_text "ref name"
            case "$lsha" in
                *[!0]*) check_range "$rsha" "$lsha" ;;
            esac
        done
        ;;
    text)
        printf '%s\n' "$2" | check_text "$1"
        ;;
    credits)
        check_credits "$1"
        ;;
    tree)
        check_content ""
        ;;
    *)
        fail "unknown mode: $mode"
        ;;
esac
