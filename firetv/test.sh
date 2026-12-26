#!/bin/bash
# Compiles the app's pairing, orders and server on plain Java and tests Beamos' side against them.
# Needs JAVA_HOME, and PYTHON (default: python3) with web/requirements.txt installed.
set -euo pipefail
cd "$(dirname "$0")"
export JAVA="$JAVA_HOME/bin/java" CLASSES
CLASSES=$(mktemp -d)
trap 'rm -r "${CLASSES:?}"' EXIT
"$JAVA_HOME/bin/javac" -Xlint:all,-serial -Werror --release 11 -encoding UTF-8 -d "$CLASSES" src/io/github/bobbyrc/beamos/tv/{Wire,Keys,Pairing,Orders,Server,Contact}.java test/TestTv.java
PYTHONPATH=../web "${PYTHON:-python3}" test/test_app.py "$@"
