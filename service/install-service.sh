#!/bin/bash

set -e

# Python versions the pinned dependencies publish wheels for (torch 2.16.0 and
# dbus-fast 5.2.0 both cover 3.11 to 3.15). Newer versions are tried, with a warning.
MIN_PYTHON="3.11"
MAX_TESTED_PYTHON="3.15"
SUPPORTED_PYTHON_RANGE="${MIN_PYTHON} to ${MAX_TESTED_PYTHON}"
# Oldest service release that runs on the dependencies below (older ones import
# dbus-next, which this installer no longer installs).
MIN_SERVICE_VERSION="1.3.0"

# Exact dependency pins for the service virtualenv. The service package itself is
# installed with --no-deps, so this list is what users actually get. Keep it in
# sync with service/constraints.txt and service/pyproject.toml (CI checks this).
SERVICE_PINS="$(cat <<'PINS'
# BEGIN speech2text-service-pins
dbus-fast==5.2.0
openai-whisper==20250625
torch==2.16.0
# END speech2text-service-pins
PINS
)"

# Parse command line arguments
INSTALL_MODE=""
FORCE_MODE=false
NON_INTERACTIVE=false
LOCAL_SOURCE_DIR=""
PYTHON_OVERRIDE=""
GPU_MODE=false
WHISPER_MODEL=""
SERVICE_VERSION=""

while [[ $# -gt 0 ]]; do
    case $1 in
        --python)
            if [[ -z "${2:-}" ]]; then
                echo "Error: --python requires a value (e.g. --python python3.12 or --python /usr/bin/python3.12)"
                exit 1
            fi
            PYTHON_OVERRIDE="$2"
            shift 2
            ;;
        --local)
            INSTALL_MODE="local"
            FORCE_MODE=true
            shift
            ;;
        --pypi)
            INSTALL_MODE="pypi"
            FORCE_MODE=true
            shift
            ;;
        --non-interactive)
            NON_INTERACTIVE=true
            shift
            ;;
        --gpu)
            GPU_MODE=true
            shift
            ;;
        --whisper-model)
            if [[ -z "${2:-}" ]]; then
                echo "Error: --whisper-model requires a value (e.g. --whisper-model base)"
                exit 1
            fi
            WHISPER_MODEL="$2"
            shift 2
            ;;
        --service-version)
            if [[ -z "${2:-}" ]]; then
                echo "Error: --service-version requires a value (e.g. --service-version $MIN_SERVICE_VERSION)"
                exit 1
            fi
            SERVICE_VERSION="$2"
            shift 2
            ;;
        --help|-h)
            echo "Speech2Text Service Installer"
            echo ""
            echo "Usage: $0 [OPTIONS]"
            echo ""
            echo "Options:"
            echo "  --python <cmd>    Use a specific Python interpreter (also via SPEECH2TEXT_PYTHON)"
            echo "  --local           Force installation from local source (requires pyproject.toml)"
            echo "  --pypi            Force installation from PyPI"
            echo "  --gpu             Install GPU-enabled ML dependencies (CUDA/accelerator support)"
            echo "  --whisper-model <name>  Record selected Whisper model (for UI display; does not affect deps)"
            echo "  --service-version <version>  Specify exact service package version to install from PyPI (e.g. $MIN_SERVICE_VERSION)"
            echo "  --non-interactive Run without user prompts (auto-accept defaults)"
            echo "  --help            Show this help message"
            echo ""
            echo "Without options, installation mode is auto-detected:"
            echo "  - Local mode: when pyproject.toml is found in script directory"
            echo "  - PyPI mode: when no local source is available"
            exit 0
            ;;
        *)
            echo "Unknown option: $1"
            echo "Use --help for usage information"
            exit 1
            ;;
    esac
done

# Default whisper model metadata (for install-state marker)
if [ -z "$WHISPER_MODEL" ]; then
    WHISPER_MODEL="base"
fi

