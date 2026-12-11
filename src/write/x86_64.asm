// JSON string escaping: x86_64, Intel syntax.
//
// What it does
//   Copies the `len` bytes at `src` to `dst` with the escapes a JSON string needs and returns
//   the address just past the last byte written. A quote becomes \" and a backslash \\; the
//   control characters below 0x20 become \b, \t, \n, \f and \r, or \u00xx with lower-case hex
//   for the others; every other byte, DEL and the bytes of non-ASCII characters included, is
//   copied as it is. The output is the one orjson wrote, which graph.json has always held.
//   `dst` needs room for 6 * len bytes. The bytes are UTF-8 text, but the routine looks at one
//   byte at a time and changes only ASCII, so it does not need them to be.
//   Konstruct writes every string of graph.json and of its other JSON files with it
//   (src/write/mod.rs).
//
// How
//   Sixteen bytes at a time with SSE2, which every x86_64 processor has: a byte needs an
//   escape when its minimum with 0x1f is itself or it equals 0x22 or 0x5c, and the mask of
//   those bytes gives the first, by bsf, so the clean bytes before it are kept from one store
//   of all sixteen. Fewer than sixteen bytes are taken eight at a time, as a 64-bit word. A word with no byte below 0x20 and none equal to
//   0x22 or 0x5c is stored whole. "Some byte of w is below 0x20" is
//   (w - 0x2020...20) & ~w & 0x8080...80, and "some byte of w is equal to c" is the same test
//   (x - 0x0101...01) & ~x & 0x8080...80 on x = w ^ (c in every byte); both are exact for the
//   question whether there is any such byte. If there is one, one byte is looked at on its own
//   and then the word test is made again from the next. When fewer than eight bytes are left,
//   four to seven are tested as one word made of their first four and their last four, which
//   overlap, and two or three as one made of their first two and last two, twice over, and are
//   stored the same way when they are clean; a single byte, or bytes that are not clean, are
//   looked at one at a time.
//
// Calling convention
//   System V AMD64, declared extern "sysv64" in Rust, so one routine serves Windows as well.
//     rdi  src  pointer to the first byte (need not be aligned; unused when len is 0)
//     rsi  len  number of bytes
//     rdx  dst  where the output goes, 6 * len bytes of room
//     rax       the address after the last byte written (returned)
//   Clobbers rax, rcx, rdx, rsi, rdi, r8 to r11, xmm0 to xmm5 and the flags, all of which the
//   convention lets a callee change. It does not use the stack.
//
// Why it is safe
//   It reads only src[0] to src[len - 1]: a vector load is made only while sixteen or more
//   bytes are left and a word load only while eight or more are, the loads of the last seven or fewer are of bytes that are left, and the rest is
//   read a byte at a time. It writes only dst[0] to dst[6 * len - 1]: a store copies bytes it
//   read to where they go, and no byte writes more than six; the store of sixteen bytes before
//   an escape is made while sixteen or more are left to read, and so 96 or more bytes of room.
//   It keeps no state between calls, so it is reentrant and thread safe.
//
// Symbol, section and alignment
//   The label is the plain name konstruct_json_escape: Rust links to it by that exact name, as
//   a leading \x01 byte in its link_name tells LLVM not to add the underscore Mach-O symbols
//   get. `.text` names the code section in all object formats; `.p2align 4` starts the
//   function on a 16-byte boundary. Local labels are numbered 2 and up: in Intel syntax a label
//   made only of 0 and 1 reads as a binary number.
//   On ELF targets the routine! macro in src/lib.rs adds the symbol's `.type` and `.size`.

    .text
    .globl konstruct_json_escape
    .p2align 4
konstruct_json_escape:
    movdqa  xmm2, xmmword ptr [rip + 20f]
    movdqa  xmm3, xmmword ptr [rip + 21f]
    movdqa  xmm4, xmmword ptr [rip + 22f]
2:
    cmp     rsi, 16
    jb      3f
    movdqu  xmm0, xmmword ptr [rdi]
    movdqa  xmm1, xmm0
    pminub  xmm1, xmm2
    pcmpeqb xmm1, xmm0                  // the bytes below 0x20
    movdqa  xmm5, xmm0
    pcmpeqb xmm5, xmm3                  // the quotes
    por     xmm1, xmm5
    movdqa  xmm5, xmm0
    pcmpeqb xmm5, xmm4                  // the backslashes
    por     xmm1, xmm5
    pmovmskb eax, xmm1
    // All sixteen are stored; when one needs an escape, only those before it are kept, and
    // the byte path writes over the rest.
    movdqu  xmmword ptr [rdx], xmm0
    test    eax, eax
    jnz     4f
    add     rdx, 16
    add     rdi, 16
    sub     rsi, 16
    jmp     2b
4:
    bsf     eax, eax                    // the first byte that needs an escape
    add     rdx, rax
    add     rdi, rax
    sub     rsi, rax
    jmp     12f
