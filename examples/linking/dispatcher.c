#include "shape.h"

int Eval<struct Shape *s>() { return 10; }

int run_shape(void) {
  struct Shape.int x;
  return Eval<&x>();
}
