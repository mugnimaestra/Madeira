#!/usr/bin/env python3
"""Verify loader_ios.c reserves opt-in jumbo holdback before FEX's host arena.

On a 512 GB non-extended-VA iPad (e.g. iPad13,4), startup has a 48 GB free hole
at [0x73ffff0000, 0x8000000000) and a ~7.2 GB free hole at
[0x7038000000, 0x71ffe00000). UE5 FMallocBinned3 issues an unhinted 48 GB
(0xc00000000 / 49152 MB) MEM_RESERVE | MEM_TOP_DOWN.

Checks:
  1. Textually in build/ntdll-unix/loader_ios.c: ios_jumbo_holdback_init() runs
     after init_thread_stack(), before ios_reserve_fex_arena(), and both run
     before load_ntdll().
  2. Behaviorally against build/ntdll-unix/virtual_ios.c's real
     ios_jumbo_holdback_init() and ios_jumbo_holdback_take() on a simulated
     512 GB iPad VA map:
     - default (jumbo-mb = 0): no-op, [0x7c00000000, 0x8000000000) stays free;
     - jumbo-mb = 49152 before FEX arena: holds [0x7400000000, 0x8000000000),
       leaves [0x7038000000, 0x71ffe00000) free for a 4 GB FEX arena, and serves
       one 48 GB request from ios_jumbo_holdback_take(0xc00000000);
     - if FEX took [0x7c00000000, 0x8000000000) first: jumbo-mb = 49152 fails to
       hold, demonstrating why holdback init must precede arena reservation.
"""
from pathlib import Path
import os
import subprocess
import tempfile

root = Path(__file__).resolve().parents[2]
loader = (root / "build/ntdll-unix/loader_ios.c").read_text()
virtual = (root / "build/ntdll-unix/virtual_ios.c").read_text()

# --- 1. Wiring check in loader_ios.c -----------------------------------------
fn_start = loader.index("void start_main_thread(")
fn_body = loader[fn_start:loader.index("\n}\n", fn_start) + 3]

pos_stack = fn_body.index("init_thread_stack(")
pos_jumbo = fn_body.index("ios_jumbo_holdback_init();")
pos_arena = fn_body.index("ios_reserve_fex_arena();")
pos_ntdll = fn_body.index("load_ntdll();")

assert pos_stack < pos_jumbo < pos_arena < pos_ntdll, (
    f"unexpected init order in start_main_thread: "
    f"stack={pos_stack}, jumbo={pos_jumbo}, arena={pos_arena}, ntdll={pos_ntdll}"
)
print("PASS: loader_ios.c calls ios_jumbo_holdback_init() before ios_reserve_fex_arena() and load_ntdll()")

# --- 2. Behavioral check on virtual_ios.c's jumbo holdback -------------------
start = virtual.index("static uintptr_t ios_jumbo_hold_base;")
end_marker = virtual.index("static uintptr_t ios_jumbo_holdback_take( size_t size )\n{", start)
jumbo_src = virtual[start:virtual.index("\n}\n", end_marker) + 3]

