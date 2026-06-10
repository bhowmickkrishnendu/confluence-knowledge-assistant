#!/bin/bash
# =============================================================================
# scripts/initial_setup.sh
# First-time setup for Confluence RAG on Red Hat Enterprise Linux 9
# Run as root or with sudo for system-level steps, then as app user
# =============================================================================

set -e  # exit on any error

echo "=============================================="
echo "  Confluence RAG  -  RHEL 9 Initial Setup"
echo "=============================================="

PYTHON_BIN=""
for candidate in python3.14 python3.13 python3.12 python3.11; do
    if command -v "$candidate" >/dev/null 2>&1; then
        PYTHON_BIN="$candidate"
        break
    fi
done

if [ -z "$PYTHON_BIN" ]; then
    echo "ERROR: Python 3.11+ not found. Install Python 3.11 to 3.14 and retry."
    exit 1
fi

# -- 1. SYSTEM DEPENDENCIES ----------------------------------------------------
echo "[1/7] Installing system dependencies..."
sudo dnf install -y \
    python3.11 \
    python3.11-devel \
    python3-pip \
    gcc \
    gcc-c++ \
    git \
    curl \
    wget

# Confirm Python version
"$PYTHON_BIN" --version

# -- 2. PROJECT DIRECTORY ------------------------------------------------------
echo "[2/7] Setting up project directory..."
APP_DIR="/opt/confluence_rag"
APP_USER="ragapp"

# Create dedicated system user (no login shell, no home directory login)
sudo useradd --system --no-create-home --shell /sbin/nologin $APP_USER 2>/dev/null || true

# Create app directory
sudo mkdir -p $APP_DIR
sudo cp -r . $APP_DIR/
sudo chown -R $APP_USER:$APP_USER $APP_DIR

echo "Project deployed to: $APP_DIR"

# -- 3. PYTHON VIRTUAL ENVIRONMENT ---------------------------------------------
echo "[3/7] Creating Python virtual environment..."
cd $APP_DIR
sudo -u $APP_USER "$PYTHON_BIN" -m venv venv
sudo -u $APP_USER $APP_DIR/venv/bin/pip install --upgrade pip
sudo -u $APP_USER $APP_DIR/venv/bin/pip install -r requirements.txt

echo "Virtual environment created at: $APP_DIR/venv"

# -- 4. ENVIRONMENT FILE -------------------------------------------------------
echo "[4/7] Setting up .env file..."
if [ ! -f "$APP_DIR/.env" ]; then
    sudo cp $APP_DIR/.env.example $APP_DIR/.env
    sudo chown $APP_USER:$APP_USER $APP_DIR/.env
    sudo chmod 600 $APP_DIR/.env   # owner read/write only  -  protects credentials
    echo ""
    echo "  ⚠️  IMPORTANT: Edit $APP_DIR/.env and fill in:"
    echo "     - CONFLUENCE_BASE_URL"
    echo "     - CONFLUENCE_USERNAME"
    echo ""
    echo "     Authentication  -  choose ONE of:"
    echo "     Method 1 (Username + Password):"
    echo "       CONFLUENCE_PASSWORD=your_password_here"
    echo ""
    echo "     Method 2 (API Token, recommended for Confluence Cloud):"
    echo "       CONFLUENCE_API_TOKEN=your_api_token_here"
    echo "       (get token: https://id.atlassian.com/manage-profile/security/api-tokens)"
    echo "       (leave CONFLUENCE_PASSWORD empty when using a token)"
    echo ""
    echo "     - CONFLUENCE_SPACE_KEYS"
    echo "     - GEMINI_API_KEY"
    echo ""
    echo "  Verify Confluence connectivity before starting:"
    echo "    curl -u 'user@company.com:password_or_token' \\"
    echo "      '\${CONFLUENCE_BASE_URL}/rest/api/space?limit=1'"
    echo ""
else
    echo ".env already exists  -  skipping"
fi

# -- 5. DATA DIRECTORIES -------------------------------------------------------
echo "[5/7] Creating data directories..."
sudo -u $APP_USER mkdir -p $APP_DIR/data/chroma_db
sudo -u $APP_USER mkdir -p $APP_DIR/logs

# -- 6. FIREWALL (open port 8000) ----------------------------------------------
echo "[6/7] Configuring firewall..."
sudo firewall-cmd --permanent --add-port=8000/tcp 2>/dev/null || \
    echo "firewall-cmd not available  -  skip (configure manually if needed)"
sudo firewall-cmd --reload 2>/dev/null || true

# -- 7. SYSTEMD SERVICE --------------------------------------------------------
echo "[7/7] Installing systemd service..."

sudo tee /etc/systemd/system/confluence-rag.service > /dev/null << EOF
[Unit]
Description=Confluence RAG API
After=network.target
Wants=network-online.target

[Service]
Type=simple
User=$APP_USER
Group=$APP_USER
WorkingDirectory=$APP_DIR
EnvironmentFile=$APP_DIR/.env
ExecStart=$APP_DIR/venv/bin/uvicorn main:app --host 0.0.0.0 --port 8000 --workers 2
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal
SyslogIdentifier=confluence-rag

# Security hardening
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable confluence-rag

echo ""
echo "=============================================="
echo "  Setup complete!"
echo "=============================================="
echo ""
echo "Next steps:"
echo "  1. Edit /opt/confluence_rag/.env with your credentials"
echo "  2. Start the service:   sudo systemctl start confluence-rag"
echo "  3. Check logs:          sudo journalctl -u confluence-rag -f"
echo "  4. Run first index:     curl -X POST http://localhost:8000/index/full"
echo "  5. Test search:         curl -X POST http://localhost:8000/search \\"
echo "       -H 'Content-Type: application/json' \\"
echo "       -d '{\"question\": \"How do I reset my VPN?\"}'"
echo ""
