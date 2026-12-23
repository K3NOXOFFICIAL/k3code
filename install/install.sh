#!/bin/sh
# k3code installer. POSIX sh, no root, safe to re-run.
#
#   curl -fsSL https://raw.githubusercontent.com/K3NOXOFFICIAL/k3code/Main/install/install.sh | sh
#   sh install/install.sh --from-source                 # the checkout this script belongs to
#   sh install/install.sh --from-git URL --ref REF      # a clone (default: the latest v* tag, else Main)
#
# Runs on Linux and macOS (x86_64, arm64). On Windows, run install\install.ps1 from PowerShell: it installs
# k3code into WSL with this script and adds k3code/k3 commands to Windows.
#
# Each run builds the requested version next to the existing ones, switches to it and keeps the version
# before it for rollback. Layout under PREFIX (default ~/.local):
#   PREFIX/bin/{k3code,k3}                                  links into share/k3code/current
#   PREFIX/share/k3code/versions/<ver>/{venv,tui,bin}
#   PREFIX/share/k3code/current -> versions/<ver>           previous: a file with the name of the version before
# Everything k3code needs is fetched into your home directory, without root: uv (and through it Python),
# a private Node runtime (PREFIX/share/k3code/node, for the TUI) and a Go toolchain (PREFIX/share/k3code/go,
# to build the k3 pane binary) when they are not on PATH. k3d, the Rust sidecar (rust/crates/k3d), is built only when
# cargo is on PATH or in ~/.cargo/bin: no Rust toolchain is fetched, and without one k3d is skipped (the gateway then
# answers k3d.* with k3d_unavailable). A k3d that fails to build or to start keeps the active version's k3d in the new
# version, so the binary is never lost to a bad build. bubblewrap is installed through the system package
# manager only when that works without a password (root or passwordless sudo). --no-install-deps fetches none of
# these toolchains; the PyPI, npm and Go module packages the build needs still download. The installer never
# runs onboarding; it ends by telling you to run `k3code onboard`.
# Presetup (after activation; --minimal skips it) checks the sandbox, installs Chromium for the browser tool and
# prints a health subset. It never fails the install.
# Env: K3CODE_SKIP_CHROMIUM=1 (presetup: no Chromium), K3_CONNECT_TIMEOUT=SECS (a download connection gives up after
#   SECS seconds and is retried; default 15). Mostly for tests: K3CODE_DATA, K3_BIN_DIR, K3_INSTALL_LOG,
#   K3_NO_DOWNLOAD (= --no-install-deps), K3_SKIP_PIP, K3_SKIP_TUI, K3_SKIP_GO, K3_SKIP_K3D, K3_STUB_VENV (fake core, no uv,
#   no network), K3_EDITABLE (--from-source only), K3_BWRAP (the bubblewrap binary to probe).
# K3_REQUIRE_TUI=1 (set by `k3code update`): a TUI build that was tried and failed fails the run, so no version without
# the TUI is staged for an update. Without it such a failure is a warning and k3code uses the line REPL.
set -eu

DEFAULT_URL=https://github.com/K3NOXOFFICIAL/k3code.git
DATA=""
BIN=""
INSTALL_LOG=""
TMP=""
BUILDING=""
REQS=""
UV_TMP=""
TUI_TMP=""
K3D_TMP=""
GIT_ERR=""
ANSWERS=""
LOCK=""

usage() {
  cat <<EOF
usage: install.sh [--from-git [URL] | --from-source] [options]

Source (default: --from-git $DEFAULT_URL):
  --from-git [URL]      clone URL and install that
  --from-source         install the checkout this script belongs to
  --ref REF             with --from-git: a tag, a branch or a full commit SHA (default: latest v* tag, else Main)
  --channel stable|dev  stable = latest tag (default); dev = Main
  --version X           same as --ref vX

Options:
  --prefix DIR          install into DIR/bin and DIR/share/k3code (default: ~/.local)
  --from-bundle FILE    after installing, import a k3code session-export (settings and sessions)
  --with-tools          after installing, run 'k3code setup --step tools' when a k3code config exists (without one,
                        the first run's onboarding does it); it seeds the tier-1 MCP servers only when mcp.servers is
                        absent
  --yes, -y             accepted for older callers; with it, presetup never prompts for sudo
  --no-install-deps     fetch no toolchains (uv, Python, Node, Go, bubblewrap, Chromium; fail or skip with the hints
                        instead); PyPI, npm and Go module packages still download
  --minimal             skip presetup: no sandbox check, no Chromium, no doctor subset
  --check               print the platform and dependency report, change nothing
  --allow-root          install as root anyway (for example in a container); refused by default
  --force               replace a k3code or k3 in the bin directory that this installer did not create
  --no-activate         build the version without switching to it (used by k3code update)
  --print-version       print the version name on stdout (used by k3code update)
  -h, --help

Fetched when missing (into PREFIX/share/k3code, no root): uv, Python 3.12+, Node 22 (the TUI), Go (the k3
pane binary). bubblewrap (sandbox, Linux) is installed only when root or passwordless sudo is available.
Never fetched: cargo. With it (on PATH or in ~/.cargo/bin) the k3d sidecar is built; without it k3d is skipped.

Presetup (on by default, after the version is activated; never fails the install): checks the sandbox, installs
Chromium for the browser tool (about 115 MiB; K3CODE_SKIP_CHROMIUM=1 skips only that) and prints a health subset.
Without bubblewrap it prints the install command and runs nothing; it asks before a sudo run only on a terminal.
EOF
}

# ---- output ----------------------------------------------------------------
redact() { # redact TEXT: credentials in URLs (https://user:token@host) become ***
  case "$*" in
    *://*@*) printf '%s\n' "$*" | sed 's#://[^/@[:space:]]*@#://***@#g' ;;
    *) printf '%s\n' "$*" ;;
  esac
}
say() { # say TEXT: stderr and the install log, no prefix (hints stay copy-pasteable)
  msg=$(redact "$*")
  printf '%s\n' "$msg" >&2
  if [ -n "$INSTALL_LOG" ]; then printf '%s\n' "$msg" >>"$INSTALL_LOG" 2>/dev/null || true; fi
}
log() { say "k3code-install: $*"; }
die() {
  log "ERROR: $*"
  exit 1
}

cleanup() {
  rc=$?
  if [ -n "$BUILDING" ]; then rm -rf "$BUILDING"; fi
  if [ -n "$TMP" ]; then rm -rf "$TMP"; fi
  if [ -n "$REQS" ]; then rm -f "$REQS"; fi
  if [ -n "$UV_TMP" ]; then rm -rf "$UV_TMP"; fi
  if [ -n "$TUI_TMP" ]; then rm -rf "$TUI_TMP"; fi
  if [ -n "$K3D_TMP" ]; then rm -rf "$K3D_TMP"; fi
  if [ -n "$GIT_ERR" ]; then rm -f "$GIT_ERR"; fi
  if [ -n "$ANSWERS" ]; then rm -f "$ANSWERS"; fi
  if [ -n "$LOCK" ]; then
    rmdir "$DATA/tmp" 2>/dev/null || true # empty once the build dirs above are gone
    rm -rf "$LOCK"
  fi
  if [ "$rc" -ne 0 ]; then say "k3code-install: FAILED (exit $rc)${INSTALL_LOG:+. Log: $INSTALL_LOG}"; fi
  exit "$rc"
}

# ---- helpers ---------------------------------------------------------------
have() { command -v "$1" >/dev/null 2>&1; }
have_git() { git --version >/dev/null 2>&1; } # macOS ships a /usr/bin/git stub that fails without the developer tools

# curl -s and wget -q say nothing while they wait for a connection and retry it, so a proxy or a firewall that swallows
# connections looked like a hang. Say so every SECS seconds, until the installer (PID) is gone or the download ends.
fetch_still_trying() { # fetch_still_trying PID HOST SECS
  waited=0
  while sleep "$3" >/dev/null 2>&1 && kill -0 "$1" 2>/dev/null; do # sleep's output closed: an orphaned sleep must not hold a pipe open
    waited=$((waited + $3))
    log "still trying to download from $2 (${waited}s): a connection attempt gives up after ${3}s and is retried; Ctrl-C stops"
  done
}

fetch() { # fetch URL FILE: https only, whichever downloader is there; a connection attempt gives up after K3_CONNECT_TIMEOUT s (15)
  case "$1" in https://*) ;; *) return 1 ;; esac
  secs=${K3_CONNECT_TIMEOUT:-15}
  case "$secs" in '' | *[!0-9]* | 0) secs=15 ;; esac
  site=${1#https://}
  site=${site%%/*}
  fetch_still_trying "$$" "${site##*@}" "$secs" &
  watcher=$!
  fetch_rc=0
  if have curl; then
    curl -fsSL --proto '=https' --tlsv1.2 --connect-timeout "$secs" --retry 3 "$1" -o "$2" || fetch_rc=$?
  else # BusyBox wget (Alpine) has no --https-only and GNU wget applies it only to recursive fetches: the case above is the guard
    wget -q -T "$secs" --tries=3 -O "$2" "$1" || fetch_rc=$? # -T: GNU wget bounds DNS, connect and read with it, BusyBox the read
  fi
  kill "$watcher" 2>/dev/null || true
  wait "$watcher" 2>/dev/null || true
  return "$fetch_rc"
}

ask_tty() { # ask_tty QUESTION: asks on the terminal only, never with --yes; no terminal means no
  if [ "$YES" = 1 ] || ! (: </dev/tty) 2>/dev/null; then return 1; fi
  # a person must see the question: with stdout and stderr both redirected (a log, a scheduled task; wsl.exe still
  # hands the Linux side a pty) nobody does, and the read would wait forever
  if ! [ -t 1 ] && ! [ -t 2 ]; then return 1; fi
  printf '%s [y/N] ' "$1" >/dev/tty
  # read -t is not POSIX: timeout bounds the read. GNU timeout puts itself in a background process group, which
  # the terminal stops on a read, so it runs with --foreground where that exists
  if have timeout; then
    tflag=""
    if timeout --foreground 1 true 2>/dev/null; then tflag="--foreground"; fi
    # shellcheck disable=SC2086,SC2016 # tflag is empty or one flag; $a belongs to the inner sh
    ans=$(timeout $tflag 60 sh -c 'read -r a </dev/tty && printf "%s" "$a"' 2>/dev/null) || ans=""
  else
    read -r ans </dev/tty || ans=""
  fi
  case "$ans" in y | Y | yes | YES) return 0 ;; esac
  return 1
}

sha256_of() { # sha256_of FILE
  if have sha256sum; then sha256sum "$1" | cut -d' ' -f1; else shasum -a 256 "$1" | cut -d' ' -f1; fi
}

can_fetch() { have curl || have wget; }

tar_extract() { # tar_extract TARBALL DIR [STRIP]: unpack a tar archive (gz or not) into DIR, dropping the first
  # STRIP path components of each member when STRIP is given; when tar cannot create directories (its openat2 mkdir
  # returns ENOSYS on some kernels and sandboxes), extract member by member: mkdir makes the directories, tar -xO
  # writes each file's content with the mode the archive lists for it, and ln -s recreates a symlink. POSIX sh.
  # install/install.sh and scripts/release/build_release.sh hold the same copy; a test compares them.
  _te_tb="$1"; _te_dst="$2"; _te_strip="${3:-0}"
  if [ "$_te_strip" = 0 ]; then
    if tar -xf "$_te_tb" -C "$_te_dst" 2>/dev/null; then return 0; fi
  else
    if tar -xf "$_te_tb" -C "$_te_dst" --strip-components="$_te_strip" 2>/dev/null; then return 0; fi
  fi
  # A TMPDIR that does not exist would fail mktemp: fall back to /tmp.
  _te_tmp=$(mktemp -d "${TMPDIR:-/tmp}/k3code-tarlist.XXXXXX" 2>/dev/null) ||
    _te_tmp=$(mktemp -d "/tmp/k3code-tarlist.XXXXXX" 2>/dev/null) || return 1
  # One verbose pass lists every member with its mode and any symlink target (tab-separated: name, mode, target),
  # so the loop below runs only tar -xO per file. The name is the fields after the time column; a symlink's line
  # ends in "name -> target", whose target becomes the third field. The listing goes through a file, not a pipe: a
  # pipe hides tar's exit status, and a damaged archive would pass as an unpacked one.
  if ! tar -tvf "$_te_tb" >"$_te_tmp/raw" 2>/dev/null || ! awk '{
    mode = $1
    name = ""
    for (i = 6; i <= NF; i++) name = name (name == "" ? "" : " ") $i
    target = ""
    p = index(name, " -> ")
    if (p > 0) { target = substr(name, p + 4); name = substr(name, 1, p - 1) }
    print name "\t" mode "\t" target
  }' "$_te_tmp/raw" >"$_te_tmp/list" || ! [ -s "$_te_tmp/list" ]; then
    rm -rf "$_te_tmp"
    return 1
  fi
  _te_rc=0
  # Directories and files first, symlinks last: no member is written through a link the archive brings.
  for _te_pass in files links; do
    while IFS="$(printf '\t')" read -r _te_m _te_mode _te_target; do
      [ -n "$_te_m" ] || continue
      # tar lists a member with non-ASCII bytes escaped as octal (\303\274); printf '%b' turns them back into the bytes
      # so the file is created under its real name, not the escaped one. _te_m stays escaped: that is the name tar -xO
      # finds the member by.
      _te_out=$(printf '%b' "$_te_m")
      case "/$_te_out/" in */../*) rm -rf "$_te_tmp"; return 1 ;; esac # it would leave DIR
      # Drop the first STRIP components of the member path (a directory keeps its trailing slash).
      _te_i=0
      while [ "$_te_i" -lt "$_te_strip" ]; do
        case "$_te_out" in */*) _te_out="${_te_out#*/}" ;; *) _te_out="" ;; esac
        _te_i=$(( _te_i + 1 ))
      done
      [ -n "$_te_out" ] || continue
      if [ "$_te_pass" = links ]; then
        case "$_te_mode" in l*) ;; *) continue ;; esac
        # The path is taken by another member: ln would fail, or put the link inside the directory that is there.
        if [ -e "$_te_dst/$_te_out" ] || [ -L "$_te_dst/$_te_out" ]; then _te_rc=1; continue; fi
        ln -s "$(printf '%b' "$_te_target")" "$_te_dst/$_te_out" || _te_rc=1
        continue
      fi
      case "$_te_out" in
        */) mkdir -p "$_te_dst/$_te_out" || _te_rc=1; continue ;;
        */*) mkdir -p "$_te_dst/${_te_out%/*}" || _te_rc=1 ;;
      esac
      # The failed tar above can have left a symlink here: writing the file would follow it.
      rm -f "$_te_dst/$_te_out" || _te_rc=1
      case "$_te_mode" in l*) continue ;; esac
      if ! tar -xOf "$_te_tb" -- "$_te_m" >"$_te_dst/$_te_out"; then _te_rc=1; continue; fi
      case "$_te_mode" in ???x*) chmod 755 "$_te_dst/$_te_out" ;; *) chmod 644 "$_te_dst/$_te_out" ;; esac
    done <"$_te_tmp/list"
  done
  rm -rf "$_te_tmp"
  return "$_te_rc"
}

as_root() { # as_root CMD...: root directly, or through sudo only after a person said yes at a terminal
  if [ "$(id -u)" = 0 ]; then "$@"; elif [ "${ROOT_APPROVED:-0}" = 1 ]; then sudo "$@"; else return 1; fi
}

node_major() { "$1" --version 2>/dev/null | sed 's/^v//; s/\..*//'; }