# Check if running interactively
INTERACTIVE=true
if [ ! -t 0 ] || [ "$NON_INTERACTIVE" = true ]; then
    INTERACTIVE=false
    if [ "$NON_INTERACTIVE" = true ]; then
        echo "Running in non-interactive mode (--non-interactive flag)"
    else
        echo "Running in non-interactive mode (piped execution)"
    fi
fi

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
NC='\033[0m' # No Color

print_status() {
    echo -e "${GREEN}==>${NC} $1"
}

print_warning() {
    echo -e "${YELLOW}Warning:${NC} $1"
}

print_error() {
    echo -e "${RED}Error:${NC} $1"
}

error_exit() {
    print_error "$1"
    exit 1
}

command_exists() {
    command -v "$1" >/dev/null 2>&1
}

version_ge() {
    printf '%s\n%s\n' "$2" "$1" | sort -V -C
}

# Distro-agnostic Python selection
python_candidate_exists() {
    local candidate="$1"
    if [[ "$candidate" == */* ]]; then
        [ -x "$candidate" ]
    else
        command_exists "$candidate"
    fi
}

resolve_python_candidate() {
    local candidate="$1"
    if [[ "$candidate" == */* ]]; then
        echo "$candidate"
    else
        command -v "$candidate" 2>/dev/null || true
    fi
}

get_python_version_major_minor() {
    local python_bin="$1"
    "$python_bin" --version 2>&1 | grep -oE '[0-9]+\.[0-9]+' | head -1
}

select_python() {
    local override="${PYTHON_OVERRIDE:-${SPEECH2TEXT_PYTHON:-}}"
    local candidates=()

    if [ -n "$override" ]; then
        candidates+=("$override")
    fi

    # Specific versions in the tested range first, then whatever python3 is.
    candidates+=("python3.12" "python3.13" "python3.14" "python3.15" "python3.11" "python3")

    local checked_any=false
    local last_problem=""

    for c in "${candidates[@]}"; do
        if ! python_candidate_exists "$c"; then
            continue
        fi

        local py
        py="$(resolve_python_candidate "$c")"
        if [ -z "$py" ]; then
            continue
        fi

        checked_any=true

        local v
        v="$(get_python_version_major_minor "$py")"
        if [ -z "$v" ]; then
            last_problem="Unable to determine Python version for: $py"
            if [ -n "$override" ] && [ "$c" = "$override" ]; then
                error_exit "$last_problem"
            fi
            continue
        fi

        if ! version_ge "$v" "$MIN_PYTHON"; then
            last_problem="Python $v detected at $py. Python $MIN_PYTHON or newer is required."
            if [ -n "$override" ] && [ "$c" = "$override" ]; then
                error_exit "$last_problem"
            fi
            continue
        fi

        # Check that venv works for this interpreter
        if ! "$py" -c "import venv" >/dev/null 2>&1; then
            last_problem="Python venv support is not available for $py (Python $v)."
            if [ -n "$override" ] && [ "$c" = "$override" ]; then
                error_exit "$last_problem"$'\n\n'"Install the venv module for this Python interpreter (often a separate system package), then retry."
            fi
            continue
        fi

        # Newer than anything tested: allowed, since the dependency install fails
        # clearly if wheels are missing, but say so up front.
        if ! version_ge "$MAX_TESTED_PYTHON" "$v"; then
            print_warning "Python $v is newer than the tested range ($SUPPORTED_PYTHON_RANGE). If installing dependencies fails, install an older Python and re-run with --python python$MAX_TESTED_PYTHON."
        fi

        PYTHON="$py"
        PYTHON_VERSION="$v"
        return 0
    done

    if [ "$checked_any" = false ]; then
        error_exit "No usable Python interpreter found on PATH."$'\n\n'"Please install Python $SUPPORTED_PYTHON_RANGE and re-run with:"$'\n'"  $0 --python python$MAX_TESTED_PYTHON"
    fi

    # If we checked at least one and none worked, provide a consolidated message
    error_exit "Could not find a compatible Python interpreter."$'\n'"Last problem: $last_problem"$'\n\n'"Please install Python $SUPPORTED_PYTHON_RANGE and re-run with:"$'\n'"  $0 --python python$MAX_TESTED_PYTHON"
}

