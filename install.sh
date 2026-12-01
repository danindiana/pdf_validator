#!/usr/bin/env bash
# install.sh — One-line Linux installer for PDF Validator (CLI + Curses TUI)
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/danindiana/pdf_validator/main/install.sh | bash
#
# Pin a release tag:
#   curl -fsSL https://raw.githubusercontent.com/danindiana/pdf_validator/main/install.sh | PDF_VALIDATOR_REF=v2.0.0 bash
#
# Uninstall:
#   curl -fsSL https://raw.githubusercontent.com/danindiana/pdf_validator/main/install.sh | bash -s -- --uninstall
#
# Environment overrides:
#   PDF_VALIDATOR_HOME  Install directory (default: ~/.local/share/pdf-validator)
#   PDF_VALIDATOR_BIN   Binary symlink directory (default: ~/.local/bin)
#   PDF_VALIDATOR_REF   Git branch or release tag (default: main)
#   PDF_VALIDATOR_SRC   Optional local directory path to install from (for offline/testing)

set -euo pipefail

REPO_OWNER="danindiana"
REPO_NAME="pdf_validator"
INSTALL_HOME="${PDF_VALIDATOR_HOME:-$HOME/.local/share/pdf-validator}"
BIN_DIR="${PDF_VALIDATOR_BIN:-$HOME/.local/bin}"
REF="${PDF_VALIDATOR_REF:-main}"
LOCAL_SRC="${PDF_VALIDATOR_SRC:-}"

# Color helpers (disabled if NO_COLOR is set or stdout is not a TTY)
if [[ -t 1 && -z "${NO_COLOR:-}" ]]; then
    C_CYAN='\033[1;36m'
    C_GREEN='\033[1;32m'
    C_YELLOW='\033[1;33m'
    C_RED='\033[1;31m'
    C_DIM='\033[2m'
    C_RESET='\033[0m'
else
    C_CYAN='' C_GREEN='' C_YELLOW='' C_RED='' C_DIM='' C_RESET=''
fi

info()  { printf "${C_CYAN}[pdf-validator]${C_RESET} %s\n" "$*"; }
ok()    { printf "${C_GREEN}[pdf-validator]${C_RESET} %s\n" "$*"; }
warn()  { printf "${C_YELLOW}[pdf-validator]${C_RESET} %s\n" "$*" >&2; }
error() { printf "${C_RED}[pdf-validator] ERROR:${C_RESET} %s\n" "$*" >&2; exit 1; }

uninstall_app() {
    info "Uninstalling PDF Validator..."
    rm -f "$BIN_DIR/pdf-validator" "$BIN_DIR/pdf-validator-tui"
    if [[ -d "$INSTALL_HOME" ]]; then
        rm -rf "$INSTALL_HOME"
    fi
    ok "PDF Validator uninstalled from $INSTALL_HOME and $BIN_DIR."
    exit 0
}

for arg in "$@"; do
    case "$arg" in
        --uninstall)
            uninstall_app
            ;;
        -h|--help)
            sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *)
            warn "Unknown option: $arg"
            ;;
    esac
done

# 1. Verify Python >= 3.10
if ! command -v python3 >/dev/null 2>&1; then
    error "python3 is required (3.10+). Install Python 3 and retry."
fi

PY_VER="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
PY_OK="$(python3 -c 'import sys; print(1 if sys.version_info >= (3, 10) else 0)')"
if [[ "$PY_OK" != "1" ]]; then
    error "Python 3.10+ is required (found Python $PY_VER)."
fi
info "Using Python $PY_VER ($(command -v python3))"

# 2. Verify venv support
if ! python3 -c 'import venv' >/dev/null 2>&1; then
    error "Python 'venv' module is missing. On Debian/Ubuntu run: sudo apt-get install -y python3-venv"
fi

# 3. Fetch source code into $INSTALL_HOME/src
SRC_DIR="$INSTALL_HOME/src"
VENV_DIR="$INSTALL_HOME/venv"
mkdir -p "$INSTALL_HOME" "$BIN_DIR"

