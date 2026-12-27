#!/usr/bin/env bash
# Runs migproof on a pull request and keeps one comment up to date. Inputs come from action.yml as variables.
set -euo pipefail

if [[ -z "${GITHUB_BASE_REF:-}" ]]; then
  echo "::error::migproof needs a pull_request event"
  exit 1
fi

# actions/checkout fetches only one commit. Do not cut the history of a full clone.
depth=()
[[ "$(git rev-parse --is-shallow-repository)" == true ]] && depth=(--depth=1)
git fetch -q --no-tags ${depth[@]+"${depth[@]}"} origin "+refs/heads/$GITHUB_BASE_REF:refs/remotes/origin/$GITHUB_BASE_REF"

args=("$MIGRATIONS" --base "${BASE:-$MIGRATIONS}" --against "refs/remotes/origin/$GITHUB_BASE_REF" --format markdown)
[[ -n "$STATS" ]] && args+=(--stats "$STATS")
[[ -n "$QUERIES" ]] && args+=(--queries "$QUERIES")
[[ -n "$IMAGE" ]] && args+=(--image "$IMAGE")
[[ -n "$MAX_BLOCK_MS" ]] && args+=(--max-block-ms "$MAX_BLOCK_MS")
[[ -n "${SERVER:-}" ]] && args+=(--server "$SERVER")

out="$RUNNER_TEMP/migproof.out" err="$RUNNER_TEMP/migproof.err" body="$RUNNER_TEMP/migproof.md"
status=0
migproof check "${args[@]}" >"$out" 2>"$err" || status=$?
cat "$err" >&2
{
  echo "<!-- migproof -->"
  if [[ -s "$out" ]]; then
    head -c 60000 "$out" # GitHub refuses comments over 65536 characters
  else
    printf '### migproof could not run\n\n~~~~\n%s\n~~~~\n' "$(tail -c 3000 "$err")"
  fi
} >"$body"
cat "$body"
cat "$body" >>"$GITHUB_STEP_SUMMARY"

comment() {
  local id method=POST path="repos/$GITHUB_REPOSITORY/issues/$PR/comments"
  id=$(gh api --paginate "$path" --jq '.[] | select(.user.type == "Bot" and (.body | startswith("<!-- migproof -->"))) | .id') || return
  id=${id%%$'\n'*}
  if [[ -n "$id" ]]; then
    method=PATCH path="repos/$GITHUB_REPOSITORY/issues/comments/$id"
  elif grep -qx -- '- no new migrations' "$out"; then
    return 0
  fi
  gh api -X "$method" "$path" -F "body=@$body" >/dev/null
}
if [[ "$COMMENT" == true ]] && ! comment; then
  echo "::warning::migproof could not comment. The job needs 'pull-requests: write', which pull requests from forks do not get. The report is in the job summary."
fi
exit "$status"
