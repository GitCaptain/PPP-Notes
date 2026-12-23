#include <dlfcn.h>
#include <stdio.h>

int main(int argc, char **argv) {
  if (argc != 2) {
    fprintf(stderr, "usage: %s ./libeval.so\n", argv[0]);
    return 1;
  }

  puts("before dlopen");
  void *h = dlopen(argv[1], RTLD_LAZY | RTLD_LOCAL);
  if (!h) {
    fprintf(stderr, "dlopen: %s\n", dlerror());
    return 1;
  }
  puts("after dlopen");

  dlerror();
  int (*run)(void) = dlsym(h, "run_shape");
  const char *error = dlerror();
  if (error) {
    fprintf(stderr, "dlsym: %s\n", error);
    dlclose(h);
    return 1;
  }
  printf("Eval = %d\n", run());

  if (dlclose(h) != 0) {
    fprintf(stderr, "dlclose: %s\n", dlerror());
    return 1;
  }
  puts("after dlclose");
  return 0;
}
