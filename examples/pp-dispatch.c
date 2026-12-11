typedef struct Payload { int value; } Payload;
typedef struct Family { int common; } case {
  first: Payload;
  second: Payload;
} Family;

int Pick<Family *a, Family *b>() { return -1; }
int Pick<Family.first *a, Family.second *b>() { return 12; }
__attribute__((noinline))
int Pick<Family.second *a, Family.first *b>() { return 21; }

int via_pointers(Family.first *a, Family.second *b) {
  return Pick<a, b>();
}

static volatile int observed;
int forward_chain(Family.second *b, int take) {
  Family.first a;
  if (!take)
    return 0;
  observed = take;
  return Pick<&a, b>();
}

int proven(void) {
  Family.second a;
  Family.first b;
  return Pick<&a, &b>();
}

__attribute__((noinline)) void retag(Family *p) {
  init_spec(Family.first, p);
}

int clobbered(void) {
  Family.second a;
  Family.first b;
  retag(&a);
  return Pick<&a, &b>();
}

__attribute__((minsize))
int prefer_size(Family.first *a, Family.second *b) {
  return Pick<a, b>();
}

int main(void) {
  Family.first a;
  Family.second b;
  if (via_pointers(&a, &b) != 12 || prefer_size(&a, &b) != 12 ||
      forward_chain(&b, 1) != 12 || forward_chain(&b, 0) != 0 ||
      proven() != 21 || clobbered() != -1)
    return 1;
  init_spec(Family.second, &a);
  if (via_pointers(&a, &b) != -1)
    return 2;
  return 0;
}
