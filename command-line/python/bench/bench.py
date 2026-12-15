"""Offline benchmark runner untuk voice_mentor.py dan floating_voice_mentor.py."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any

BENCH_DIR = Path(__file__).resolve().parent
PYTHON_DIR = BENCH_DIR.parent
CLK_TCK = os.sysconf(os.sysconf_names["SC_CLK_TCK"])


# Lewati ekor startup (import lazy, koneksi) sebelum mengukur CPU steady.
STEADY_SKIP_S = 5.0


def _read_proc_metrics(pid: int) -> dict[str, Any] | None:
    """Baca RSS, HWM, threads, CPU ticks, dan total voluntary_ctxt_switches dari /proc."""
    status_path = Path(f"/proc/{pid}/status")
    stat_path = Path(f"/proc/{pid}/stat")
    task_dir = Path(f"/proc/{pid}/task")
    try:
        status_txt = status_path.read_text(encoding="utf-8", errors="ignore")
        stat_txt = stat_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None

    rss_kb = 0
    hwm_kb = 0
    threads = 1
    for line in status_txt.splitlines():
        if line.startswith("VmRSS:"):
            rss_kb = int(line.split()[1])
        elif line.startswith("VmHWM:"):
            hwm_kb = int(line.split()[1])
        elif line.startswith("Threads:"):
            threads = int(line.split()[1])

    # Sum voluntary_ctxt_switches across all threads in /proc/<pid>/task/*/status
    vol_switches = 0
    try:
        for t in task_dir.iterdir():
            try:
                t_txt = (t / "status").read_text(encoding="utf-8", errors="ignore")
                for line in t_txt.splitlines():
                    if line.startswith("voluntary_ctxt_switches:"):
                        vol_switches += int(line.split()[1])
                        break
            except OSError:
                continue
    except OSError:
        pass

    # Parse utime (14) + stime (15) after closing ')' of comm
    rparen = stat_txt.rfind(")")
    fields = stat_txt[rparen + 2 :].split()
    utime = int(fields[11])
    stime = int(fields[12])

    return {
        "rss_mb": rss_kb / 1024.0,
        "hwm_mb": hwm_kb / 1024.0,
        "threads": threads,
        "cpu_ticks": utime + stime,
        "vol_switches": vol_switches,
    }


def _child_runner(
    target: str,
    scenario: str,
    idle_seconds: float,
    mic_seconds: float,
    result_file: str,
) -> None:
    """Jalankan satu skenario di child process dengan FakeGenAIClient & FakePyAudio."""
    sys.path.insert(0, str(PYTHON_DIR))
    sys.path.insert(0, str(BENCH_DIR))

    import fake_live  # noqa: E402
    from google import genai  # noqa: E402
    import pyaudio  # noqa: E402

    tracker = fake_live.BenchMetricsTracker()
    ready_evt_async: asyncio.Event | None = None
    ready_thread_evt = __import__("threading").Event()

    reply_every = 12 if (target == "cli" and scenario == "S4_conversation") else 0

    def session_factory():
        nonlocal ready_evt_async
        ready_evt_async = asyncio.Event()
        return fake_live.FakeLiveSession(
            tracker=tracker,
            reply_every_n_audio_chunks=reply_every,
            chunks_per_turn=10,
            chunk_interval_s=0.035,
            ready_event=ready_evt_async,
        )

    genai.Client = lambda **_kw: fake_live.FakeGenAIClient(session_factory)
    pyaudio.PyAudio = lambda: fake_live.FakePyAudio(tracker)

    # Ensure no real key is needed and no real audio stderr noise occurs
    os.environ["GEMINI_API_KEY"] = "bench-fake-key"

    t_start_ns = int(os.environ.get("BENCH_T0_NS", str(time.monotonic_ns())))
    startup_ms = 0.0

    if target == "gui":
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PyQt6.QtCore import QTimer  # noqa: E402
        from PyQt6.QtWidgets import QApplication  # noqa: E402
        import floating_voice_mentor as fvm  # noqa: E402

        app = QApplication([])
        bridge = fvm.MentorBridge()
        worker = fvm.LiveSessionWorker(
            model=fvm.DEFAULT_MODEL,
            bridge=bridge,
            half_duplex=False,
            no_noise=True,
        )
        win = fvm.FloatingMentorWindow(worker=worker, bridge=bridge)
        win.show()

        def on_status(status: str):
            nonlocal startup_ms
            if status == "Connected" and not ready_thread_evt.is_set():
                startup_ms = (time.monotonic_ns() - t_start_ns) / 1_000_000.0
                ready_thread_evt.set()
                if scenario == "S1_startup":
                    QTimer.singleShot(20, app.quit)
                elif scenario == "S2_idle":
                    QTimer.singleShot(int(idle_seconds * 1000), app.quit)
                elif scenario == "S3_mic_active":
                    worker.set_mic_enabled(True)
                    QTimer.singleShot(int(mic_seconds * 1000), app.quit)
                elif scenario == "S4_conversation":
                    # Kirim 5 giliran teks berurutan setelah masing-masing selesai
                    sent_turns = {"n": 0}

                    def send_next():
                        if sent_turns["n"] < 5:
                            sent_turns["n"] += 1
                            worker.send_text_message(f"Jelaskan struktur repo giliran {sent_turns['n']}")

                    def check_done():
                        if tracker.turns_completed >= 5:
                            app.quit()
                        elif tracker.turns_completed >= sent_turns["n"] and sent_turns["n"] < 5:
                            send_next()

                    poll = QTimer(app)
                    poll.setInterval(50)
                    poll.timeout.connect(check_done)
                    poll.start()
                    send_next()

        bridge.status_changed.connect(on_status)
        worker.start()
        app.exec()
        worker.stop()
    elif target == "headless":
        import session_core  # noqa: E402

        assert "PyQt6" not in sys.modules, "PyQt6 tidak boleh dimuat di mode headless"
        done_evt = __import__("threading").Event()

        def on_status(status: str):
            nonlocal startup_ms
            if status == "Connected" and not ready_thread_evt.is_set():
                startup_ms = (time.monotonic_ns() - t_start_ns) / 1_000_000.0
                ready_thread_evt.set()

        core = session_core.LiveSessionCore(
            model=session_core.DEFAULT_MODEL,
            callbacks=session_core.SessionCallbacks(on_status=on_status),
            half_duplex=False,
            no_noise=True,
        )
        core.start()
        ready_thread_evt.wait(timeout=10.0)
        try:
            if scenario == "S1_startup":
                pass
            elif scenario == "S2_idle":
                done_evt.wait(timeout=idle_seconds)
            elif scenario == "S3_mic_active":
                core.set_mic_enabled(True)
                done_evt.wait(timeout=mic_seconds)
            elif scenario == "S4_conversation":
                for turn_idx in range(1, 6):
                    core.send_text_message(f"Jelaskan struktur repo giliran {turn_idx}")
                    deadline = time.perf_counter() + 10.0
                    while tracker.turns_completed < turn_idx and time.perf_counter() < deadline:
                        time.sleep(0.02)
        finally:
            core.stop(allow_force_exit=False)
    else:
        import voice_mentor  # noqa: E402

        async def run_cli():
            nonlocal startup_ms
            client = genai.Client(http_options={"api_version": "v1beta"})
            config = voice_mentor.build_config()
            voice_mentor.pya = pyaudio.PyAudio()
            voice_mentor.suppress_audio_noise = True

            async with client.aio.live.connect(model=voice_mentor.MODEL, config=config) as session:
                startup_ms = (time.monotonic_ns() - t_start_ns) / 1_000_000.0
                if scenario == "S1_startup":
                    return

                tasks = [
                    asyncio.create_task(voice_mentor.receive_audio(session)),
                    asyncio.create_task(voice_mentor.play_audio()),
                ]
                if scenario in ("S3_mic_active", "S4_conversation"):
                    tasks.append(asyncio.create_task(voice_mentor.send_realtime(session, half_duplex=False)))
                    tasks.append(asyncio.create_task(voice_mentor.listen_audio()))

                try:
                    if scenario == "S2_idle":
                        await asyncio.sleep(idle_seconds)
                    elif scenario == "S3_mic_active":
                        await asyncio.sleep(mic_seconds)
                    elif scenario == "S4_conversation":
                        deadline = time.perf_counter() + 45.0
                        while tracker.turns_completed < 5 and time.perf_counter() < deadline:
                            await asyncio.sleep(0.05)
                finally:
                    for t in tasks:
                        t.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)

        asyncio.run(run_cli())

    payload = {
        "startup_ms": startup_ms,
        "latencies_ms": tracker.latencies_ms,
        "speaker_underruns": tracker.speaker_underruns,
        "turns_completed": tracker.turns_completed,
        "tool_calls_completed": tracker.tool_calls_completed,
        "audio_chunks_sent": tracker.audio_chunks_sent,
    }
    Path(result_file).write_text(json.dumps(payload), encoding="utf-8")


def run_single(
    target: str,
    scenario: str,
    idle_seconds: float,
    mic_seconds: float,
) -> dict[str, Any]:
    """Jalankan satu putaran skenario dalam subprocess terisolasi dan ukur via /proc."""
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
        result_file = tf.name

    try:
        env = os.environ.copy()
        env["QT_QPA_PLATFORM"] = "offscreen"
        env["BENCH_T0_NS"] = str(time.monotonic_ns())
        t0 = time.perf_counter()
        proc = subprocess.Popen(
            [
                sys.executable,
                str(Path(__file__).resolve()),
                "--child",
                "--target",
                target,
                "--scenario",
                scenario,
                "--idle-seconds",
                str(idle_seconds),
                "--mic-seconds",
                str(mic_seconds),
                "--result-file",
                result_file,
            ],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        rss_init: float | None = None
        rss_peak = 0.0
        rss_end = 0.0
        threads_max = 1
        cpu_samples: list[float] = []
        max_vol_switches = 0

        prev = None
        prev_t = t0
        first = None
        steady_start = None
        steady_t0 = 0.0

        while proc.poll() is None:
            m = _read_proc_metrics(proc.pid)
            now = time.perf_counter()
            if m is not None:
                if rss_init is None:
                    rss_init = m["rss_mb"]
                    first = m
                if steady_start is None and (now - t0) >= STEADY_SKIP_S:
                    steady_start = m
                    steady_t0 = now
                rss_peak = max(rss_peak, m["rss_mb"], m["hwm_mb"])
                rss_end = m["rss_mb"]
                threads_max = max(threads_max, m["threads"])
                max_vol_switches = max(max_vol_switches, m["vol_switches"])
                if prev is not None and (now - prev_t) >= 0.2:
                    dt = now - prev_t
                    dcpu = (m["cpu_ticks"] - prev["cpu_ticks"]) / float(CLK_TCK)
                    cpu_samples.append((dcpu / dt) * 100.0)
                    prev = m
                    prev_t = now
                elif prev is None:
                    prev = m
                    prev_t = now
            time.sleep(0.05)

        rc = proc.wait()
        total_wall = max(0.001, time.perf_counter() - t0)
        if rc != 0:
            raise RuntimeError(f"Child gagal ({target}/{scenario}) rc={rc}")

        child_data = json.loads(Path(result_file).read_text(encoding="utf-8"))
        # Average CPU & wakeups across whole run
        if first is not None and prev is not None:
            total_cpu_s = (prev["cpu_ticks"] - first["cpu_ticks"]) / float(CLK_TCK)
            cpu_avg = (total_cpu_s / total_wall) * 100.0
            wakeups_per_sec = max(0.0, (max_vol_switches - first["vol_switches"]) / total_wall)
        else:
            cpu_avg = 0.0
            wakeups_per_sec = 0.0

        # Steady-state CPU & wakeups (after 1.0s startup warmup)
        if steady_start is not None and prev is not None and (prev_t - steady_t0) >= 0.5:
            steady_dt = prev_t - steady_t0
            steady_cpu_s = max(0.0, (prev["cpu_ticks"] - steady_start["cpu_ticks"]) / float(CLK_TCK))
            cpu_steady = (steady_cpu_s / steady_dt) * 100.0
            wakeups_steady = max(0.0, (max_vol_switches - steady_start["vol_switches"]) / steady_dt)
        else:
            cpu_steady = cpu_avg
            wakeups_steady = wakeups_per_sec

        cpu_peak = max(cpu_samples) if cpu_samples else cpu_avg
        latencies = child_data.get("latencies_ms") or []
        latency_med = statistics.median(latencies) if latencies else 0.0

        return {
            "rss_init_mb": round(rss_init or 0.0, 2),
            "rss_peak_mb": round(rss_peak, 2),
            "rss_end_mb": round(rss_end, 2),
            "cpu_avg_pct": round(cpu_avg, 2),
            "cpu_steady_pct": round(cpu_steady, 2),
            "cpu_peak_pct": round(cpu_peak, 2),
            "threads": threads_max,
            "wakeups_per_sec": round(wakeups_per_sec, 1),
            "wakeups_steady_per_sec": round(wakeups_steady, 1),
            "startup_ms": round(child_data.get("startup_ms", 0.0), 1),
            "latency_ms": round(latency_med, 1),
            "underruns": int(child_data.get("speaker_underruns", 0)),
        }
    finally:
        try:
            os.unlink(result_file)
        except OSError:
            pass


def measure_importtime(module_name: str, top_n: int = 15) -> list[dict[str, Any]]:
    """Ukur 15 import terberat menggunakan python -X importtime."""
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONPATH"] = str(PYTHON_DIR)
    proc = subprocess.run(
        [sys.executable, "-X", "importtime", "-c", f"import {module_name}"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    entries = []
    for line in proc.stderr.splitlines():
        if not line.startswith("import time:"):
            continue
        # Format: import time: self [us] | cumulative | imported package
        parts = line.replace("import time:", "").split("|")
        if len(parts) != 3:
            continue
        try:
            self_us = int(parts[0].strip())
            cum_us = int(parts[1].strip())
            pkg = parts[2].strip()
        except ValueError:
            continue
        entries.append({"package": pkg, "self_ms": round(self_us / 1000.0, 2), "cum_ms": round(cum_us / 1000.0, 2)})

    # Top-level / heaviest by cumulative time (excluding nested indentation duplicates by taking max per name)
    by_pkg: dict[str, dict[str, Any]] = {}
    for e in entries:
        name = e["package"].lstrip()
        if name not in by_pkg or e["cum_ms"] > by_pkg[name]["cum_ms"]:
            by_pkg[name] = {**e, "package": name}

    ranked = sorted(by_pkg.values(), key=lambda x: x["cum_ms"], reverse=True)
    return ranked[:top_n]


def summarize_runs(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Hitung median dan rentang (min-max) untuk setiap metrik."""
    keys = list(runs[0].keys())
    summary = {}
    for k in keys:
        vals = [r[k] for r in runs]
        summary[k] = {
            "median": round(float(statistics.median(vals)), 2),
            "min": round(float(min(vals)), 2),
            "max": round(float(max(vals)), 2),
        }
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark offline voice-mentor")
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--target", choices=["gui", "cli", "headless", "both"], default="both")
    parser.add_argument("--scenario", default="all")
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--idle-seconds", type=float, default=60.0)
    parser.add_argument("--mic-seconds", type=float, default=60.0)
    parser.add_argument("--result-file", default="")
    parser.add_argument("--json-out", default="")
    parser.add_argument("--budget", default="", help="Path ke budget.json untuk validasi batas")
    parser.add_argument("--quick", action="store_true", help="Mode ringkas: 1 putaran, 12s idle, 5s mic")
    args = parser.parse_args()

    if args.child:
        _child_runner(
            target=args.target,
            scenario=args.scenario,
            idle_seconds=args.idle_seconds,
            mic_seconds=args.mic_seconds,
            result_file=args.result_file,
        )
        return

    if args.quick:
        args.runs = 1
        args.idle_seconds = 12.0
        args.mic_seconds = 5.0

    targets = ["gui", "cli"] if args.target == "both" else [args.target]
    scenarios = (
        ["S1_startup", "S2_idle", "S3_mic_active", "S4_conversation"]
        if args.scenario == "all"
        else [args.scenario]
    )

    report: dict[str, Any] = {
        "machine": {
            "python": sys.version.split()[0],
            "cores": os.cpu_count(),
        },
        "config": {
            "runs": args.runs,
            "idle_seconds": args.idle_seconds,
            "mic_seconds": args.mic_seconds,
        },
        "importtime": {},
        "results": {},
    }

    for tgt in targets:
        mod = {
            "gui": "floating_voice_mentor",
            "cli": "voice_mentor",
            "headless": "session_core",
        }[tgt]
        report["importtime"][tgt] = measure_importtime(mod, top_n=15)
        report["results"][tgt] = {}
        for sc in scenarios:
            print(f"[BENCH] {tgt} / {sc} ({args.runs} runs)...", file=sys.stderr, flush=True)
            runs = [
                run_single(tgt, sc, args.idle_seconds, args.mic_seconds)
                for _ in range(args.runs)
            ]
            report["results"][tgt][sc] = {
                "runs": runs,
                "summary": summarize_runs(runs),
            }

    if args.json_out:
        Path(args.json_out).write_text(json.dumps(report, indent=2), encoding="utf-8")

    # Cetak tabel ringkas + JSON
    print("\n=== SUMMARY (median [min..max]) ===")
    for tgt, sc_map in report["results"].items():
        print(f"\nTarget: {tgt}")
        header = f"{'Scenario':<16} {'RSS Peak(MB)':<18} {'CPU Avg(%)':<16} {'Wakeup/s':<16} {'Startup/Lat(ms)':<18} {'Underrun'}"
        print(header)
        print("-" * len(header))
        for sc, data in sc_map.items():
            s = data["summary"]
            lat_key = "startup_ms" if sc == "S1_startup" else "latency_ms"
            print(
                f"{sc:<16} "
                f"{s['rss_peak_mb']['median']} [{s['rss_peak_mb']['min']}..{s['rss_peak_mb']['max']}]".ljust(18) + " "
                f"{s['cpu_avg_pct']['median']} [{s['cpu_avg_pct']['min']}..{s['cpu_avg_pct']['max']}]".ljust(16) + " "
                f"{s['wakeups_per_sec']['median']} [{s['wakeups_per_sec']['min']}..{s['wakeups_per_sec']['max']}]".ljust(16) + " "
                f"{s[lat_key]['median']} [{s[lat_key]['min']}..{s[lat_key]['max']}]".ljust(18) + " "
                f"{s['underruns']['median']}"
            )

    print("\n=== JSON ===")
    print(json.dumps(report, indent=2))

    if args.budget:
        budget = json.loads(Path(args.budget).read_text(encoding="utf-8"))
        tgt = budget.get("target", "headless")
        sc_map = report["results"].get(tgt, {})
        failures: list[str] = []

        max_rss = float(budget.get("max_rss_peak_mb", 70.0))
        for sc, data in sc_map.items():
            rss = data["summary"]["rss_peak_mb"]["median"]
            if rss > max_rss:
                failures.append(f"{tgt}/{sc} rss_peak_mb={rss} > budget {max_rss}")

        if "S2_idle" in sc_map:
            s2 = sc_map["S2_idle"]["summary"]
            cpu_key = "cpu_avg_pct" if args.idle_seconds >= 60.0 else "cpu_steady_pct"
            wk_key = "wakeups_per_sec" if args.idle_seconds >= 60.0 else "wakeups_steady_per_sec"
            max_cpu = float(budget.get("max_s2_idle_cpu_pct", 1.0))
            max_wk = float(budget.get("max_s2_idle_wakeups_per_sec", 2.0))
            if s2[cpu_key]["median"] > max_cpu:
                failures.append(f"{tgt}/S2_idle {cpu_key}={s2[cpu_key]['median']} > budget {max_cpu}")
            if s2[wk_key]["median"] > max_wk:
                failures.append(f"{tgt}/S2_idle {wk_key}={s2[wk_key]['median']} > budget {max_wk}")

        if failures:
            print("\n[BUDGET FAILED]", file=sys.stderr)
            for f in failures:
                print(" -", f, file=sys.stderr)
            sys.exit(1)
        print("\n[BUDGET OK]")


if __name__ == "__main__":
    main()