harness = r'''
#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <string.h>
#include <stdarg.h>
#include <errno.h>
#include <sys/mman.h>

typedef int kern_return_t;
typedef unsigned int mach_msg_type_number_t, natural_t;
typedef int mach_port_t;
typedef uint64_t mach_vm_address_t, mach_vm_size_t;
typedef int *vm_region_recurse_info_t, *task_info_t;
typedef struct { int protection; } vm_region_submap_info_data_64_t;
typedef struct { unsigned long long max_address; } task_vm_info_data_t;
#define KERN_SUCCESS 0
#define VM_REGION_SUBMAP_INFO_COUNT_64 1
#define TASK_VM_INFO 22
#define TASK_VM_INFO_COUNT 1
static int mach_task_self(void) { return 1; }

struct reg { uint64_t lo, hi; };
static struct reg map[32];
static int map_n;

static void map_add(uint64_t lo, uint64_t hi)
{
    int i = map_n++;
    while (i > 0 && map[i - 1].lo > lo) { map[i] = map[i - 1]; i--; }
    map[i].lo = lo; map[i].hi = hi;
}

static int map_overlaps(uint64_t lo, uint64_t hi)
{
    for (int i = 0; i < map_n; i++)
        if (map[i].lo < hi && lo < map[i].hi) return 1;
    return 0;
}

static void map_remove(uint64_t lo, uint64_t hi)
{
    struct reg keep[32];
    int n = 0;
    for (int i = 0; i < map_n; i++)
    {
        if (map[i].hi <= lo || map[i].lo >= hi) { keep[n++] = map[i]; continue; }
        if (map[i].lo < lo) { keep[n].lo = map[i].lo; keep[n].hi = lo; n++; }
        if (map[i].hi > hi) { keep[n].lo = hi; keep[n].hi = map[i].hi; n++; }
    }
    memcpy(map, keep, sizeof(keep[0]) * n);
    map_n = n;
}

static kern_return_t mach_vm_region_recurse(int t, mach_vm_address_t *a, mach_vm_size_t *s, natural_t *d,
                                            vm_region_recurse_info_t i, mach_msg_type_number_t *c)
{
    (void)t; (void)d; (void)i; (void)c;
    for (int k = 0; k < map_n; k++)
        if (map[k].hi > *a)
        {
            *a = map[k].lo;
            *s = map[k].hi - map[k].lo;
            return KERN_SUCCESS;
        }
    return 1;
}

static kern_return_t task_info(int t, int f, task_info_t out, mach_msg_type_number_t *c)
{
    (void)t; (void)f; (void)c;
    ((task_vm_info_data_t *)out)->max_address = 0x8000000000ull;
    return KERN_SUCCESS;
}

static void *anon_mmap_tryfixed(void *start, size_t size, int prot, int flags)
{
    uint64_t lo = (uint64_t)(uintptr_t)start, hi = lo + size;
    (void)prot; (void)flags;
    if (map_overlaps(lo, hi)) { errno = ENOMEM; return MAP_FAILED; }
    map_add(lo, hi);
    return start;
}

static int fake_munmap(void *a, size_t s)
{
    map_remove((uint64_t)(uintptr_t)a, (uint64_t)(uintptr_t)a + s);
    return 0;
}
#define munmap fake_munmap

static int cfg_jumbo_mb;
static int madeira_cfg_int(const char *key, int def)
{
    return !strcmp(key, "jumbo-mb") ? cfg_jumbo_mb : def;
}

static int quiet_dprintf(int fd, const char *fmt, ...)
{
    (void)fd; (void)fmt;
    return 0;
}
#define dprintf quiet_dprintf
''' + jumbo_src + r'''
#undef dprintf
#undef munmap

static void setup_ipad_512gb_map(void)
{
    map_n = 0;
    /* Occupied low VA up to 0x7038000000, leaving ~7.2 GB free at [0x7038000000, 0x71ffe00000),
     * then occupied [0x71ffe00000, 0x73ffff0000), leaving 48 GB + 64 KB at [0x73ffff0000, 0x8000000000). */
    map_add(0x0000000000ull, 0x7038000000ull);
    map_add(0x71ffe00000ull, 0x73ffff0000ull);
}

int main(int argc, char **argv)
{
    const char *mode = argc > 1 ? argv[1] : "";
    const uint64_t gb48 = 49152ull << 20;

    setup_ipad_512gb_map();

    if (!strcmp(mode, "default-off"))
    {
        cfg_jumbo_mb = 0;
        ios_jumbo_holdback_init();
        if (ios_jumbo_hold_base != 0 || ios_jumbo_hold_size != 0)
        {
            fprintf(stderr, "FAIL: jumbo-mb=0 created a holdback\n");
            return 1;
        }
        if (map_overlaps(0x7c00000000ull, 0x8000000000ull))
        {
            fprintf(stderr, "FAIL: jumbo-mb=0 touched FEX high band\n");
            return 1;
        }
        printf("PASS: jumbo-mb=0 is a no-op and leaves [0x7c00000000, 0x8000000000) free for FEX\n");
        return 0;
    }

    if (!strcmp(mode, "ue5-48g"))
    {
        cfg_jumbo_mb = 49152;
        ios_jumbo_holdback_init();
        if (ios_jumbo_hold_base != 0x7400000000ull || ios_jumbo_hold_size != gb48)
        {
            fprintf(stderr, "FAIL: expected hold [0x7400000000, +49152 MB), got 0x%llx +%llu MB\n",
                    (unsigned long long)ios_jumbo_hold_base, (unsigned long long)(ios_jumbo_hold_size >> 20));
            return 1;
        }
        /* The 7.2 GB hole remains free for a 4 GB FEX arena (arena-mb = 4096). */
        if (map_overlaps(0x7038000000ull, 0x7138000000ull))
        {
            fprintf(stderr, "FAIL: 7.2 GB hole for FEX arena was disturbed\n");
            return 1;
        }
        if (ios_jumbo_holdback_take(gb48) != 0x7400000000ull)
        {
            fprintf(stderr, "FAIL: 48 GB UE5 reserve did not receive the holdback\n");
            return 1;
        }
        if (map_overlaps(0x7400000000ull, 0x8000000000ull) || ios_jumbo_hold_size != 0)
        {
            fprintf(stderr, "FAIL: holdback was not unmapped/cleared after take\n");
            return 1;
        }
        if (ios_jumbo_holdback_take(gb48) != 0)
        {
            fprintf(stderr, "FAIL: holdback was handed out twice\n");
            return 1;
        }
        printf("PASS: jumbo-mb=49152 before FEX arena holds [0x7400000000, 0x8000000000), keeps 7.2 GB hole free, and serves 48 GB once\n");
        return 0;
    }

    if (!strcmp(mode, "fex-first-breaks-48g"))
    {
        /* Simulate the old order: FEX reserves 16 GB at [0x7c00000000, 0x8000000000) first. */
        map_add(0x7c00000000ull, 0x8000000000ull);
        cfg_jumbo_mb = 49152;
        ios_jumbo_holdback_init();
        if (ios_jumbo_hold_base != 0 || ios_jumbo_hold_size != 0)
        {
            fprintf(stderr, "FAIL: unexpectedly held 48 GB after FEX broke the hole\n");
            return 1;
        }
        printf("PASS: FEX high-band reservation before holdback breaks the 48 GB hole (confirming init order)\n");
        return 0;
    }

    fprintf(stderr, "unknown mode %s\n", mode);
    return 2;
}
'''

cc = os.environ.get("CC", "cc")
with tempfile.TemporaryDirectory(prefix="madeira-jumbo-order-") as tmp:
    c = Path(tmp) / "h.c"
    exe = Path(tmp) / "h"
    c.write_text(harness)
    subprocess.run([cc, "-std=gnu11", "-Wall", "-Werror", "-Wno-unused-function",
                    "-Wno-unused-variable", "-o", str(exe), str(c)], check=True)
    for mode in ("default-off", "ue5-48g", "fex-first-breaks-48g"):
        run = subprocess.run([str(exe), mode], capture_output=True, text=True)
        print(run.stdout, end="")
        assert run.returncode == 0, (mode, run.stdout + run.stderr)
