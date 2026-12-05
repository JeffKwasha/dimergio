// SPDX-License-Identifier: GPL-2.0
/* dimergio mmap tracer — BPF half.
 *
 * Counts mmap(2) page-fault reads per (pid, mapping start); fanotify emits
 * nothing for those accesses. Key on the address, not the inode: mergerfs
 * faults on the backing file, whose inode never matches the FUSE inode.
 *
 * Hook handle_mm_fault, not filemap_fault: do_read_fault() tries
 * vm_ops->map_pages() first and filemap_map_pages() serves a page-cache hit
 * without ever calling filemap_fault(), so a fault hook one level deeper
 * misses every re-read of an already cached file.
 *
 * Hot path: one filter-map lookup plus one counter increment; no path
 * resolution in-kernel (userspace maps the address via /proc/<pid>/maps).
 */
#include "vmlinux.h"

#include <bpf/bpf_helpers.h>
#include <bpf/bpf_tracing.h>

char LICENSE[] SEC("license") = "GPL";

/* Pids being traced; faults from any other pid are filtered in-kernel. */
struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, 4096);
    __type(key, __u32);
    __type(value, __u8);
} enabled_pids SEC(".maps");

struct fault_key {
    __u32 pid;
    __u64 addr;
};

struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, 131072);
    __type(key, struct fault_key);
    __type(value, __u64);
} faults SEC(".maps");

SEC("kprobe/handle_mm_fault")
int BPF_KPROBE(trace_mmap_fault, struct vm_area_struct *vma,
               unsigned long address, unsigned int flags)
{
    __u32 pid = bpf_get_current_pid_tgid() >> 32;
    if (!bpf_map_lookup_elem(&enabled_pids, &pid))
        return 0;
    if (flags & FAULT_FLAG_WRITE)
        return 0;

    struct file *file = NULL;
    unsigned long addr = 0;
    bpf_probe_read_kernel(&file, sizeof(file), &vma->vm_file);
    if (!file)
        return 0;
    bpf_probe_read_kernel(&addr, sizeof(addr), &vma->vm_start);
    if (!addr)
        return 0;

    struct fault_key key = { .pid = pid, .addr = addr };
    __u64 *count = bpf_map_lookup_elem(&faults, &key);
    if (count) {
        __sync_fetch_and_add(count, 1);
    } else {
        __u64 one = 1;
        bpf_map_update_elem(&faults, &key, &one, BPF_ANY);
    }
    return 0;
}
