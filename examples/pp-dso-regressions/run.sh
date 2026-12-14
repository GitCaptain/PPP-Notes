#!/usr/bin/env bash
set -euo pipefail

mode=${1:-compare}
case "$mode" in
    baseline|current|compare) ;;
    *) printf 'Usage: %s [baseline|current|compare]\n' "$0" >&2; exit 2 ;;
esac

src=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
cc=$(command -v "${CC:-cc}")
reader=$(command -v "${READELF:-readelf}")
if [[ $mode != current ]]; then
    old=$(realpath "${OLD_CLANG:?set OLD_CLANG to a pre-LLD PPC clang}")
    stock=$(command -v "${STOCK_LLD:-ld.lld}")
    # LLD selects its driver from argv[0]; do not resolve the ld.lld symlink.
    if [[ $stock != /* ]]; then stock=$PWD/$stock; fi
fi
if [[ $mode != baseline ]]; then
    bin=$(realpath "${NEW_BIN:-$PWD/build/bin}")
    new=$bin/clang
    patched=$bin/ld.lld
fi

tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
cd "$tmp"
"$cc" -c "$src/client.c" -o client.o
"$cc" -c "$src/table-metadata.s" -o table-metadata.o

regressions=0

check_run() {
    local label=$1 expected=$2 executable=$3 actual
    actual=$("$executable") || { printf 'FAIL %s: client exited nonzero\n' "$label" >&2; exit 2; }
    if [[ $actual != "$expected" ]]; then
        printf 'FAIL %s: expected %s, got %s\n' "$label" "$expected" "$actual" >&2
        exit 2
    fi
    printf 'PASS %s: %s\n' "$label" "$actual"
}

check_dso() {
    local label=$1 expected=$2 diagnostic=$3
    shift 3
    if "$@" -shared -z defs -o "$label.so" >"$label.log" 2>&1; then
        "$cc" client.o -L. "-l:$label.so" -Wl,-rpath,'$ORIGIN' -o "$label"
        check_run "$label" "$expected" "./$label"
        if [[ $mode == compare && -n $diagnostic ]]; then
            printf 'XPASS %s: expected a link rejection in compare mode\n' "$label" >&2
            exit 2
        fi
    elif [[ -n $diagnostic ]] && grep -Fq -- "$diagnostic" "$label.log"; then
        printf 'FAIL %s: %s\n' "$label" "$diagnostic"
        regressions=$((regressions + 1))
    else
        cat "$label.log" >&2
        printf 'FAIL %s: unexpected linker error\n' "$label" >&2
        exit 2
    fi
}

cases=(default-only concrete-only concrete-dispatch)
values=(7 53 42)
tag_error='R_X86_64_PC32 cannot refer to absolute symbol: __pp_tagval_'
errors=('pp_table_EmptyEval: position-independent output is not supported'
        "${tag_error}__pp_struct_Head__int"
        "${tag_error}__pp_struct_Shape__int")

if [[ $mode != current ]]; then
    check_dso stock-metadata 7 '' "$stock" table-metadata.o
    for i in "${!cases[@]}"; do
        name=${cases[i]}
        "$old" -O0 -fPIC -c "$src/$name.c" -o "old-$name.o"
        check_dso "old-$name" "${values[i]}" '' "$old" --ld-path="$stock" \
            "old-$name.o"
    done
fi
if [[ $mode != baseline ]]; then
    if [[ $mode == compare ]]; then
        # Changing only the linker does not break objects using the old ABI.
        check_dso old-object-patched-lld 42 '' "$old" --ld-path="$patched" \
            old-concrete-dispatch.o
    fi
    "$new" --ld-path="$patched" -no-pie client.o table-metadata.o -o non-pie-metadata
    "$reader" -SW non-pie-metadata > non-pie-sections.txt
    grep -F 'pp_table_Probe' non-pie-sections.txt
    check_run non-pie-metadata 7 ./non-pie-metadata
    check_dso patched-metadata 7 'pp_table_Probe: position-independent output is not supported' \
        "$patched" table-metadata.o
    for i in "${!cases[@]}"; do
        name=${cases[i]}
        "$new" -O0 -fPIC -c "$src/$name.c" -o "new-$name.o"
        check_dso "new-$name" "${values[i]}" "${errors[i]}" "$new" --ld-path="$patched" \
            "new-$name.o"
    done
fi

if [[ $mode == current && $regressions != 0 ]]; then
    printf '%s regression(s) against baseline behavior\n' "$regressions"
    exit 1
elif [[ $mode == compare ]]; then
    printf 'PASS comparison: %s expected rejections reproduced\n' "$regressions"
fi