home_of() { # home_of USER: that user's home directory, empty when unknown
  case "$1" in '' | *[!A-Za-z0-9._-]*) return 0 ;; esac
  h=$(eval "printf '%s' ~$1")
  case "$h" in /*) printf '%s' "$h" ;; esac
}

# The install belongs to the user whose home it is in. Root (sudo included) would leave root-owned files there, or
# install into root's home; --allow-root is for a deliberate root install such as a container. `k3code update` runs
# this script as root again for such an install and says so with K3_ALLOW_ROOT=1 (an older installer would reject a flag).
check_user() {
  if [ "$ALLOW_ROOT" = 1 ] || [ "${K3_ALLOW_ROOT:-0}" = 1 ]; then return 0; fi
  if [ "$(id -u)" = 0 ]; then
    die "refusing to run as root${SUDO_USER:+ (through sudo)}: run the installer as the user who will use k3code, without sudo (--allow-root installs for root, for example in a container)"
  fi
  if [ -n "${SUDO_USER:-}" ]; then # sudo -u: HOME must be the home of the user this runs as
    h=$(home_of "$(id -un)")
    if [ -n "$h" ] && [ "$h" != "$HOME" ]; then
      die "HOME is $HOME but this runs as $(id -un) (home $h) through sudo: run it as that user with their HOME (sudo -H), or as yourself without sudo"
    fi
  fi
  return 0
}

LOCK_STALE_MIN=360 # a lock that names no process is taken over after this many minutes

pid_running() { # pid_running PID: kill -0, or /proc for a process of another user (kill -0 fails with EPERM)
  kill -0 "$1" 2>/dev/null && return 0
  [ -d /proc/self ] && [ -d "/proc/$1" ]
}

proc_start() { # proc_start PID: when PID started, to tell it from a later process given the same pid; empty when unknown
  # k3code update (update.py _process_start) writes and compares the same value: keep the two in step
  if [ -d /proc/self ]; then
    # field 22 of /proc/PID/stat; the command name (field 2) may hold spaces and ")", so count from the last ")"
    stat_line=$(cat "/proc/$1/stat" 2>/dev/null) || return 0
    printf '%s\n' "${stat_line##*")"}" | awk '{ print $20 }'
  else # macOS: no /proc. A fixed locale and time zone, so every run prints the same text for the same process
    LC_ALL=C TZ=UTC ps -o lstart= -p "$1" 2>/dev/null | awk '{ $1 = $1; print }'
  fi
}

tui_tmp_root() { # the temp dir the TUI build uses, without trailing slashes (macOS TMPDIR ends in "/")
  root=${TMPDIR:-/tmp}
  while [ "$root" != / ] && [ "${root%/}" != "$root" ]; do root=${root%/}; done
  printf '%s\n' "$root"
}

# Builds run in DATA/tmp, not in TMPDIR: a noexec /tmp (hardened and CIS-style hosts) can run neither the Go just
# unpacked nor the binaries npm ci's postinstall scripts start. Only a run that holds the install lock uses it.
stage_dir() { # stage_dir KIND: a new k3code-KIND.* in DATA/tmp (0700)
  mkdir -p "$DATA/tmp" && chmod 700 "$DATA/tmp" && mktemp -d "$DATA/tmp/k3code-$1.XXXXXX"
}

clean_stage() { # under the lock, whatever DATA/tmp holds was left by a killed run
  if [ -n "$(ls -A "$DATA/tmp" 2>/dev/null)" ]; then
    rm -rf "${DATA:?}/tmp"
    log "removed $DATA/tmp, the build scratch an interrupted install left"
  fi
}

record_tmp() { # record_tmp KIND PATH: a k3code-KIND.* this run made in the temp dir, noted in the lock for a takeover after SIGKILL
  if [ -n "$LOCK" ]; then printf '%s\n' "$2" >"$LOCK/${1}_tmp"; fi
}

clean_recorded_tmp() { # clean_recorded_tmp LOCK: what the install that held LOCK recorded of its temp paths (killed mid-run)
  for kind in tui src giterr uv node go reqs; do # the kinds record_tmp is called with; update.py RECORDED_TMP_KINDS has the same
    t=$(cat "$1/${kind}_tmp" 2>/dev/null || true)
    name=${t#"$(tui_tmp_root)"/}
    while [ "${name#/}" != "$name" ] && [ "$name" != "$t" ]; do name=${name#/}; done # a "//" from a trailing-slash TMPDIR
    # never follow an arbitrary path from a lock file: only a k3code-KIND.* directly in the temp dir this run uses
    case "$name" in "$t" | */*) continue ;; "k3code-$kind".?*) ;; *) continue ;; esac
    if [ -e "$t" ]; then
      rm -rf "$t"
      if [ "$kind" = giterr ]; then rm -f "$t.refs"; fi # the ref list read without git
      if [ "$kind" = tui ]; then
        log "removed the TUI build directory $t that the interrupted install left"
      else
        log "removed $t, which the interrupted install left"
      fi
    fi
  done
}

