"""Per-container browser admission. Never interrupt an operation already admitted."""
import time

from spark_console.ops_monitor import _memory_metrics, _read_cgroup_cpu_sample

MIB = 1024**2


class BrowserBudget:
    def __init__(self, maximum, *, sending=False):
        self.maximum = max(1, min(4, maximum))
        self.sending = sending
        self.last_cpu = None
        self.usage = None
        self.blocked_until = 0.0

    def limit(self, *, now=None):
        if self.maximum == 1:
            return 1
        now = time.monotonic() if now is None else now
        current = _read_cgroup_cpu_sample()
        if current is not None and current[1] > 0:
            ticks, cpus = current
            if self.last_cpu is None or ticks < self.last_cpu[1] or self.last_cpu[2] != cpus:
                self.last_cpu = now, ticks, cpus
                self.usage = None
            elif now - self.last_cpu[0] >= 0.5:
                then, previous, _ = self.last_cpu
                self.last_cpu = now, ticks, cpus
                self.usage = (ticks - previous) / (1_000_000 * (now - then) * cpus)
        else:
            self.last_cpu = self.usage = None
        memory = _memory_metrics()
        total = memory["total_bytes"] or 0
        available = total - (memory["used_bytes"] or 0)
        reserve = (320 if self.sending else 224) * MIB
        if (total and available < reserve) or (self.usage is not None and self.usage >= 0.85):
            self.blocked_until = now + 10
        if now < self.blocked_until:
            return 1
        if self.sending:
            # Only expand after measuring real container limits and a CPU interval.
            if (memory["source"] != "cgroup_v2" or memory["used_bytes"] is None
                    or self.usage is None):
                return 1
            return max(1, min(self.maximum, (total - 128 * MIB) // reserve))
        return self.maximum
