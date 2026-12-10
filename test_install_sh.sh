#!/usr/bin/env bash
# ============================================================================
# Test Suite for install.sh (F9.2 Validation)
# Validates all phases of the installation script
# ============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TEST_RESULTS=()
PASSED=0
FAILED=0

# Colors
GREEN='\033[0;32m'
RED='\033[0;31m'
YELLOW='\033[1;33m'
NC='\033[0m'

log_test() {
    echo -e "${YELLOW}[TEST]${NC} $*"
}

pass_test() {
    echo -e "${GREEN}[PASS]${NC} $*"
    TEST+=("PASS: $*")
    PASSED=$((PASSED + 1))
}

fail_test() {
    echo -e "${RED}[FAIL]${NC} $*"
    TEST+=("FAIL: $*")
    FAILED=$((FAILED + 1))
}

# ----------------------------------------------------------------------------
# Test 1: Script Existence and Executability
# ----------------------------------------------------------------------------
test_script_exists() {
    log_test "Testing install.sh existence and permissions..."
    
    if [[ ! -f "${SCRIPT_DIR}/install.sh" ]]; then
        fail_test "install.sh does not exist"
        return
    fi
    
    if [[ ! -x "${SCRIPT_DIR}/install.sh" ]]; then
        fail_test "install.sh is not executable"
        return
    fi
    
    pass_test "install.sh exists and is executable"
}

# ----------------------------------------------------------------------------
# Test 2: Syntax Validation
# ----------------------------------------------------------------------------
test_syntax() {
    log_test "Validating bash syntax..."
    
    if bash -n "${SCRIPT_DIR}/install.sh" 2>&1; then
        pass_test "Bash syntax is valid"
    else
        fail_test "Bash syntax errors detected"
    fi
}

# ----------------------------------------------------------------------------
# Test 3: Help Flag Works
# ----------------------------------------------------------------------------
test_help_flag() {
    log_test "Testing --help flag..."
    
    local output
    if output=$("${SCRIPT_DIR}/install.sh" --help 2>&1); then
        if echo "$output" | grep -q "USAGE:"; then
            pass_test "--help flag displays usage information"
        else
            fail_test "--help output missing USAGE section"
        fi
    else
        fail_test "--help flag caused error"
    fi
}

# ----------------------------------------------------------------------------
# Test 4: Argument Parsing
# ----------------------------------------------------------------------------
test_argument_parsing() {
    log_test "Testing command-line argument parsing..."
    
    # Test that invalid arguments cause proper error
    local output
    if output=$("${SCRIPT_DIR}/install.sh" --invalid-flag 2>&1); then
        fail_test "Invalid argument should cause error"
    else
        if echo "$output" | grep -qi "unknown argument\|error"; then
            pass_test "Invalid arguments properly rejected"
        else
            fail_test "Invalid argument handling unclear"
        fi
    fi
}

