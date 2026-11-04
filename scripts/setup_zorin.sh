#!/usr/bin/env bash
# Savona Campus Robot Delivery — development machine setup for Zorin OS 17/18 (Ubuntu 22.04/24.04 based).
#
# Installs: base build tools, PostgreSQL client, poppler (pdftotext), uv + Python 3.12,
#           Node.js LTS (nvm) + pnpm, Docker Engine + Compose plugin, optional Claude Code CLI.
# Then, if run inside the project, installs project dependencies (backend, fake-robot, frontend),
# creates .env from .env.example with generated secrets, and pre-pulls Docker images.
#
# Usage:  ./scripts/setup_zorin.sh [options]
#   --no-docker      skip Docker Engine
#   --no-node        skip Node.js / pnpm
#   --no-python      skip uv / Python
#   --with-claude    also install the Claude Code CLI
#   --deps-only      only install project dependencies (tools already installed)
#   -y, --yes        do not ask for confirmation
#   -h, --help       show this help
#
# Safe to run more than once: every step checks whether its tool is already installed.

set -Eeuo pipefail

NODE_MAJOR=24          # Node.js LTS line
NVM_VERSION=v0.40.3
PYTHON_VERSION=3.12
DOCKER_IMAGES=(postgres:16 axllent/mailpit:latest python:3.12-slim node:24-alpine)

WITH_DOCKER=1 WITH_NODE=1 WITH_PYTHON=1 WITH_CLAUDE=0 DEPS_ONLY=0 ASSUME_YES=0

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
LOG_FILE="${TMPDIR:-/tmp}/savona-setup-$(date +%Y%m%d-%H%M%S).log"

# ---------- helpers ----------
c_blue=$'\e[34m'; c_green=$'\e[32m'; c_yellow=$'\e[33m'; c_red=$'\e[31m'; c_off=$'\e[0m'
step() { printf '\n%s==> %s%s\n' "$c_blue" "$*" "$c_off"; }
ok()   { printf '%s  ✓ %s%s\n' "$c_green" "$*" "$c_off"; }
warn() { printf '%s  ! %s%s\n' "$c_yellow" "$*" "$c_off"; }
die()  { printf '%s  ✗ %s%s\n' "$c_red" "$*" "$c_off" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }
on_err() { trap - ERR; die "Failed at line $1 (see $LOG_FILE)"; }
trap 'on_err $LINENO' ERR
# nvm is not safe under errexit/nounset/ERR traps: relax them while it runs
relax()  { trap - ERR; set +eu; }
strict() { set -eu; trap 'on_err $LINENO' ERR; }
CURRENT_USER="${USER:-$(id -un)}"

usage() { sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; exit 0; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --no-docker)   WITH_DOCKER=0 ;;
    --no-node)     WITH_NODE=0 ;;
    --no-python)   WITH_PYTHON=0 ;;
    --with-claude) WITH_CLAUDE=1 ;;
    --deps-only)   DEPS_ONLY=1 ;;
    -y|--yes)      ASSUME_YES=1 ;;
    -h|--help)     usage ;;
    *) die "Unknown option: $1 (use --help)" ;;
  esac
  shift
done

exec > >(tee -a "$LOG_FILE") 2>&1

# ---------- preflight ----------
step "Checking the system"
[[ $EUID -ne 0 ]] || die "Run this script as your normal user (it uses sudo when needed), not as root."
[[ -r /etc/os-release ]] || die "/etc/os-release not found."
# shellcheck disable=SC1091
. /etc/os-release
UBU_CODENAME="${UBUNTU_CODENAME:-${VERSION_CODENAME:-}}"
case "$UBU_CODENAME" in
  noble|jammy) ok "$PRETTY_NAME (Ubuntu base: $UBU_CODENAME)" ;;
  *) warn "Untested base '$UBU_CODENAME' ($PRETTY_NAME). Zorin OS 17 (jammy) and 18 (noble) are supported." ;;
esac
ARCH="$(dpkg --print-architecture)"
ok "Architecture: $ARCH"
ok "Log file: $LOG_FILE"