clean_unfinished_versions() { # versions/<v> a killed install left without .complete (never the one current names)
  cur=$(basename "$(readlink "$DATA/current" 2>/dev/null)" 2>/dev/null || true)
  for d in "$DATA"/versions/*/; do
    [ -d "$d" ] || continue
    d=${d%/}
    if [ -f "$d/.complete" ] || [ "$(basename "$d")" = "$cur" ]; then continue; fi
    rm -rf "$d"
    log "removed the unfinished version $(basename "$d") that the interrupted install left"
  done
}

take_lock() { # one installer at a time per install root; the lock goes when this run exits
  lock=$DATA/.install.lock
  if ! mkdir "$lock" 2>/dev/null; then
    pid=$(cat "$lock/pid" 2>/dev/null || true)
    case "$pid" in *[!0-9]*) pid="" ;; esac
    if [ -n "$pid" ]; then
      if pid_running "$pid"; then
        # a pid is reused: a live pid is still that install only if it started when the lock says (a lock without
        # a start time, from an older installer, or a start time that cannot be read here, trusts the pid alone)
        started=$(cat "$lock/start" 2>/dev/null || true)
        now=""
        if [ -n "$started" ]; then now=$(proc_start "$pid"); fi
        if [ -z "$now" ] || [ "$now" = "$started" ]; then
          die "another install into $DATA is running (pid $pid); wait for it to finish"
        fi
        why="its pid $pid now belongs to another process (started $now, not $started)"
      else
        why="its install (pid $pid) is not running"
      fi
    elif [ -n "$(find "$lock" -prune -mmin +"$LOCK_STALE_MIN" 2>/dev/null)" ]; then
      why="it names no process and is older than $((LOCK_STALE_MIN / 60)) hours"
    else
      die "an install lock without a pid is in $lock (an install that is just starting?): if no other install runs, remove it (rm -r '$lock') and re-run"
    fi
    log "taking over the install lock in $lock: $why (killed mid-install?)"
    clean_recorded_tmp "$lock"
    # Not atomic: two runs that find the same stale lock can interleave (one removes it and makes its own, the other
    # then removes that one) and both go on; only a run that arrives between the rm and the mkdir is stopped, by the
    # mkdir. It takes two installs started within the same few milliseconds over a lock a killed install left, so it
    # is documented here rather than closed with a retry. k3code update (update.py _take_over_stale_lock) has the same.
    rm -rf "$lock"
    mkdir "$lock" 2>/dev/null || die "another install into $DATA took the lock just now; wait for it to finish"
    LOCK=$lock
    proc_start "$$" >"$LOCK/start" # before the pid: a kill between the two must not leave a pid without its start time
    printf '%s\n' "$$" >"$LOCK/pid"
    clean_unfinished_versions
    clean_stage
    return 0
  fi
  LOCK=$lock
  proc_start "$$" >"$LOCK/start" # before the pid, as above
  printf '%s\n' "$$" >"$LOCK/pid"
  clean_stage # a lock removed by hand (the hint above) leaves no other trace of the killed run
}

# ---- platform and package manager ------------------------------------------
detect_platform() {
  OS_NAME=$(uname -s)
  case "$OS_NAME" in
    Linux)
      PLATFORM=Linux
      # shellcheck source=/dev/null
      DISTRO=$(. /etc/os-release 2>/dev/null && printf '%s' "${PRETTY_NAME:-Linux}") || DISTRO=Linux
      if grep -qi microsoft /proc/sys/kernel/osrelease 2>/dev/null; then DISTRO="$DISTRO, WSL"; fi
      ;;
    Darwin)
      PLATFORM=macOS
      DISTRO="macOS $(sw_vers -productVersion 2>/dev/null || true)"
      ;;
    MINGW* | MSYS* | CYGWIN* | Windows_NT)
      die "this is a Windows shell ($OS_NAME). k3code runs in WSL on Windows: in PowerShell run install\\install.ps1"
      ;;
    *) die "unsupported OS: $OS_NAME (k3code runs on Linux and macOS; on Windows use install\\install.ps1)" ;;
  esac
  ARCH=$(uname -m)
  case "$ARCH" in
    x86_64 | amd64 | aarch64 | arm64) ;;
    *) die "unsupported architecture: $ARCH (x86_64 and arm64/aarch64 are supported)" ;;
  esac
  case "$ARCH" in x86_64 | amd64) NODE_ARCH=x64 GO_ARCH=amd64 ;; *) NODE_ARCH=arm64 GO_ARCH=arm64 ;; esac
  case "$PLATFORM" in Linux) NODE_OS=linux GO_OS=linux ;; *) NODE_OS=darwin GO_OS=darwin ;; esac
  MUSL=0
  if [ "$PLATFORM" = Linux ] && running_on_musl; then MUSL=1; fi # Alpine: no official Node build
}

running_on_musl() { # the C library this system runs on; a /lib/ld-musl-* file alone proves nothing (Debian's musl package ships one)
  if have ldd; then
    case $(ldd --version 2>&1 || true) in
      *[Mm][Uu][Ss][Ll]*) return 0 ;;
      *GLIBC* | *GNU*) return 1 ;;
    esac
  fi
  [ -e /etc/alpine-release ]
}

detect_pm() {
  PM=""
  for p in dnf apt-get pacman zypper apk brew; do
    if have "$p"; then
      PM=$p
      return 0
    fi
  done
  return 0
}

hint_cmd() { # hint_cmd NAME: the command that installs NAME here (run it yourself; no root is used)
  if [ "$PLATFORM" = macOS ]; then
    case "$1" in
      git) echo "xcode-select --install" && return 0 ;;
      curl) echo "curl ships with macOS; check your PATH" && return 0 ;;
    esac
  fi
  case "$1:$PM" in
    uv:brew) echo "brew install uv" ;;
    uv:*) echo "curl -LsSf https://astral.sh/uv/install.sh | sh" ;;
    python:*) echo "uv python install 3.12" ;;
    curl:dnf) echo "sudo dnf install -y curl ca-certificates" ;;
    curl:apt-get) echo "sudo apt-get install -y curl ca-certificates" ;;
    curl:pacman) echo "sudo pacman -S --needed curl ca-certificates" ;;
    curl:zypper) echo "sudo zypper install -y curl ca-certificates" ;;
    curl:apk) echo "sudo apk add curl ca-certificates" ;;
    curl:*) echo "install curl (or wget) with your system package manager" ;;
    git:dnf) echo "sudo dnf install -y git" ;;
    git:apt-get) echo "sudo apt-get install -y git" ;;
    git:pacman) echo "sudo pacman -S --needed git" ;;
    git:zypper) echo "sudo zypper install -y git" ;;
    git:apk) echo "sudo apk add git" ;;
    git:*) echo "install git with your system package manager" ;;
    node:brew) echo "brew install node" ;;
    node:dnf) echo "sudo dnf install -y nodejs npm" ;;
    node:apt-get) echo "sudo apt-get install -y nodejs npm" ;;
    node:pacman) echo "sudo pacman -S --needed nodejs npm" ;;
    node:zypper) echo "sudo zypper install -y nodejs npm" ;;
    node:apk) echo "sudo apk add nodejs npm" ;;
    node:*) echo "download Node 22 LTS from https://nodejs.org/" ;;
    go:brew) echo "brew install go" ;;
    go:dnf) echo "sudo dnf install -y golang" ;;
    go:apt-get) echo "sudo apt-get install -y golang-go" ;;
    go:pacman) echo "sudo pacman -S --needed go" ;;
    go:zypper) echo "sudo zypper install -y go" ;;
    go:apk) echo "sudo apk add go" ;;
    go:*) echo "download Go from https://go.dev/dl/ (go build fetches its own toolchain if yours is old)" ;;
    bwrap:dnf) echo "sudo dnf install -y bubblewrap" ;;
    bwrap:apt-get) echo "sudo apt-get install -y bubblewrap" ;;
    bwrap:pacman) echo "sudo pacman -S --needed bubblewrap" ;;
    bwrap:zypper) echo "sudo zypper install -y bubblewrap" ;;
    bwrap:apk) echo "sudo apk add bubblewrap" ;;
    bwrap:*) echo "install bubblewrap with your system package manager" ;;
    cargo:*) echo "install Rust with rustup (https://rustup.rs, no root), then run k3code update" ;;
    *) echo "see the k3code README" ;;
  esac
}

# ---- dependency lookup -----------------------------------------------------
find_uv() { # sets UV; succeeds when uv is on PATH or in BIN
  UV=""
  if have uv; then
    UV=$(command -v uv)
  elif [ -x "$BIN/uv" ]; then
    UV=$BIN/uv
  fi
  [ -n "$UV" ]
}

find_python() { # sets PY_FOUND to the first python3 that is 3.12 or newer
  PY_FOUND=""
  for p in python3.14 python3.13 python3.12 python3; do
    c=$(command -v "$p" 2>/dev/null || true)
    [ -n "$c" ] || continue
    if "$c" -c 'import sys; sys.exit(sys.version_info[:2] < (3, 12))' 2>/dev/null; then
      PY_FOUND=$c
      return 0
    fi
  done
  return 0
}

find_node() { # sets NODE_OK=1 when node 20+ and npm work (also accepts a node from an older install)
  NODE_OK=0
  if have node && have npm && [ "$(node_major node)" -ge 20 ] 2>/dev/null; then
    NODE_OK=1
    return 0
  fi
  for n in "$DATA"/node/*/bin/node; do
    [ -x "$n" ] || continue
    if [ "$(node_major "$n")" -ge 20 ] 2>/dev/null && [ -x "$(dirname "$n")/npm" ]; then
      PATH="$(dirname "$n"):$PATH"
      export PATH
      NODE_OK=1
      return 0
    fi
  done
  return 0
}

item() { # item ok|missing NAME [NOTE]
  if [ "$1" = ok ]; then say "  [ok]      $2${3:+ ($3)}"; else say "  [missing] $2${3:+ -- $3}"; fi
}

report() {
  find_python
  find_node
  say "k3code-install: platform $PLATFORM $ARCH${DISTRO:+, $DISTRO}; package manager: ${PM:-none found}"
  say "dependencies:"
  if find_uv; then item ok "uv"; else
    item missing "uv" "required; uv $UV_VERSION is fetched from its release archive, sha256 pinned (or install it yourself, see below)"
    say "      $(hint_cmd uv)"
    if ! have curl && ! have wget; then
      item missing "curl or wget" "needed to install uv"
      say "      $(hint_cmd curl)"
    fi
  fi
  if [ -n "$PY_FOUND" ]; then item ok "python 3.12+" "$PY_FOUND"; else
    item missing "python 3.12+" "uv downloads a managed one when needed"
    say "      $(hint_cmd python)"
  fi
  if have_git; then item ok "git"; else
    item missing "git" "used by --from-git, the default; without it only GitHub URLs install (as archives)"
    say "      $(hint_cmd git)"
  fi
  if [ "$NODE_OK" = 1 ]; then item ok "node 20+ with npm"; else
    if [ "$NO_DEPS" != 1 ] && [ "$MUSL" != 1 ] && can_fetch; then
      item missing "node 20+ with npm" "a private Node 22 is fetched into $DATA/node for the TUI"
    else
      item missing "node 20+ with npm" "optional: builds the TUI; without it k3code uses the line REPL"
      say "      $(hint_cmd node)"
    fi
  fi
  if find_go; then item ok "go" "$GO"; else
    if [ "$NO_DEPS" != 1 ] && can_fetch; then
      item missing "go" "a Go toolchain is fetched into $DATA/go to build the k3 pane binary"
    else
      item missing "go" "optional: builds the k3 pane binary"
      say "      $(hint_cmd go)"
    fi
  fi
  if find_cargo; then item ok "cargo" "$CARGO"; else
    item missing "cargo" "optional: builds the k3d sidecar (never fetched; without it the gateway answers k3d_unavailable)"
    say "      $(hint_cmd cargo)"
  fi
  if [ "$PLATFORM" = Linux ]; then
    if have bwrap; then item ok "bubblewrap"; else
      item missing "bubblewrap" "optional: sandbox for unattended runs"
      say "      $(hint_cmd bwrap)"
    fi
  fi
  return 0
}

# uv is fetched as a release archive of this pinned version, never through a moving install script. The archive has to
# match both the .sha256 file published next to it and the hash pinned here.
UV_VERSION=0.12.24
uv_pinned_sha256() { # uv_pinned_sha256 TARGET
  case "$1" in
    x86_64-unknown-linux-gnu) echo b4dfaef47d491a7296981f8374a4595f55dbf84e8937c8ecd2983574d8bb3da6 ;;
    aarch64-unknown-linux-gnu) echo 5231be65f496304623895dacdbf1de8504fec90303684bdf05805aa34414dd21 ;;
    x86_64-unknown-linux-musl) echo 48170bd200a5430298c18f3b264485a1f3a8605f01088277daf6e37633edf0f5 ;;
    aarch64-unknown-linux-musl) echo 7f9ab4726d743b6a92e310477a7840c8a8a7b3938cb3c4657d541342fca75011 ;;
    x86_64-apple-darwin) echo 4fa82e37cb94767661f532b001e470b67a186c7260e305bd84ddb78fd545c0b6 ;;
    aarch64-apple-darwin) echo 0c4346de7abdb49495b393b9ec809fe387aa43e586be20fecb972216c1e71732 ;;
  esac
}

uv_target() { # the uv release target for this machine
  case "$GO_ARCH" in amd64) a=x86_64 ;; *) a=aarch64 ;; esac
  if [ "$PLATFORM" = macOS ]; then
    echo "$a-apple-darwin"
  elif [ "$MUSL" = 1 ]; then
    echo "$a-unknown-linux-musl"
  else
    echo "$a-unknown-linux-gnu"
  fi
}

ensure_uv() {
  if find_uv; then return 0; fi
  if [ "$NO_DEPS" = 1 ]; then die "uv is missing and --no-install-deps is set; install it: $(hint_cmd uv)"; fi
  if ! can_fetch; then die "curl or wget is needed to install uv: $(hint_cmd curl)"; fi
  target=$(uv_target)
  pinned=$(uv_pinned_sha256 "$target")
  base=https://github.com/astral-sh/uv/releases/download/$UV_VERSION
  log "uv is missing: installing uv $UV_VERSION ($target) into $BIN from its release archive (sha256 pinned in this script)"
  UV_TMP=$(mktemp -d "${TMPDIR:-/tmp}/k3code-uv.XXXXXX")
  record_tmp uv "$UV_TMP"
  if ! { fetch "$base/uv-$target.tar.gz" "$UV_TMP/uv.tar.gz" && fetch "$base/uv-$target.tar.gz.sha256" "$UV_TMP/uv.sha256"; }; then
    die "could not download uv $UV_VERSION (no network?); install uv yourself: $(hint_cmd uv)"
  fi
  got=$(sha256_of "$UV_TMP/uv.tar.gz")
  published=$(cut -d' ' -f1 <"$UV_TMP/uv.sha256")
  if [ "$got" != "$published" ] || [ "$got" != "$pinned" ]; then
    die "the uv download does not match its checksum (sha256 $got; the release lists ${published:-nothing}, this installer pins $pinned): nothing was installed"
  fi
  tar_extract "$UV_TMP/uv.tar.gz" "$UV_TMP" || die "could not unpack the uv archive"
  mkdir -p "$BIN"
  for x in uv uvx; do
    [ -f "$UV_TMP/uv-$target/$x" ] || continue
    if ! { cp "$UV_TMP/uv-$target/$x" "$BIN/.$x.new" && chmod 755 "$BIN/.$x.new" && mv -f "$BIN/.$x.new" "$BIN/$x"; }; then
      die "could not write $BIN/$x"
    fi
  done
  rm -rf "$UV_TMP"
  UV_TMP=""
  find_uv || die "uv installation failed"
}

version_ge() { # version_ge A B: dotted version A is B or newer (three numeric parts at most)
  awk -v a="$1" -v b="$2" 'BEGIN {
    split(a, x, "."); split(b, y, ".")
    for (i = 1; i <= 3; i++) { if (x[i] + 0 > y[i] + 0) exit 0; if (x[i] + 0 < y[i] + 0) exit 1 }
    exit 0
  }'
}

