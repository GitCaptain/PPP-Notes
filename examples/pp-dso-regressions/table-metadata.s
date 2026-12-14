.text
.globl probe
.type probe,@function
probe:
  movl $7, %eax
  retq
.size probe, .-probe

.section .rodata,"a",@progbits
.Lvoid:
  .asciz "void"

.section pp_specs_Probe,"aw",@progbits
.p2align 3
.globl __pp_marker___pp_struct_Probe
.hidden __pp_marker___pp_struct_Probe
__pp_marker___pp_struct_Probe:
  .quad .Lvoid, 0

# A one-axis descriptor with a default handler, but no nonzero tags.
.section pp_desc_Probe,"aw",@progbits
.p2align 3
.quad probe, __start_pp_specs_Probe

.section .note.GNU-stack,"",@progbits
