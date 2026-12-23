#!/usr/bin/env bash
# Check the contents of the wheel in dist/, then install it in a fresh venv and run it on the
# small data set. Run from the repository root; used by ci.yml and release.yml.
set -eo pipefail

PACKAGE=balance_the_loan_books
ENTRY_POINT=balance-the-loan-books
src=$PWD
tmp=${RUNNER_TEMP:-$(mktemp -d)}

shopt -s nullglob
wheels=(dist/*.whl)
if (( ${#wheels[@]} != 1 )); then
  echo "::error::Expected exactly one wheel in dist/, found ${#wheels[@]}"
  exit 1
fi
unzip -Z1 "${wheels[0]}" | tee "$tmp/wheel-files.txt"
grep -qx "$PACKAGE/__init__.py" "$tmp/wheel-files.txt" \
  || { echo "::error::wheel is missing $PACKAGE/__init__.py"; exit 1; }
grep -qx "$PACKAGE/py.typed" "$tmp/wheel-files.txt" \
  || { echo "::error::wheel is missing $PACKAGE/py.typed"; exit 1; }
if grep -Eq '^(tests|data)/' "$tmp/wheel-files.txt"; then
  echo "::error::wheel must not contain tests/ or data/"
  exit 1
fi

wheel=$(realpath "${wheels[0]}")
venv="$tmp/venv"
uv venv "$venv"
uv pip install --python "$venv/bin/python" "$wheel"
# Run from another directory so the checkout cannot shadow the installed package.
mkdir -p "$tmp/ds" "$tmp/run"
cp -R "$src/data/small/input" "$tmp/ds/input"
cd "$tmp/run"
"$venv/bin/$ENTRY_POINT" --version
"$venv/bin/$ENTRY_POINT" "$tmp/ds"
diff -u "$src/data/small/output/assignments.csv" "$tmp/ds/output/assignments.csv"
diff -u "$src/data/small/output/yields.csv" "$tmp/ds/output/yields.csv"