# Helper function for interactive prompts
ask_user() {
    local prompt="$1"
    local default="$2"
    local response=""
    
    if [ "$INTERACTIVE" = true ]; then
        read -r -p "$prompt" response
    else
        echo "$prompt$default (non-interactive default)"
        response="$default"
    fi
    
    echo "$response"
}



# Detect installation mode
detect_install_mode() {
    SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"    # .../speech2text-extension/service
    REPO_ROOT="$(dirname "$SCRIPT_DIR")"                           # .../speech2text-extension
    SERVICE_SRC_DIR="$REPO_ROOT/service"                            # .../speech2text-extension/service

    if [ "$FORCE_MODE" = true ]; then
        echo "🔧 Installation mode forced: $INSTALL_MODE"
        if [ "$INSTALL_MODE" = "local" ]; then
            if [ -f "$SERVICE_SRC_DIR/pyproject.toml" ]; then
                LOCAL_SOURCE_DIR="$SERVICE_SRC_DIR"
                echo "📦 Using local service source: $LOCAL_SOURCE_DIR"
            else
                echo "❌ Local source not found at $SERVICE_SRC_DIR"
                echo "   Tip: Run this from the repository root or omit --local to install from PyPI."
                exit 1
            fi
        fi
        return
    fi

    # Prefer local service source when present in repo root
    if [ -f "$SERVICE_SRC_DIR/pyproject.toml" ]; then
        INSTALL_MODE="local"
        LOCAL_SOURCE_DIR="$SERVICE_SRC_DIR"
        echo "📦 Local service source detected: $LOCAL_SOURCE_DIR"
        return
    fi

    INSTALL_MODE="pypi"
    echo "📦 PyPI installation mode - no local source found"
}

print_status "Installing Speech2Text D-Bus Service"

# Detect installation mode early
detect_install_mode

# Fail before downloading anything if the requested service release predates
# the dependencies this installer sets up.
if [ -n "$SERVICE_VERSION" ] && ! version_ge "$SERVICE_VERSION" "$MIN_SERVICE_VERSION"; then
    error_exit "Service version $SERVICE_VERSION is too old for this installer (needs $MIN_SERVICE_VERSION or newer)."$'\n'"Re-run with --service-version $MIN_SERVICE_VERSION, or leave the flag out to get the latest."
fi

# Select Python interpreter early (distro-agnostic)
print_status "Selecting Python interpreter..."
select_python
print_status "Using Python: $PYTHON (version $PYTHON_VERSION)"

