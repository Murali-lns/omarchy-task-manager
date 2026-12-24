#!/usr/bin/python3
"""Unit tests for the Task Manager collector. No live process is killed except
a sleep child this file starts itself, and only by that exact PID."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "bin"))
import taskman  # noqa: E402


def stat_line(pid, comm, state, ppid, flags, utime, stime, starttime):
    # Fields after comm: state ppid pgrp session tty tpgid flags minflt cminflt
    # majflt cmajflt utime stime cutime cstime priority nice num_threads
    # itrealvalue starttime
    rest = [
        state, ppid, pid, pid, 0, -1, flags,
        0, 0, 0, 0,
        utime, stime, 0, 0,
        20, 0, 1, 0, starttime,
    ]
    return f"{pid} ({comm}) " + " ".join(str(part) for part in rest) + "\n"


class ParserTests(unittest.TestCase):
    def test_pid_stat_keeps_spaces_inside_comm(self):
        parsed = taskman.parse_pid_stat("42 (my app) S 1 1 1 0 -1 0 0 0 0 0 5 7 0 0 20 0 1 0 99\n")
        self.assertEqual(parsed["comm"], "my app")
        self.assertEqual(parsed["pid"], 42)
        self.assertEqual(parsed["ppid"], 1)
        self.assertEqual(parsed["utime"], 5)
        self.assertEqual(parsed["stime"], 7)
        self.assertEqual(parsed["starttime"], 99)

    def test_host_cpu_percent_uses_idle_delta(self):
        self.assertIsNone(taskman.host_cpu_percent(None, None, 100, 50))
        self.assertEqual(taskman.host_cpu_percent(100, 80, 200, 100), 80.0)
        self.assertEqual(taskman.host_cpu_percent(100, 40, 100, 40), None)

    def test_process_cpu_is_share_of_total_not_one_core(self):
        self.assertEqual(taskman.process_cpu_percent(10, 20, 100), 10.0)
        self.assertIsNone(taskman.process_cpu_percent(None, 20, 100))
        self.assertIsNone(taskman.process_cpu_percent(30, 20, 100))

    def test_meminfo_treats_available_as_free(self):
        text = "MemTotal: 1000 kB\nMemAvailable: 250 kB\nSwapTotal: 100 kB\nSwapFree: 40 kB\n"
        parsed = taskman.parse_meminfo(text)
        self.assertEqual(parsed["memTotal"], 1000 * 1024)
        self.assertEqual(parsed["memUsed"], 750 * 1024)
        self.assertEqual(parsed["memPercent"], 75.0)
        self.assertEqual(parsed["swapUsed"], 60 * 1024)

    def test_net_dev_skips_loopback(self):
        text = "lo: 9 0 0 0 0 0 0 0 8 0 0 0 0 0 0 0\neth0: 100 0 0 0 0 0 0 0 40 0 0 0 0 0 0 0\n"
        self.assertEqual(taskman.parse_net_dev(text), (100, 40))

    def test_diskstats_skips_partitions_and_loop(self):
        text = "\n".join([
            "7 0 loop0 1 0 10 0 1 0 10 0 0 0 0 0 0 0 0",
            "8 0 sda 1 0 100 0 1 0 50 0 0 0 0 0 0 0 0",
            "8 1 sda1 1 0 80 0 1 0 20 0 0 0 0 0 0 0 0",
            "259 0 nvme0n1 1 0 4 0 1 0 2 0 0 0 0 0 0 0 0",
            "259 1 nvme0n1p1 1 0 4 0 1 0 2 0 0 0 0 0 0 0 0",
        ])
        self.assertEqual(taskman.parse_diskstats(text), ((100 + 4) * 512, (50 + 2) * 512))

    def test_user_hidden_overrides_system_autostart(self):
        system = [taskman.parse_desktop(
            "[Desktop Entry]\nName=Printer\nExec=print-applet\n",
            "system",
            "print-applet.desktop",
        )]
        user = [taskman.parse_desktop("[Desktop Entry]\nHidden=true\n", "user", "print-applet.desktop")]
        merged = taskman.merge_autostart(system, user)
        self.assertEqual(merged, [{
            "name": "Printer",
            "exec": "print-applet",
            "enabled": False,
            "source": "user",
            "file": "print-applet.desktop",
            "icon": "",
        }])

    def test_autostart_icon_is_a_theme_name_and_never_a_path(self):
        def icon(value):
            return taskman.parse_desktop(f"[Desktop Entry]\nName=A\nIcon={value}\n", "user", "a.desktop")["icon"]
        self.assertEqual(icon("org.telegram.desktop"), "org.telegram.desktop")
        for hostile in ("/etc/passwd", "file:///tmp/x.png", "https://example.com/x.png", "../x", "a" * 200):
            with self.subTest(icon=hostile):
                self.assertEqual(icon(hostile), "")

    def test_protection_refuses_init_kernel_other_user_and_session(self):
        self.assertIn("init", taskman.protection_reason(1, "systemd", "S", 0, 0, 1000))
        self.assertIn("Kernel", taskman.protection_reason(9, "kthread", "S", taskman.PF_KTHREAD, 0, 1000))
        self.assertIn("Session-critical", taskman.protection_reason(20, "quickshell", "S", 0, 1000, 1000))
        self.assertIn("another user", taskman.protection_reason(30, "firefox", "S", 0, 0, 1000))
        self.assertEqual(taskman.protection_reason(30, "firefox", "S", 0, 1000, 1000), "")


class EndTests(unittest.TestCase):
    def live(self, **overrides):
        row = {"comm": "sleep", "state": "S", "flags": 0, "uid": 1000, "starttime": 50}
        row.update(overrides)
        return row

    def test_end_refuses_bad_pid_signal_and_recycled_starttime(self):
        calls = []
        for pid in (0, 1, -5, True):
            result = taskman.perform_end(pid, 50, "TERM", self.live(), 1000, calls.append)
            self.assertFalse(result["ok"])
        recycled = taskman.perform_end(42, 50, "TERM", self.live(starttime=51), 1000, calls.append)
        self.assertIn("reused", recycled["error"])
        missing = taskman.perform_end(42, 50, "TERM", None, 1000, calls.append)
        self.assertIn("already gone", missing["error"])
        bad_signal = taskman.perform_end(42, 50, "HUP", self.live(), 1000, calls.append)
        self.assertFalse(bad_signal["ok"])
        self.assertEqual(calls, [])

    def test_end_signals_only_the_matching_pid(self):
        calls = []

        def killer(pid, sig):
            calls.append((pid, sig))

        result = taskman.perform_end(42, 50, "KILL", self.live(), 1000, killer)
        self.assertTrue(result["ok"])
        self.assertEqual(calls, [(42, signal.SIGKILL)])

    def test_cli_refuses_pid_one_without_signaling(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "1").mkdir()
            (root / "1" / "stat").write_text(stat_line(1, "systemd", "S", 0, 0, 1, 1, 1))
            (root / "1" / "status").write_text("Uid:\t0\t0\t0\t0\nVmRSS:\t1 kB\n")
            completed = subprocess.run(
                [sys.executable, str(Path(__file__).resolve().parent / "bin" / "taskman.py"),
                 "end", "--pid", "1", "--starttime", "1", "--signal", "KILL", "--proc-root", str(root)],
                check=False,
                capture_output=True,
                text=True,
            )
        payload = json.loads(completed.stdout)
        self.assertFalse(payload["ok"])
        self.assertIn("greater than 1", payload["error"])
        self.assertNotEqual(completed.returncode, 0)

    def test_perform_end_batch_signals_multiple_matching_pids(self):
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for pid, start in [(10, 50), (20, 60)]:
                (root / str(pid)).mkdir()
                (root / str(pid) / "stat").write_text(stat_line(pid, "sleep", "S", 1, 0, 1, 1, start))
                (root / str(pid) / "status").write_text("Uid:\t1000\t1000\t1000\t1000\nVmRSS:\t100 kB\n")
            targets = [{"pid": 10, "starttime": 50}, {"pid": 20, "starttime": 60}]
            result = taskman.perform_end_batch(targets, "TERM", root, 1000, lambda pid, sig: calls.append((pid, sig)))
        self.assertTrue(result["ok"])
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["ended"], [10, 20])
        self.assertEqual(calls, [(10, signal.SIGTERM), (20, signal.SIGTERM)])

    def test_production_end_does_not_signal_by_pid(self):
        source = (Path(__file__).resolve().parent / "bin" / "taskman.py").read_text(encoding="utf-8")
        self.assertNotIn("os.kill", source)
        self.assertIn("pidfd_open", source)
        self.assertIn("pidfd_send_signal", source)
        self.assertNotIn('["hyprctl"', source)
        self.assertIn('HYPRCTL = "/usr/bin/hyprctl"', source)


class SnapshotTests(unittest.TestCase):
    def write_tree(self, root: Path, user, idle=1000, net_rx=1000):
        (root / "stat").write_text(
            f"cpu  {user} 0 0 {idle} 0 0 0 0 0 0\n"
            f"cpu0 {user} 0 0 {idle} 0 0 0 0 0 0\n"
        )
        (root / "meminfo").write_text("MemTotal: 1000 kB\nMemAvailable: 400 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n")
        (root / "uptime").write_text("120.0 0\n")
        (root / "loadavg").write_text("0.10 0.20 0.30 1/2 1\n")
        (root / "net").mkdir(exist_ok=True)
        (root / "net" / "dev").write_text(f"lo: 1 0 0 0 0 0 0 0 1 0 0 0 0 0 0 0\neth0: {net_rx} 0 0 0 0 0 0 0 500 0 0 0 0 0 0 0\n")
        (root / "diskstats").write_text("8 0 sda 1 0 10 0 1 0 4 0 0 0 0 0 0 0 0\n")
        proc = root / "77"
        proc.mkdir(exist_ok=True)
        (proc / "stat").write_text(stat_line(77, "sleep", "S", 1, 0, user, 0, 10))
        (proc / "status").write_text("Uid:\t1000\t1000\t1000\t1000\nVmRSS:\t12 kB\n")
        (proc / "cmdline").write_bytes(b"/usr/bin/sleep\x0030\x00")

    def test_second_detail_sample_reports_cpu_and_app_kind(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "proc"
            root.mkdir()
            state = Path(tmp) / "sample.json"
            self.write_tree(root, 10)

            def sleeper(_seconds):
                self.write_tree(root, 30)

            first = taskman.collect_snapshot(root, state, True, {77: "sleep"}, [], 1000, 1.0, sleeper)
            self.assertTrue(first["ok"])
            self.assertEqual(first["host"]["cpuPercent"], 100.0)
            self.assertEqual(len(first["processes"]), 1)
            row = first["processes"][0]
            self.assertEqual(row["name"], "sleep")
            self.assertEqual(row["kind"], "app")
            self.assertEqual(row["windowTitle"], "sleep")
            self.assertEqual(row["cpu"], 100.0)
            self.assertFalse(row["protected"])
            self.assertEqual(row["memBytes"], 12 * 1024)
            saved = json.loads(state.read_text())
            self.assertEqual(saved["detail"], True)
            self.assertNotIn("cmdline", json.dumps(saved))

    def test_summary_omits_process_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "proc"
            root.mkdir()
            state = Path(tmp) / "sample.json"
            self.write_tree(root, 10)
            taskman.collect_snapshot(root, state, False, {}, [], 1000, 1.0, lambda _s: None)
            self.write_tree(root, 20, idle=1010)
            second = taskman.collect_snapshot(root, state, False, {}, [{"name": "hidden"}], 1000, 3.0, lambda _s: None)
        self.assertEqual(second["processes"], [])
        self.assertEqual(second["startup"], [])
        self.assertEqual(second["host"]["cpuPercent"], 50.0)
        self.assertEqual(second["host"]["memPercent"], 60.0)
        self.assertEqual(second["host"]["netRxBps"], 0.0)
        self.assertEqual(second["host"]["gpus"], [])


class GpuTests(unittest.TestCase):
    def test_nvidia_query_converts_mib_and_ignores_missing_util(self):
        text = "0, NVIDIA GeForce GTX 1650, 0, 511, 4096, 66\n1, Broken, N/A, N/A, N/A, N/A\n"
        rows = taskman.parse_nvidia_query(text)
        self.assertEqual(rows[0]["name"], "NVIDIA GeForce GTX 1650")
        self.assertEqual(rows[0]["busyPercent"], 0.0)
        self.assertEqual(rows[0]["memUsed"], 511 * 1024 * 1024)
        self.assertEqual(rows[0]["memTotal"], 4096 * 1024 * 1024)
        self.assertEqual(rows[0]["tempC"], 66)
        self.assertIsNone(rows[1]["busyPercent"])
        self.assertIsNone(rows[1]["memUsed"])

    def test_hybrid_cards_prefer_sysfs_for_amd_and_smi_for_nvidia(self):
        cards = [
            {
                "vendor": "0x10de", "device": "0x1f9d", "driver": "nvidia", "boot": False,
                "busy": None, "memUsed": None, "memTotal": None, "tempC": None,
            },
            {
                "vendor": "0x1002", "device": "0x164c", "driver": "amdgpu", "boot": True,
                "busy": 14, "memUsed": 1000, "memTotal": 4000, "tempC": 75,
            },
        ]
        names = {("1002", "164c"): "Lucienne"}
        nvidia = taskman.parse_nvidia_query("0, NVIDIA GeForce GTX 1650, 3, 512, 4096, 70\n")
        rows = taskman.assemble_gpus(cards, nvidia, names)
        self.assertEqual([row["shortName"] for row in rows], ["AMD", "NVIDIA"])
        self.assertEqual(rows[0]["name"], "AMD Lucienne")
        self.assertEqual(rows[0]["busyPercent"], 14.0)
        self.assertEqual(rows[0]["memPercent"], 25.0)
        self.assertEqual(rows[0]["tempC"], 75)
        self.assertEqual(rows[1]["busyPercent"], 3.0)
        self.assertNotIn("_boot", rows[0])

    def test_smi_failure_still_reports_the_other_gpu(self):
        cards = [{
            "vendor": "0x1002", "device": "0x164c", "driver": "amdgpu", "boot": True,
            "busy": 8, "memUsed": 10, "memTotal": 20, "tempC": None,
        }]
        rows = taskman.assemble_gpus(cards, [], {})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "AMD GPU")
        self.assertIsNone(rows[0]["tempC"])

    def test_sysfs_ignores_connectors_and_reads_busy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            connector = root / "card2-eDP-1" / "device"
            connector.mkdir(parents=True)
            (connector / "vendor").write_text("0x1002\n")
            (connector / "gpu_busy_percent").write_text("99\n")
            device = root / "card2" / "device"
            device.mkdir(parents=True)
            (device / "vendor").write_text("0x1002\n")
            (device / "device").write_text("0x164c\n")
            (device / "boot_vga").write_text("1\n")
            (device / "gpu_busy_percent").write_text("14\n")
            (device / "mem_info_vram_used").write_text("1000\n")
            (device / "mem_info_vram_total").write_text("4000\n")
            hwmon = device / "hwmon" / "hwmon0"
            hwmon.mkdir(parents=True)
            (hwmon / "temp1_input").write_text("75000\n")
            os.symlink("amdgpu", device / "driver")
            nvidia = root / "card1" / "device"
            nvidia.mkdir(parents=True)
            (nvidia / "vendor").write_text("0x10de\n")
            (nvidia / "device").write_text("0x1f9d\n")
            os.symlink("nvidia", nvidia / "driver")
            ids = root / "pci.ids"
            ids.write_text("1002  AMD\n\t164c  Lucienne\n")
            calls = []

            def runner():
                calls.append("smi")
                return "0, NVIDIA GeForce GTX 1650, 1, 256, 4096, 60\n"

            rows = taskman.read_live_gpus(root, runner, ids)
        self.assertEqual(calls, ["smi"])
        self.assertEqual([row["name"] for row in rows], ["AMD Lucienne", "NVIDIA GeForce GTX 1650"])
        self.assertEqual(rows[0]["tempC"], 75)
        self.assertEqual(rows[0]["busyPercent"], 14.0)

    def test_snapshot_keeps_gpu_out_of_the_delta_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "proc"
            root.mkdir()
            state = Path(tmp) / "sample.json"
            (root / "stat").write_text("cpu  1 0 0 1 0 0 0 0 0 0\n")
            (root / "meminfo").write_text("MemTotal: 1000 kB\nMemAvailable: 500 kB\n")
            (root / "uptime").write_text("1.0 0\n")
            (root / "loadavg").write_text("0 0 0 1/1 1\n")
            (root / "net").mkdir()
            (root / "net" / "dev").write_text("")
            (root / "diskstats").write_text("")
            gpus = [{"name": "AMD Lucienne", "vendor": "amd", "shortName": "AMD", "busyPercent": 9, "memUsed": 10, "memTotal": 40, "tempC": 40}]
            payload = taskman.collect_snapshot(root, state, False, {}, [], 1000, 1.0, lambda _s: None, gpus)
            saved = state.read_text()
        self.assertEqual(payload["host"]["gpus"][0]["busyPercent"], 9.0)
        self.assertNotIn("Lucienne", saved)


class ProcessGpuTests(unittest.TestCase):
    def test_fdinfo_merges_the_same_client_and_keeps_engine_time(self):
        card = taskman.parse_fdinfo_gpu(
            "drm-driver:\tamdgpu\n"
            "drm-client-id:\t11\n"
            "drm-pdev:\t0000:05:00.0\n"
            "drm-engine-gfx:\t1000000000 ns\n"
            "drm-engine-compute:\t0 ns\n"
            "drm-resident-vram:\t12 KiB\n"
        )
        render = taskman.parse_fdinfo_gpu(
            "drm-driver:\tamdgpu\n"
            "drm-client-id:\t11\n"
            "drm-pdev:\t0000:05:00.0\n"
            "drm-resident-vram:\t4 MiB\n"
        )
        other = taskman.parse_fdinfo_gpu(
            "drm-driver:\tamdgpu\n"
            "drm-client-id:\t22\n"
            "drm-pdev:\t0000:05:00.0\n"
            "drm-resident-vram:\t1 MiB\n"
        )
        merged = taskman.accumulate_fdinfo([card, render, other])
        self.assertEqual(merged["engines"], 1000000000)
        self.assertEqual(merged["vram"], 4 * 1024 * 1024 + 1024 * 1024)
        self.assertEqual(merged["drivers"], ["amdgpu"])
        self.assertEqual(taskman.gpu_engine_percent(1000000000, 1500000000, 1.0), 50.0)
        self.assertIsNone(taskman.gpu_engine_percent(1500000000, 1000000000, 1.0))

    def test_pmon_keeps_memory_when_utilization_is_blank(self):
        text = (
            "# gpu pid type sm mem enc dec jpg ofa fb ccpm command\n"
            "0 1066 C - - - - - - 508 0 python\n"
        )
        parsed = taskman.parse_nvidia_pmon(text)
        self.assertEqual(parsed[1066]["sm"], None)
        self.assertEqual(parsed[1066]["mem"], 508 * 1024 * 1024)
        fields = taskman.process_gpu_fields(
            {"stat": {"pid": 1066, "starttime": 9}, "gpuNs": None, "gpuVram": 0, "gpuDrivers": []},
            {},
            1.0,
            parsed,
        )
        self.assertFalse(fields["gpuKnown"])
        self.assertEqual(fields["gpuMemBytes"], 508 * 1024 * 1024)
        self.assertIn("NVIDIA", fields["gpuNote"])
        self.assertIn("508 MB", fields["gpuNote"])

    def test_card_fdinfo_becomes_a_process_percent(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp) / "77"
            (proc / "fd").mkdir(parents=True)
            (proc / "fdinfo").mkdir()
            os.symlink("/dev/dri/card0", proc / "fd" / "3")
            (proc / "fdinfo" / "3").write_text(
                "drm-driver:\tamdgpu\n"
                "drm-client-id:\t11\n"
                "drm-pdev:\t0000:05:00.0\n"
                "drm-engine-gfx:\t1000000000 ns\n"
                "drm-resident-vram:\t12 KiB\n"
            )
            first = taskman.read_process_gpu(proc)
            (proc / "fdinfo" / "3").write_text(
                "drm-driver:\tamdgpu\n"
                "drm-client-id:\t11\n"
                "drm-pdev:\t0000:05:00.0\n"
                "drm-engine-gfx:\t1500000000 ns\n"
                "drm-resident-vram:\t12 KiB\n"
            )
            second = taskman.read_process_gpu(proc)
        self.assertEqual(first["engines"], 1000000000)
        fields = taskman.process_gpu_fields(
            {"stat": {"pid": 77, "starttime": 10}, "gpuNs": second["engines"], "gpuVram": second["vram"], "gpuDrivers": second["drivers"]},
            {"start": 10, "gpuNs": first["engines"]},
            1.0,
            {},
        )
        self.assertEqual(fields["gpu"], 50.0)
        self.assertTrue(fields["gpuKnown"])
        self.assertEqual(fields["gpuNote"], "AMD 12 KB")


class LiveChildTests(unittest.TestCase):
    def test_end_stops_only_a_child_this_test_started(self):
        child = subprocess.Popen(["sleep", "30"])
        try:
            stat = Path(f"/proc/{child.pid}/stat").read_text()
            parsed = taskman.parse_pid_stat(stat)
            self.assertIsNotNone(parsed)
            completed = subprocess.run(
                [sys.executable, str(Path(__file__).resolve().parent / "bin" / "taskman.py"),
                 "end", "--pid", str(child.pid), "--starttime", str(parsed["starttime"]), "--signal", "TERM"],
                check=False,
                capture_output=True,
                text=True,
            )
            payload = json.loads(completed.stdout)
            self.assertTrue(payload["ok"], payload)
            self.assertEqual(payload["pid"], child.pid)
            child.wait(timeout=3)
            self.assertNotEqual(child.returncode, None)
        finally:
            if child.poll() is None:
                os.kill(child.pid, signal.SIGKILL)
                child.wait(timeout=3)

    def test_wrong_starttime_leaves_the_child_running(self):
        child = subprocess.Popen(["sleep", "30"])
        try:
            stat = Path(f"/proc/{child.pid}/stat").read_text()
            parsed = taskman.parse_pid_stat(stat)
            self.assertIsNotNone(parsed)
            completed = subprocess.run(
                [sys.executable, str(Path(__file__).resolve().parent / "bin" / "taskman.py"),
                 "end", "--pid", str(child.pid), "--starttime", str(parsed["starttime"] + 1), "--signal", "KILL"],
                check=False,
                capture_output=True,
                text=True,
            )
            payload = json.loads(completed.stdout)
            self.assertFalse(payload["ok"], payload)
            self.assertIn("reused", payload["error"])
            self.assertIsNone(child.poll())
            with self.assertRaises(taskman.IdentityChanged):
                taskman.signal_pinned(child.pid, parsed["starttime"] + 1, signal.SIGKILL, Path("/proc"))
            self.assertIsNone(child.poll())
        finally:
            if child.poll() is None:
                os.kill(child.pid, signal.SIGKILL)
                child.wait(timeout=3)

    def test_end_targets_stops_multiple_children(self):
        child1 = subprocess.Popen(["sleep", "30"])
        child2 = subprocess.Popen(["sleep", "30"])
        try:
            stat1 = Path(f"/proc/{child1.pid}/stat").read_text()
            parsed1 = taskman.parse_pid_stat(stat1)
            stat2 = Path(f"/proc/{child2.pid}/stat").read_text()
            parsed2 = taskman.parse_pid_stat(stat2)
            self.assertIsNotNone(parsed1)
            self.assertIsNotNone(parsed2)
            targets = json.dumps([
                {"pid": child1.pid, "starttime": parsed1["starttime"]},
                {"pid": child2.pid, "starttime": parsed2["starttime"]}
            ])
            completed = subprocess.run(
                [sys.executable, str(Path(__file__).resolve().parent / "bin" / "taskman.py"),
                 "end", "--targets", targets, "--signal", "TERM"],
                check=False,
                capture_output=True,
                text=True,
            )
            payload = json.loads(completed.stdout)
            self.assertTrue(payload["ok"], payload)
            self.assertEqual(payload["count"], 2)
            self.assertEqual(sorted(payload["ended"]), sorted([child1.pid, child2.pid]))
            child1.wait(timeout=3)
            child2.wait(timeout=3)
            self.assertNotEqual(child1.returncode, None)
            self.assertNotEqual(child2.returncode, None)
        finally:
            for c in (child1, child2):
                if c.poll() is None:
                    os.kill(c.pid, signal.SIGKILL)
                    c.wait(timeout=3)


class UntrustedTextTests(unittest.TestCase):
    """Window titles, names, and command lines come from other programs."""

    HOSTILE_TITLE = "Docs\u202e\x07<img src=x onerror=alert(1)>\nsecond line"

    def test_window_titles_become_one_plain_line(self):
        titles = taskman.window_titles([{"pid": 42, "title": self.HOSTILE_TITLE}])
        self.assertEqual(titles[42], "Docs <img src=x onerror=alert(1)> second line")

    def test_window_title_falls_back_to_class_and_is_capped(self):
        titles = taskman.window_titles([
            {"pid": 7, "class": "kitty"},
            {"pid": 8, "title": "x" * 500},
        ])
        self.assertEqual(titles[7], "kitty")
        self.assertEqual(len(titles[8]), 160)

    def test_window_classes_come_from_valid_clients_only(self):
        clients = [{"pid": 7, "class": "kitty", "title": "shell"}, {"pid": 8, "title": "x"},
                   {"pid": 9, "class": "k" * 500}, {"pid": 1, "class": "init"}, "not a client"]
        classes = taskman.window_classes(clients)
        self.assertEqual((classes[7], classes[8], len(classes[9])), ("kitty", "", 120))
        self.assertNotIn(1, classes)
        self.assertEqual(taskman.read_windows(lambda: "not json"), ({}, {}))
        self.assertEqual(taskman.read_windows(lambda: '[{"pid": 7, "class": "kitty"}]'), ({7: "kitty"}, {7: "kitty"}))

    def test_window_titles_skip_invalid_entries(self):
        titles = taskman.window_titles([
            {"pid": 1, "title": "init"},
            {"pid": True, "title": "bool"},
            "not a client",
        ])
        self.assertEqual(titles, {})

    def test_display_name_cleans_a_hostile_comm(self):
        self.assertEqual(taskman.display_name("evil\u202e\x07name", ""), "evil name")
        self.assertEqual(taskman.display_name("", "/usr/bin/\u200bapp"), "app")

    def test_cmdline_is_single_line_and_capped(self):
        raw = b"app\0--title\0" + b"a" * 400
        cleaned = taskman.decode_cmdline(raw)
        self.assertNotIn("\0", cleaned)
        self.assertLessEqual(len(cleaned), taskman.CMDLINE_LIMIT)

    def test_autostart_labels_are_cleaned(self):
        entry = taskman.parse_desktop(
            "[Desktop Entry]\nName=Bad\x07Name\u202e\nExec=app --x\n",
            "system",
            "bad\x07.desktop",
        )
        self.assertEqual(entry["name"], "Bad Name")
        self.assertEqual(entry["file"], "bad .desktop")


class OverlaySinkTests(unittest.TestCase):
    """Every Text element must render literal text, never markup.

    Window titles and command lines are controlled by other programs. Qt's
    default AutoText would let a crafted title request an image URL, so each
    Text is pinned to PlainText and the whole file is checked for rich text.
    """

    ROOT = Path(__file__).resolve().parent

    @staticmethod
    def text_blocks(source: str):
        lines = source.splitlines()
        blocks = []
        index = 0
        while index < len(lines):
            if re.match(r"^\s*Text\s*\{\s*$", lines[index]):
                depth = 0
                end = index
                while end < len(lines):
                    depth += lines[end].count("{") - lines[end].count("}")
                    if depth == 0:
                        break
                    end += 1
                blocks.append((index + 1, "\n".join(lines[index:end + 1])))
                index = end + 1
                continue
            index += 1
        return blocks

    def test_every_text_element_pins_plain_text(self):
        checked = 0
        for path in sorted(self.ROOT.glob("*.qml")):
            source = path.read_text()
            for token in ("AutoText", "RichText", "StyledText"):
                self.assertNotIn(token, source, f"{path.name} uses {token}")
            for line, block in self.text_blocks(source):
                self.assertIn(
                    "textFormat: Text.PlainText",
                    block,
                    f"{path.name}:{line} renders without a plain-text pin",
                )
                checked += 1
        self.assertGreater(checked, 20, "QML Text scan found too few sinks to trust")

    def test_window_title_sink_is_plain_text(self):
        source = (self.ROOT / "Overlay.qml").read_text()
        blocks = [block for _, block in self.text_blocks(source) if "rowItem.entry.label" in block or "rowItem.entry.windowTitle" in block]
        self.assertEqual(len(blocks), 2, "process name and window title Texts not found")
        for block in blocks:
            self.assertIn("textFormat: Text.PlainText", block)

    def test_command_line_sink_is_plain_text(self):
        source = (self.ROOT / "Overlay.qml").read_text()
        blocks = [block for _, block in self.text_blocks(source) if "TaskModel.describe(" in block]
        self.assertTrue(blocks, "detail line Text not found")
        for block in blocks:
            self.assertIn("textFormat: Text.PlainText", block)


class SearchFocusTests(unittest.TestCase):
    """Typing in the search field must never reach the list's shortcuts."""

    def test_search_keeps_the_keyboard_and_letters_cannot_end_a_task(self):
        source = (Path(__file__).resolve().parent / "Overlay.qml").read_text()
        self.assertNotIn("focus: root.opened && !searchField.activeFocus", source)
        handler = source[source.index("Keys.onPressed: function(event) {"):]
        guard = handler.index("if (searchField.activeFocus && ")
        self.assertLess(guard, handler.index("root.askEnd("))
        self.assertLess(guard, handler.index("root.dismiss()"))


