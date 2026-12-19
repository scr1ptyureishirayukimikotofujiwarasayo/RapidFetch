#!/usr/bin/env bash
# Uninstall RapidFetch for the current user. No sudo required.
set -euo pipefail

usage() {
    cat <<'EOF'
Usage: ./uninstall.sh [--purge]

Removes the installed RapidFetch app.py, the ~/.local/bin/rapidfetch launcher,
and the rapidfetch.desktop entry. Directories are removed only if they are
empty. history.json is preserved by default.

  --purge   Also delete the whole installed application data directory,
            including history.json. Requires an interactive "yes" unless
            RAPIDFETCH_UNINSTALL_PURGE=YES is set.
  -h, --help
            Show this help.
EOF
}

PURGE=0
for arg in "$@"; do
    case "$arg" in
        --purge)
            PURGE=1
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            printf 'Error: unknown option: %s\n\n' "$arg" >&2
            usage >&2
            exit 2
            ;;
    esac
done

if [ -z "${HOME:-}" ]; then
    printf 'Error: HOME is not set.\n' >&2
    exit 1
fi

# Follow the XDG Base Directory spec: ignore empty or relative XDG_DATA_HOME.
DATA_HOME="${XDG_DATA_HOME:-}"
case "$DATA_HOME" in
    /*) ;;
    *) DATA_HOME="$HOME/.local/share" ;;
esac

APP_DIR="$DATA_HOME/rapidfetch"
APP_FILE="$APP_DIR/app.py"
HISTORY_FILE="$APP_DIR/history.json"
BIN_DIR="$HOME/.local/bin"
LAUNCHER="$BIN_DIR/rapidfetch"
APPLICATIONS_DIR="$DATA_HOME/applications"
DESKTOP_FILE="$APPLICATIONS_DIR/rapidfetch.desktop"

CONFIRMED_PURGE=0
if [ "$PURGE" -eq 1 ]; then
    if [ "${RAPIDFETCH_UNINSTALL_PURGE:-}" = "YES" ]; then
        CONFIRMED_PURGE=1
    else
        printf 'PURGE will permanently delete the entire RapidFetch data directory:\n  %s\n' "$APP_DIR"
        printf 'This includes history.json and any other files stored there.\n'
        REPLY=""
        if ! IFS= read -r -p 'Type "yes" to continue: ' REPLY; then
            printf '\nNo confirmation received; aborting without changing anything.\n' >&2
            exit 1
        fi
        case "$REPLY" in
            yes|YES|Yes)
                CONFIRMED_PURGE=1
                ;;
            *)
                printf 'Purge not confirmed; the data directory will be kept.\n'
                ;;
        esac
    fi
fi

remove_file() {
    target="$1"
    if [ -e "$target" ] || [ -L "$target" ]; then
        rm -f -- "$target"
        printf 'Removed %s\n' "$target"
    else
        printf 'Not installed: %s\n' "$target"
    fi
}

remove_dir_if_empty() {
    target="$1"
    if [ -d "$target" ] && rmdir -- "$target" 2>/dev/null; then
        printf 'Removed empty directory %s\n' "$target"
    fi
}

remove_file "$APP_FILE"
remove_file "$LAUNCHER"
remove_file "$DESKTOP_FILE"

if command -v update-desktop-database >/dev/null 2>&1 && [ -d "$APPLICATIONS_DIR" ]; then
    update-desktop-database "$APPLICATIONS_DIR" >/dev/null 2>&1 || true
fi

if [ "$CONFIRMED_PURGE" -eq 1 ]; then
    case "$APP_DIR" in
        ""|"/"|"$HOME"|"$HOME/")
            printf 'Error: refusing to purge unsafe path: %s\n' "$APP_DIR" >&2
            exit 1
            ;;
    esac
    if [ -e "$APP_DIR" ] || [ -L "$APP_DIR" ]; then
        rm -rf -- "$APP_DIR"
        printf 'Removed data directory %s\n' "$APP_DIR"
    else
        printf 'Data directory not present: %s\n' "$APP_DIR"
    fi
else
    remove_dir_if_empty "$APP_DIR"
    if [ -e "$HISTORY_FILE" ]; then
        printf 'Preserved history: %s\n' "$HISTORY_FILE"
    fi
fi

remove_dir_if_empty "$BIN_DIR"
remove_dir_if_empty "$APPLICATIONS_DIR"

printf 'RapidFetch uninstalled.\n'
