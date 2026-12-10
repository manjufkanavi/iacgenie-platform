#!/usr/bin/env bash
# ============================================================================
# Example: Using install.sh in Different Scenarios
# ============================================================================
# This script demonstrates various ways to use the IaCGenie installer
# ============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "=========================================="
echo "  IaCGenie Installation Examples"
echo "=========================================="
echo ""

# ----------------------------------------------------------------------------
# Example 1: Standard Interactive Installation
# ----------------------------------------------------------------------------
example_interactive() {
    echo "Example 1: Standard Interactive Installation"
    echo "--------------------------------------------"
    echo "This is the default mode - prompts for customization at each step"
    echo ""
    echo "Command:"
    echo "  ./install.sh"
    echo ""
    echo "Use cases:"
    echo "  - First-time installation"
    echo "  - Learning the platform"
    echo "  - Customizing configuration"
    echo ""
}

# ----------------------------------------------------------------------------
# Example 2: Automated Installation (CI/CD)
# ----------------------------------------------------------------------------
example_non_interactive() {
    echo "Example 2: Automated Installation (CI/CD)"
    echo "-----------------------------------------"
    echo "Skips all prompts, uses sensible defaults"
    echo ""
    echo "Command:"
    echo "  ./install.sh --non-interactive"
    echo ""
    echo "Or shorthand:"
    echo "  ./install.sh -y"
    echo ""
    echo "Use cases:"
    echo "  - CI/CD pipelines"
    echo "  - Automated testing"
    echo "  - Provisioning scripts"
    echo "  - Batch installations"
    echo ""
    echo "Capturing outputs:"
    cat <<'EOF'
  # Get instance ID for tracking
  INSTANCE_ID=$(cat .instance-id)
  
  # Get admin credentials (handle carefully!)
  ADMIN_EMAIL=$(grep ADMIN_EMAIL .bootstrap-admin | cut -d= -f2)
  ADMIN_PASSWORD=*** ADMIN_PASSWORD .bootstrap-admin | cut -d= -f2)
  
  echo "Installed instance: $INSTANCE_ID"
  echo "Admin email: $ADMIN_EMAIL"
EOF
    echo ""
}

# ----------------------------------------------------------------------------
# Example 3: Offline/Airgap Installation
# ----------------------------------------------------------------------------
example_offline() {
    echo "Example 3: Offline/Airgap Installation"
    echo "---------------------------------------"
    echo "Installs without internet connectivity"
    echo ""
    echo "Step 1: Prepare images on connected machine"
    cat <<'EOF'
  # Download and save all required images
  docker pull iacgenie-backend:latest
  docker pull iacgenie-frontend:latest
  docker pull postgres:15
  docker pull redis:7
  docker pull minio/minio:latest
  docker pull openbao/openbao:latest
  
  # Save to tarball
  docker save -o iacgenie-images.tar \
    iacgenie-backend:latest \
    iacgenie-frontend:latest \
    postgres:15 \
    redis:7 \
    minio/minio:latest \
    openbao/openbao:latest
EOF
    echo ""
    echo "Step 2: Transfer to airgapped machine"
    echo "  scp iacgenie-images.tar user@airgap-host:/tmp/"
    echo ""
    echo "Step 3: Load images and install"
    cat <<'EOF'
  # Load images
  docker load -i /tmp/iacgenie-images.tar
  
  # Install with offline flag
  ./install.sh --offline
  
  # Or combine with non-interactive
  ./install.sh --offline --non-interactive
EOF
    echo ""
}

# ----------------------------------------------------------------------------
# Example 4: Skipping Prerequisites (Advanced Users)
# ----------------------------------------------------------------------------
example_skip_prereqs() {
    echo "Example 4: Skipping Prerequisites (Advanced)"
    echo "---------------------------------------------"
    echo "⚠️  WARNING: Not recommended for production"
    echo ""
    echo "Command:"
    echo "  ./install.sh --skip-prereqs"
    echo ""
    echo "Use cases:"
    echo "  - Development environments"
    echo "  - Known-good systems"
    echo "  - Testing installer logic"
    echo "  - Containers with pre-installed dependencies"
    echo ""
    echo "Risk: May fail later if prerequisites aren't met"
    echo ""
}

