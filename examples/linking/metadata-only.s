.text
.globl run_shape
.type run_shape,@function
run_shape:
  movl $7, %eax
  retq
.size run_shape, .-run_shape

.section .rodata,"a",@progbits
.Lvoid:
  .asciz "void"

.section pp_specs_Shape,"aw",@progbits
.p2align 3
.globl __pp_marker___pp_struct_Shape
.hidden __pp_marker___pp_struct_Shape
__pp_marker___pp_struct_Shape:
  .quad .Lvoid, 0

# A one-axis descriptor with a default handler, but no nonzero tags.
.section pp_desc_Eval,"aw",@progbits
.p2align 3
.quad run_shape, __start_pp_specs_Shape

.section .note.GNU-stack,"",@progbits
