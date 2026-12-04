#!/bin/bash
# Install the tools every agent needs, on a Rocky Linux 10 system, as root.
#
# This one script is used in both places agents run, so they get the same
# tools at the same versions:
#   - images/agent/Containerfile runs it to build the agent container image;
#   - the sandbox base image build (factory/sandbox/base_image.py) runs it
#     inside the VM.
#
# Inputs (environment variables):
#   CLAUDE_CODE_VERSION   Claude Code version to install (from config/factory.toml)
#
# Safe to re-run.

# -e: stop at the first failing command; -u: unset variables are errors;
# -o pipefail: a pipeline fails if any part of it fails.
set -euo pipefail

: "${CLAUDE_CODE_VERSION:?set CLAUDE_CODE_VERSION}"

# ── Packages ────────────────────────────────────────────────────────────────
# gh (the GitHub CLI) comes from GitHub's own package repository.
dnf install -y dnf-plugins-core
dnf config-manager --add-repo https://cli.github.com/packages/rpm/gh-cli.repo
# EPEL provides shellcheck (agents shellcheck any shell they change).
dnf install -y epel-release
dnf install -y git gh python3 jq tar gzip which procps-ng findutils diffutils \
    shellcheck openssh-clients

# ── Claude Code ─────────────────────────────────────────────────────────────
# The official installer, asked for an exact version. It installs for the
# current user (root) under ~/.local; link it onto the standard PATH so
# every shell finds it.
curl -fsSL https://claude.ai/install.sh -o /tmp/claude-install.sh
bash /tmp/claude-install.sh "$CLAUDE_CODE_VERSION"
rm -f /tmp/claude-install.sh
ln -sf /root/.local/bin/claude /usr/local/bin/claude

# Check we got what we asked for: `claude --version` prints e.g.
# "2.1.336 (Claude Code)"; compare its first word.
installed="$(claude --version | awk '{print $1}')"
if [ "$installed" != "$CLAUDE_CODE_VERSION" ]; then
    echo "FATAL: wanted Claude Code $CLAUDE_CODE_VERSION, got $installed" >&2
    exit 1
fi
echo "install-agent-tools: done (Claude Code $installed)"
