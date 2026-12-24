import assert from "node:assert/strict"
import { createRequire } from "node:module"
import { test } from "node:test"

const require = createRequire(import.meta.url)
const TaskModel = require("./TaskModel.js")

const rows = [
  { pid: 2, name: "sleep", user: "alpha", status: "Sleeping", kind: "background", cpu: 0.2, memBytes: 1000, windowTitle: "", cmdline: "/usr/bin/sleep 30" },
  { pid: 9, name: "firefox", user: "alpha", status: "Running", kind: "app", cpu: 12.5, memBytes: 500000000, windowTitle: "Docs", cmdline: "/usr/bin/firefox" },
  { pid: 4, name: "quickshell", user: "alpha", status: "Sleeping", kind: "background", cpu: null, memBytes: 80000000, windowTitle: "", cmdline: "quickshell" }
]

test("formatBytes and rates stay readable", () => {
  assert.equal(TaskModel.formatBytes(0), "0 B")
  assert.equal(TaskModel.formatBytes(1536), "1.50 KB")
  assert.equal(TaskModel.formatBytes(1024 * 1024 * 1024), "1.00 GB")
  assert.equal(TaskModel.formatRate(null), "—")
  assert.equal(TaskModel.formatRate(2048), "2.00 KB/s")
  assert.equal(TaskModel.formatCpu(null), "—")
  assert.equal(TaskModel.formatCpu(3.26), "3.3%")
})

test("gpu header and detail name each card", () => {
  assert.equal(TaskModel.gpuHeader([]), "")
  assert.equal(TaskModel.gpuHeader([{ memUsed: 180 * 1024 * 1024, shortName: "AMD" }]), "GPU 180 MB")
  assert.equal(TaskModel.gpuHeader([
    { memUsed: 180 * 1024 * 1024, shortName: "AMD" },
    { memUsed: null, shortName: "NVIDIA" }
  ]), "AMD 180 MB   NVIDIA —")
  assert.equal(TaskModel.gpuDetail({
    busyPercent: 0,
    memUsed: 511 * 1024 * 1024,
    memTotal: 4 * 1024 * 1024 * 1024,
    tempC: 66
  }), "Busy 0.0% of 4.00 GB   66°C")
  assert.equal(TaskModel.gpuDetail({ memTotal: null, tempC: null }), "Busy —")
  assert.equal(TaskModel.formatGpu(null), "—")
  assert.equal(TaskModel.formatGpu({ gpu: 25, gpuKnown: true, gpuMemBytes: 12 * 1024 }), "12.0 KB")
  assert.equal(TaskModel.formatGpu({ gpu: null, gpuKnown: false, gpuMemBytes: 508 * 1024 * 1024 }), "508 MB")
  assert.equal(TaskModel.formatGpu({ gpu: 0, gpuKnown: true, gpuMemBytes: 0 }), "—")
  const ranked = TaskModel.visibleRows([
    { pid: 1, name: "idle", user: "a", status: "Sleeping", kind: "background", cpu: 9, gpu: 80, gpuKnown: true, gpuMemBytes: 1024, memBytes: 1 },
    { pid: 2, name: "holder", user: "a", status: "Sleeping", kind: "background", cpu: 0, gpu: null, gpuKnown: false, gpuMemBytes: 508 * 1024 * 1024, memBytes: 1 }
  ], "", "all", "gpu", true, [])
  assert.deepEqual(ranked.map((row) => row.pid), [2, 1])
})

test("formatUptime uses the largest useful unit", () => {
  assert.equal(TaskModel.formatUptime(90), "1m")
  assert.equal(TaskModel.formatUptime(3700), "1h 1m")
  assert.equal(TaskModel.formatUptime(90000), "1d 1h")
})

test("same-name processes collapse until the group is expanded", () => {
  const hermes = [
    { pid: 10, name: "Hermes", user: "alpha", status: "Running", state: "R", kind: "background", cpu: 3.5, memBytes: 100, windowTitle: "", cmdline: "hermes", starttime: 100 },
    { pid: 11, name: "hermes", user: "alpha", status: "Sleeping", state: "S", kind: "background", cpu: 0.2, memBytes: 50, windowTitle: "", cmdline: "hermes", starttime: 101 },
    { pid: 12, name: "Hermes", user: "alpha", status: "Running", state: "R", kind: "app", cpu: 0.6, memBytes: 80, windowTitle: "Hermes", cmdline: "hermes", starttime: 102 },
    { pid: 9, name: "firefox", user: "alpha", status: "Running", state: "R", kind: "app", cpu: 1, memBytes: 10, windowTitle: "Docs", cmdline: "firefox", starttime: 90 }
  ]
  const collapsed = TaskModel.visibleRows(hermes, "", "all", "cpu", true, [])
  assert.equal(collapsed.filter((row) => row.groupKey === "hermes" && row.type === "group").length, 1)
  assert.equal(collapsed.filter((row) => row.groupKey === "hermes" && row.type === "process").length, 0)
  const group = collapsed.find((row) => row.id === "g:hermes")
  assert.equal(group.expandable, true)
  assert.equal(group.expanded, false)
  assert.equal(group.count, 3)
  assert.equal(group.cpu, 4.3)
  assert.equal(group.memBytes, 230)
  assert.equal(group.name, "Hermes")
  assert.equal(group.pid, 0)
  assert.deepEqual(group.targets, [
    { pid: 10, starttime: 100 },
    { pid: 12, starttime: 102 },
    { pid: 11, starttime: 101 }
  ])

  const open = TaskModel.visibleRows(hermes, "", "all", "cpu", true, ["hermes"])
  assert.deepEqual(
    open.filter((row) => row.groupKey === "hermes" && row.type === "process").map((row) => row.pid),
    [10, 12, 11]
  )
  assert.equal(open.find((row) => row.pid === 10).depth, 1)

  const searched = TaskModel.visibleRows(hermes, "docs", "all", "cpu", true, [])
  assert.deepEqual(searched.map((row) => row.pid), [9])
})

