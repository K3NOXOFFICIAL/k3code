#!/bin/sh
# Build the k3code release export: git archive of a ref, internal paths removed, a personal-data scan,
# then k3code-<version>.tar.gz and SHA256SUMS in the output directory.
#
# Usage: build_release.sh [-o DIR] [REF]      build the export (REF defaults to HEAD; DIR defaults to
#                                             $CLAUDE_JOB_DIR, else dist/)
#        build_release.sh --scan DIR          scan an unpacked export and report; builds nothing
#
# The scan prints file names only, never the text it matched.
set -eu

# Internal paths: they stay in the repository and never reach an export. panes/k3 is a 36 MB Linux build output
# that the repository tracks by mistake (since 556cfe8); it is left out until it is untracked.
EXCLUDED="scripts/dev scripts/exit docs/reports GOAL.md panes/k3"
# The names and hosts to keep out of an export are NOT listed in this file: a list would publish what it guards. They
# are read from the owner's machine, outside the repository (default folder ~/.config/k3code-release, or
# $K3_RELEASE_RULES):
#   personal.re   extended regexes, one per line, matched case-insensitively after a non-letter
#   names.re      extended regexes, one per line, matched case-sensitively (a first name that is also a word)
# Blank lines and # comments are ignored. Without the files the scan still checks every tailnet (100.x) address and
# every absolute home path, and it says that the name check did not run.
RULES_DIR=${K3_RELEASE_RULES:-${HOME:-/nonexistent}/.config/k3code-release}
join_rules() { # join_rules FILE: the file's regexes as a|b|c, or nothing
  [ -s "$1" ] || return 0
  grep -v -e '^[[:space:]]*#' -e '^[[:space:]]*$' "$1" | paste -sd '|' - || true
}
personal=$(join_rules "$RULES_DIR/personal.re")
names=$(join_rules "$RULES_DIR/names.re")
PERSONAL_RE=
NAME_RE=
[ -z "$personal" ] || PERSONAL_RE="(^|[^A-Za-z])($personal)"
[ -z "$names" ] || NAME_RE="(^|[^A-Za-z])($names)([^A-Za-z]|\$)"
TAILNET_RE='(^|[^0-9.])100\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}([^0-9]|$)'
# Absolute home paths: any /home/<name> fails unless <name> is a generic placeholder used in upstream fixtures.
HOME_RE='(^|[^A-Za-z0-9_.~])/home/[A-Za-z0-9_-]+'
HOME_ALLOW='/home/(user|u|me|x|you|someone|ubuntu|ada|dana|dev|d|g|guest|fuzz|al|alex|linuxbrew)([^A-Za-z0-9_.-]|$)'

die() {
  printf '%s\n' "build_release: $*" >&2
  exit 1
}

usage() {
  cat <<'USAGE'
usage: build_release.sh [-o DIR] [REF]
       build_release.sh --scan DIR

Builds k3code-<version>.tar.gz and SHA256SUMS in DIR (default: $CLAUDE_JOB_DIR, else dist/)
from the git ref REF (default HEAD). --scan only runs the personal-data scan on DIR.
USAGE
}

# scan_dir DIR: print the file names that match, return 1 if any match.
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

scan_dir() {
  hits="$work/hits"
  if [ -z "$PERSONAL_RE$NAME_RE" ]; then
    printf '%s\n' "build_release: warning: no name rules in $RULES_DIR; only tailnet addresses and home paths were checked" >&2
  fi
  (
    cd "$1" || exit 2
    {
      if [ -n "$PERSONAL_RE" ]; then grep -rlaiE --exclude-dir=.git -e "$PERSONAL_RE" . || true; fi
      if [ -n "$NAME_RE" ]; then grep -rlaE --exclude-dir=.git -e "$NAME_RE" . || true; fi
      grep -rlaE --exclude-dir=.git -e "$TAILNET_RE" . || true
      grep -raoHE --exclude-dir=.git -e "$HOME_RE" . | grep -vaE -e "$HOME_ALLOW" | cut -d: -f1 || true
      if [ -n "$PERSONAL_RE" ]; then find . -name .git -prune -o -print | grep -iE -e "$PERSONAL_RE" || true; fi
    } | sort -u
  ) > "$hits"
  if [ -s "$hits" ]; then
    sed 's|^\./||' "$hits" >&2
    return 1
  fi
  return 0
}

out=${CLAUDE_JOB_DIR:-dist}
ref=HEAD
scan_only=
while [ $# -gt 0 ]; do
  case $1 in
    -o)
      [ $# -ge 2 ] || die "-o needs a directory"
      out=$2
      shift 2
      ;;
    --scan)
      [ $# -ge 2 ] || die "--scan needs a directory"
      scan_only=$2
      shift 2
      ;;
    -h | --help)
      usage
      exit 0
      ;;
    -*) die "unknown option: $1" ;;
    *)
      ref=$1
      shift
      ;;
  esac
done

work=$(mktemp -d "${TMPDIR:-/tmp}/k3code-release.XXXXXX")
trap 'rm -rf "$work"' EXIT HUP INT TERM

if [ -n "$scan_only" ]; then
  [ -d "$scan_only" ] || die "not a directory: $scan_only"
  if scan_dir "$scan_only"; then
    echo "scan passed: $scan_only"
    exit 0
  fi
  die "personal-data scan failed; the files above match (matched text not shown)"
fi

script_dir=$(cd "$(dirname -- "$0")" && pwd)
repo=$(cd "$script_dir/../.." && pwd)
git -C "$repo" rev-parse --verify --quiet "$ref^{commit}" >/dev/null || die "not a commit: $ref"

stage="$work/src"
mkdir "$stage"
# git archive through a file, not a pipe: tar_extract reads the archive again when tar cannot create directories.
git -C "$repo" archive --format=tar "$ref" >"$work/src.tar"
tar_extract "$work/src.tar" "$stage" || die "could not unpack the source archive"
rm -f "$work/src.tar"
[ -f "$stage/VERSION" ] || die "no VERSION file at $ref"
version=$(tr -d ' \t\r\n' < "$stage/VERSION")
printf '%s\n' "$version" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+([-.][0-9A-Za-z.]+)?$' ||
  die "VERSION is not a version number"

for p in $EXCLUDED; do
  rm -rf "${stage:?}/$p"
done

name="k3code-$version"
mv "$stage" "$work/$name"

if ! scan_dir "$work/$name"; then
  die "personal-data scan failed; fix the files above before building a release"
fi
count=$(find "$work/$name" -type f | wc -l | tr -d ' ')

mkdir -p "$out"
out=$(cd "$out" && pwd)
tar -C "$work" -cf "$work/$name.tar" "$name"
gzip -n -9 -c "$work/$name.tar" > "$out/$name.tar.gz"
(
  cd "$out"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$name.tar.gz"
  else
    shasum -a 256 "$name.tar.gz"
  fi
) > "$out/SHA256SUMS"

echo "wrote $out/$name.tar.gz ($count files; personal-data scan passed)"
echo "wrote $out/SHA256SUMS"