# Check for required system dependencies
check_system_dependencies() {
    local missing_deps=()
    local missing_python_version=false

    if [ -z "${PYTHON:-}" ]; then
        print_error "No Python interpreter selected."
        missing_deps+=("python ($SUPPORTED_PYTHON_RANGE)")
    elif ! version_ge "$PYTHON_VERSION" "$MIN_PYTHON"; then
        print_warning "Python $PYTHON_VERSION detected. Python $MIN_PYTHON or newer is required"
        missing_python_version=true
    else
        print_status "Python $PYTHON_VERSION (compatible)"
    fi

    # pip is installed inside the service virtualenv (via venv/ensurepip), so we do not
    # require pip to be available on the base interpreter here.

    # Check for FFmpeg
    if ! command_exists ffmpeg; then
        print_error "FFmpeg not found (required for audio recording)"
        missing_deps+=("ffmpeg")
    else
        print_status "FFmpeg found"
    fi

    # Check for xdotool (for text insertion on X11 only)
    if [ "${XDG_SESSION_TYPE:-}" != "wayland" ]; then
        if ! command_exists xdotool; then
            print_warning "xdotool not found (text insertion on X11 will not work)"
            missing_deps+=("xdotool")
        else
            print_status "xdotool found (text insertion support)"
        fi
    else
        print_status "Skipping xdotool check (not needed for Wayland sessions)"
    fi

    # Check for clipboard tools (session-type specific)
    local clipboard_found=false
    if [ "${XDG_SESSION_TYPE:-}" = "wayland" ]; then
        if command_exists wl-copy; then
            print_status "wl-copy found (clipboard support for Wayland)"
            clipboard_found=true
        else
            print_warning "wl-copy not found (required for Wayland clipboard)"
            missing_deps+=("wl-clipboard")
        fi
    else
        # X11 or unknown - check for xclip/xsel
        for cmd in xclip xsel; do
            if command_exists "$cmd"; then
                print_status "$cmd found (clipboard support for X11)"
                clipboard_found=true
                break
            fi
        done
        
        if [ "$clipboard_found" = false ]; then
            print_warning "No clipboard tool found (xclip recommended for X11)"
            missing_deps+=("xclip")
        fi
    fi

    # Note: D-Bus bindings are provided by the service venv via dbus-fast,
    # so we intentionally do NOT require system-provided dbus-python / PyGObject here.

    # If there are missing dependencies, provide guidance
    if [ ${#missing_deps[@]} -gt 0 ] || [ "$missing_python_version" = true ]; then
        echo
        print_warning "Some dependencies are missing or outdated"
        echo
        
        echo -e "${CYAN}Required dependencies:${NC}"
        printf '%s\n' "${missing_deps[@]}"
        echo
        
        echo -e "${CYAN}Please install these dependencies using your distribution's package manager (for the selected Python interpreter).${NC}"
        echo
        
        local install_anyway
        install_anyway=$(ask_user "Continue installation anyway? (y/N): " "n")
        if [[ ! "$install_anyway" =~ ^[Yy]$ ]]; then
            error_exit "Please install the required dependencies first"
        fi
    else
        print_status "All system dependencies found"
    fi
}

print_status "Checking system dependencies..."
check_system_dependencies

# Create virtual environment for the service
SERVICE_DIR="$HOME/.local/share/speech2text-extension-service"
VENV_DIR="$SERVICE_DIR/venv"

print_status "Creating service directory: $SERVICE_DIR"
mkdir -p "$SERVICE_DIR"

print_status "Stopping any running Speech2Text service (best-effort)..."
# The service is D-Bus activated; if it's running while we rebuild the venv, it may keep old libs loaded.
# Ignore errors if no process is running.
if command_exists pkill; then
    pkill -f "$SERVICE_DIR/venv/bin/speech2text-extension-service" 2>/dev/null || true
    pkill -f "$SERVICE_DIR/speech2text-extension-service" 2>/dev/null || true
else
    print_warning "pkill not found; skipping best-effort service stop."
    print_warning "If the service is currently running, consider logging out/in (Wayland) or restarting GNOME Shell (X11)."
fi

print_status "Rebuilding service virtual environment (fresh install)..."
if [ -d "$VENV_DIR" ]; then
    rm -rf "$VENV_DIR"
fi

print_status "Creating Python virtual environment..."
if ! "$PYTHON" -m venv "$VENV_DIR" 2>/dev/null; then
    print_error "Failed to create virtual environment. python3-venv may not be installed."
    echo ""
    echo "Please install venv support for the selected Python interpreter using your distribution's package manager."
    error_exit "Python venv support is required. Please install it and run this script again."
fi

print_status "Upgrading pip..."
if [ ! -x "$VENV_DIR/bin/pip" ]; then
    print_warning "pip was not created in the venv; attempting to bootstrap with ensurepip..."
    "$VENV_DIR/bin/python" -m ensurepip --upgrade || true
fi
"$VENV_DIR/bin/python" -m pip install --upgrade pip

print_status "Installing Python dependencies..."

# Install ML dependencies first, then install service package with --no-deps.
# This lets us force CPU-only torch wheels by default (so pip won't pull NVIDIA/CUDA packages).
install_ml_dependencies() {
    # Every install below is constrained to the exact pins at the top of this script.
    local constraints_file="$VENV_DIR/speech2text-constraints.txt"
    printf '%s\n' "$SERVICE_PINS" > "$constraints_file"
    local wheel_hint="If no wheels exist for Python $PYTHON_VERSION, re-run with --python python$MAX_TESTED_PYTHON (supported: $SUPPORTED_PYTHON_RANGE)."

    if [ "$GPU_MODE" = true ]; then
        print_status "Installing ML dependencies (GPU mode)..."
        echo -e "${YELLOW}Note:${NC} GPU mode requires a working accelerator stack (typically NVIDIA CUDA on Linux)."
        "$VENV_DIR/bin/python" -m pip install --upgrade \
            --index-url "https://pypi.org/simple" \
            -c "$constraints_file" \
            dbus-fast openai-whisper torch \
            || error_exit "Failed to install GPU ML dependencies. $wheel_hint"
    else
        print_status "Installing ML dependencies (CPU-only mode)..."
        # IMPORTANT:
        # Install CPU-only torch FIRST. If we install openai-whisper first,
        # pip may pull a CUDA-enabled torch wheel from PyPI and install nvidia-*-cu12 packages.
        # The pin matches the CPU index's "+cpu" build of the same version.
        "$VENV_DIR/bin/python" -m pip install --upgrade \
            --index-url "https://download.pytorch.org/whl/cpu" \
            --extra-index-url "https://pypi.org/simple" \
            -c "$constraints_file" \
            torch \
            || error_exit "Failed to install CPU-only torch. $wheel_hint"

        # Now install remaining deps from PyPI. With CPU torch already installed,
        # openai-whisper should not pull CUDA-enabled torch wheels.
        "$VENV_DIR/bin/python" -m pip install --upgrade \
            --index-url "https://pypi.org/simple" \
            --upgrade-strategy only-if-needed \
            -c "$constraints_file" \
            dbus-fast openai-whisper \
            || error_exit "Failed to install base dependencies. $wheel_hint"
    fi
}

install_ml_dependencies

# Install the service package based on detected mode
install_service_package() {
    case "$INSTALL_MODE" in
        "local")
            print_status "Installing speech2text-extension-service from local source..."
            SRC_DIR="$LOCAL_SOURCE_DIR"
            if [ -z "$SRC_DIR" ] || [ ! -f "$SRC_DIR/pyproject.toml" ]; then
                error_exit "Local installation requested but pyproject.toml not found in $SRC_DIR. Run from repo root or use --pypi."
            fi
            
            "$VENV_DIR/bin/pip" install --no-deps "$SRC_DIR" || error_exit "Failed to install local speech2text-extension-service package"
            echo "✅ Installed from local source: $SRC_DIR"
            ;;
            
        "pypi")
            print_status "Installing speech2text-extension-service from PyPI..."
            
            # Use provided service version, or fall back to default for backwards compatibility
            if [ -n "$SERVICE_VERSION" ]; then
                REQUIRED_SERVICE_VERSION="$SERVICE_VERSION"
                print_status "Installing exact version: $REQUIRED_SERVICE_VERSION"
                PIP_SPEC="speech2text-extension-service==$REQUIRED_SERVICE_VERSION"
            else
                REQUIRED_SERVICE_VERSION="$MIN_SERVICE_VERSION"
                print_status "Using minimum version: $REQUIRED_SERVICE_VERSION"
                PIP_SPEC="speech2text-extension-service>=$REQUIRED_SERVICE_VERSION"
            fi
            
            # Try PyPI installation with fallback
            # Require a service version built for the dependencies pinned above (dbus-fast).
            if "$VENV_DIR/bin/pip" install --upgrade --no-deps --index-url "https://pypi.org/simple" "$PIP_SPEC"; then
                echo "✅ Installed from PyPI: https://pypi.org/project/speech2text-extension-service/"
            else
                echo ""
                print_warning "PyPI installation failed!"
                if [ -n "$SERVICE_VERSION" ]; then
                    echo "This installer requires speech2text-extension-service == $REQUIRED_SERVICE_VERSION."
                else
                    echo "This installer requires speech2text-extension-service >= $REQUIRED_SERVICE_VERSION."
                fi
                echo "If you are developing locally, re-run with --local to install from this repository."
                
                # Offer local fallback if available
                FALLBACK_DIR="$LOCAL_SOURCE_DIR"
                if [ -n "$FALLBACK_DIR" ] && [ -f "$FALLBACK_DIR/pyproject.toml" ]; then
                    echo "Local source code is available as fallback."
                    local fallback
                    fallback=$(ask_user "Try installing from local source instead? [Y/n]: " "Y")
                    
                    if [[ "$fallback" =~ ^[Yy]$ ]] || [ -z "$fallback" ]; then
                        print_status "Attempting local installation as fallback..."
                        "$VENV_DIR/bin/pip" install --no-deps "$FALLBACK_DIR" || error_exit "Both PyPI and local installation failed"
                        echo "✅ Installed from local source (fallback)"
                    else
                        error_exit "PyPI installation failed and local fallback declined"
                    fi
                else
                    echo "No local source available for fallback."
                    error_exit "PyPI installation failed. If you installed the extension from GNOME Extensions, please update the service package on PyPI and try again."
                fi
            fi
            ;;
            
        *)
            error_exit "Unknown installation mode: $INSTALL_MODE"
            ;;
    esac
}