class PollCostTests(unittest.TestCase):
    """The shell runs a snapshot every 2-4 seconds; these pin the cheap path."""

    ROOT = Path(__file__).resolve().parent

    def run_launcher(self, *args, state):
        env = dict(os.environ, TASKMAN_STATE_PATH=str(state))
        return subprocess.run(
            [sys.executable, "-I", "-S", str(self.ROOT / "bin" / "taskman-run.py"), *args],
            check=False,
            capture_output=True,
            text=True,
            env=env,
        )

    def test_launcher_under_isolated_flags_emits_a_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            completed = self.run_launcher("snapshot", state=Path(tmp) / "sample.json")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertTrue(json.loads(completed.stdout)["ok"])

    def test_poll_commands_skip_argparse_but_other_arguments_do_not(self):
        probe = (
            "import sys; sys.path.insert(0, sys.argv[1]); import taskman, io, contextlib\n"
            "with contextlib.redirect_stdout(io.StringIO()):\n"
            "    taskman.main(sys.argv[2:])\n"
            "print('argparse' in sys.modules)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, TASKMAN_STATE_PATH=str(Path(tmp) / "sample.json"))
            for args, expected in ((["snapshot"], "False"), (["snapshot", "--detail"], "False"),
                                   (["end", "--pid", "1", "--starttime", "1"], "True")):
                completed = subprocess.run(
                    [sys.executable, "-I", "-S", "-c", probe, str(self.ROOT / "bin"), *args],
                    check=False, capture_output=True, text=True, env=env,
                )
                self.assertEqual(completed.stdout.strip().splitlines()[-1], expected, (args, completed.stderr))

    def test_unknown_poll_arguments_are_still_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            completed = self.run_launcher("snapshot", "--bogus", state=Path(tmp) / "sample.json")
        self.assertEqual(completed.returncode, 2)
        self.assertIn("unrecognized arguments", completed.stderr)

    def test_pci_lookup_streams_and_stops_after_the_last_wanted_name(self):
        consumed = []

        def lines():
            for line in ("1002  AMD\n", "\t164c  Lucienne\n", "10de  NVIDIA\n", "\t1f9d  TU117\n"):
                consumed.append(line)
                yield line

        names = taskman.lookup_pci_names([("0x1002", "0x164c")], lines())
        self.assertEqual(names, {("1002", "164c"): "Lucienne"})
        self.assertEqual(len(consumed), 2)
        text = "1002  AMD\n\t164c  Lucienne\n"
        self.assertEqual(taskman.lookup_pci_names([("0x1002", "0x164c")], text), names)

    def test_fd_walk_stops_at_the_fdinfo_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp) / "88"
            (proc / "fd").mkdir(parents=True)
            (proc / "fdinfo").mkdir()
            for fd in range(taskman.FDINFO_READ_CAP + 5):
                os.symlink("/dev/dri/renderD128", proc / "fd" / str(fd))
                (proc / "fdinfo" / str(fd)).write_text(
                    f"drm-driver:\tamdgpu\ndrm-client-id:\t{fd}\ndrm-resident-vram:\t1 KiB\n"
                )
            result = taskman.read_process_gpu(proc)
        self.assertEqual(result["vram"], taskman.FDINFO_READ_CAP * 1024)

    def test_service_starts_the_cached_launcher_with_isolated_flags(self):
        source = (self.ROOT / "Service.qml").read_text()
        self.assertIn('Qt.resolvedUrl("bin/taskman-run.py")', source)
        self.assertIn('readonly property var pythonFlags: ["-I", "-S"]', source)
        self.assertEqual(source.count("[root.python].concat(root.pythonFlags, [root.script,"), 2)
        self.assertNotIn("[root.python, root.script", source)