# go_isolate GO: in a subshell, keeps a Go fetched into $DATA inside $DATA (uninstall.sh removes it all): the module
# cache (dropped after the build), the build cache, and the config dir where the go command keeps its telemetry. That
# leaves ~/go, ~/.cache/go-build and ~/.config/go untouched. A Go from PATH is the user's own and is left alone.
go_isolate() {
  case "$1" in
    "$DATA"/*) export GOPATH="$DATA/go/path" GOCACHE="$DATA/go/cache" XDG_CONFIG_HOME="$DATA/go/config" GOFLAGS=-modcacherw GOTOOLCHAIN=local ;;
  esac
}
go_version_of() ( # `go version` writes telemetry counters too
  export GOTOOLCHAIN=local
  go_isolate "$1"
  "$1" version 2>/dev/null | sed -n 's/^go version go\([0-9][0-9.]*\).*/\1/p'
)

go_wanted() { # the Go release panes/go.mod asks for, named the way go.dev names it (go 1.22 is go1.22.0)
  v=$(sed -n 's/^go \([0-9][0-9.]*\)$/\1/p' "$SRC_ROOT/panes/go.mod" 2>/dev/null | head -n 1)
  case "$v" in
    1.*.*) ;;
    1.*) if [ "${v#1.}" -ge 21 ] 2>/dev/null; then v="$v.0"; fi ;;
  esac
  printf '%s' "$v"
}

# Sets GO to a go that is GO_WANT or newer (the one on PATH first, then the one fetched into DATA/go). Without one,
# GO is an older go if there is any (GO_OLD=1): go build may still fetch its own toolchain.
find_go() {
  GO="" GO_OLD=0
  for g in "$(command -v go 2>/dev/null || true)" "$DATA"/go/go*/bin/go; do
    if [ -z "$g" ] || [ ! -x "$g" ]; then continue; fi
    if [ -z "${GO_WANT:-}" ] || version_ge "$(go_version_of "$g")" "$GO_WANT"; then
      GO=$g GO_OLD=0
      return 0
    fi
    if [ -z "$GO" ]; then GO=$g GO_OLD=1; fi
  done
  [ -n "$GO" ]
}

# rustup installs into ~/.cargo/bin, which the shell `k3code update` runs in (the daemon, a service) often lacks
find_cargo() { # sets CARGO; never fetched
  CARGO=$(command -v cargo 2>/dev/null || true)
  if [ -z "$CARGO" ] && [ -x "$HOME/.cargo/bin/cargo" ]; then CARGO=$HOME/.cargo/bin/cargo; fi
  [ -n "$CARGO" ]
}

ensure_node() { # a private Node 22 LTS in DATA/node/<ver>, checked against nodejs.org's SHASUMS256.txt
  find_node
  if [ "$NODE_OK" = 1 ] || [ "$NO_DEPS" = 1 ] || [ "${K3_SKIP_TUI:-0}" = 1 ]; then return 0; fi
  if [ "$MUSL" = 1 ] || ! can_fetch; then return 0; fi
  base=https://nodejs.org/dist/latest-v22.x
  t=$(mktemp -d "${TMPDIR:-/tmp}/k3code-node.XXXXXX")
  record_tmp node "$t"
  if ! fetch "$base/SHASUMS256.txt" "$t/SHASUMS256.txt"; then
    log "WARNING: could not reach nodejs.org; the TUI is skipped (k3code uses the line REPL)"
    rm -rf "$t"
    return 0
  fi
  if have gpg && fetch "$base/SHASUMS256.txt.asc" "$t/SHASUMS256.txt.asc" &&
    gpg --status-fd 1 --verify "$t/SHASUMS256.txt.asc" "$t/SHASUMS256.txt" 2>/dev/null | grep -q '^\[GNUPG:\] BADSIG '; then
    log "WARNING: the signature on nodejs.org's SHASUMS256.txt is bad; the TUI is skipped (k3code uses the line REPL)"
    rm -rf "$t"
    return 0
  fi # no gpg, no .asc or a key gpg does not know passes silently: the checksum list over https is the baseline
  line=$(grep " node-v[0-9.]*-$NODE_OS-$NODE_ARCH\.tar\.gz\$" "$t/SHASUMS256.txt" | head -n 1)
  name=${line##* }
  want=${line%% *}
  nver=${name%-"$NODE_OS"-*}
  log "fetching $nver ($NODE_OS-$NODE_ARCH) into $DATA/node for the TUI"
  if fetch "$base/$name" "$t/$name" && [ "$(sha256_of "$t/$name")" = "$want" ] &&
    mkdir -p "$DATA/node" && tar_extract "$t/$name" "$t" && rm -rf "${DATA:?}/node/$nver" &&
    mv "$t/${name%.tar.gz}" "$DATA/node/$nver"; then
    for d in "$DATA"/node/*; do # keep only this Node
      if [ "$d" != "$DATA/node/$nver" ]; then rm -rf "$d"; fi
    done
  else
    log "WARNING: the Node download failed or did not match its checksum; the TUI is skipped"
  fi
  rm -rf "$t"
  find_node
}

go_sha256() { # go_sha256 JSON FILE: the sha256 go.dev lists for the download FILE
  s=$(awk -v f="\"filename\": \"$2\"" 'index($0, f) { on = 1 } on && /"sha256":/ { sub(/.*"sha256": *"/, ""); sub(/".*/, ""); print; exit }' "$1")
  case "$s" in *[!0-9a-f]* | "") return 0 ;; esac
  if [ ${#s} -eq 64 ]; then printf '%s' "$s"; fi
}

ensure_go() { # the Go release panes/go.mod asks for, from go.dev, checked against the sha256 go.dev lists for it
  if [ "${K3_SKIP_GO:-0}" = 1 ]; then return 0; fi
  GO_WANT=$(go_wanted)
  if find_go && [ "$GO_OLD" != 1 ]; then return 0; fi
  if [ "$NO_DEPS" = 1 ] || ! can_fetch || [ -z "$GO_WANT" ]; then return 0; fi
  gv=$GO_WANT
  name="go$gv.$GO_OS-$GO_ARCH.tar.gz"
  t=$(stage_dir go)
  record_tmp go "$t"
  log "fetching Go $gv ($GO_OS-$GO_ARCH) into $DATA/go to build the k3 pane binary${GO:+ ($GO is older)}"
  want=""
  if fetch "https://go.dev/dl/?mode=json&include=all" "$t/releases.json"; then want=$(go_sha256 "$t/releases.json" "$name"); fi
  if [ -z "$want" ]; then
    log "WARNING: no sha256 for $name from go.dev (unreachable, or no such release); Go is not downloaded"
  elif ! { fetch "https://go.dev/dl/$name" "$t/$name" && [ "$(sha256_of "$t/$name")" = "$want" ] &&
    tar_extract "$t/$name" "$t"; }; then
    log "WARNING: the Go download failed or did not match the sha256 go.dev lists; nothing was installed"
  elif [ -z "$(go_version_of "$t/go/bin/go")" ]; then # run it: [ -x ] says no on a noexec mount even when go works
    log "WARNING: the downloaded Go does not run here ('$t/go/bin/go version' failed); nothing was installed"
  else
    mkdir -p "$DATA/go"
    rm -rf "$DATA/go/go$gv"
    mv "$t/go" "$DATA/go/go$gv"
    for d in "$DATA"/go/go*; do # keep only this toolchain
      if [ "$d" != "$DATA/go/go$gv" ]; then rm -rf "$d"; fi
    done
  fi
  rm -rf "$t"
  find_go || true
}

ensure_bwrap() { # Linux sandbox: through the package manager, as root or after a yes at a terminal
  if [ "$PLATFORM" != Linux ] || have bwrap || [ "$NO_DEPS" = 1 ] || [ -z "$PM" ] || [ "$PM" = brew ]; then return 0; fi
  # Never sudo unattended: a passwordless sudo is not consent. Root installs directly; anyone else is asked on the
  # terminal (/dev/tty: stdin is /dev/null or the piped script; never with --yes, never without a terminal), and sudo
  # then asks for the password itself.
  if [ "$(id -u)" != 0 ] && [ "${ROOT_APPROVED:-0}" != 1 ] && have sudo; then
    BWRAP_ASKED=1
    if ask_tty "Install bubblewrap now with sudo (it asks for your password)?"; then ROOT_APPROVED=1; fi
  fi
  if [ "$(id -u)" != 0 ] && [ "${ROOT_APPROVED:-0}" != 1 ]; then
    log "bubblewrap (the sandbox for unattended runs) needs root to install: $(hint_cmd bwrap)"
    return 0
  fi
  log "installing bubblewrap with $PM (the sandbox for unattended runs)"
  case "$PM" in
    dnf) as_root dnf install -y bubblewrap >&2 ;;
    apt-get) # a fresh image has no package index yet
      as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y bubblewrap >&2 ||
        { as_root apt-get update -q >&2 && as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y bubblewrap >&2; }
      ;;
    pacman) as_root pacman -S --needed --noconfirm bubblewrap >&2 ;;
    zypper) as_root zypper --non-interactive install bubblewrap >&2 ;;
    apk) as_root apk add bubblewrap >&2 ;;
  esac || log "WARNING: bubblewrap did not install; k3code runs unattended commands without the sandbox"
  return 0
}

default_ref() { # latest v* release tag on the remote (never a pre-release such as v1.2.0-rc1), else Main; fails
  # (prints nothing) when the remote cannot be reached
  if [ "$CHANNEL" = dev ]; then
    echo Main
    return 0
  fi
  if [ "$NO_GIT" = 1 ]; then
    out=$(remote_refs) || return 1
    t=$(printf '%s\n' "$out" | sed -n 's#.*refs/tags/v\([0-9][^/^-]*\)$#\1#p' | sort -t. -k1,1n -k2,2n -k3,3n | tail -n 1)
    if [ -n "$t" ]; then echo "v$t"; else echo Main; fi
    return 0
  fi
  out=$(git ls-remote --tags --refs --sort=-v:refname "$GIT_URL" 2>"$GIT_ERR") || return 1
  t=$(printf '%s\n' "$out" | sed -n 's#.*refs/tags/\(v[0-9][^/-]*\)$#\1#p' | head -n 1)
  echo "${t:-Main}"
}

