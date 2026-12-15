#!/usr/bin/env bash
# Pre-release AI code review with Open Code Review (ocr), plus a pass/fail gate.
#
#   scripts/ocr-prerelease.sh                 review everything committed since the last release tag
#   scripts/ocr-prerelease.sh --from v0.5.5   review since a given tag/branch/commit
#   scripts/ocr-prerelease.sh --scan          review every tracked source file (slow, costs more)
#   scripts/ocr-prerelease.sh --preview       list the files that would be reviewed; no AI call
#
# Environment:
#   OCR_FAIL_ON   lowest severity that blocks the release: critical|high|medium|low|none (default high)
#   OCR_MODEL     model for this run (default: the one set with `ocr config model`)
#   OCR_EFFORT    low|medium|high (default medium)
#
# Results go to reviews/ocr/ (git-ignored): <name>.json from ocr and <name>.md from the gate.
# Exit status: 0 pass, 1 blocking findings, 2 the review itself failed.
# Project review rules live in .opencodereview/rule.json.
set -euo pipefail

repo="$(git rev-parse --show-toplevel)"
cd "$repo"

mode="range"
from=""
preview=0
while [ $# -gt 0 ]; do
  case "$1" in
    --scan) mode="scan" ;;
    --from) from="${2:?--from needs a ref}"; shift ;;
    --preview) preview=1 ;;
    -h|--help) sed -n '2,17p' "$0"; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

if ! command -v ocr >/dev/null 2>&1; then
  echo "ocr is not installed. Run: npm install -g @alibaba-group/open-code-review" >&2
  exit 2
fi

fail_on="${OCR_FAIL_ON:-high}"
effort="${OCR_EFFORT:-medium}"
model_args=()
[ -n "${OCR_MODEL:-}" ] && model_args=(--model "$OCR_MODEL")

background="Customizable Transcriber: a local, single-user Python web app (127.0.0.1) that \
sends archival page images to Gemini or Claude, writes plain-text transcriptions, exports \
DOCX/XLSX, and ships Mac/Windows installers. This is a pre-release review: focus on \
security, data loss, paid-API misuse, and correctness."

if [ "$mode" = "range" ]; then
  if [ -z "$from" ]; then
    from="$(git describe --tags --abbrev=0 2>/dev/null || true)"
    if [ -z "$from" ]; then
      echo "No release tag found; pass --from <ref> or use --scan." >&2
      exit 2
    fi
  fi
  target_args=(review --from "$from" --to HEAD)
  label="review-${from}..$(git rev-parse --short HEAD)"
  if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
    echo "Note: uncommitted changes are not part of a range review. Commit them first to include them." >&2
  fi
else
  target_args=(scan)
  label="scan-$(git rev-parse --short HEAD)"
fi

if [ "$preview" = 1 ]; then
  exec ocr "${target_args[@]}" --preview
fi

out_dir="reviews/ocr"
mkdir -p "$out_dir"
stamp="$(date +%Y%m%d-%H%M%S)"
result="$out_dir/${label//\//_}-$stamp.json"

echo "Running: ocr ${target_args[*]} (effort $effort, blocks on $fail_on)"
if ! ocr "${target_args[@]}" \
    --format json --output "$result" \
    --effort "$effort" \
    --background "$background" \
    ${model_args[@]+"${model_args[@]}"}; then
  echo "The review itself failed (see above). Not a pass." >&2
  echo "Interrupted reviews can be resumed: ocr session list" >&2
  exit 2
fi

python3 -I "$repo/scripts/ocr_gate.py" "$result" --fail-on "$fail_on"
