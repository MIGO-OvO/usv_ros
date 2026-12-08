#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "$SCRIPT_DIR/common_env.sh"

log_import() {
    echo "[usvimport] $*"
}

usage() {
    cat <<EOF
Usage:
  usvimport [bundle_path] [--build] [--restart] [--auto-stash] [--allow-dirty]

Default bundle_path: ~/usv_ros_update.bundle

Examples:
  usvoff
  usvimport
  usvbuild
  usvon

  usvimport ~/usv_ros_update.bundle --auto-stash --build --restart

Options:
  --build        run catkin_make after importing
  --restart      stop before import, start after import
  --auto-stash   back up local changes (including untracked files) with git stash before importing
  --allow-dirty  allow local uncommitted files (not recommended)
EOF
}

main() {
    local BUNDLE_PATH="$HOME/usv_ros_update.bundle"
    local BUNDLE_SET="false"
    local PARSE_OPTS="true"
    local REMOTE_REF="${USV_IMPORT_REF:-refs/usv/import}"
    local DO_BUILD="false"
    local DO_RESTART="false"
    local ALLOW_DIRTY="false"
    local AUTO_STASH="false"

    while [[ $# -gt 0 ]]; do
        if [[ "$PARSE_OPTS" == "true" ]]; then
            case "$1" in
                --)
                    PARSE_OPTS="false"
                    shift
                    continue
                    ;;
                --build)
                    DO_BUILD="true"
                    shift
                    continue
                    ;;
                --restart)
                    DO_RESTART="true"
                    shift
                    continue
                    ;;
                --auto-stash)
                    AUTO_STASH="true"
                    shift
                    continue
                    ;;
                --allow-dirty)
                    ALLOW_DIRTY="true"
                    shift
                    continue
                    ;;
                -h|--help)
                    usage
                    return 0
                    ;;
                -*)
                    log_import "ERROR: unknown option: $1"
                    return 2
                    ;;
            esac
        fi

        if [[ "$BUNDLE_SET" == "true" ]]; then
            log_import "ERROR: unexpected argument: $1"
            return 2
        fi
        BUNDLE_PATH="$1"
        BUNDLE_SET="true"
        shift
    done

    if [[ "$BUNDLE_PATH" == "~/"* ]]; then
        BUNDLE_PATH="$HOME/${BUNDLE_PATH:2}"
    fi
    if [[ "$BUNDLE_PATH" == -* ]]; then
        BUNDLE_PATH="./$BUNDLE_PATH"
    fi
    BUNDLE_PATH="$(readlink -f -- "$BUNDLE_PATH" 2>/dev/null || printf '%s' "$BUNDLE_PATH")"
    if [[ ! -f "$BUNDLE_PATH" ]]; then
        log_import "ERROR: bundle not found: $BUNDLE_PATH"
        return 2
    fi

    local BEFORE_HEAD BEFORE_HEAD_FULL
    BEFORE_HEAD="$(git -C "$PKG_DIR" rev-parse --short HEAD 2>/dev/null || echo unknown)"
    BEFORE_HEAD_FULL="$(git -C "$PKG_DIR" rev-parse HEAD 2>/dev/null || echo "$BEFORE_HEAD")"
    log_import "repo=$PKG_DIR"
    log_import "before_head=$BEFORE_HEAD ($BEFORE_HEAD_FULL)"
    log_import "bundle=$BUNDLE_PATH"

    local LOCK_OPEN="false"
    release_lock() {
        if [[ "${LOCK_OPEN:-false}" == "true" ]]; then
            exec 9>&-
            LOCK_OPEN="false"
        fi
    }
    trap release_lock RETURN EXIT
    if command -v flock >/dev/null 2>&1; then
        ensure_run_dirs
        exec 9>"$RUN_DIR/hotspot_import.lock"
        if ! flock -n 9; then
            exec 9>&-
            log_import "ERROR: another hotspot import is already running"
            return 1
        fi
        LOCK_OPEN="true"
    fi

    local git_dir marker
    git_dir="$(git -C "$PKG_DIR" rev-parse --git-dir 2>/dev/null || true)"
    if [[ -n "$git_dir" ]]; then
        [[ "$git_dir" != /* ]] && git_dir="$PKG_DIR/$git_dir"
        for marker in MERGE_HEAD REBASE_HEAD CHERRY_PICK_HEAD REVERT_HEAD rebase-merge rebase-apply; do
            if [[ -e "$git_dir/$marker" ]]; then
                log_import "ERROR: repo has unfinished git operation ($marker): resolve or abort before importing"
                return 1
            fi
        done
    fi

    log_import "verify bundle"
    git -C "$PKG_DIR" bundle verify "$BUNDLE_PATH"

    if [[ "$ALLOW_DIRTY" != "true" && "$AUTO_STASH" != "true" ]]; then
        local pre_status
        pre_status="$(git -C "$PKG_DIR" -c core.fileMode=false status --porcelain --untracked-files=all)"
        if [[ -n "$pre_status" ]]; then
            log_import "ERROR: local repo has uncommitted changes: $PKG_DIR"
            log_import "Run git status, commit/stash changes, or pass --auto-stash."
            return 1
        fi
    fi

    log_import "fetch bundle -> $REMOTE_REF"
    git -C "$PKG_DIR" fetch "$BUNDLE_PATH" "+HEAD:$REMOTE_REF"

    if ! git -C "$PKG_DIR" merge-base --is-ancestor HEAD "$REMOTE_REF"; then
        log_import "ERROR: bundle commit is not a fast-forward from current HEAD ($BEFORE_HEAD); refusing to stop running system"
        return 1
    fi

    if [[ "$DO_RESTART" == "true" ]]; then
        bash "$SCRIPT_DIR/stop_usv_all.sh" 9>&-
    else
        if [[ -f "$RUN_DIR/usv_system.pid" ]]; then
            local pid
            pid="$(cat "$RUN_DIR/usv_system.pid" 2>/dev/null || true)"
            if [[ -n "$pid" ]] && is_pid_running "$pid"; then
                log_import "ERROR: system is running. Run usvoff first, or use --restart."
                return 1
            fi
        fi
    fi

    if [[ "$ALLOW_DIRTY" != "true" ]]; then
        local repo_status
        repo_status="$(git -C "$PKG_DIR" -c core.fileMode=false status --porcelain --untracked-files=all)"
        if [[ -n "$repo_status" ]]; then
            if [[ "$AUTO_STASH" == "true" ]]; then
                log_import "back up local changes (including untracked files) before import"
                if ! git -C "$PKG_DIR" -c core.fileMode=false \
                    -c "user.name=${GIT_AUTHOR_NAME:-usvimport}" \
                    -c "user.email=${GIT_AUTHOR_EMAIL:-usvimport@localhost}" \
                    stash push --include-untracked \
                    -m "usvimport auto-stash before import $(date -u +%Y-%m-%dT%H:%M:%SZ)"; then
                    log_import "ERROR: could not stash local changes; import stopped."
                    return 1
                fi

                local backup_ref
                backup_ref="$(git -C "$PKG_DIR" rev-parse refs/stash)"
                log_import "local changes saved in stash: $backup_ref (kept; not automatically restored)"
                log_import "inspect backup: git -C \"$PKG_DIR\" stash show --stat $backup_ref"
                log_import "restore manually (may conflict): git -C \"$PKG_DIR\" stash apply --index $backup_ref"

                repo_status="$(git -C "$PKG_DIR" -c core.fileMode=false status --porcelain --untracked-files=all)"
                if [[ -n "$repo_status" ]]; then
                    log_import "ERROR: local changes remain after stashing; import stopped."
                    return 1
                fi
            else
                log_import "ERROR: local repo has uncommitted changes: $PKG_DIR"
                log_import "Run git status, commit/stash changes, or pass --auto-stash."
                return 1
            fi
        fi
    fi

    log_import "merge --ff-only $REMOTE_REF"
    if ! git -C "$PKG_DIR" -c core.fileMode=false merge --ff-only "$REMOTE_REF"; then
        log_import "ERROR: merge failed; rollback target: $BEFORE_HEAD_FULL"
        return 1
    fi

    chmod +x "$SCRIPT_DIR"/*.sh "$SCRIPT_DIR"/*.py "$SCRIPT_DIR"/map_resources/*.sh "$SCRIPT_DIR"/map_resources/*.py 2>/dev/null || true

    if [[ "$DO_BUILD" == "true" ]]; then
        if [[ ! -f "$ROS_SETUP" ]]; then
            log_import "ERROR: Install ROS Noetic before building (rollback: git -C \"$PKG_DIR\" reset --hard $BEFORE_HEAD_FULL)"
            return 1
        fi
        set +u
        # shellcheck disable=SC1090
        source "$ROS_SETUP"
        set -u
        log_import "catkin_make: $WS_DIR"
        if ! (cd "$WS_DIR" && catkin_make); then
            log_import "ERROR: catkin_make failed after updating to $(git -C "$PKG_DIR" rev-parse --short HEAD 2>/dev/null || echo unknown); rollback: git -C \"$PKG_DIR\" reset --hard $BEFORE_HEAD_FULL"
            return 1
        fi
    fi

    if [[ "$DO_RESTART" == "true" ]]; then
        if ! bash "$SCRIPT_DIR/start_usv_all.sh" 9>&-; then
            log_import "ERROR: start_usv_all.sh failed after updating from $BEFORE_HEAD_FULL; cleaning up partial services"
            bash "$SCRIPT_DIR/stop_usv_all.sh" 9>&- || true
            log_import "Rollback hint: git -C \"$PKG_DIR\" reset --hard $BEFORE_HEAD_FULL"
            return 1
        fi
    fi

    release_lock

    local AFTER_HEAD
    AFTER_HEAD="$(git -C "$PKG_DIR" rev-parse --short HEAD 2>/dev/null || echo unknown)"
    log_import "head: $BEFORE_HEAD -> $AFTER_HEAD"
    log_import "done"
}

main "$@"
exit $?