class BoundedReadTests(unittest.TestCase):
    """Every read of outside data is capped (marketplace review bar, Nov 2026)."""

    ROOT = Path(__file__).resolve().parent

    def test_text_reads_stop_at_the_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            big = Path(tmp) / "big.desktop"
            big.write_bytes(b"x" * (taskman.MAX_TEXT_BYTES * 3))
            self.assertEqual(len(taskman.read_text(big)), taskman.MAX_TEXT_BYTES)
            self.assertEqual(len(taskman.read_bytes(big, 4096)), 4096)

    def test_oversized_state_file_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "sample.json"
            state.write_text('{"a": "' + "x" * (taskman.MAX_TEXT_BYTES + 10) + '"}')
            self.assertEqual(taskman.load_state(state), {})
            state.write_text('{"a": 1}')
            self.assertEqual(taskman.load_state(state), {"a": 1})

    def test_state_write_refuses_a_planted_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "victim"
            target.write_text("keep")
            state = Path(tmp) / "state" / "sample.json"
            state.parent.mkdir()
            os.symlink(target, state.with_suffix(".json.tmp"))
            with self.assertRaises(OSError):
                taskman.save_state(state, {"a": 1})
            self.assertEqual(target.read_text(), "keep")

    def test_flooding_tool_is_killed_and_gives_nothing(self):
        flood = [sys.executable, "-c", "import sys\nwhile True: sys.stdout.write('x' * 65536)"]
        started = time.monotonic()
        self.assertEqual(taskman.run_capped(flood, 20.0, limit=64 * 1024), "")
        self.assertLess(time.monotonic() - started, 10)

    def test_hung_tool_hits_its_deadline(self):
        started = time.monotonic()
        self.assertEqual(taskman.run_capped([sys.executable, "-c", "import time; time.sleep(30)"], 1.0), "")
        self.assertLess(time.monotonic() - started, 6)

    def test_normal_tool_output_and_failure_status(self):
        self.assertEqual(taskman.run_capped([sys.executable, "-c", "print('ok')"], 10.0), "ok\n")
        self.assertEqual(taskman.run_capped([sys.executable, "-c", "raise SystemExit(2)"], 10.0), "")
        self.assertEqual(taskman.run_capped(["/nonexistent/tool"], 10.0), "")

    def test_autostart_folder_is_read_up_to_a_fixed_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            user = Path(tmp) / "user"
            user.mkdir()
            for i in range(taskman.MAX_AUTOSTART_FILES + 40):
                (user / f"app{i:03d}.desktop").write_text(f"[Desktop Entry]\nName=App {i}\nExec=/bin/true\n")
            rows = taskman.read_autostart(user, Path(tmp) / "none")
        self.assertLessEqual(len(rows), taskman.MAX_AUTOSTART_FILES)

    def test_no_unbounded_capture_or_whole_file_read_remains(self):
        source = (self.ROOT / "bin" / "taskman.py").read_text()
        self.assertNotIn("capture_output", source)
        self.assertNotIn("subprocess.run(", source)
        self.assertNotIn(".read_text(", source)
        self.assertNotRegex(source, r"handle\.read\(\)")
        self.assertIn("read_bytes(base + \"/cmdline\", CMDLINE_READ_BYTES)", source)
        self.assertIn("for name in names[:MAX_PROCESS_ENTRIES]:", source)

    def test_service_processes_get_a_clean_env_and_a_deadline(self):
        source = (self.ROOT / "Service.qml").read_text()
        self.assertEqual(source.count("clearEnvironment: true"), 2)
        self.assertEqual(source.count("environment: root.childEnv"), 2)
        for needle in ("pollDeadline.restart()", "endDeadline.restart()",
                       "pollProcess.running = false", "endProcess.running = false"):
            self.assertIn(needle, source)
        env = source[source.index("readonly property var childEnv"):]
        env = env[:env.index("})")]
        self.assertEqual(sorted(re.findall(r'"([A-Z_]+)":', env)),
                         ["HOME", "HYPRLAND_INSTANCE_SIGNATURE", "XDG_RUNTIME_DIR"])


if __name__ == "__main__":
    unittest.main()