if [[ $ASSUME_YES -eq 0 ]]; then
  echo
  echo "This will install system packages with sudo$([[ $WITH_DOCKER -eq 1 ]] && echo ', add the Docker apt repository and add you to the docker group')."
  read -r -p "Continue? [y/N] " reply
  [[ "$reply" =~ ^[Yy]$ ]] || { echo "Aborted."; exit 0; }
fi

if [[ $DEPS_ONLY -eq 0 ]]; then
  sudo -v
  # keep sudo alive while the script runs
  while true; do sudo -n true; sleep 50; kill -0 "$$" 2>/dev/null || exit; done 2>/dev/null &

  # ---------- base packages ----------
  step "Installing base packages (apt)"
  sudo apt-get update -y
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y \
    build-essential pkg-config ca-certificates curl wget gnupg lsb-release \
    git git-lfs unzip zip jq make openssl \
    libpq-dev postgresql-client \
    poppler-utils \
    python3 python3-venv python3-dev python3-pip
  ok "Base packages installed"

  # ---------- Python via uv ----------
  if [[ $WITH_PYTHON -eq 1 ]]; then
    step "Installing uv and Python $PYTHON_VERSION"
    if ! have uv; then
      curl -LsSf https://astral.sh/uv/install.sh | sh
    fi
    export PATH="$HOME/.local/bin:$PATH"
    have uv || die "uv was not found after installation (expected in ~/.local/bin)."
    uv self update >/dev/null 2>&1 || true
    uv python install "$PYTHON_VERSION"
    ok "uv $(uv --version | awk '{print $2}'), Python $PYTHON_VERSION available to uv"
  fi

  # ---------- Node.js via nvm + pnpm ----------
  if [[ $WITH_NODE -eq 1 ]]; then
    step "Installing Node.js $NODE_MAJOR (nvm) and pnpm"
    export NVM_DIR="$HOME/.nvm"
    if [[ ! -s "$NVM_DIR/nvm.sh" ]]; then
      curl -fsSL "https://raw.githubusercontent.com/nvm-sh/nvm/${NVM_VERSION}/install.sh" | bash
    fi
    relax
    # shellcheck disable=SC1091
    . "$NVM_DIR/nvm.sh"
    nvm install "$NODE_MAJOR" && nvm alias default "$NODE_MAJOR" >/dev/null && nvm use default >/dev/null
    nvm_rc=$?
    strict
    [[ $nvm_rc -eq 0 ]] || die "nvm could not install Node.js $NODE_MAJOR"
    if ! have pnpm; then
      npm install -g pnpm@latest
    fi
    ok "node $(node --version), npm $(npm --version), pnpm $(pnpm --version)"
  fi

  # ---------- Docker Engine ----------
  if [[ $WITH_DOCKER -eq 1 ]]; then
    step "Installing Docker Engine + Compose plugin"
    if have docker && docker compose version >/dev/null 2>&1; then
      ok "Docker already installed: $(docker --version)"
    else
      for pkg in docker.io docker-doc docker-compose docker-compose-v2 podman-docker containerd runc; do
        if dpkg -s "$pkg" >/dev/null 2>&1; then
          warn "Removing conflicting package: $pkg"
          sudo apt-get remove -y "$pkg"
        fi
      done
      sudo install -m 0755 -d /etc/apt/keyrings
      sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
      sudo chmod a+r /etc/apt/keyrings/docker.asc
      echo "deb [arch=$ARCH signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $UBU_CODENAME stable" \
        | sudo tee /etc/apt/sources.list.d/docker.list >/dev/null
      sudo apt-get update -y
      sudo DEBIAN_FRONTEND=noninteractive apt-get install -y \
        docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
      ok "Docker installed: $(docker --version)"
    fi
    sudo systemctl enable --now docker >/dev/null
    if ! id -nG "$CURRENT_USER" | grep -qw docker; then
      sudo usermod -aG docker "$CURRENT_USER"
      warn "Added $CURRENT_USER to the 'docker' group — log out and back in (or reboot) to use docker without sudo."
    fi
  fi

  # ---------- Claude Code (optional) ----------
  if [[ $WITH_CLAUDE -eq 1 ]]; then
    step "Installing Claude Code CLI"
    if have claude; then
      ok "Claude Code already installed: $(claude --version 2>/dev/null || echo present)"
    else
      curl -fsSL https://claude.ai/install.sh | bash
      ok "Claude Code installed (run 'claude' in the project folder)"
    fi
  fi