test("visibleRows filters kind and search, and sorts cpu with nulls last", () => {
  const apps = TaskModel.visibleRows(rows, "", "app", "cpu", true)
  assert.deepEqual(apps.map((row) => row.pid), [9])

  const found = TaskModel.visibleRows(rows, "docs", "all", "name", false)
  assert.deepEqual(found.map((row) => row.pid), [9])

  const byCpu = TaskModel.visibleRows(rows, "", "all", "cpu", true)
  assert.deepEqual(byCpu.map((row) => row.pid), [9, 2, 4])
})

test("cleanLabel turns a hostile title into one bounded plain line", () => {
  assert.equal(TaskModel.cleanLabel("Docs\u202e\u0007<img src=x>\nsecond line"), "Docs <img src=x> second line")
  assert.equal(TaskModel.cleanLabel("x".repeat(300), 160).length, 160)
  assert.equal(TaskModel.cleanLabel(null), "")
})

test("a hostile window title stays literal and bounded in a row", () => {
  const hostile = "Docs\u202e\u0007<img src=x onerror=alert(1)>"
  const rows = TaskModel.visibleRows([{
    pid: 12,
    name: "firefox",
    user: "alpha",
    status: "Running",
    kind: "app",
    windowTitle: hostile,
    cmdline: "firefox"
  }], "", "all", "cpu", true, [])
  assert.equal(rows.length, 1)
  assert.equal(rows[0].name, "firefox — Docs <img src=x onerror=alert(1)>")
  assert.equal(rows[0].windowTitle, "Docs <img src=x onerror=alert(1)>")
  const capped = TaskModel.visibleRows([{
    pid: 13, name: "app", user: "alpha", status: "Running", kind: "app",
    windowTitle: "y".repeat(500), cmdline: "app"
  }], "", "all", "cpu", true, [])
  assert.equal(capped[0].windowTitle.length, 160)
  assert.ok(capped[0].name.length <= 200)
})

const member = (over) => ({ pid: 1, name: "app", user: "me", status: "Sleeping", state: "S", kind: "background",
  cpu: 0, memBytes: 1, windowTitle: "", windowClass: "", cmdline: "app", starttime: 1, ...over })

test("the list prints only unusual states and other people's processes", () => {
  assert.equal(TaskModel.statusText(member()), "")
  assert.equal(TaskModel.statusText(member({ state: "I", status: "Idle" })), "")
  assert.equal(TaskModel.statusText(member({ state: "Z", status: "Zombie" })), "Zombie")
  assert.equal(TaskModel.statusText(member({ state: "R", status: "Running" })), "Running")
  assert.equal(TaskModel.userText(member(), "me"), "")
  assert.equal(TaskModel.userText(member({ user: "root" }), "me"), "root")
  assert.equal(TaskModel.userText(member(), ""), "me", "an unknown signed-in user hides nothing")
  assert.equal(TaskModel.userText({ user: "—" }, "me"), "mixed")
})

test("the detail line still gives what the row leaves out", () => {
  const [row] = TaskModel.visibleRows([member({ cmdline: "/usr/bin/app --x", gpuNote: "NVIDIA 230 MB" })], "", "all", "cpu", true, [])
  assert.equal(TaskModel.describe(row), "Sleeping  ·  me  ·  NVIDIA 230 MB  ·  /usr/bin/app --x")
  assert.equal(TaskModel.describe({ ...row, protectReason: "Session-critical." }), "Session-critical.")
  const group = (second) => TaskModel.visibleRows([member(), member({ pid: 2, ...second })], "", "all", "cpu", true, [])[0]
  assert.equal(TaskModel.describe(group({})), "2 processes  ·  End task stops all of them")
  assert.equal(TaskModel.describe(group({ protected: true })), "2 processes  ·  End task stops 1 of them")
})

test("members of a group are told apart", () => {
  assert.equal(TaskModel.childLabel(member({ windowTitle: "Docs" })), "Docs")
  assert.equal(TaskModel.childLabel(member({ cmdline: "/opt/brave --lang=en --type=renderer" })), "renderer")
  assert.equal(TaskModel.childLabel(member({ cmdline: "/usr/bin/python3 -I /srv/jobs/mail.py --once" })), "mail.py")
  assert.equal(TaskModel.childLabel(member({ cmdline: "app --flag" })), "app")
  assert.equal(TaskModel.childLabel(member({ cmdline: "" })), "app")
})

test("a group shows its window's class and never hides a stuck member", () => {
  const rows = TaskModel.visibleRows([
    member({ cpu: 5 }), member({ pid: 2, state: "T", status: "Stopped" }),
    member({ pid: 3, kind: "app", windowTitle: "Docs", windowClass: "org.app" })
  ], "", "all", "cpu", true, ["app"])
  assert.equal(rows[0].status, "Stopped")
  assert.equal(rows[0].windowClass, "org.app")
  assert.equal(rows[0].label, "app")
  assert.equal(rows[0].windowTitle, "Docs")
  assert.equal(rows.length, 4)
})
