struct Empty { int x; } <>;

int EmptyEval<struct Empty *p>() { return 7; }

int probe(void) {
  struct Empty x;
  return EmptyEval<&x>();
}
