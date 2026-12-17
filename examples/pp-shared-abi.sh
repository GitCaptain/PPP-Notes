#!/usr/bin/env bash
set -euo pipefail

# Historical reproduction from llvm-project: B points to the pre-PIC
# f413c0e5b447 toolchain, not to the current PPC build.
old=$(realpath "${1:?pass the pre-LLD PPC clang as the first argument}")
bin=$(realpath "${B:-$PWD/build/bin}")
new=$bin/clang
ld=$bin/ld.lld
plain_cc=${CC:-cc}

tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
cd "$tmp"

cat > plain-lib.c <<'EOF'
int plain_value(void) { return 7; }
EOF
cat > plain-app.c <<'EOF'
#include <stdio.h>
int lib_run(void);
int main(void) { printf("dso=%d\n", lib_run()); }
EOF
cat > shape-lib.c <<'EOF'
struct Shape { int x; } < int; double; >;
int LibEval<struct Shape *s>() { return 10; }
int LibEval<struct Shape.int *s>() { return 41; }
int LibEval<struct Shape.double *s>() { return 42; }
int lib_eval(void *p) { return LibEval<(struct Shape *)p>(); }
int lib_run(void) { struct Shape.int x; return LibEval<&x>(); }
EOF
cat > pp-app.c <<'EOF'
#include <stdio.h>
int plain_value(void);
int lib_eval(void *);
int lib_run(void);
#ifdef SAME
struct Shape { int x; } < double; int; >;
#define HEAD struct Shape
#define ITEM struct Shape.int
#else
struct Other { int x; } < int; >;
#define HEAD struct Other
#define ITEM struct Other.int
#endif
int AppEval<HEAD *p>() { return 30; }
int AppEval<ITEM *p>() { return 31; }
int main(void) {
  ITEM x;
  int a = AppEval<&x>();
#ifdef PLAIN
  printf("self=%d dso=%d", a, plain_value());
#else
  printf("self=%d dso=%d", a, lib_run());
#endif
#ifdef CROSS
  printf(" cross=%d", lib_eval(&x));
#endif
  putchar('\n');
  return 0;
}
EOF
cat > head-lib.c <<'EOF'
#ifdef CONCRETE
struct Shared { int x; } < int; >;
#else
struct Shared { int x; } <>;
#endif
int common_value(struct Shared *p) { return p->x; }
EOF
cat > head-app.c <<'EOF'
#include <stdio.h>
struct Shared { int x; } < int; >;
int common_value(struct Shared *p);
int main(void) {
  struct Shared.int x;
  x.x = 53;
  printf("head=%d\n", common_value(&x));
}
EOF

shared() {
    local compiler=$1
    shift
    "$compiler" --ld-path="$ld" -O0 -fPIC -shared -Wl,-z,defs "$@"
}

app() {
    local compiler=$1
    shift
    "$compiler" --ld-path="$ld" -O0 -fno-pic -fno-pie -no-pie \
        -L. '-Wl,-rpath,$ORIGIN' "$@"
}

expect() {
    local expected=$1 actual
    shift
    actual=$("$@")
    printf '%s: %s\n' "$*" "$actual"
    if [[ $actual != "$expected" ]]; then
        printf 'Expected: %s\n' "$expected" >&2
        return 1
    fi
}

reject_pic_tag() {
    local label=$1
    shift
    if shared "$new" "$@" -o "$label.so" >"$label.log" 2>&1; then
        printf 'Unexpectedly built %s.so\n' "$label" >&2
        return 1
    fi
    grep -m 1 'R_X86_64_PC32 cannot refer to absolute symbol' "$label.log"
}

"$plain_cc" -fPIC -shared plain-lib.c -o libplain.so
shared "$old" shape-lib.c -o libshape.so
"$plain_cc" plain-app.c -L. -lshape '-Wl,-rpath,$ORIGIN' -o plain-app
expect 'dso=41' ./plain-app
reject_pic_tag new-shape shape-lib.c
reject_pic_tag concrete-head -DCONCRETE head-lib.c

for abi in old new; do
    compiler=${!abi}
    app "$compiler" -DPLAIN pp-app.c -lplain -o "$abi-plain"
    expect 'self=31 dso=7' "./$abi-plain"
    app "$compiler" pp-app.c -lshape -o "$abi-independent"
    expect 'self=31 dso=41' "./$abi-independent"
    app "$compiler" -DSAME pp-app.c -lshape -o "$abi-same-local"
    expect 'self=31 dso=41' "./$abi-same-local"

    crossed=41
    if [[ $abi == new ]]; then crossed=42; fi
    app "$compiler" -DSAME -DCROSS pp-app.c -lshape -o "$abi-cross"
    expect "self=31 dso=41 cross=$crossed" "./$abi-cross"
    app "$compiler" -DSAME -DCROSS -Wl,--export-dynamic pp-app.c -lshape -o "$abi-export"
    expect "self=31 dso=41 cross=$crossed" "./$abi-export"

    shared "$compiler" head-lib.c -o "libhead-$abi.so"
    app "$compiler" head-app.c "-lhead-$abi" -o "$abi-head"
    expect 'head=53' "./$abi-head"
done

readelf -sW new-cross | grep -E '__pp_tagval_.*Shape'
readelf -SW libhead-new.so | grep -E 'pp_(specs|table)_'
