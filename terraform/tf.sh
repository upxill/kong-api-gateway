#!/usr/bin/env bash
# Wraps Terraform with the safeguards that state in Git needs.
#   bash tf.sh plan    save a plan and show it
#   bash tf.sh apply   apply exactly that plan, then check the state for secrets
set -euo pipefail
cd "$(dirname "$0")"
umask 077
PLAN="saved.tfplan"

: "${DECK_KONNECT_TOKEN:?Set DECK_KONNECT_TOKEN first}"
export TF_VAR_konnect_token="$DECK_KONNECT_TOKEN"

# Git gives no locking, so refuse to work from anything but the latest shared state
current_state() {
  if [ "$(git branch --show-current)" != "main" ]; then
    echo "Switch to main first. State on another branch would diverge." >&2; exit 1
  fi
  git fetch --quiet origin main
  if [ "$(git rev-parse HEAD)" != "$(git rev-parse origin/main)" ]; then
    echo "main differs from GitHub. Pull or push first, so everyone uses the same state." >&2; exit 1
  fi
  if [ -n "$(git status --porcelain -- .)" ]; then
    echo "There are uncommitted changes in terraform/. Commit them first:" >&2
    git status --short -- . >&2; exit 1
  fi
}

case "${1:-}" in
  plan)
    current_state
    terraform init -input=false -lockfile=readonly > /dev/null
    terraform plan -input=false -out="$PLAN"
    echo; echo "Review the plan above. To apply exactly this:  bash tf.sh apply"
    ;;
  apply)
    [ -f "$PLAN" ] || { echo "No saved plan. Run: bash tf.sh plan" >&2; exit 1; }
    current_state
    terraform show "$PLAN"
    read -r -p "Apply this plan? [y/N] " ANSWER
    [ "$ANSWER" = "y" ] || { echo "Stopped. Nothing was applied."; exit 1; }
    STATUS=0
    terraform apply -input=false "$PLAN" || STATUS=$?
    rm -f "$PLAN"
    if [ -f terraform.tfstate ]; then
      python3 check_state.py terraform.tfstate
      echo; echo "Now commit the state, even if the apply failed partway:"
      echo "  git add terraform.tfstate && git commit -m \"Update Terraform state\" && git push"
    fi
    exit "$STATUS"
    ;;
  *)
    echo "Usage: bash tf.sh plan | apply" >&2; exit 1 ;;
esac
