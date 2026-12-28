# LVTOJ Temporary VPS Isolated Judge Worker

Isolated fallback judge designed for a 1 vCPU / 1 GB RAM VPS (`abs-vm`) when the home Docker Judge servers (HP ProBook / T430 / Xeon) are offline.

## Security & Isolation Guarantees
- Runs as a dedicated unprivileged system user (`lvtoj-judge`) listening ONLY on `127.0.0.1:9001` with `X-Judge-Token` authentication.
- Both compilation and test execution run inside `bubblewrap` (`bwrap`) with:
  - `--unshare-all` (isolated mount, PID, IPC, UTS, network, user, and cgroup namespaces)
  - Read-only dedicated Debian Trixie rootfs (`/opt/lvtoj-vps-rootfs`) containing `g++` (GCC 14 with C++14/17/20/26 + static libs) and `python3`
  - Zero host filesystem visibility (no `/home`, no `.env`, no `oj.db`, no Caddy config)
  - Zero network access (`--unshare-net`)
  - `--cap-drop ALL`, `--new-session`, `--die-with-parent`, `--clearenv`
- Every compile and test execution runs inside its own ephemeral Linux cgroup v2 child cgroup:
  - `cpu.max` = 70% of 1 vCPU
  - `memory.max` = capped at 256 MB (run) / 352 MB (compile), `memory.swap.max = 0`
  - `pids.max` = 16 (run) / 64 (compile)
  - Atomic `cgroup.kill` on completion or wall-clock timeout
- Strict concurrency limit (`VPS_MAX_CONCURRENT_JOBS=1`) with bounded FIFO queue (`VPS_MAX_QUEUE_SIZE=20`).
- Refuses to execute if `bwrap`, rootfs, or cgroup v2 delegation is unavailable.
