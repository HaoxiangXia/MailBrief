#!/usr/bin/env bash
#
# MailBrief literal environment loader.
#
# Usage (source it, from the repository root):
#   . scripts/load_env.sh [PATH]
#
# PATH defaults to deploy/.env next to this script's repository. When executed
# rather than sourced, exports happen in the subshell and are lost.
#
# Values are parsed literally, exactly like scripts/phase0_check.sh: KEY=value
# per line, no shell expansion, no command substitution, no word splitting.
# A matching pair of surrounding single or double quotes is stripped.
# Keys already present in the environment are not overwritten.
# This script never prints values.

_mailbrief_load_env() {
    local file="${1:-}" root line key value

    if [[ -z "$file" ]]; then
        root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)" || return 1
        file="$root/deploy/.env"
    fi
    if [[ ! -r "$file" ]]; then
        printf 'load_env: cannot read %s\n' "$file" >&2
        return 1
    fi

    while IFS= read -r line || [[ -n "$line" ]]; do
        line=${line%$'\r'}
        [[ "$line" =~ ^[[:space:]]*$ ]] && continue
        [[ "$line" =~ ^[[:space:]]*# ]] && continue
        [[ "$line" != *=* ]] && continue
        key=${line%%=*}
        value=${line#*=}
        key="${key#"${key%%[![:space:]]*}"}"
        key="${key%"${key##*[![:space:]]}"}"
        key=${key#export }
        key="${key#"${key%%[![:space:]]*}"}"
        if [[ ! "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
            printf 'load_env: %s: invalid variable name, skipped\n' "$file" >&2
            continue
        fi
        if [[ ${#value} -ge 2 ]]; then
            if [[ "${value:0:1}" == '"' && "${value: -1}" == '"' ]]; then
                value=${value:1:${#value}-2}
            elif [[ "${value:0:1}" == "'" && "${value: -1}" == "'" ]]; then
                value=${value:1:${#value}-2}
            fi
        fi
        if [[ -z ${!key+x} ]]; then
            printf -v "$key" '%s' "$value"
            export "$key"
        fi
    done < "$file"
    return 0
}

_mailbrief_load_env "${1:-}"
