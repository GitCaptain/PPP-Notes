struct Shape { int x; } < int; >;

int Eval<struct Shape *p>() { return 10; }
int Eval<struct Shape.int *p>() { return 42; }

int probe(void) {
  struct Shape.int x;
  return Eval<&x>();
}