install_service_package

print_status "Creating service wrapper script..."
# Create a wrapper script that activates the venv and runs the service
cat > "$SERVICE_DIR/speech2text-extension-service" << 'EOF'
#!/bin/bash
# Speech2Text Service Wrapper
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="$SCRIPT_DIR/venv"
exec "$VENV_DIR/bin/speech2text-extension-service" "$@"
EOF
chmod +x "$SERVICE_DIR/speech2text-extension-service"

print_status "Installing D-Bus service..."
# Install D-Bus service file
DBUS_SERVICE_DIR="$HOME/.local/share/dbus-1/services"
mkdir -p "$DBUS_SERVICE_DIR"

# Create D-Bus service file based on installation mode
install_dbus_service_file() {
    case "$INSTALL_MODE" in
        "local")
            # Use local data directory
            SRC_DIR="$LOCAL_SOURCE_DIR"
            if [ -z "$SRC_DIR" ]; then
                SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
            fi
            if [ -f "$SRC_DIR/data/org.gnome.Shell.Extensions.Speech2Text.service" ]; then
                sed "s|/usr/bin/speech2text-service|$SERVICE_DIR/speech2text-extension-service|g" \
                    "$SRC_DIR/data/org.gnome.Shell.Extensions.Speech2Text.service" | \
                    grep -vE '^User=' > "$DBUS_SERVICE_DIR/org.gnome.Shell.Extensions.Speech2Text.service"
                echo "✅ D-Bus service file installed from local data"
            else
                # Fallback: create directly if data file isn't present
                cat > "$DBUS_SERVICE_DIR/org.gnome.Shell.Extensions.Speech2Text.service" << EOF