3:
    cmp     rsi, 8
    jb      5f
    // Eight to fifteen bytes: the first eight and the last eight, which overlap.
    movq    xmm0, qword ptr [rdi]
    movq    xmm1, qword ptr [rdi + rsi - 8]
    punpcklqdq xmm0, xmm1
    movdqa  xmm1, xmm0
    pminub  xmm1, xmm2
    pcmpeqb xmm1, xmm0                  // the bytes below 0x20
    movdqa  xmm5, xmm0
    pcmpeqb xmm5, xmm3                  // the quotes
    por     xmm1, xmm5
    movdqa  xmm5, xmm0
    pcmpeqb xmm5, xmm4                  // the backslashes
    por     xmm1, xmm5
    pmovmskb eax, xmm1
    test    eax, eax
    jnz     12f
    mov     rax, qword ptr [rdi]
    mov     rcx, qword ptr [rdi + rsi - 8]
    mov     qword ptr [rdx], rax
    mov     qword ptr [rdx + rsi - 8], rcx
    add     rdx, rsi
    jmp     9f
5:
    cmp     rsi, 4
    jb      13f
    // Four to seven bytes: the first four and the last four, in the low eight lanes.
    movd    xmm0, dword ptr [rdi]
    movd    xmm1, dword ptr [rdi + rsi - 4]
    punpckldq xmm0, xmm1
    movdqa  xmm1, xmm0
    pminub  xmm1, xmm2
    pcmpeqb xmm1, xmm0                  // the bytes below 0x20
    movdqa  xmm5, xmm0
    pcmpeqb xmm5, xmm3                  // the quotes
    por     xmm1, xmm5
    movdqa  xmm5, xmm0
    pcmpeqb xmm5, xmm4                  // the backslashes
    por     xmm1, xmm5
    pmovmskb eax, xmm1
    test    eax, 0xff                   // the high lanes are zero, and not the text's
    jnz     12f
    mov     eax, dword ptr [rdi]
    mov     ecx, dword ptr [rdi + rsi - 4]
    mov     dword ptr [rdx], eax
    mov     dword ptr [rdx + rsi - 4], ecx
    add     rdx, rsi
    jmp     9f
13:
    cmp     rsi, 2
    jb      14f
    // Two or three bytes: the first two and the last two, in the low four lanes.
    movzx   eax, word ptr [rdi]
    movzx   ecx, word ptr [rdi + rsi - 2]
    shl     ecx, 16
    or      eax, ecx
    movd    xmm0, eax
    movdqa  xmm1, xmm0
    pminub  xmm1, xmm2
    pcmpeqb xmm1, xmm0                  // the bytes below 0x20
    movdqa  xmm5, xmm0
    pcmpeqb xmm5, xmm3                  // the quotes
    por     xmm1, xmm5
    movdqa  xmm5, xmm0
    pcmpeqb xmm5, xmm4                  // the backslashes
    por     xmm1, xmm5
    pmovmskb eax, xmm1
    test    eax, 0xf
    jnz     12f
    movzx   eax, word ptr [rdi]
    movzx   ecx, word ptr [rdi + rsi - 2]
    mov     word ptr [rdx], ax
    mov     word ptr [rdx + rsi - 2], cx
    add     rdx, rsi
    jmp     9f
14:
    test    rsi, rsi
    jz      9f
12:
    movzx   eax, byte ptr [rdi]
    inc     rdi
    dec     rsi
    cmp     al, 0x22
    je      6f
    cmp     al, 0x5c
    je      7f
    cmp     al, 0x20
    jb      8f
    mov     byte ptr [rdx], al
    inc     rdx
    jmp     2b
6:
    mov     word ptr [rdx], 0x225c      // \"
    add     rdx, 2
    jmp     2b
7:
    mov     word ptr [rdx], 0x5c5c      // \\
    add     rdx, 2
    jmp     2b
8:
    mov     ecx, 0x625c                 // \b
    cmp     al, 8
    je      10f
    mov     ecx, 0x745c                 // \t
    cmp     al, 9
    je      10f
    mov     ecx, 0x6e5c                 // \n
    cmp     al, 10
    je      10f
    mov     ecx, 0x665c                 // \f
    cmp     al, 12
    je      10f
    mov     ecx, 0x725c                 // \r
    cmp     al, 13
    je      10f
    mov     dword ptr [rdx], 0x3030755c // \u00
    mov     ecx, eax
    shr     ecx, 4
    add     cl, 0x30                    // the high digit is 0 or 1
    mov     byte ptr [rdx + 4], cl
    and     eax, 15
    lea     ecx, [rax + 0x30]
    lea     r8d, [rax + 0x57]
    cmp     al, 10
    cmovae  ecx, r8d                    // a to f for 10 to 15
    mov     byte ptr [rdx + 5], cl
    add     rdx, 6
    jmp     2b
10:
    mov     word ptr [rdx], cx
    add     rdx, 2
    jmp     2b
9:
    mov     rax, rdx
    ret

    // The byte each test compares with, in every lane.
    .p2align 4
20:
    .fill   16, 1, 0x1f
21:
    .fill   16, 1, 0x22
22:
    .fill   16, 1, 0x5c