if [[ -n "$LOCAL_SRC" ]]; then
    [[ -d "$LOCAL_SRC" ]] || error "PDF_VALIDATOR_SRC directory does not exist: $LOCAL_SRC"
    info "Copying local source from $LOCAL_SRC..."
    rm -rf "$SRC_DIR"
    mkdir -p "$SRC_DIR"
    cp -a "$LOCAL_SRC/pdf_validator.py" "$LOCAL_SRC/pdf_validator_tui.py" \
          "$LOCAL_SRC/pyproject.toml" "$LOCAL_SRC/requirements.txt" \
          "$LOCAL_SRC/README.md" "$LOCAL_SRC/LICENSE" "$SRC_DIR/"
else
    TMP_TAR="$(mktemp -t pdf_validator_XXXXXX.tar.gz)"
    trap 'rm -f "$TMP_TAR"' EXIT

    TAR_URL="https://github.com/${REPO_OWNER}/${REPO_NAME}/archive/${REF}.tar.gz"
    info "Downloading ${REPO_OWNER}/${REPO_NAME} (${REF})..."
    if ! curl -fsSL "$TAR_URL" -o "$TMP_TAR"; then
        error "Failed to download $TAR_URL. Check network connectivity or PDF_VALIDATOR_REF."
    fi

    rm -rf "$SRC_DIR"
    mkdir -p "$SRC_DIR"
    tar -xzf "$TMP_TAR" -C "$SRC_DIR" --strip-components=1
fi

# 4. Create / refresh isolated virtual environment and install package
if [[ ! -d "$VENV_DIR" ]]; then
    info "Creating isolated virtual environment at $VENV_DIR..."
    if ! python3 -m venv "$VENV_DIR"; then
        error "Failed to create virtualenv. On Debian/Ubuntu run: sudo apt-get install -y python3-venv"
    fi
fi

info "Installing pdf-validator and dependencies (PyMuPDF, tqdm)..."
"$VENV_DIR/bin/pip" install --quiet --upgrade pip
"$VENV_DIR/bin/pip" install --quiet --upgrade "${SRC_DIR}[ui]"

# 5. Link CLI & TUI entry points into $BIN_DIR
ln -sf "$VENV_DIR/bin/pdf-validator" "$BIN_DIR/pdf-validator"
ln -sf "$VENV_DIR/bin/pdf-validator-tui" "$BIN_DIR/pdf-validator-tui"

INSTALLED_VER="$("$BIN_DIR/pdf-validator" --version 2>&1 || true)"
ok "Installed successfully: $INSTALLED_VER"
ok "Commands available:"
printf "  ${C_GREEN}•${C_RESET} %s/pdf-validator\n" "$BIN_DIR"
printf "  ${C_GREEN}•${C_RESET} %s/pdf-validator-tui\n" "$BIN_DIR"

# 6. Check optional external PDF repair/audit tools
MISSING_OPT=()
command -v qpdf >/dev/null 2>&1 || MISSING_OPT+=("qpdf")
command -v gs   >/dev/null 2>&1 || MISSING_OPT+=("ghostscript")
if (( ${#MISSING_OPT[@]} > 0 )); then
    printf "${C_DIM}Optional repair/audit tools not found (%s). Install if desired:${C_RESET}\n" "${MISSING_OPT[*]}"
    printf "${C_DIM}  sudo apt-get install -y %s${C_RESET}\n" "${MISSING_OPT[*]}"
fi

# 7. PATH check
case ":${PATH}:" in
    *":${BIN_DIR}:"*)
        ;;
    *)
        warn "$BIN_DIR is not currently in your PATH."
        printf "Add this line to your ~/.bashrc or ~/.zshrc and restart your shell:\n"
        printf "  export PATH=\"%s:\$PATH\"\n" "$BIN_DIR"
        ;;
esac

printf "\nQuick start:\n"
printf "  pdf-validator --tui                  # Launch full-screen Curses TUI\n"
printf "  pdf-validator /path/to/pdfs --repair # Parallel scan + atomic repair\n"
