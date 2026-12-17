# Linux x86-64 entry point used with -nostartfiles. No .init_array calls.
.text
.globl _start
.type _start,@function
_start:
  call run_shape
  movl %eax, %edi
  movl $60, %eax
  syscall
.size _start, .-_start
.section .note.GNU-stack,"",@progbits
