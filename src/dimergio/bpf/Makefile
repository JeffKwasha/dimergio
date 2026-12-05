# Build the dimergio mmap tracer (CO-RE eBPF). Needs clang, bpftool,
# libbpf-dev, and a kernel with BTF at /sys/kernel/btf/vmlinux.
#
# Override CFLAGS/LIBS for a custom libbpf prefix, or set STATIC=1 for a
# fully static binary.

CLANG ?= clang
BPFTOOL ?= $(shell command -v bpftool 2>/dev/null || echo /usr/sbin/bpftool)
CC ?= cc
PKG_CONFIG ?= pkg-config

# BIN is the installed package's own bin/, so an uninstall removes the tracer
# with the package. No DESTDIR/PREFIX on purpose: root execution is guarded
# by ownership checks a system-wide, group-writable location would weaken.
BIN := $(abspath $(dir $(abspath $(lastword $(MAKEFILE_LIST))))../bin)

VMLINUX ?= /sys/kernel/btf/vmlinux

.PHONY: all clean install uninstall

ARCH := $(shell uname -m)
ifeq ($(ARCH),x86_64)
TARGET_ARCH := x86
else ifeq ($(ARCH),aarch64)
TARGET_ARCH := arm64
endif

BPF_CFLAGS ?= -g -O2 -Wall -target bpf -D__TARGET_ARCH_$(TARGET_ARCH)
CFLAGS ?= -g -O2 -Wall
CFLAGS += $(shell $(PKG_CONFIG) --cflags libbpf 2>/dev/null)
# --static pulls libbpf's private deps (libelf, zlib, zstd, lzma), keeping the
# same LIBS correct for dynamic and fully-static linking.
LIBS ?= $(shell $(PKG_CONFIG) --static --libs libbpf 2>/dev/null)

ifeq ($(STATIC),1)
CFLAGS += -static
endif

.PHONY: all clean install

all: dimergio-mmap

vmlinux.h: $(VMLINUX)
	$(BPFTOOL) btf dump file $(VMLINUX) format c > $@

mmap_tracer.bpf.o: mmap_tracer.bpf.c vmlinux.h
	$(CLANG) $(BPF_CFLAGS) -c mmap_tracer.bpf.c -o $@

mmap_tracer.skel.h: mmap_tracer.bpf.o
	$(BPFTOOL) gen skeleton mmap_tracer.bpf.o > $@

dimergio-mmap: mmap_tracer.c mmap_tracer.skel.h
	$(CC) $(CFLAGS) -o $@ mmap_tracer.c $(LIBS)

install: dimergio-mmap
	install -d -m 0750 $(BIN)
	install -m 0750 dimergio-mmap $(BIN)/dimergio-mmap
	@echo "Installed $(BIN)/dimergio-mmap"
	@echo "Grant it: sudo setcap cap_bpf,cap_perfmon+ep $(BIN)/dimergio-mmap"

uninstall:
	rm -f $(BIN)/dimergio-mmap

clean:
	rm -f dimergio-mmap mmap_tracer mmap_tracer.bpf.o mmap_tracer.skel.h vmlinux.h
