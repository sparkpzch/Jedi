#!/usr/bin/env bash
# Turn the default Hermes profile into "Jedi", an intelligent personal secretary.
# Backs up the current SOUL.md / config.yaml first. Idempotent.
#
#   ./scripts/setup-jedi.sh               # persona + skin + hermes-flow skill + model from ROLE_JEDI
#   ./scripts/setup-jedi.sh --keep-model  # everything except the model
#   ./scripts/setup-jedi.sh --model-only  # only re-point the model (used by `hflow --mode/--set`)
set -euo pipefail
source "$(dirname "$0")/_common.sh"
MODE="${1:-}"

# ROLE_JEDI=JEDI would be circular: Jedi then simply keeps its `hermes model` choice.
set_jedi_model() { [[ "$ROLE_JEDI" == JEDI ]] && { echo "  ↷ Jedi keeps its own model (hermes model)"; return; }; apply_preset default "$ROLE_JEDI"; }

if [[ "$MODE" == "--model-only" ]]; then
  set_jedi_model
  exit 0     # flow_models.apply re-syncs the fallback chain itself
fi
require_home_root

stamp="$(date +%Y%m%d%H%M%S)"
[[ -f "$HERMES_HOME/SOUL.md" ]] && cp "$HERMES_HOME/SOUL.md" "$HERMES_HOME/SOUL.md.bak-jedi-$stamp"
cp "$HERMES_HOME/config.yaml" "$HERMES_HOME/config.yaml.bak-jedi-$stamp"

install -m 0644 "$ROOT/profiles/jedi/SOUL.md" "$HERMES_HOME/SOUL.md"
mkdir -p "$HERMES_HOME/skins"
install -m 0644 "$ROOT/profiles/jedi/skin.yaml" "$HERMES_HOME/skins/jedi.yaml"
hermes config set display.skin jedi >/dev/null
echo "✓ Jedi persona + skin installed (backups: *.bak-jedi-$stamp)"

# Software work goes through hflow (team + evidence gate) or claude_run.py. delegate_task
# would skip both, and a prompt rule alone did not stop a small model from using it.
hermes tools disable delegation >/dev/null
echo "✓ delegate_task disabled for Jedi (software work: code_run.py or hflow)"

# Code-level guard rails (no claimed-but-not-run dispatch, no clarify loops). Copied, not
# linked: Hermes plugins run in-process, so the installed copy changes only through here.
mkdir -p "$HERMES_HOME/plugins/jedi-guard"
install -m 0644 "$ROOT/plugins/jedi-guard/plugin.yaml" "$ROOT/plugins/jedi-guard/__init__.py" \
  "$HERMES_HOME/plugins/jedi-guard/"
hermes plugins enable jedi-guard >/dev/null
echo "✓ jedi-guard plugin installed + enabled"

# Skills live in this repo and are loaded in place (edits apply without reinstalling).
# Folders that no longer exist (an old location of this repo) are dropped.
skills_dir="$ROOT/skills"
current="$(hermes config get skills.external_dirs 2>/dev/null || true)"
ROOT_SKILLS="$skills_dir" CURRENT="$current" python3 - <<'EOF' | xargs -0 hermes config set skills.external_dirs >/dev/null
import json, os, sys
try:
    dirs = json.loads(os.environ["CURRENT"].replace("'", '"'))
    dirs = dirs if isinstance(dirs, list) else []
except Exception:
    dirs = []
dirs = [d for d in dirs if isinstance(d, str) and os.path.isdir(os.path.expanduser(d))]
if os.environ["ROOT_SKILLS"] not in dirs:
    dirs.append(os.environ["ROOT_SKILLS"])
sys.stdout.write(json.dumps(dirs))
EOF
echo "✓ skills.external_dirs → $(hermes config get skills.external_dirs)"

# The bundled `obsidian` skill writes notes directly with write_file; Jedi uses our
# `obsidian-vault` skill instead (vault.py propose → user approves → apply).
current="$(hermes config get skills.disabled 2>/dev/null || true)"
if [[ "$current" != *"'obsidian'"* && "$current" != *'"obsidian"'* && "$current" != *"- obsidian"* ]]; then
  CURRENT="$current" python3 - <<'EOF' | xargs -0 hermes config set skills.disabled >/dev/null
import json, os, sys
raw = os.environ["CURRENT"].strip()
raw = "" if "not set" in raw else raw
try:
    names = json.loads(raw.replace("'", '"')) if raw.startswith("[") else \
        [l.strip(" -") for l in raw.splitlines() if l.strip(" -")]
except Exception:
    names = []
names = [n for n in names if n and n not in ("None", "null", "[]")]
sys.stdout.write(json.dumps(sorted(set(names) | {"obsidian"})))
EOF
fi
echo "✓ bundled obsidian skill off (Jedi: obsidian-vault skill + approval) — vault: $("$ROOT/scripts/vault.py" where 2>&1 | head -1)"

if [[ "$MODE" != "--keep-model" ]]; then
  set_jedi_model
fi
# Jedi's own model fallback (JEDI_FALLBACK in models.env → Hermes fallback_model)
python3 -c "import sys; sys.path.insert(0, '$ROOT/scripts'); import flow_models; flow_models.sync_jedi_fallback()"
echo "Start a new session to load the changes:  hermes   (messaging: hermes gateway restart)"
