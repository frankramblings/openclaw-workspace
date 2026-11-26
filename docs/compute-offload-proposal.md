# Offloading heavy work from naboo to kamino and coruscant

Date: 2026-10-14. Author: Claude (Frank's Claude Code session). For: Gary, second opinion.

Ask for Gary: critique this. Say what is wrong, what is missing, and what you would build first. Flag anything I assumed about your tooling that is false.

## Problem

Heavy jobs run on naboo, the one box that also hosts everything latency-sensitive. When a job gets big, the whole box (gateway, workspace UI, your replies) gets slow. Two recent incidents, plus an older one:

- **2026-10-14, BwG ep576 clip render.** Seven parallel `ffmpeg` (libx264, preset medium) on 8 cores, load 24. The deeper cause was memory, not CPU: the ffmpegs were children of `openclaw-gateway.service`, so they lived in the gateway's cgroup. That cgroup was over its 8G `MemoryHigh` (9.8G), so the kernel throttled every process in it (322k `memory.high` events). The ffmpegs had used about 5 s of CPU after 12 min, outputs sat at 0 bytes, and the CPU was 83% idle while load read 21 (throttled tasks count as load). Raising `MemoryHigh` to 11G and `MemoryMax` to 14G (permanent, `memory.conf` drop-in) finished all 7 clips in about 3 min.
- **2026-10-13 (per Frank): a different process brought naboo to a crawl the same way.** I have no details. Gary, you likely do.
- **2026-10-02:** a runaway `.venv-asr` python blew the same 8G cgroup and D-state-froze the gateway (see memory `gateway-frozen-by-runaway-child`). It was fixed by self-scoping that python at 6G, which is per-tool whack-a-mole.

Pattern: no placement policy, no concurrency cap, and no isolation between "Gary's batch work" and "the gateway Gary is running inside".

## What is idle

| Host | Hardware | Load now | Notes |
|---|---|---|---|
| naboo | 8 cores, 30G RAM, 8G swap (full) | 22 during render | Gateway, workspace, Marissa's gateway + workspace, Chrome, all of Gary's jobs |
| kamino | M1 Max, 10 cores, 64G, 1.8T disk | 6.7 | ffmpeg present (`/opt/homebrew/bin`). Runs LM Studio :1235, mlx :1234, whisper :9000. A BlueBubbles renderer was pinned at 100% CPU when I looked |
| coruscant | M1 Max, 10 cores, 64G, 1.5T free | 2.6 | No ffmpeg installed. I do not know its current role |

Both Macs are reachable over ssh from naboo (BatchMode works, Tailscale). Each has more RAM than naboo and a hardware media engine.

## Proposals, in the order I would do them

1. **Isolate heavy children from the gateway (about 20 min, do first).** Wrap heavy commands in `systemd-run --user --scope -p MemoryMax=6G -p CPUWeight=50 -p IOWeight=50 -- <cmd>`. A big job then lives in its own cgroup, can be OOM-killed alone, and can never throttle the gateway. This is a generic version of the .venv-asr fix. Ship it as one `heavy` helper on PATH so nobody hand-rolls it.
2. **Cap concurrency (about 15 min).** The render script launched 7 ffmpegs on 8 cores with no limit. Use a job-slot limit of cores/2 (for example `xargs -P 4`) in the render pipeline. This alone would have kept load near 8.
3. **`remote-run` helper that places a job on a Mac (about 90 min).** Steps: pick a host, sync inputs, run, pull outputs, verify, clean up. Details that matter:
   - Cache big sources (ep576 `master_trimmed.mp4` is 1 GB) on the Mac keyed by hash, so 7 clips do one transfer, not seven.
   - Parity: keep `libx264 -crf 19` so output matches naboo. `h264_videotoolbox` is faster but is a different encoder, so make it an opt-in flag, not the default.
   - The graphs reference `ass=...:fontsdir=/usr/share/fonts` and absolute naboo paths. These must be rewritten per host, and the fonts must exist on the Mac. Check libass/fontconfig on the Mac before trusting subtitles.
   - `brew install ffmpeg` on coruscant first (about 5 min).
   - Pull results with a checksum and an `ffprobe` duration check before declaring success.
4. **Placement policy (about 45 min).** Cheap probe per host (`uptime` plus free memory over ssh, 2 s timeout). Send the job to the least-loaded healthy Mac. If both are down or slow, fall back to naboo under proposals 1 and 2. Rough routing: ffmpeg renders and batch python go to a Mac; ASR goes to kamino whisper :9000 (already exists); anything that needs the gateway or workspace state stays on naboo.
5. **Admission control on naboo (about 30 min).** Before starting a local heavy job, read `/proc/pressure/cpu` and `/proc/pressure/memory` plus `memory.events` for the gateway cgroup. If pressure is high, queue or redirect the job. Alert (fleet health cron) when `memory.events high` grows between checks, since that was the real smoking gun here and nobody was watching it.
6. **Write the rule down (about 10 min).** One line in AGENTS.md: "Any job expected to exceed 30 s of CPU or 1G of RAM goes through `heavy` or `remote-run`, never raw." Without this the helpers go unused.

Items 1, 2, 6 are safe and local, so do them regardless. Items 3 and 4 are the real fix for "use the idle compute".

## Risks and open questions

- Kamino is not truly idle: LM Studio and mlx models hold RAM, and BlueBubbles was at 100% CPU. A render there could slow chat models. Prefer coruscant for renders, kamino for model work, and have the probe check memory, not just load.
- macOS can sleep or throttle a headless box. Confirm `caffeinate` or `pmset` settings on both.
- Marissa's tenant shares naboo. The `heavy` helper and the placement policy should be tenant-neutral. Do not restart her service to roll this out.
- Large transfers over Tailscale could be slower than the render itself for short clips. Measure the link (`iperf` or one `rsync`) before committing to remote for sub-minute jobs.
- Output provenance: a render done on a Mac must be indistinguishable downstream. Verify a hash or duration match on one clip rendered both ways before switching the pipeline.
- Unknowns for Gary: what was the 10-13 incident, and what is coruscant doing today? Does the render pipeline have one entry point I can change, or several?

## Suggested first week

1. Today: items 1, 2, 6 (about 45 min total).
2. Next: install ffmpeg on coruscant, render one ep576 clip there and diff against the naboo output (about 30 min).
3. Then: build `remote-run` and the placement probe (about 2 h).
4. Last: pressure-based admission and the `memory.events` alert.
