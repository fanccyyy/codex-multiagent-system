#!/bin/bash
set -euo pipefail

bundle="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
if ! "${PYTHON:-python3}" -I -B -c 'import tomllib' >/dev/null 2>&1; then
    printf '%s\n' 'Требуется Python 3.11+. Укажите его через PYTHON, например PYTHON=python3.13.' >&2
    exit 1
fi
exec "${PYTHON:-python3}" -I -B "$bundle/setup.py" "$@"