# Without git, a GitHub repository is read over HTTPS: its ref list (what git ls-remote reads) and codeload archives.
github_slug() { # OWNER/REPO of an https://github.com URL; fails for any other URL
  s=${GIT_URL#https://github.com/}
  [ "$s" != "$GIT_URL" ] || return 1
  s=${s%/}
  s=${s%.git}
  case "$s" in */*/* | /* | */ | *[!A-Za-z0-9._/-]*) return 1 ;; */*) printf '%s' "$s" ;; *) return 1 ;; esac
}

remote_refs() { # "<sha> <ref>" lines like git ls-remote (annotated tags also as <ref>^{}): git, else GitHub over HTTPS
  if [ "$NO_GIT" != 1 ]; then
    git ls-remote "$GIT_URL" 2>"$GIT_ERR"
    return
  fi
  rr="$GIT_ERR.refs"
  if ! fetch "https://github.com/$(github_slug).git/info/refs?service=git-upload-pack" "$rr" 2>"$GIT_ERR"; then
    rm -f "$rr"
    return 1
  fi
  # pkt-lines: 4 hex digits of length, the SHA, a space, the ref (the first one also carries NUL + capabilities)
  tr '\000' ' ' <"$rr" | sed -n 's#^[0-9a-f]\{4\}\([0-9a-f]\{40\}\) \(refs/[^ ]*\).*$#\1 \2#p'
  rm -f "$rr"
}

archive_source() { # without git: REF's tree from GitHub's codeload into SRC_ROOT; sets SHA
  refs=$(remote_refs) || return 1
  sha=$(printf '%s\n' "$refs" | awk -v t="refs/tags/$REF" '$2 == t "^{}" { p = $1 } $2 == t { s = $1 } END { print (p ? p : s) }')
  path=refs/tags/$REF
  if [ -z "$sha" ]; then
    sha=$(printf '%s\n' "$refs" | awk -v h="refs/heads/$REF" '$2 == h { print $1; exit }')
    path=refs/heads/$REF
  fi
  if [ -z "$sha" ]; then
    case "$REF" in *[!0-9a-f]*) ;; *) if [ ${#REF} -eq 40 ]; then sha=$REF path=$REF; fi ;; esac
  fi
  if [ -z "$sha" ]; then
    echo "no branch, tag or full commit SHA named '$REF'" >"$GIT_ERR"
    return 1
  fi
  fetch "https://codeload.github.com/$(github_slug)/tar.gz/$path" "$TMP/src.tar.gz" 2>"$GIT_ERR" || return 1
  tar_extract "$TMP/src.tar.gz" "$SRC_ROOT" 1 2>"$GIT_ERR" || return 1
  rm -f "$TMP/src.tar.gz"
  SHA=$(printf '%s' "$sha" | cut -c 1-7)
}

# Network failures are told apart from private-repo failures: the git error text decides.
git_error_reason() { # prints private, offline or other, from the last git error in GIT_ERR
  if grep -qiE 'terminal prompts disabled|could not read username|authentication failed|repository not found|returned error: (401|403)' "$GIT_ERR" 2>/dev/null; then
    echo private
  elif grep -qiE 'could not resolve host|temporary failure in name resolution|failed to connect|network is unreachable|connection (timed out|refused|reset)|operation timed out' "$GIT_ERR" 2>/dev/null; then
    echo offline
  else
    echo other
  fi
}

git_error_hint() { # git_error_hint REASON: what to tell the user after "could not fetch"
  case "$1" in
    offline) echo "no network: check the connection and re-run" ;;
    private) echo "the repo is private or needs credentials: gh auth login && gh auth setup-git (or check --ref)" ;;
    *) echo "git said: $(tail -n 1 "$GIT_ERR" 2>/dev/null)" ;;
  esac
}

# The installed version built from REF (a complete one; the active version wins), empty when there is none.
recorded_version() {
  if [ -f "$DATA/current/.complete" ] && [ "$(cat "$DATA/current/.ref" 2>/dev/null)" = "$1" ]; then
    basename "$(readlink "$DATA/current")"
    return 0
  fi
  found=""
  for d in "$DATA"/versions/*; do
    [ -f "$d/.complete" ] && [ "$(cat "$d/.ref" 2>/dev/null)" = "$1" ] && found=$(basename "$d")
  done
  printf '%s' "$found"
}

plain_url() { # plain_url URL: an http(s) URL without its user:password@ part, so no credential is ever stored
  case "$1" in
    http://* | https://*)
      pu_rest=${1#*://}
      pu_auth=${pu_rest%%/*}
      printf '%s://%s%s\n' "${1%%://*}" "${pu_auth##*@}" "${pu_rest#"$pu_auth"}"
      ;;
    *) printf '%s\n' "$1" ;;
  esac
}

installed_ref() { # the ref the active version was built from, if it was recorded
  if [ -f "$DATA/current/.ref" ]; then cat "$DATA/current/.ref"; fi
  return 0
}

checkout_root() { # the k3code checkout this script sits in, if any
  d=$(cd "$(dirname "$0")/.." 2>/dev/null && pwd) || return 1
  [ -f "$d/core/pyproject.toml" ] && [ -f "$d/VERSION" ] && printf '%s' "$d"
}

# Sets REF: the latest tag on the remote, else Main; offline, the ref of the active version.
# Returns 3 when the remote is unreachable, nothing is installed yet and this script runs from a checkout of the
# default repository: the caller then installs that checkout (for example a Windows clone made with Windows git,
# whose credentials the WSL side does not have).
pick_default_ref() {
  if REF=$(default_ref); then return 0; fi
  REF=$(installed_ref)
  if [ -z "$REF" ]; then
    if [ "$GIT_URL" = "$DEFAULT_URL" ] && checkout_root >/dev/null; then
      log "could not reach $GIT_URL ($(git_error_hint "$(git_error_reason)")): installing this checkout instead (--from-source)"
      return 3
    fi
    die "could not reach $GIT_URL to find the latest version: $(git_error_hint "$(git_error_reason)"). Pass --ref to choose one"
  fi
  log "could not reach $GIT_URL for the latest version: keeping the installed $REF"
}

# git fetches a commit only by its full SHA. A shorter one is resolved against the remote's branch and tag tips.
resolve_short_sha() {
  case "$REF" in *[!0-9a-f]*) return 0 ;; esac
  if [ ${#REF} -lt 7 ] || [ ${#REF} -ge 40 ]; then return 0; fi
  refs=$(remote_refs) || return 0 # unreachable: the fetch below reports it
  if printf '%s\n' "$refs" | awk -v r="$REF" '$2 == "refs/heads/" r || $2 == "refs/tags/" r { f = 1 } END { exit !f }'; then
    return 0 # a branch or tag that happens to look like a SHA
  fi
  full=$(printf '%s\n' "$refs" | awk -v r="$REF" 'index($1, r) == 1 { print $1 }' | sort -u)
  case "$full" in
    "") die "--ref $REF looks like a short commit SHA, which git cannot fetch: pass the full 40-character SHA, a tag or a branch" ;;
    *[!0-9a-f]*) die "--ref $REF matches more than one commit on $GIT_URL: pass the full 40-character SHA" ;;
  esac
  log "--ref $REF is commit $full"
  REF=$full
}

# ---- source ----------------------------------------------------------------
# git in the checkout this script installs. A checkout owned by another user (a Windows clone seen from WSL, a
# shared one) is "dubious" to git, which then refuses every command: rev-parse failed silently, so each build was
# named X.Y.Z-src and an update never left the first one. Its own install.sh runs anyway, so its config is trusted.
# Both spellings of the path: git before 2.46 compares safe.directory with the symlink-free one.
SRC_PATHS="VERSION core tui panes rust" # what an install reads from a checkout (fixed names without spaces)
src_git() {
  gd=$(win_gitdir)
  if [ -n "$gd" ]; then
    git --git-dir="$gd" --work-tree="$SRC_ROOT" -C "$SRC_ROOT" "$@"
  else
    git -c safe.directory="$SRC_ROOT" -c safe.directory="$(cd "$SRC_ROOT" && pwd -P)" -C "$SRC_ROOT" "$@"
  fi
}

# A worktree that Windows git made (`git worktree add`, Orca, an agent's .claude/worktrees) holds a .git FILE naming
# its git directory as a Windows path (gitdir: C:/Users/.../.git/worktrees/x), which git in WSL cannot open: every
# command failed and install.ps1 --from-source stopped with "git cannot read the checkout". In WSL that path is
# translated and passed as --git-dir (an explicit git dir also skips the ownership check a Windows clone fails).
win_gitdir() {
  [ -f "$SRC_ROOT/.git" ] && have wslpath || return 0
  line=$(head -n 1 "$SRC_ROOT/.git" 2>/dev/null | tr -d '\r')
  case "$line" in
    "gitdir: "[A-Za-z]:[/\\]*) wslpath -a "${line#gitdir: }" 2>/dev/null || true ;;
  esac
}

# Without git there is no commit to name a build by, and a plain X.Y.Z-src made a second checkout look installed
# already. The name is then a checksum of the checkout's file names and contents: another checkout gets its own
# version and the same one keeps its name. File times do not count, the C locale fixes the sort order, and a fixed
# list of caches, dependencies and build outputs is skipped, so a test run or a TUI build does not change it.
# Only what the install reads counts (VERSION, core, tui, panes, rust): a Finder .DS_Store, editor state or an agent's
# .claude directory elsewhere in the checkout must not turn an unchanged tree into a new version.
tree_id() {
  if have sha256sum; then set -- sha256sum; else set -- shasum -a 256; fi
  roots=""
  for r in $SRC_PATHS; do [ -e "$SRC_ROOT/$r" ] && roots="$roots ./$r"; done
  # shellcheck disable=SC2086 # the roots are fixed names without spaces
  (cd "$SRC_ROOT" && LC_ALL=C find $roots \( -name .git -o -name .venv -o -name node_modules -o -name .k3dev \
    -o -name __pycache__ -o -name dist -o -name .pytest_cache -o -name .ruff_cache -o -name .k3code \
    -o -name .DS_Store -o -path ./panes/k3 -o -path ./rust/target \) -prune -o -type f ! -name '*.pyc' -exec "$@" {} +) | LC_ALL=C sort | "$@" | cut -c 1-12
}

acquire_source() {
  COMMIT_TIME="" # the committer time of the commit built (recorded as .committed, so a later install can tell which is older)
  if [ "$FROM" = source ]; then
    d=$(cd "$(dirname "$0")/.." 2>/dev/null && pwd) || d=""
    if [ -n "$d" ] && [ -f "$d/core/pyproject.toml" ] && [ -f "$d/VERSION" ]; then
      SRC_ROOT=$d
    elif [ -f ./core/pyproject.toml ] && [ -f ./VERSION ]; then
      SRC_ROOT=$(pwd)
    else
      die "--from-source must run from a k3code checkout (sh install/install.sh --from-source)"
    fi
    SOURCE_PATH=$SRC_ROOT
    SHA=$(src_git rev-parse --short HEAD 2>/dev/null || true)
    if [ -z "$SHA" ] && [ -e "$SRC_ROOT/.git" ] && have_git; then
      die "git cannot read the checkout $SRC_ROOT ($(src_git rev-parse HEAD 2>&1 | head -n 1)): without its commit every build of it would get the same version name"
    fi
    # Uncommitted edits get their own version (a checksum of the changes), so they are not hidden by the
    # build of the clean HEAD. Only what the install reads counts (as in tree_id): an agent's untracked .claude
    # directory (worktrees, which ls-files lists as directories cat cannot read) named every build of a clean HEAD
    # .dirty4294967295, and each update rebuilt it.
    # shellcheck disable=SC2086 # SRC_PATHS is a list of fixed names
    if [ -n "$SHA" ] && [ -n "$(src_git status --porcelain --untracked-files=normal -- $SRC_PATHS 2>/dev/null)" ]; then
      dirty=$( (src_git diff HEAD -- $SRC_PATHS && src_git ls-files --others --exclude-standard -- $SRC_PATHS |
        while IFS= read -r f; do cat "$SRC_ROOT/$f"; done) 2>/dev/null | cksum | cut -d' ' -f1)
      SHA="$SHA.dirty$dirty"
    fi
    if [ -n "$SHA" ]; then COMMIT_TIME=$(src_git log -1 --format=%ct HEAD 2>/dev/null || true); fi
    if [ -z "$SHA" ]; then
      id=$(tree_id)
      # without a checksum tool the name would be a bare X.Y.Z-src.tree and a second checkout would look installed
      case "$id" in *[!0-9a-f]*) id="" ;; esac
      if [ ${#id} -ne 12 ]; then die "cannot name this checkout without git: neither sha256sum nor shasum is available (install one of them or git)"; fi
      SHA=tree$id
    fi
  else
    [ -n "$GIT_URL" ] || GIT_URL=$DEFAULT_URL
    GIT_ERR=$(mktemp "${TMPDIR:-/tmp}/k3code-giterr.XXXXXX")
    record_tmp giterr "$GIT_ERR"
    if [ -z "$REF" ]; then
      if ! pick_default_ref; then
        FROM=source
        acquire_source
        return 0
      fi
    fi
    resolve_short_sha
    # A tag never moves, so a complete install of it needs no network at all (this works offline).
    case "$REF" in
      v[0-9]*)
        VER=$(recorded_version "$REF")
        if [ -n "$VER" ]; then
          VERDIR=$DATA/versions/$VER
          SRC_ROOT=""
          return 0
        fi
        ;;
    esac
    TMP=$(stage_dir src) # the TUI and the k3 binary build in this checkout
    record_tmp src "$TMP"
    SRC_ROOT=$TMP/src
    mkdir "$SRC_ROOT"
    log "fetching $REF from $GIT_URL"
    if [ "$NO_GIT" = 1 ]; then
      fetched=0
      if archive_source; then fetched=1; fi
    else
      git -c init.defaultBranch=main init -q "$SRC_ROOT"
      fetched=0
      # no auto-maintenance: its worktree prune deletes files through a linked .git/worktrees
      if git -c maintenance.auto=false -c gc.auto=0 -C "$SRC_ROOT" fetch -q --depth 1 "$GIT_URL" "$REF" 2>"$GIT_ERR"; then
        git -C "$SRC_ROOT" checkout -q FETCH_HEAD
        SHA=$(git -C "$SRC_ROOT" rev-parse --short HEAD)
        COMMIT_TIME=$(git -C "$SRC_ROOT" log -1 --format=%ct HEAD 2>/dev/null || true)
        fetched=1
      fi
    fi
    if [ "$fetched" != 1 ]; then
      msg="could not fetch '$REF' from $GIT_URL: $(git_error_hint "$(git_error_reason)")"
      # A branch moves, so it is always fetched first; the installed build of it is the fallback when that fails.
      VER=$(recorded_version "$REF")
      if [ -z "$VER" ]; then die "$msg"; fi
      log "$msg. Using the installed version $VER"
      VERDIR=$DATA/versions/$VER
      SRC_ROOT=""
      return 0
    fi
  fi
  if [ ! -f "$SRC_ROOT/core/pyproject.toml" ] || [ ! -f "$SRC_ROOT/VERSION" ]; then
    die "not a k3code checkout (no core/pyproject.toml or VERSION): $SRC_ROOT"
  fi
  VER="$(tr -d '[:space:]' <"$SRC_ROOT/VERSION")-src${SHA:+.$SHA}"
  VERDIR="$DATA/versions/$VER"
  return 0
}

# ---- build -----------------------------------------------------------------
tui_failed() { # tui_failed WHY: the TUI was built and the build failed (a skipped one is not a failure)
  # `k3code update` stages with --no-activate and must not switch to a version that lost the TUI because the npm
  # registry was unreachable; the half-built version is removed on exit, so the next update builds it again
  if [ "${K3_REQUIRE_TUI:-0}" = 1 ]; then die "$1; nothing was activated"; fi
  log "WARNING: $1; k3code will use the line REPL"
}

build_tui() {
  if [ "${K3_SKIP_TUI:-0}" = 1 ]; then return 0; fi
  if [ "$NODE_OK" != 1 ]; then
    log "TUI skipped: node 20+ with npm not found (k3code falls back to the line REPL)"
    return 0
  fi
  log "building the TUI (npm ci; this takes a minute)"
  tui=$SRC_ROOT/tui
  if [ "$FROM" = source ]; then # the build writes node_modules and dist: never into the user's checkout
    TUI_TMP=$(stage_dir tui)
    # cleanup removes it on exit; after a SIGKILL the run that takes over the lock finds it here
    record_tmp tui "$TUI_TMP"
    # Copy through a tarball file, not a tar pipe: tar's own mkdir can fail (openat2 ENOSYS) on some kernels and
    # sandboxes, and tar_extract falls back to a member-wise copy there. The tarball is removed with the stage dir.
    if ! tar -cf "$TUI_TMP/tui.tar" -C "$SRC_ROOT" --exclude=node_modules --exclude=dist tui ||
      ! tar_extract "$TUI_TMP/tui.tar" "$TUI_TMP"; then
      tui_failed "could not copy the TUI sources to $TUI_TMP"
      return 0
    fi
    rm -f "$TUI_TMP/tui.tar"
    tui=$TUI_TMP/tui
  fi
  if (cd "$tui" && npm ci --no-audit --no-fund >&2 && npm run build:ink >&2 && npm run build >&2) &&
    [ -d "$tui/dist" ]; then
    cp -R "$tui/dist" "$VERDIR/tui/dist"
    # Build receipts belong to the build tooling; nothing at runtime reads them.
    rm -f "$VERDIR/tui/dist/hermes-build.json" "$VERDIR/tui/dist/.k3code-product"
  else
    tui_failed "the TUI did not build (output above)"
  fi
  return 0
}

build_panes() {
  if [ "${K3_SKIP_GO:-0}" = 1 ]; then return 0; fi
  if ! find_go; then
    log "k3 pane binary skipped: go not found (optional)"
    return 0
  fi
  log "building the k3 pane binary"
  if ! (cd "$SRC_ROOT/panes" && go_isolate "$GO" && CGO_ENABLED=0 "$GO" build -trimpath -ldflags "-s -w" -o "$VERDIR/bin/k3" ./cmd/k3 >&2); then
    log "WARNING: the k3 pane binary did not build (output above); the multi-window binary is missing"
    printf 'k3: the go build failed\n' >"$VERDIR/.degraded" # k3code update reports it (k3 is optional: the version stays)
  fi
  if [ -d "$DATA/go/path" ]; then rm -rf "$DATA/go/path"; fi # the module cache is only needed during the build
  return 0
}

# A complete version whose k3 build failed (.degraded) is reused as it is by every later run for the same commit, so
# the build is tried again there; .degraded goes once the binary is in place (a skip, no go, leaves it).
retry_k3_build() {
  if ! grep -q '^k3:' "$VERDIR/.degraded" 2>/dev/null || [ ! -d "$SRC_ROOT/panes" ]; then return 0; fi
  log "the k3 pane binary of $VER did not build last time: trying again"
  mkdir -p "$VERDIR/bin"
  build_panes
  if [ -f "$VERDIR/bin/k3" ]; then rm -f "$VERDIR/.degraded"; fi
  return 0
}

# k3d (rust/crates/k3d) is optional like k3: without it the gateway answers k3d.* with k3d_unavailable.
k3d_starts() { # k3d_starts BIN: BIN runs. k3d has no --version: an unknown flag prints its usage and exits (no socket)
  # a probe that never returns fails (and the previous k3d is kept) instead of hanging the install or the update
  if have timeout; then
    out=$(timeout 5 "$1" --version 2>&1 </dev/null) || true
  else # no timeout (stock macOS): the probe runs in the background and is killed by pid after 5 s
    probe=$(stage_dir probe)
    "$1" --version >"$probe/out" 2>&1 </dev/null &
    probe_pid=$!
    probe_secs=0
    while kill -0 "$probe_pid" 2>/dev/null && [ "$probe_secs" -lt 5 ]; do
      sleep 1
      probe_secs=$((probe_secs + 1))
    done
    kill "$probe_pid" 2>/dev/null || true
    wait "$probe_pid" 2>/dev/null || true
    out=$(cat "$probe/out" 2>/dev/null) || true
    rm -rf "$probe"
  fi
  case "$out" in "usage: k3d"* | "k3d "*) return 0 ;; esac
  return 1
}

# Only the current and the previous version are kept, so a version without k3d after a failed build would lose it for
# good two updates later. The active version's k3d goes into the new version instead (`k3code update --rollback`
# still returns to the whole previous version).
keep_previous_k3d() { # keep_previous_k3d WHY
  printf 'k3d: %s\n' "$1" >"$VERDIR/.k3d-pending" # retry_k3d_build tries again on the next run for this version
  prev=$DATA/current/bin/k3d
  if [ -f "$prev" ] && k3d_starts "$prev"; then
    cp "$prev" "$VERDIR/bin/k3d.new" && chmod 755 "$VERDIR/bin/k3d.new" && mv -f "$VERDIR/bin/k3d.new" "$VERDIR/bin/k3d"
    log "WARNING: $1; keeping the k3d sidecar of $(basename "$(readlink "$DATA/current")")"
  else
    log "WARNING: $1; there is no k3d sidecar (the gateway answers k3d.* with k3d_unavailable)"
  fi
  return 0
}

build_k3d() {
  if [ "${K3_SKIP_K3D:-0}" = 1 ] || [ ! -f "$SRC_ROOT/rust/crates/k3d/Cargo.toml" ]; then return 0; fi
  if ! find_cargo; then
    log "k3d sidecar skipped: cargo not found (optional; the gateway answers k3d.* with k3d_unavailable)"
    printf 'k3d: cargo not found\n' >"$VERDIR/.k3d-pending" # retry_k3d_build tries again once cargo is there
    return 0
  fi
  log "building the k3d sidecar (cargo build --release; the first build takes a minute)"
  # the build writes its target dir: never into the user's checkout. cleanup removes it on exit; after a SIGKILL the
  # run that takes over the lock removes DATA/tmp (clean_stage)
  K3D_TMP=$(stage_dir cargo)
  built=$K3D_TMP/release/k3d
  # in rust/, so rustup reads rust-toolchain.toml; --locked builds the Cargo.lock set and never rewrites it
  if (cd "$SRC_ROOT/rust" && PATH="$(dirname "$CARGO"):$PATH" CARGO_TARGET_DIR=$K3D_TMP \
    "$CARGO" build --release --locked -p k3d >&2) && [ -f "$built" ]; then
    if k3d_starts "$built"; then
      # through a rename: on a retry the old binary may be running (cp onto it fails with "text file busy")
      cp "$built" "$VERDIR/bin/k3d.new" && chmod 755 "$VERDIR/bin/k3d.new" && mv -f "$VERDIR/bin/k3d.new" "$VERDIR/bin/k3d"
      rm -f "$VERDIR/.k3d-pending"
    else
      keep_previous_k3d "the new k3d sidecar does not start"
    fi
  else
    keep_previous_k3d "the k3d sidecar did not build (output above)"
  fi
  rm -rf "$K3D_TMP"
  K3D_TMP=""
  return 0
}

# A complete version is reused as it is by every later run for the same commit, so a k3d that was skipped (no cargo)
# or did not build or start (.k3d-pending), or a version an older installer made without k3d, is built there. Without
# cargo it stays as it is (doctor warns).
retry_k3d_build() {
  if [ "${K3_SKIP_K3D:-0}" = 1 ] || [ ! -f "$SRC_ROOT/rust/crates/k3d/Cargo.toml" ]; then return 0; fi
  if [ -f "$VERDIR/bin/k3d" ] && [ ! -f "$VERDIR/.k3d-pending" ]; then return 0; fi
  if ! find_cargo; then return 0; fi
  log "the k3d sidecar of $VER was not built last time: trying again"
  mkdir -p "$VERDIR/bin"
  build_k3d
  return 0
}

# The installed core is a regular copy (it must not depend on a checkout that can be switched or deleted).
# Its runtime dependencies are the locked set from core/uv.lock without the dev group, so the install is the
# set CI tested. --locked fails on a stale lock (a missing dependency) instead of installing the stale set.
# The export keeps the lock's hashes and --require-hashes installs only files that match them (every uv with
# `export` writes them).
# A checkout without a lock file (an older tag) resolves the dependencies as before.
install_core_copy() {
  if [ ! -f "$SRC_ROOT/core/uv.lock" ]; then
    log "no core/uv.lock in this checkout: resolving the dependencies"
    "$UV" pip install --quiet --python "$VERDIR/venv/bin/python" "$SRC_ROOT/core" >&2
    return 0
  fi
  REQS=$(mktemp "${TMPDIR:-/tmp}/k3code-reqs.XXXXXX")
  record_tmp reqs "$REQS"
  "$UV" export --quiet --project "$SRC_ROOT/core" --locked --no-dev --no-emit-project -o "$REQS" >/dev/null ||
    die "could not export the locked runtime dependencies (core/uv.lock is stale?): run 'uv lock' in core/"
  "$UV" pip install --quiet --python "$VERDIR/venv/bin/python" --require-hashes -r "$REQS" >&2
  "$UV" pip install --quiet --python "$VERDIR/venv/bin/python" --no-deps "$SRC_ROOT/core" >&2
  rm -f "$REQS"
  REQS=""
}

# put_file FILE VALUE: FILE holds VALUE. It is only written when it differs (a repeated run changes nothing), through a
# temp file and a rename, so an interrupted write never leaves a torn file.
put_file() {
  if [ "$(cat "$1" 2>/dev/null)" != "$2" ]; then
    printf '%s\n' "$2" >"$1.new"
    mv -f "$1.new" "$1"
  fi
  return 0
}

# A git build and a source build of one commit share the version name, so the version may be complete already: the way
# this run was asked for is recorded on every run, not only on a build. A git install keeps `.ref` and `.url` (the ref
# and the remote `k3code update` follows: a SHA pins it, a branch or tag does not; a fork or mirror, not upstream) and
# no checkout path; a source install keeps the checkout path and neither (it follows the checkout).
record_origin() {
  if [ "$FROM" = source ]; then
    put_file "$DATA/source_path" "$SOURCE_PATH"
    rm -f "$VERDIR/.ref" "$VERDIR/.url"
  fi
  if [ "$FROM" = git ]; then
    put_file "$VERDIR/.ref" "$REF"
    put_file "$VERDIR/.url" "$(plain_url "$GIT_URL")"
  fi
  return 0
}

install_version() {
  if [ -f "$VERDIR/.complete" ]; then
    log "version $VER already installed"
    retry_k3_build
    retry_k3d_build
    record_origin # the build is reused, but the ref, remote and checkout asked for now are what the install follows
    return 0
  fi
  log "installing version $VER into $VERDIR"
  rm -rf "$VERDIR"
  mkdir -p "$VERDIR"
  BUILDING=$VERDIR
  if [ "${K3_STUB_VENV:-0}" = 1 ]; then # tests: a fake core command, no uv, no network
    mkdir -p "$VERDIR/venv/bin"
    # the stub answers --version, and fails on `doctor` so the tests show that presetup ignores the doctor's status;
    # it echoes its arguments on `setup`, so the tests see how --with-tools calls it
    # shellcheck disable=SC2016 # the $1 belongs to the stub script, not to this shell
    printf '#!/bin/sh\ncase "$1" in\ndoctor) echo "! browser: stub (K3_STUB_VENV) data=$K3CODE_DATA"; exit 1 ;;\nsetup) echo "stub-setup: $*" ;;\n*) echo "k3code %s" ;;\nesac\n' "$VER" \
      >"$VERDIR/venv/bin/k3code"
    chmod +x "$VERDIR/venv/bin/k3code"
  else
    "$UV" venv --quiet --python '>=3.12' "$VERDIR/venv" >&2 ||
      die "could not create a Python 3.12+ environment; try: $(hint_cmd python)"
    if [ "${K3_SKIP_PIP:-0}" != 1 ]; then
      log "installing the k3code core"
      if [ "${K3_EDITABLE:-0}" = 1 ]; then
        "$UV" pip install --quiet --python "$VERDIR/venv/bin/python" -e "$SRC_ROOT/core" >&2
      else
        install_core_copy
      fi
    fi
  fi
  mkdir -p "$VERDIR/tui" "$VERDIR/bin"
  build_tui
  build_panes
  build_k3d
  if [ "${K3_SKIP_PIP:-0}" != 1 ]; then
    "$VERDIR/venv/bin/k3code" --version >&2 || die "the new version does not start (k3code --version failed); nothing was activated"
  fi
  record_origin
  if [ -n "${COMMIT_TIME:-}" ]; then printf '%s\n' "$COMMIT_TIME" >"$VERDIR/.committed"; fi
  printf '%s\n' "$VER" >"$VERDIR/.complete"
  BUILDING=""
  return 0
}

# ---- activation ------------------------------------------------------------
link_bin() { # link_bin NAME TARGET: BIN/NAME -> TARGET; drops a stale link of ours; never replaces someone else's
  lb=$(readlink "$BIN/$1" 2>/dev/null || true)
  if [ -e "$2" ]; then
    if [ "$lb" = "$2" ]; then return 0; fi
    if [ -e "$BIN/$1" ] || [ -L "$BIN/$1" ]; then
      case "$lb" in
        "$DATA"/*) ;;
        *)
          if [ "$FORCE" != 1 ]; then
            log "WARNING: $BIN/$1 is not a link into $DATA (another program?): left in place; --force replaces it"
            return 0
          fi
          rm -f "$BIN/$1"
          ;;
      esac
    fi
    ln -sfn "$2" "$BIN/$1"
  else
    case "$lb" in
      "$DATA"/*) rm -f "$BIN/$1" ;;
    esac
  fi
  return 0
}

set_current() { # set_current DIR: point DATA/current at DIR with one rename, so no reader ever sees it missing
  nl="$DATA/.current.$$"
  rm -f "$nl"
  ln -s "$1" "$nl"
  if mv -T "$nl" "$DATA/current" 2>/dev/null; then return 0; fi # GNU, busybox
  if [ -L "$nl" ] && mv -h "$nl" "$DATA/current" 2>/dev/null; then return 0; fi # macOS, BSD: -h does not follow
  rm -f "$nl"
  ln -sfn "$1" "$DATA/current"
}

prune_versions() { # keep the current and the previous version, and the one the running daemon executes from
  prev=$(cat "$DATA/previous" 2>/dev/null || true)
  busy=$(daemon_version)
  for d in "$DATA"/versions/*; do
    [ -d "$d" ] || continue
    n=$(basename "$d")
    case "$n" in "$VER" | "$prev") continue ;; esac
    if [ -n "$busy" ] && [ "$n" = "$busy" ]; then
      log "kept old version $n: the running k3code daemon still executes from it"
      continue
    fi
    rm -rf "$d"
    log "removed old version $n"
  done
  return 0
}

# The daemon is a systemd user unit only when `k3code service install` wrote one (the path uninstall.sh uses too).
daemon_unit() { [ "$PLATFORM" = Linux ] && have systemctl && [ -f "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/k3code.service" ]; }

daemon_version() { # the versions/<name> the running k3code daemon executes from; empty when none or unknown
  daemon_unit || return 0
  pid=$(systemctl --user show -p MainPID --value k3code.service 2>/dev/null || true)
  case "$pid" in '' | 0 | *[!0-9]*) return 0 ;; esac
  [ -d "/proc/$pid" ] || return 0
  real=$(cd "$DATA" 2>/dev/null && pwd -P) || real=$DATA
  # a venv python's exe is the base interpreter, so the version shows in its cwd or command line (the shebang path)
  {
    readlink "/proc/$pid/exe"
    readlink "/proc/$pid/cwd"
    tr '\0' '\n' <"/proc/$pid/cmdline"
  } 2>/dev/null |
    while IFS= read -r p; do
      case "$p" in
        "$DATA"/versions/*) p=${p#"$DATA"/versions/} ;;
        "$real"/versions/*) p=${p#"$real"/versions/} ;;
        *) continue ;;
      esac
      printf '%s\n' "${p%%/*}"
      break
    done
}

restart_daemon() { # a running daemon keeps executing the old version until it restarts
  daemon_unit || return 0
  systemctl --user is-active --quiet k3code.service 2>/dev/null || return 0
  systemctl --user reset-failed k3code.service 2>/dev/null || true
  if systemctl --user restart k3code.service >&2; then
    log "restarted the k3code daemon (k3code.service) on $VER"
  else
    log "WARNING: could not restart k3code.service; it still runs the old version: systemctl --user restart k3code.service"
  fi
  return 0
}

# lt, gt or eq: how the X.Y.Z that starts version name A compares with B's. eq too when either is not dotted numbers.
version_order() {
  awk -v a="${1%%-*}" -v b="${2%%-*}" 'BEGIN {
    if (a !~ /^[0-9]+(\.[0-9]+)*$/ || b !~ /^[0-9]+(\.[0-9]+)*$/) { print "eq"; exit }
    n = split(a, x, "."); m = split(b, y, ".")
    for (i = 1; i <= (n > m ? n : m); i++) {
      if (x[i] + 0 != y[i] + 0) { print (x[i] + 0 < y[i] + 0 ? "lt" : "gt"); exit }
    }
    print "eq"
  }'
}

# Is VER older than the installed version CUR? A lower X.Y.Z says so; at the same X.Y.Z the commit times recorded at
# build do. An install from before they were recorded, or a build without git, cannot be compared: not older.
older_than_installed() {
  case $(version_order "$VER" "$1") in
    lt) return 0 ;;
    gt) return 1 ;;
  esac
  new=$(cat "$VERDIR/.committed" 2>/dev/null || true)
  old=$(cat "$DATA/versions/$1/.committed" 2>/dev/null || true)
  case "$new" in '' | *[!0-9]*) return 1 ;; esac
  case "$old" in '' | *[!0-9]*) return 1 ;; esac
  [ "$new" -lt "$old" ]
}

activate() {
  cur=""
  if [ -L "$DATA/current" ]; then cur=$(basename "$(readlink "$DATA/current")"); fi
  if [ "$cur" != "$VER" ]; then
    if [ -n "$cur" ]; then printf '%s\n' "$cur" >"$DATA/previous"; fi
    set_current "$VERDIR"
    log "current -> $VER${cur:+ (previous: $cur, kept for rollback)}"
    if [ -n "$cur" ] && older_than_installed "$cur"; then
      log "this is older than the installed version $cur: activated anyway; k3code update --rollback returns to $cur"
    fi
  fi
  if [ "$FROM" = git ] && [ -e "$DATA/source_path" ]; then rm -f "$DATA/source_path"; fi
  link_bin k3code "$DATA/current/venv/bin/k3code"
  link_bin k3 "$DATA/current/bin/k3"
  if [ "$cur" != "$VER" ]; then restart_daemon; fi
  prune_versions
}

import_bundle() {
  [ -f "$BUNDLE" ] || die "bundle not found: $BUNDLE"
  log "importing $BUNDLE (settings and sessions; secrets are not in bundles)"
  "$DATA/current/venv/bin/k3code" import "$BUNDLE" --yes >&2 || die "import of $BUNDLE failed"
}

# --with-tools: seeds the tier-1 MCP servers (only when mcp.servers is absent). Runs only when a config exists: it
# writes one, and first_run skips onboarding once a config is there. Never fails the install.
setup_tools() {
  if [ ! -f "${K3CODE_HOME:-$HOME/.k3code}/config.yaml" ]; then
    log "--with-tools: no k3code config yet; the first run's onboarding sets up the tools"
    return 0
  fi
  ANSWERS=$(mktemp "${TMPDIR:-/tmp}/k3code-answers.XXXXXX") || {
    log "--with-tools: could not create an answers file; skipped"
    return 0
  }
  printf '{}\n' >"$ANSWERS" # --answers needs an existing file; {} keeps every default
  log "--with-tools: k3code setup --step tools"
  "$DATA/current/venv/bin/k3code" setup --step tools --non-interactive --answers "$ANSWERS" --no-probe >&2 ||
    log "--with-tools: the tools step did not finish; continuing"
  return 0
}

# ---- presetup ----------------------------------------------------------------
# Optional extras after activation (--minimal skips them all). Never fails the install: each step runs in its own
# `||` context, so a failing step is reported and the next one still runs. Every step is safe to re-run: it
# writes a marker only when it did something, so a second run changes nothing.
presetup() {
  log "presetup (optional; --minimal skips it):"
  presetup_step sandbox presetup_sandbox
  presetup_step chromium presetup_chromium
  presetup_step doctor presetup_doctor
  return 0
}

presetup_step() { # presetup_step NAME FUNC
  "$2" || log "presetup: $1 step did not finish; continuing"
  return 0
}

# Same probe as k3code's sandbox.usable(): bwrap has to run a command inside its namespaces.
bwrap_cmd() { printf '%s' "${K3_BWRAP:-bwrap}"; }
bwrap_usable() {
  b=$(command -v "$(bwrap_cmd)" 2>/dev/null) || return 1
  if have timeout; then
    timeout 10 "$b" --die-with-parent --unshare-pid --ro-bind / / --dev /dev --proc /proc /bin/true >/dev/null 2>&1
  else
    "$b" --die-with-parent --unshare-pid --ro-bind / / --dev /dev --proc /proc /bin/true >/dev/null 2>&1
  fi
}

# Never runs sudo unattended: the install command is printed, and run only after a yes on a terminal.
presetup_sandbox() {
  if [ "$PLATFORM" != Linux ]; then return 0; fi
  if bwrap_usable; then
    log "presetup: sandbox ok (bubblewrap works here)"
    return 0
  fi
  if have "$(bwrap_cmd)"; then
    log "presetup: WARNING: bubblewrap is installed but cannot create a sandbox here (user namespaces blocked?)"
    say "      unattended runs (auto, yolo, background) are not sandboxed until this is fixed"
    # Ubuntu 23.10+ (24.04 LTS): AppArmor lets an unprivileged program create a user namespace only under a profile
    # that allows it, and bwrap has none. Same text as doctor.py _unusable_bwrap_fix; K3_APPARMOR_USERNS is for tests.
    if [ "$(cat "${K3_APPARMOR_USERNS:-/proc/sys/kernel/apparmor_restrict_unprivileged_userns}" 2>/dev/null)" = 1 ]; then
      b=$(command -v "$(bwrap_cmd)" 2>/dev/null) || b=$(bwrap_cmd)
      say "      Ubuntu restricts user namespaces with AppArmor. Allow bwrap: write these 3 lines to /etc/apparmor.d/bwrap: \`abi <abi/4.0>,\` \`include <tunables/global>\` \`profile bwrap $b flags=(unconfined) { userns, }\`, then \`sudo apparmor_parser -r /etc/apparmor.d/bwrap\`; or lift the restriction for every program: \`sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0\` (persist it in /etc/sysctl.d/)"
    fi
    return 0
  fi
  log "presetup: WARNING: bubblewrap is not installed; unattended runs (auto, yolo, background) are not sandboxed"
  cmd=$(hint_cmd bwrap)
  say "      install it:  $cmd"
  case "$cmd" in
    "sudo "*)
      if [ "${BWRAP_ASKED:-0}" != 1 ] && ask_tty "Run that now? (sudo asks for your password)"; then # asked once per run
        if sh -c "$cmd" </dev/tty >/dev/tty 2>&1 && bwrap_usable; then
          log "presetup: sandbox ok (bubblewrap installed)"
        else
          log "presetup: bubblewrap still not usable; run the command above by hand"
        fi
      fi
      ;;
  esac
  return 0
}
# Chromium for the browser tool: the headless shell only (about 115 MiB download plus ffmpeg, about 266 MB on disk).
# The full browser would add about 196 MB. It lives under $DATA/browsers, outside versions/, so an update keeps it.
PLAYWRIGHT_VERSION=1.63.0
chromium_present() { # the marker from an earlier run and the browser it names are both still there
  [ -f "$DATA/presetup/chromium-$PLAYWRIGHT_VERSION" ] || return 1
  if [ "${K3_STUB_VENV:-0}" = 1 ]; then return 0; fi
  # the Playwright package lives in the version's venv: a new version without it repeats only the cheap pip step
  "$VERDIR/venv/bin/python" -c "import playwright" >/dev/null 2>&1 || return 1
  for d in "$DATA"/browsers/chromium_headless_shell-*; do
    [ -d "$d" ] && return 0
  done
  return 1
}

# A downloaded headless shell can still fail to start: Playwright does not install the system libraries it links
# (libnss3, libnspr4 and libasound2 are missing on a bare Ubuntu). Start it once; on a failure name what the loader
# cannot find. The health subset that follows prints the install command. Returns 1 only when it ran and failed.
chromium_starts() {
  b=""
  for f in "$DATA"/browsers/chromium_headless_shell-*/*/chrome-headless-shell "$DATA"/browsers/chromium_headless_shell-*/*/headless_shell; do
    if [ -x "$f" ]; then
      b=$f
      break
    fi
  done
  if [ -z "$b" ]; then return 0; fi # nothing to start (a stub run, or the download is elsewhere)
  if have timeout; then out=$(timeout 20 "$b" --version 2>&1) && return 0; else out=$("$b" --version 2>&1) && return 0; fi
  missing=""
  if have ldd; then missing=$(ldd "$b" 2>/dev/null | sed -n 's/^[[:space:]]*\(.*\) => not found.*/\1/p' | tr '\n' ' ') || missing=""; fi
  if [ -n "$missing" ]; then
    log "presetup: WARNING: Chromium is downloaded but cannot start: missing system libraries: ${missing% }"
    say "      the browser tool stays off until they are installed (the health check below gives the command)"
  else
    log "presetup: WARNING: Chromium is downloaded but failed to run: $(printf '%s\n' "$out" | head -n 1)"
  fi
  return 1
}