# ----------------------------------------------------------------------------
# Test 5: Phase Functions Exist
# ----------------------------------------------------------------------------
test_phase_functions() {
    log_test "Checking all phase functions are defined..."
    
    local required_functions=(
        "check_prerequisites"
        "generate_secrets"
        "initialize_openbao"
        "run_database_migrations"
        "create_bootstrap_admin"
        "run_health_tests"
        "activate_license"
        "prepare_first_run_wizard"
    )
    
    local missing=()
    for func in "${required_functions[@]}"; do
        if ! grep -q "^${func}()" "${SCRIPT_DIR}/install.sh"; then
            missing+=("$func")
        fi
    done
    
    if [[ ${#missing[@]} -eq 0 ]]; then
        pass_test "All ${#required_functions[@]} phase functions defined"
    else
        fail_test "Missing functions: ${missing[*]}"
    fi
}

# ----------------------------------------------------------------------------
# Test 6: Secret Generation Patterns
# ----------------------------------------------------------------------------
test_secret_patterns() {
    log_test "Verifying secret generation follows run_local.sh patterns..."
    
    # Check that we're generating secrets properly
    if grep -q "openssl rand" "${SCRIPT_DIR}/install.sh" || \
       grep -q "/dev/urandom" "${SCRIPT_DIR}/install.sh"; then
        pass_test "Uses cryptographic randomness for secrets"
    else
        fail_test "No cryptographic randomness detected"
    fi
    
    # Check that secrets directory has proper permissions
    if grep -q "chmod 700.*SECRETS_DIR\|chmod 600.*secret" "${SCRIPT_DIR}/install.sh"; then
        pass_test "Secret files have restrictive permissions"
    else
        fail_test "Secret file permissions not properly restricted"
    fi
}

# ----------------------------------------------------------------------------
# Test 7: OpenBao Integration
# ----------------------------------------------------------------------------
test_openbao_integration() {
    log_test "Checking OpenBao initialization logic..."
    
    if grep -q "bao operator init" "${SCRIPT_DIR}/install.sh"; then
        pass_test "Includes OpenBao initialization"
    else
        fail_test "Missing OpenBao initialization"
    fi
    
    if grep -q "bao operator unseal" "${SCRIPT_DIR}/install.sh"; then
        pass_test "Includes OpenBao unsealing"
    else
        fail_test "Missing OpenBao unsealing"
    fi
}

# ----------------------------------------------------------------------------
# Test 8: Bootstrap Admin Logic
# ----------------------------------------------------------------------------
test_bootstrap_admin_logic() {
    log_test "Verifying bootstrap admin creation conditions..."
    
    # Should mention checking if users table is empty
    if grep -qi "users table.*empty\|table is empty" "${SCRIPT_DIR}/install.sh"; then
        pass_test "Checks for empty users table before creating admin"
    else
        fail_test "Doesn't check for empty users table"
    fi
    
    # Should enforce password change
    if grep -qi "force.*password.*change\|CHANGE.*PASSWORD" "${SCRIPT_DIR}/install.sh"; then
        pass_test "Enforces password change on first login"
    else
        fail_test "No password change enforcement"
    fi
}

# ----------------------------------------------------------------------------
# Test 9: Health Checks Implementation
# ----------------------------------------------------------------------------
test_health_checks() {
    log_test "Validating health check implementations..."
    
    # Should check backend API
    if grep -q "curl.*3003\|backend.*health" "${SCRIPT_DIR}/install.sh"; then
        pass_test "Includes backend health check"
    else
        fail_test "Missing backend health check"
    fi
    
    # Should check frontend
    if grep -q "curl.*3002\|frontend" "${SCRIPT_DIR}/install.sh"; then
        pass_test "Includes frontend health check"
    else
        fail_test "Missing frontend health check"
    fi
}

# ----------------------------------------------------------------------------
# Test 10: Documentation Quality
# ----------------------------------------------------------------------------
test_documentation() {
    log_test "Assessing script documentation..."
    
    # Check for header comments
    if head -20 "${SCRIPT_DIR}/install.sh" | grep -q "#.*===" ; then
        pass_test "Has proper header documentation"
    else
        fail_test "Insufficient header documentation"
    fi
    
    # Check for inline comments in major sections
    local comment_count=$(grep -c "^#" "${SCRIPT_DIR}/install.sh" || echo 0)
    if [[ $comment_count -gt 50 ]]; then
        pass_test "Well-commented (${comment_count} comment lines)"
    else
        fail_test "Could use more comments (${comment_count} lines)"
    fi
}

# ----------------------------------------------------------------------------
# Test 11: Error Handling
# ----------------------------------------------------------------------------
test_error_handling() {
    log_test "Checking error handling mechanisms..."
    
    # Should have die function
    if grep -q "^die()" "${SCRIPT_DIR}/install.sh"; then
        pass_test "Defines die() error handler"
    else
        fail_test "Missing die() function"
    fi
    
    # Should use set -euo pipefail
    if grep -q "set -euo pipefail" "${SCRIPT_DIR}/install.sh"; then
        pass_test "Strict error mode enabled"
    else
        fail_test "Not using strict error mode"
    fi
}

# ----------------------------------------------------------------------------
# Test 12: Integration Points
# ----------------------------------------------------------------------------
test_integration_points() {
    log_test "Verifying integration with existing infrastructure..."
    
    # Should reference docker compose files
    if grep -q "docker-compose" "${SCRIPT_DIR}/install.sh"; then
        pass_test "References docker-compose configuration"
    else
        fail_test "No docker-compose integration"
    fi
    
    # Should create .env file
    if grep -q "\.env" "${SCRIPT_DIR}/install.sh"; then
        pass_test "Creates .env configuration file"
    else
        fail_test "Doesn't create .env file"
    fi
}

# ----------------------------------------------------------------------------
# Run All Tests
# ----------------------------------------------------------------------------
main() {
    echo "=========================================="
    echo "  install.sh Test Suite (F9.2)"
    echo "=========================================="
    echo ""
    
    test_script_exists
    test_syntax
    test_help_flag
    test_argument_parsing
    test_phase_functions
    test_secret_patterns
    test_openbao_integration
    test_bootstrap_admin_logic
    test_health_checks
    test_documentation
    test_error_handling
    test_integration_points
    
    echo ""
    echo "=========================================="
    echo "  TEST SUMMARY"
    echo "=========================================="
    echo -e "${GREEN}Passed: ${PASSED}${NC}"
    echo -e "${RED}Failed: ${FAILED}${NC}"
    echo ""
    
    if [[ $FAILED -eq 0 ]]; then
        echo -e "${GREEN}✅ All tests passed!${NC}"
        exit 0
    else
        echo -e "${RED}❌ Some tests failed${NC}"
        echo ""
        echo "Failures:"
        for result in "${TEST_RESULTS[@]}"; do
            if [[ "$result" == FAIL:* ]]; then
                echo "  - ${result#FAIL: }"
            fi
        done
        exit 1
    fi
}

main "$@"