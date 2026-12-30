#!/usr/bin/env python3
"""Exercise actual Gnulib poll and pselect replacements on native syscalls."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

root = Path(__file__).resolve().parents[1]
cc = os.environ.get("CC", "cc")
harness = r"""
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/select.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>
int whp_poll(struct pollfd *, nfds_t, int);
int whp_pselect(int, fd_set *, fd_set *, fd_set *, const struct timespec *, const sigset_t *);
#define CHECK(x) do { if (!(x)) { fprintf(stderr, "failed: %s (errno=%d)\n", #x, errno); return 1; } } while (0)

static int calls, mask_calls, mask_failure;
static struct timeval last_timeout;
int whp_select(int nfds, fd_set *r, fd_set *w, fd_set *e, struct timeval *t) {
  ++calls;
  if (t) {
    last_timeout = *t;
    /* Darwin select rejects an out-of-range timeval subsecond member. */
    if (t->tv_usec < 0 || t->tv_usec >= 1000000) {
      errno = EINVAL;
      return -1;
    }
  }
  return select(nfds, r, w, e, t);
}
int whp_sigmask(int how, const sigset_t *set, sigset_t *old) {
  ++mask_calls;
  if (mask_failure == mask_calls) return EINVAL;
  return pthread_sigmask(how, set, old);
}
int main(void) {
  int s[2], count;
  char byte;
  CHECK(socketpair(AF_UNIX, SOCK_DGRAM, 0, s) == 0);
  CHECK(send(s[0], "", 0, 0) == 0);
  struct pollfd p = {s[1], POLLIN, 0};
  count = whp_poll(&p, 1, 0);
  printf("empty datagram: count=%d events=%#x\n", count, p.revents);
  CHECK(count == 1 && p.revents == POLLIN);
  CHECK(recv(s[1], &byte, 1, 0) == 0);
  CHECK(send(s[0], "Z", 1, 0) == 1);
  CHECK(whp_poll(&p, 1, 0) == 1 && p.revents == POLLIN);
  CHECK(recv(s[1], &byte, 1, 0) == 1 && byte == 'Z');
  close(s[0]); close(s[1]);

  int n = open("/dev/null", O_RDONLY);
  CHECK(n >= 0);
  p = (struct pollfd){n, POLLIN, 0};
  CHECK(whp_poll(&p, 1, 0) == 1 && p.revents == POLLIN);
  close(n);

  CHECK(socketpair(AF_UNIX, SOCK_STREAM, 0, s) == 0);
  CHECK(send(s[0], "S", 1, 0) == 1);
  p = (struct pollfd){s[1], POLLIN, 0};
  CHECK(whp_poll(&p, 1, 0) == 1 && p.revents == POLLIN);
  CHECK(recv(s[1], &byte, 1, 0) == 1 && byte == 'S');
  close(s[0]);
  CHECK(whp_poll(&p, 1, 0) == 1 && (p.revents & POLLHUP));
  close(s[1]);

  CHECK(pipe(s) == 0);
  CHECK(write(s[1], "P", 1) == 1);
  fd_set readfds;
  FD_ZERO(&readfds); FD_SET(s[0], &readfds);
  struct timespec ts = {0, 999999999};
  CHECK(whp_pselect(s[0]+1, &readfds, NULL, NULL, &ts, NULL) == 1);
  CHECK(last_timeout.tv_sec == 1 && last_timeout.tv_usec == 0);
  CHECK(ts.tv_sec == 0 && ts.tv_nsec == 999999999);
  ts = (struct timespec){-1, 0};
  errno = 0;
  CHECK(whp_pselect(0, NULL, NULL, NULL, &ts, NULL) == -1 && errno == EINVAL);
  ts = (struct timespec){0, 1000000000};
  CHECK(whp_pselect(0, NULL, NULL, NULL, &ts, NULL) == -1 && errno == EINVAL);
  if (sizeof(time_t) == sizeof(int64_t)) {
    ts = (struct timespec){(time_t)INT64_MAX, 999999999};
    CHECK(whp_pselect(0, NULL, NULL, NULL, &ts, NULL) == -1 && errno == EOVERFLOW);
  }
  ts = (struct timespec){0, 0};
  sigset_t requested, before, after;
  sigemptyset(&requested);
  sigaddset(&requested, SIGUSR1);
  CHECK(pthread_sigmask(SIG_SETMASK, NULL, &before) == 0);
  calls = mask_calls = 0;
  mask_failure = 1;
  CHECK(whp_pselect(0, NULL, NULL, NULL, &ts, &requested) == -1 && errno == EINVAL);
  CHECK(calls == 0 && mask_calls == 1);
  mask_failure = calls = mask_calls = 0;
  CHECK(whp_pselect(0, NULL, NULL, NULL, &ts, &requested) == 0);
  CHECK(calls == 1 && mask_calls == 2);
  CHECK(pthread_sigmask(SIG_SETMASK, NULL, &after) == 0);
  CHECK(sigismember(&before, SIGUSR1) == sigismember(&after, SIGUSR1));
  close(s[0]); close(s[1]);
  puts("poll readiness, stream EOF, pselect rounding and signal mask checks passed");
  return 0;
}
"""
with tempfile.TemporaryDirectory(prefix="gnulib-multiplex-") as name:
    work = Path(name)
    (work / "config.h").write_text(
        "#define HAVE_SYS_IOCTL_H 1\n#define HAVE_PSELECT 0\n"
        "#define _GL_CONFIG_H_INCLUDED 1\n"
        + ("#define HAVE_SYS_FILIO_H 1\n" if sys.platform == "darwin" else "")
    )
    (work / "check.c").write_text(harness)
    flags = ["-std=gnu11", "-D_GNU_SOURCE", "-pthread", "-I" + str(work),
             "-I" + str(root / "lib")]
    source = (root / "lib/poll.c").read_text()
    modes = ["native"] if sys.platform == "darwin" else ["native", "darwin-branch"]
    for mode in modes:
        # Exercise the Darwin implementation even when the local computer
        # is Linux; native macOS CI builds the original condition unchanged.
        poll = work / "poll.c"
        poll.write_text(source if mode == "native" else source.replace(
            "defined __MACH__ && defined __APPLE__", "1"))
        subprocess.run([cc, *flags, "-Dpoll=whp_poll", "-c", str(poll),
                        "-o", str(work / "poll.o")], check=True)
        subprocess.run([cc, *flags, "-Dpselect=whp_pselect", "-Dselect=whp_select",
                        "-Dpthread_sigmask=whp_sigmask", "-c", str(root / "lib/pselect.c"),
                        "-o", str(work / "pselect.o")], check=True)
        subprocess.run([cc, *flags, str(work / "check.c"), str(work / "poll.o"),
                        str(work / "pselect.o"), "-o", str(work / "check")], check=True)
        print(mode, flush=True)
        subprocess.run([str(work / "check")], check=True, timeout=5)