presetup_chromium() {
  if [ "${K3CODE_SKIP_CHROMIUM:-0}" = 1 ]; then
    log "presetup: Chromium skipped (K3CODE_SKIP_CHROMIUM=1)"
    return 0
  fi
  if chromium_present; then
    if chromium_starts; then log "presetup: Chromium already installed in $DATA/browsers"; fi
    return 0
  fi
  if [ "${K3_STUB_VENV:-0}" = 1 ]; then # tests: nothing is downloaded; the marker records the decision
    mkdir -p "$DATA/presetup"
    printf 'stub\n' >"$DATA/presetup/chromium-$PLAYWRIGHT_VERSION"
    log "presetup: Chromium stub (K3_STUB_VENV)"
    return 0
  fi
  if [ "$NO_DEPS" = 1 ]; then
    log "presetup: Chromium not installed (--no-install-deps; it downloads about 115 MiB)"
    return 0
  fi
  log "presetup: installing Chromium for the browser tool (about 115 MiB download; K3CODE_SKIP_CHROMIUM=1 skips it)"
  if ! "$UV" pip install --quiet --python "$VERDIR/venv/bin/python" "playwright==$PLAYWRIGHT_VERSION" >&2; then
    log "presetup: WARNING: could not install Playwright; the browser tool stays off"
    return 0
  fi
  if ! PLAYWRIGHT_BROWSERS_PATH="$DATA/browsers" "$VERDIR/venv/bin/python" -m playwright install --only-shell chromium >&2; then
    log "presetup: WARNING: Chromium did not install (output above); run the installer again to retry"
    return 0
  fi
  mkdir -p "$DATA/presetup"
  printf '%s\n' "$PLAYWRIGHT_VERSION" >"$DATA/presetup/chromium-$PLAYWRIGHT_VERSION"
  if chromium_starts; then log "presetup: Chromium installed in $DATA/browsers"; fi
  return 0
}
presetup_doctor() {
  if [ ! -x "$DATA/current/venv/bin/k3code" ]; then
    log "presetup: health subset skipped (k3code is not installed)"
    return 0
  fi
  log "presetup: health subset (warnings only; 'k3code doctor' gives the full report)"
  out=$(K3CODE_DATA="$DATA" "$DATA/current/venv/bin/k3code" doctor --install 2>/dev/null) || true
  if [ -n "$out" ]; then say "$out"; fi
  return 0
}

