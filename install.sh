#!/usr/bin/env bash
# Usage: ./install.sh [--launchd] [--systemd]
#   Installs adw into ADW_HOME (default $HOME/.claude/adw), puts its commands on PATH via
#   ~/.local/bin, links its skills into ~/.claude/skills, and links hooks/ into ADW_HOME (hooks are
#   never registered for you). Safe to re-run.
#   --launchd  also render and load a launchd agent that keeps the ADW Board running (macOS).
#   --systemd  also install and start the user timers for the event poller and digest (Linux).
#   Env: ADW_HOME, ADW_BIN_DIR (default ~/.local/bin), ADW_LAUNCHD_LABEL (default com.example.adw-board).
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
ADW_HOME="${ADW_HOME:-$HOME/.claude/adw}"
BIN_DIR="${ADW_BIN_DIR:-$HOME/.local/bin}"
SKILLS_DIR="$HOME/.claude/skills"
LABEL="${ADW_LAUNCHD_LABEL:-com.example.adw-board}"

want_launchd=0
want_systemd=0
for arg in "$@"; do
  case "$arg" in
    --launchd) want_launchd=1 ;;
    --systemd) want_systemd=1 ;;
    -h|--help) sed -n "2,8p" "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown argument: $arg" >&2; exit 2 ;;
  esac
done

note() { printf '  %s\n' "$*"; }

link() {
  local src="$1" dest="$2" parent
  parent="$(cd "$(dirname "$dest")" 2>/dev/null && pwd -P)" || parent=""
  case "$parent/" in
    "$REPO"/*)
      note "SKIPPED $dest: its folder resolves into this repo (a symlinked parent); not writing there"
      return 0
      ;;
  esac
  if [ -L "$dest" ]; then
    local cur
    cur="$(readlink "$dest")"
    if [ "$cur" = "$src" ]; then
      return 0
    fi
    case "$cur" in
      "$REPO"/*) ln -sfn "$src" "$dest"; note "relinked $dest -> $src" ;;
      *) note "SKIPPED $dest (exists, not ours)" ;;
    esac
  elif [ -e "$dest" ]; then
    note "SKIPPED $dest (exists, not ours)"
  else
    ln -s "$src" "$dest"
    note "linked $dest -> $src"
  fi
}

echo "adw: installing from $REPO"
mkdir -p "$ADW_HOME" "$BIN_DIR" "$SKILLS_DIR"
for target in "$ADW_HOME" "$BIN_DIR" "$SKILLS_DIR"; do
  case "$(cd "$target" && pwd -P)/" in
    "$REPO"/*) echo "adw: $target resolves inside this repo ($REPO); refusing to install into it" >&2; exit 1 ;;
  esac
done
mkdir -p "$ADW_HOME/epics"

echo "commands -> $BIN_DIR"
for f in "$REPO"/bin/*; do
  [ -f "$f" ] || continue
  case "$f" in *.bak-*|*.pyc) continue ;; esac
  chmod +x "$f"
  link "$f" "$BIN_DIR/$(basename "$f")"
done
for pair in "adw-board:board/board.py" "adw-ask:board/asks.py" "adw-status:board/status.py" "adw-epic-report:board/epic-report.py" "adw-events:board/events.py"; do
  name="${pair%%:*}"
  src="$REPO/${pair#*:}"
  if [ -f "$src" ]; then
    chmod +x "$src"
    link "$src" "$BIN_DIR/$name"
  else
    note "missing $src; $name not installed"
  fi
done

echo "skills -> $SKILLS_DIR"
for d in "$REPO"/skills/*/; do
  [ -d "$d" ] || continue
  d="${d%/}"
  dest="$SKILLS_DIR/$(basename "$d")"
  if [ -d "$dest" ] && [ ! -L "$dest" ]; then
    for part in SKILL.md references; do
      [ -e "$d/$part" ] && link "$d/$part" "$dest/$part"
    done
  else
    link "$d" "$dest"
  fi
done

echo "engine -> $ADW_HOME"
link "$REPO/review" "$ADW_HOME/review"
link "$REPO/board" "$ADW_HOME/board"
link "$REPO/docs" "$ADW_HOME/docs"
link "$REPO/hooks" "$ADW_HOME/hooks"
link "$REPO/hubd" "$ADW_HOME/hubd"
link "$REPO/mcp_bridge" "$ADW_HOME/mcp_bridge"
link "$REPO/evals" "$ADW_HOME/evals"
link "$REPO/templates" "$ADW_HOME/templates"

echo "config -> $ADW_HOME"
for f in "$REPO"/config/*.example.json; do
  [ -f "$f" ] || continue
  base="$(basename "$f")"
  dest="$ADW_HOME/${base/.example/}"
  if [ -e "$dest" ]; then
    note "kept existing $dest"
  else
    cp "$f" "$dest"
    note "created $dest (edit it)"
  fi
done

if [ ! -e "$ADW_HOME/review/reliability-checklist.yml" ] && [ -f "$REPO/review/reliability-checklist.example.yml" ]; then
  cp "$REPO/review/reliability-checklist.example.yml" "$ADW_HOME/review/reliability-checklist.yml"
  note "created $ADW_HOME/review/reliability-checklist.yml (edit for your repos)"
fi

echo "hooks -> $ADW_HOME/hooks (not registered; adw never edits ~/.claude/settings.json)"
note "register them yourself: see $ADW_HOME/docs/hooks.md for the settings.json snippet"

case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *) echo "note: $BIN_DIR is not on your PATH; add it in your shell profile." ;;
esac

if [ "$want_launchd" -eq 1 ]; then
  if [ "$(uname -s)" != "Darwin" ]; then
    echo "--launchd is macOS only; start the board yourself with: adw-board --serve 4518" >&2
    exit 1
  fi
  template="$REPO/launchd/adw-board.plist.template"
  plist="$HOME/Library/LaunchAgents/$LABEL.plist"
  python_bin="$(command -v python3)"
  mkdir -p "$HOME/Library/LaunchAgents"
  sed -e "s#com\.example\.adw-board#$LABEL#g" \
      -e "s#__PYTHON__#$python_bin#g" \
      -e "s#__ADW_HOME__#$ADW_HOME#g" \
      -e "s#__HOME__#$HOME#g" \
      "$template" > "$plist"
  plutil -lint "$plist" >/dev/null
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$plist"
  echo "launchd: loaded $LABEL ($plist); board on http://127.0.0.1:4518/"
fi

if [ "$want_systemd" -eq 1 ]; then
  if ! command -v systemctl >/dev/null 2>&1; then
    echo "--systemd needs systemctl; run '$ADW_HOME/board/events.py poll' from cron or a launchd job instead" >&2
    exit 1
  fi
  unit_dir="$HOME/.config/systemd/user"
  mkdir -p "$unit_dir"
  for u in adw-events.service adw-events.timer adw-digest.service adw-digest.timer adw-watchdog.service adw-watchdog.timer; do
    cp "$REPO/systemd/$u" "$unit_dir/$u"
  done
  systemctl --user daemon-reload
  systemctl --user enable --now adw-events.timer adw-digest.timer adw-watchdog.timer
  echo "systemd: adw-events.timer polls every 2 minutes; adw-digest.timer posts at 09:00 and 17:00 host time; adw-watchdog.timer runs every 5 minutes"
  note "units assume ADW_HOME=\$HOME/.claude/adw; edit $unit_dir/adw-*.service if yours differs"
fi

echo "done. Next: edit $ADW_HOME/manifest.json, then run: adw-board --serve 4518"