[D-BUS Service]
Name=org.gnome.Shell.Extensions.Speech2Text
Exec=$SERVICE_DIR/speech2text-extension-service
EOF
                echo "✅ D-Bus service file created (fallback)"
            fi
            ;;
            
        "pypi")
            # Create D-Bus service file directly (since data files aren't included in PyPI package for GNOME compliance)
            cat > "$DBUS_SERVICE_DIR/org.gnome.Shell.Extensions.Speech2Text.service" << EOF
[D-BUS Service]
Name=org.gnome.Shell.Extensions.Speech2Text
Exec=$SERVICE_DIR/speech2text-extension-service
EOF
            echo "✅ D-Bus service file created for PyPI installation"
            ;;
    esac
}

install_dbus_service_file

print_status "Creating desktop entry..."
DESKTOP_DIR="$HOME/.local/share/applications"
mkdir -p "$DESKTOP_DIR"

echo "[Desktop Entry]" > "$DESKTOP_DIR/speech2text-extension-service.desktop"
echo "Type=Application" >> "$DESKTOP_DIR/speech2text-extension-service.desktop"
echo "Name=Speech2Text Service" >> "$DESKTOP_DIR/speech2text-extension-service.desktop"
echo "Comment=D-Bus service for speech-to-text functionality" >> "$DESKTOP_DIR/speech2text-extension-service.desktop"
echo "Exec=$SERVICE_DIR/speech2text-extension-service" >> "$DESKTOP_DIR/speech2text-extension-service.desktop"
echo "Icon=audio-input-microphone" >> "$DESKTOP_DIR/speech2text-extension-service.desktop"
echo "StartupNotify=false" >> "$DESKTOP_DIR/speech2text-extension-service.desktop"
echo "NoDisplay=true" >> "$DESKTOP_DIR/speech2text-extension-service.desktop"
echo "Categories=Utility;" >> "$DESKTOP_DIR/speech2text-extension-service.desktop"

