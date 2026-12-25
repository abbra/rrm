#!/bin/sh
# Fail if a tracked file has something that looks like a credential. Needs detect-secrets (pip install detect-secrets==1.5.0).
# Reword or generate the value rather than adding an exception; those below are references and placeholders in examples.
# There is no baseline file on purpose: other scanners report the hashes in it.
set -eu
cd "$(dirname "$0")/.."
git ls-files -z | xargs -0 detect-secrets-hook --no-verify \
  --exclude-secrets '^(env|file):' \
  --exclude-secrets '^(change-me-before-|choose-a-password$|rrm-tls$|rrm-admin-password,)'