# ----------------------------------------------------------------------------
# Example 5: Complete Installation Workflow
# ----------------------------------------------------------------------------
example_full_workflow() {
    echo "Example 5: Complete Installation Workflow"
    echo "------------------------------------------"
    cat <<'EOF'
  #!/usr/bin/env bash
  set -euo pipefail
  
  echo "Starting IaCGenie installation..."
  
  # Phase 1: Install
  ./install.sh --non-interactive
  
  # Phase 2: Capture important values
  INSTANCE_ID=$(cat .instance-id)
  TIMESTAMP=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
  
  echo "Instance ID: $INSTANCE_ID"
  echo "Installed at: $TIMESTAMP"
  
  # Phase 3: Run migrations
  echo "Running database migrations..."
  docker compose -f docker-compose.migrator.yml up
  docker compose -f docker-compose.migrator.yml down
  
  # Phase 4: Start main stack
  echo "Starting main stack..."
  docker compose \
    -f infra/docker-compose/docker-compose.base.yml \
    -f infra/docker-compose/environments/prod/docker-compose.override.yml \
    --env-file .env up -d
  
  # Phase 5: Wait for health
  echo "Waiting for services to become healthy..."
  sleep 30
  docker compose ps
  
  # Phase 6: Run smoke tests
  echo "Running smoke tests..."
  ./test_install_sh.sh
  
  # Phase 7: Backup secrets (critical!)
  BACKUP_DIR="/secure/backups/iacgenie-${INSTANCE_ID}"
  mkdir -p "$BACKUP_DIR"
  cp -r .secrets "$BACKUP_DIR/"
  cp -r .openbao-keys "$BACKUP_DIR/"
  cp .env "$BACKUP_DIR/"
  chmod 700 "$BACKUP_DIR"
  chmod 600 "$BACKUP_DIR"/*
  
  echo "✅ Installation complete!"
  echo "Secrets backed up to: $BACKUP_DIR"
  echo "Access frontend at: http://localhost:3002"
EOF
    echo ""
}

# ----------------------------------------------------------------------------
# Example 6: Verification and Testing
# ----------------------------------------------------------------------------
example_verification() {
    echo "Example 6: Post-Installation Verification"
    echo "------------------------------------------"
    cat <<'EOF'
  # Run the test suite
  ./test_install_sh.sh
  
  # Check individual components
  echo "Checking Docker..."
  docker info > /dev/null && echo "✓ Docker OK"
  
  echo "Checking Compose..."
  docker compose version > /dev/null && echo "✓ Compose OK"
  
  echo "Checking services..."
  docker compose ps
  
  echo "Checking endpoints..."
  curl -sf http://localhost:3003/api/health && echo "✓ Backend OK"
  curl -sf http://localhost:3002 > /dev/null && echo "✓ Frontend OK"
  
  echo "Checking secrets..."
  ls -la .secrets/
  ls -la .openbao-keys/
  
  echo "Verification complete!"
EOF
    echo ""
}

# ----------------------------------------------------------------------------
# Example 7: Troubleshooting常见 Issues
# ----------------------------------------------------------------------------
example_troubleshooting() {
    echo "Example 7: Common Troubleshooting"
    echo "---------------------------------"
    cat <<'EOF'
  # Issue: Port already in use
  lsof -i :3002  # Find what's using the port
  # Solution: Stop conflicting service or change port in .env
  
  # Issue: OpenBao won't unseal
  docker exec -it iacgenie-openbao-init bao operator unseal \
    $(cat .openbao-keys/unseal.key)
  
  # Issue: Migration failed
  docker compose -f docker-compose.migrator.yml logs db-migrator
  # Common causes: DB not ready, wrong credentials, network issues
  
  # Issue: Services not healthy
  docker compose logs <service-name>
  docker compose restart <service-name>
  
  # Issue: Can't access web UI
  curl -I http://localhost:3002
  # Check: Is frontend container running? Firewall rules?
  
  # Full diagnostic
  ./test_install_sh.sh
  cat install.log | tail -100
EOF
    echo ""
}

# ----------------------------------------------------------------------------
# Main Menu
# ----------------------------------------------------------------------------
show_menu() {
    echo ""
    echo "Please select an example:"
    echo ""
    echo "  1) Standard interactive installation"
    echo "  2) Automated installation (CI/CD)"
    echo "  3) Offline/airgap installation"
    echo "  4) Skip prerequisites (advanced)"
    echo "  5) Complete installation workflow"
    echo "  6) Post-installation verification"
    echo "  7) Common troubleshooting"
    echo "  8) Run all examples (documentation only)"
    echo "  0) Exit"
    echo ""
    read -p "Choice [0-8]: " choice
    echo ""
    
    case $choice in
        1) example_interactive ;;
        2) example_non_interactive ;;
        3) example_offline ;;
        4) example_skip_prereqs ;;
        5) example_full_workflow ;;
        6) example_verification ;;
        7) example_troubleshooting ;;
        8) 
            example_interactive
            example_non_interactive
            example_offline
            example_skip_prereqs
            example_full_workflow
            example_verification
            example_troubleshooting
            ;;
        0) exit 0 ;;
        *) echo "Invalid choice" ;;
    esac
}

# ----------------------------------------------------------------------------
# Entry Point
# ----------------------------------------------------------------------------
if [[ "${1:-}" == "--all" ]]; then
    example_interactive
    example_non_interactive
    example_offline
    example_skip_prereqs
    example_full_workflow
    example_verification
    example_troubleshooting
else
    show_menu
fi