fi

# ---------- project dependencies ----------
export PATH="$HOME/.local/bin:$PATH"
if [[ -s "$HOME/.nvm/nvm.sh" ]]; then
  export NVM_DIR="$HOME/.nvm"
  relax
  # shellcheck disable=SC1091
  . "$NVM_DIR/nvm.sh"
  nvm use default >/dev/null 2>&1
  strict
fi

step "Installing project dependencies in $PROJECT_DIR"

if [[ -f "$PROJECT_DIR/.env.example" && ! -f "$PROJECT_DIR/.env" ]]; then
  cp "$PROJECT_DIR/.env.example" "$PROJECT_DIR/.env"
  jwt="$(openssl rand -hex 32)"
  fernet="$(python3 -c 'import base64,os;print(base64.urlsafe_b64encode(os.urandom(32)).decode())')"
  sed -i "s|^JWT_SECRET=.*|JWT_SECRET=$jwt|; s|^FERNET_KEY=.*|FERNET_KEY=$fernet|" "$PROJECT_DIR/.env"
  ok "Created .env with generated JWT_SECRET and FERNET_KEY"
fi

for py_project in backend fake-robot planner-mock; do
  if [[ -f "$PROJECT_DIR/$py_project/pyproject.toml" ]]; then
    have uv || die "uv is required for $py_project (run without --no-python)."
    (cd "$PROJECT_DIR/$py_project" && uv sync --python "$PYTHON_VERSION")
    ok "$py_project: Python dependencies installed (.venv)"
  fi
done

if [[ -f "$PROJECT_DIR/frontend/package.json" ]]; then
  have pnpm || die "pnpm is required for the frontend (run without --no-node)."
  (cd "$PROJECT_DIR/frontend" && pnpm install)
  ok "frontend: npm packages installed"
fi

if have docker; then
  DOCKER="docker"
  docker info >/dev/null 2>&1 || DOCKER="sudo docker"
  for img in "${DOCKER_IMAGES[@]}"; do
    if $DOCKER pull -q "$img" >/dev/null; then ok "pulled $img"; else warn "could not pull $img"; fi
  done
  if [[ -f "$PROJECT_DIR/docker-compose.yml" ]]; then
    (cd "$PROJECT_DIR" && $DOCKER compose pull --ignore-buildable -q) || warn "docker compose pull had issues (fine before the first build)"
  fi
fi

# ---------- summary ----------
step "Summary"
printf '  %-14s %s\n' "git"       "$(git --version 2>/dev/null | awk '{print $3}')"
printf '  %-14s %s\n' "uv"        "$(uv --version 2>/dev/null | awk '{print $2}' || echo '-')"
printf '  %-14s %s\n' "python"    "$(uv python find "$PYTHON_VERSION" 2>/dev/null || echo '-')"
printf '  %-14s %s\n' "node"      "$(node --version 2>/dev/null || echo '-')"
printf '  %-14s %s\n' "pnpm"      "$(pnpm --version 2>/dev/null || echo '-')"
printf '  %-14s %s\n' "docker"    "$(docker --version 2>/dev/null | awk '{print $3}' | tr -d , || echo '-')"
printf '  %-14s %s\n' "compose"   "$(docker compose version --short 2>/dev/null || echo '-')"
printf '  %-14s %s\n' "psql"      "$(psql --version 2>/dev/null | awk '{print $3}' || echo '-')"
printf '  %-14s %s\n' "pdftotext" "$(pdftotext -v 2>&1 | head -1 | awk '{print $3}' || echo '-')"
printf '  %-14s %s\n' "claude"    "$(claude --version 2>/dev/null || echo '-')"

cat <<EOF

${c_green}Done.${c_off}  Next steps:
  1. Open a new terminal (or run: source ~/.bashrc) so PATH changes for uv / nvm apply.
  2. If you were just added to the docker group: log out and back in, then check with 'docker run --rm hello-world'.
  3. In the project folder: start the agent with the prompt in AGENT_PROMPT.md.
Log: $LOG_FILE
EOF
