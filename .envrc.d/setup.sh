# Gitignored workspace for inputs, intermediates, outputs, models, and default vault.
export INBOX_DIR="$PWD/local/inbox"
export TRANSCRIPTS_DIR="$PWD/local/transcripts"
export SUMMARIES_DIR="$PWD/local/summaries"
export MODELS_DIR="$PWD/local/models"
export VAULT_DIR="$PWD/local/vault"

mkdir -p "$INBOX_DIR" "$TRANSCRIPTS_DIR" "$SUMMARIES_DIR" "$MODELS_DIR" "$VAULT_DIR"