print_status "Installation complete!"
echo ""
echo -e "${BLUE}========================================${NC}"
echo -e "${BLUE}  Speech2Text Service Installed  ${NC}"
echo -e "${BLUE}========================================${NC}"
echo ""
echo -e "${YELLOW}Installation mode: $INSTALL_MODE${NC}"
if [ "$INSTALL_MODE" = "pypi" ]; then
    echo -e "${YELLOW}Package source: https://pypi.org/project/speech2text-extension-service/${NC}"
else
    echo -e "${YELLOW}Package source: Local repository${NC}"
fi
echo ""

# Record install state for the GNOME extension UI (what environment was installed).
# This is intentionally simple key=value to keep it portable and distro-agnostic.
INSTALL_STATE_FILE="$SERVICE_DIR/install-state.conf"
INSTALLED_DEVICE="cpu"
if [ "$GPU_MODE" = true ]; then
    INSTALLED_DEVICE="gpu"
fi
INSTALLED_AT="$(date -u +'%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || echo "unknown")"
{
    echo "device=$INSTALLED_DEVICE"
    echo "model=$WHISPER_MODEL"
    echo "installed_at=$INSTALLED_AT"
    echo "installer_mode=$INSTALL_MODE"
} > "$INSTALL_STATE_FILE" 2>/dev/null || true

echo -e "${YELLOW}The D-Bus service has been installed and registered.${NC}"
echo -e "${YELLOW}It will start automatically when the GNOME extension requests it.${NC}"
echo ""
echo -e "${YELLOW}To manually test the service:${NC}"
echo "  $SERVICE_DIR/speech2text-extension-service"
echo ""
echo -e "${YELLOW}To verify D-Bus registration:${NC}"
echo "  dbus-send --session --dest=org.gnome.Shell.Extensions.Speech2Text --print-reply /org/gnome/Shell/Extensions/Speech2Text org.gnome.Shell.Extensions.Speech2Text.GetServiceStatus"
echo ""
echo -e "${YELLOW}To uninstall the service:${NC}"
echo "  rm -rf $SERVICE_DIR"
echo "  rm $DBUS_SERVICE_DIR/org.gnome.Shell.Extensions.Speech2Text.service"
echo "  rm $DESKTOP_DIR/speech2text-extension-service.desktop"
echo ""
echo -e "${GREEN}🎉 Service installation completed successfully!${NC}"
echo -e "${GREEN}The service is ready to be used by the GNOME Shell extension.${NC}"