# ---- main ------------------------------------------------------------------
main() {
  export GIT_TERMINAL_PROMPT=0
  FROM="" GIT_URL="" REF="" CHANNEL=stable WANT_VERSION="" PREFIX="$HOME/.local" BUNDLE=""
  YES=0 NO_DEPS=0 CHECK=0 ACTIVATE=1 PRINT_VERSION=0 PRESETUP=1 ALLOW_ROOT=0 FORCE=0 NO_GIT=0 WITH_TOOLS=0
  if [ "${K3_NO_DOWNLOAD:-0}" = 1 ]; then NO_DEPS=1; fi
  while [ $# -gt 0 ]; do
    case "$1" in
      --from-source) FROM=source ;;
      --from-git)
        FROM=git
        if [ $# -ge 2 ]; then
          case "$2" in
            -*) ;;
            *)
              GIT_URL=$2
              shift
              ;;
          esac
        fi
        ;;
      --ref)
        [ $# -ge 2 ] || die "--ref needs a value"
        REF=$2
        shift
        ;;
      --channel)
        [ $# -ge 2 ] || die "--channel needs a value"
        CHANNEL=$2
        shift
        ;;
      --version)
        [ $# -ge 2 ] || die "--version needs a value"
        WANT_VERSION=${2#v}
        shift
        ;;
      --prefix)
        [ $# -ge 2 ] || die "--prefix needs a directory"
        PREFIX=$2
        shift
        ;;
      --from-bundle)
        [ $# -ge 2 ] || die "--from-bundle needs a file"
        BUNDLE=$2
        shift
        ;;
      --yes | -y) YES=1 ;; # older callers; nothing is asked, and presetup never prompts for sudo
      --no-install-deps) NO_DEPS=1 ;;
      --minimal) PRESETUP=0 ;;
      --with-tools) WITH_TOOLS=1 ;;
      --check) CHECK=1 ;;
      --allow-root) ALLOW_ROOT=1 ;;
      --force) FORCE=1 ;;
      --no-activate) ACTIVATE=0 ;;
      --print-version) PRINT_VERSION=1 ;;
      --no-setup | --headless) ;; # legacy no-ops: setup no longer runs here; old callers (k3code update) still pass it
      -h | --help)
        usage
        exit 0
        ;;
      *) die "unknown option: $1 (see --help)" ;;
    esac
    shift
  done
  case "$CHANNEL" in stable | dev) ;; *) die "--channel must be stable or dev" ;; esac
  if [ -n "$BUNDLE" ] && [ ! -f "$BUNDLE" ]; then die "bundle not found: $BUNDLE (checked before installing anything)"; fi
  if [ -n "$WANT_VERSION" ] && [ -z "$REF" ]; then REF="v$WANT_VERSION"; fi
  if [ -z "$FROM" ]; then FROM=git; fi
  if [ "${K3_EDITABLE:-0}" = 1 ] && [ "$FROM" = git ]; then
    die "K3_EDITABLE=1 needs --from-source (a --from-git build comes from a temporary clone)"
  fi
  case "$PREFIX" in /*) ;; *) PREFIX="$(pwd)/$PREFIX" ;; esac # links must not be relative to the cwd
  DATA="${K3CODE_DATA:-$PREFIX/share/k3code}"
  BIN="${K3_BIN_DIR:-$PREFIX/bin}"
  case "$DATA" in /*) ;; *) DATA="$(pwd)/$DATA" ;; esac
  case "$BIN" in /*) ;; *) BIN="$(pwd)/$BIN" ;; esac
  trap cleanup EXIT
  trap 'exit 1' INT TERM
  detect_platform
  detect_pm
  if [ "$CHECK" = 1 ]; then
    report
    exit 0
  fi
  check_user
  mkdir -p "$DATA" "$BIN"
  take_lock
  INSTALL_LOG="${K3_INSTALL_LOG:-$DATA/install.log}"
  # only the user reads the log: it names URLs and paths (credentials in URLs are redacted)
  (umask 077 && : >>"$INSTALL_LOG") 2>/dev/null || true
  chmod 600 "$INSTALL_LOG" 2>/dev/null || true
  printf '\n==== %s install start (args: %s) ====\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$(redact "$*")" >>"$INSTALL_LOG" 2>/dev/null || true
  report
  if [ "$NO_DEPS" = 1 ]; then export UV_PYTHON_DOWNLOADS=never; fi
  if [ "$FROM" = git ] && ! have_git; then
    GIT_URL=${GIT_URL:-$DEFAULT_URL}
    github_slug >/dev/null || die "git is needed for --from-git $GIT_URL (without git only GitHub https URLs work): $(hint_cmd git)"
    NO_GIT=1
    log "git not found: reading $GIT_URL over HTTPS and fetching source archives from codeload.github.com"
  fi
  ensure_uv
  if [ -z "$PY_FOUND" ] && [ "$NO_DEPS" != 1 ]; then
    log "no Python 3.12+ here: uv will download a managed one (kept in uv's own data directory)"
  fi
  ensure_bwrap
  acquire_source
  if [ ! -f "$VERDIR/.complete" ]; then
    ensure_node
    ensure_go
  fi
  install_version
  if [ "$ACTIVATE" = 1 ]; then activate; fi
  if [ "$PRINT_VERSION" = 1 ]; then
    printf '%s\n' "$VER"
    exit 0
  fi
  if [ "$ACTIVATE" != 1 ]; then exit 0; fi
  if [ -n "$BUNDLE" ]; then import_bundle; fi
  if [ "$WITH_TOOLS" = 1 ]; then setup_tools; fi
  if [ "$PRESETUP" = 1 ]; then presetup || log "presetup did not finish; k3code is installed and works without it"; fi
  case ":$PATH:" in
    *":$BIN:"*) ;;
    *)
      case "${SHELL:-}" in
        */zsh) say "Add $BIN to your PATH:  echo 'export PATH=\"$BIN:\$PATH\"' >>~/.zshrc" ;;
        */fish) say "Add $BIN to your PATH:  fish_add_path $BIN" ;;
        *) say "Add $BIN to your PATH:  echo 'export PATH=\"$BIN:\$PATH\"' >>~/.bashrc" ;;
      esac
      ;;
  esac
  if [ "$DATA" != "$HOME/.local/share/k3code" ]; then
    say "For a non-default prefix, 'k3code update' needs:  export K3CODE_DATA=\"$DATA\""
  fi
  # shellcheck disable=SC2016 # the backticks are literal text for the user
  say "$(printf 'Installed k3code %s. Next: run `k3code onboard` to set up your provider (or `k3code` to start).' "$VER")"
}

main "$@" </dev/null
