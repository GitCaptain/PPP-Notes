struct Head { int x; } < int; >;

int probe(void) {
  struct Head.int x;
  x.x = 53;
  return x.x;
}
