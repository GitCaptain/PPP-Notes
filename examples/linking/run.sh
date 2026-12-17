#!/usr/bin/env bash
set -euo pipefail

mode=${1:-lld}
case "$mode" in
    constructors|pre-pic|lld) ;;
    *) printf 'Usage: %s [constructors|pre-pic|lld]\n' "$0" >&2; exit 2 ;;
esac

src=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
bin=${B:-"$PWD/build/bin"}
clang=$(command -v "${CLANG:-$bin/clang}")
lld=$(command -v "${LLD:-$bin/ld.lld}")
# Keep the basename ld.lld: the driver is selected using argv[0].
[[ $clang = /* ]] || clang=$PWD/$clang
[[ $lld = /* ]] || lld=$PWD/$lld

work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
cd "$work"

link() { "$clang" --ld-path="$lld" "$@"; }

expect() {
    local program=$1 expected=$2 actual
    actual=$("./$program")
    if [[ $actual != "$expected" ]]; then
        printf 'FAIL %s: expected %s, got %s\n' "$program" "$expected" "$actual" >&2
        exit 1
    fi
    printf 'PASS %s: %s\n' "$program" "$actual"
}

reject() {
    local pattern=$1
    shift
    if "$@" > rejected.log 2>&1 || ! grep -m 1 -E "$pattern" rejected.log; then
        cat rejected.log >&2
        printf 'FAIL: expected link rejection: %s\n' "$pattern" >&2
        exit 1
    fi
}

# Use the same C sources for every layout. The client itself uses no PPC.
"${CC:-cc}" -O0 -fno-pic -fno-pie -c "$src/main.c" -o main.o
"$clang" -O0 -fno-pic -fno-pie -c "$src/dispatcher.c" "$src/handler.c"
link -no-pie main.o dispatcher.o handler.o -o one-link
readelf -SW one-link > one-link.sections
if [[ $mode == constructors ]]; then
    if grep -F 'pp_table_Eval' one-link.sections; then
        printf 'FAIL: the constructor ABI should not emit pp_table_Eval\n' >&2
        exit 1
    fi
    printf 'PASS: no pp_table_Eval in the constructor ABI ELF\n'
else
    readelf -x pp_table_Eval one-link
    grep -E 'pp_table_Eval[[:space:]]+PROGBITS' one-link.sections
fi
expect one-link 42

# Without the CRT entry point, this program never runs the executable's
# initializers. The handler result becomes the process exit status.
link -no-pie -nostartfiles "$src/start.s" dispatcher.o handler.o -o no-startup
status=0
(ulimit -c 0; exec ./no-startup) || status=$?
expected_status=42
if [[ $mode == constructors ]]; then expected_status=139; fi
if [[ $status != "$expected_status" ]]; then
    printf 'FAIL no-startup: expected exit status %d, got %d\n' "$expected_status" "$status" >&2
    exit 1
fi
printf 'PASS no-startup: exit status %d\n' "$status"

"$clang" -O0 -fPIC -c "$src/dispatcher.c" -o dispatcher.pic.o
"$clang" -O0 -fPIC -c "$src/handler.c" -o handler.pic.o

if [[ $mode != constructors ]]; then
    # Hold the input object fixed to isolate the linker from Clang and tags.
    "${CC:-cc}" -c "$src/metadata-only.s" -o metadata.o
    "${STOCK_LD:-ld.bfd}" -shared -z defs metadata.o -o libstock.so
    readelf -SW libstock.so > stock.sections
    if grep -F 'pp_table_Eval' stock.sections; then
        printf 'FAIL: stock linker synthesized a PPC table\n' >&2
        exit 1
    fi
    link -no-pie main.o -L. -lstock '-Wl,-rpath,$ORIGIN' -o stock-client
    expect stock-client 7
fi

if [[ $mode == pre-pic ]]; then
    reject 'pp_table_Eval: position-independent output is not supported' \
        "$lld" -shared -z defs metadata.o -o libmetadata.so
    reject 'R_X86_64_PC32 cannot refer to absolute symbol: __pp_tagval_.*Shape__int' \
        link -shared -Wl,-z,defs dispatcher.pic.o handler.pic.o -o libclosed.so
    exit 0
fi

# An independent library is fine if it owns both the dispatcher and handler.
link -shared -Wl,-z,defs dispatcher.pic.o handler.pic.o -o libclosed.so
link -no-pie main.o -L. -lclosed '-Wl,-rpath,$ORIGIN' -o closed
expect closed 42

# The old ABI could register the executable's handler in the library's table.
link -shared -Wl,-z,defs dispatcher.pic.o -o libowner.so
split_args=(-no-pie main.o handler.o -Wl,--export-dynamic -L. -lowner '-Wl,-rpath,$ORIGIN' -o split)
if [[ $mode == constructors ]]; then
    link "${split_args[@]}"
    expect split 42
    exit 0
fi
reject 'PPC implementation section has no pp_desc_Eval descriptor' link "${split_args[@]}"

"$lld" -shared -z defs metadata.o -o libmetadata.so
readelf -SW libmetadata.so > metadata.sections
grep -E 'pp_table_Eval[[:space:]]+NOBITS' metadata.sections
link -no-pie main.o -L. -lmetadata '-Wl,-rpath,$ORIGIN' -o metadata-client
expect metadata-client 7

readelf -SW libclosed.so > closed.sections
readelf -dW libclosed.so > closed.dynamic
grep -E 'pp_table_Eval[[:space:]]+NOBITS' closed.sections
if grep -Fq TEXTREL closed.dynamic; then
    printf 'FAIL: PIC library has text relocations\n' >&2
    exit 1
fi
link -O0 -fPIE -pie "$src/main.c" "$src/dispatcher.c" "$src/handler.c" -o pie
expect pie 42

# An implementation-only archive member must first be extracted by the linker.
ar rcs libhandlers.a handler.o
link -no-pie main.o dispatcher.o libhandlers.a -o lazy
expect lazy 10
link -no-pie main.o dispatcher.o -Wl,--whole-archive libhandlers.a -Wl,--no-whole-archive -o whole
expect whole 42
"$lld" -r dispatcher.o handler.o -o combined.o
readelf -SW combined.o > combined.sections
if grep -F 'pp_table_Eval' combined.sections; then
    printf 'FAIL: ld.lld -r synthesized a dispatch table\n' >&2
    exit 1
fi
link -no-pie main.o combined.o -o combined
expect combined 42
