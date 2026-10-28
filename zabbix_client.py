"""
Minimal Zabbix JSON-RPC API client for the Server Health Report feature.

Credentials are never stored - a caller logs in, does its work, and logs out
within a single request. Only standard library (urllib) is used, no new
dependency.
"""

import json
import time
import urllib.error
import urllib.request


class ZabbixAPIError(Exception):
    pass


def _call(api_url, method, params, auth=None, req_id=1, timeout=15):
    body = {"jsonrpc": "2.0", "method": method, "params": params, "id": req_id}
    headers = {"Content-Type": "application/json-rpc"}
    if auth:
        headers["Authorization"] = f"Bearer {auth}"
    data = json.dumps(body).encode()
    req = urllib.request.Request(api_url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            result = json.loads(resp.read().decode())
    except urllib.error.URLError as e:
        raise ZabbixAPIError(f"Could not reach Zabbix API at {api_url}: {e}")
    if "error" in result:
        err = result["error"]
        raise ZabbixAPIError(err.get("data") or err.get("message") or str(err))
    return result["result"]


def login(api_url, username, password):
    return _call(api_url, "user.login", {"username": username, "password": password})


def logout(api_url, auth):
    try:
        _call(api_url, "user.logout", {}, auth=auth)
    except ZabbixAPIError:
        pass


def find_host_by_ip(api_url, auth, ip):
    """Returns {"hostid", "host", "name"} for the host whose interface has
    this IP, or None if nothing matches."""
    interfaces = _call(api_url, "hostinterface.get", {"output": "extend", "filter": {"ip": ip}}, auth=auth)
    if not interfaces:
        return None
    hostid = interfaces[0]["hostid"]
    hosts = _call(api_url, "host.get", {"output": ["hostid", "host", "name"], "hostids": [hostid]}, auth=auth)
    return hosts[0] if hosts else None


# Known metric key prefixes, in priority order, with a plain-English label
# and explanation. Anything not matching one of these still gets reported,
# just without a canned explanation (see explain_metric's fallback).
METRIC_PATTERNS = [
    ("system.cpu.util", "CPU Utilization",
     "How busy the CPU is, as a percentage of capacity. Sustained values above "
     "~80% mean the server is under heavy load or something is consuming more "
     "CPU than expected."),
    ("vm.memory.size[pused]", "Memory Utilization",
     "Percentage of total RAM currently in use. Consistently high values "
     "(above ~85-90%) can lead to swapping and slowdowns."),
    ("system.swap.size[,pfree]", "Page File Free %",
     "Percentage of the Windows page file (virtual memory) still free. A low "
     "value alongside high memory use can indicate memory pressure."),
    ("vfs.fs.size[", "Disk Usage",
     "Percentage of a disk/drive's capacity currently used. Running close to "
     "100% risks application failures or the OS being unable to write logs/data."),
    ("system.uptime", "System Uptime",
     "How long, in seconds, the server has been running without a restart."),
    ("icmppingloss", "Ping Packet Loss",
     "Percentage of ICMP ping packets lost when polled from the Zabbix server. "
     "Non-zero values point to network reachability issues."),
    ("agent.ping", "Agent Availability",
     "Whether the Zabbix agent on this host is responding to the Zabbix server "
     "(1 = reachable, 0 = not reachable)."),
]

# Per-virtual-adapter noise that clutters Windows hosts with dozens of
# meaningless zero counters - skipped entirely rather than explained.
_NOISY_NAME_FRAGMENTS = ("Teredo", "6to4", "Kernel Debug", "IP-HTTPS", "Remote NDIS")


def explain_metric(key):
    # net.if.in[...]/net.if.out[...] covers several different sub-metrics
    # (bytes, packets, drops, errors) via a trailing parameter rather than a
    # distinct key prefix, so it needs its own check instead of a flat
    # prefix match - otherwise drop/error counters get mislabeled as plain
    # traffic and (being legitimately 0 most of the time) get swept away by
    # build_report's all-zero "unused interface" cleanup.
    if key.startswith("net.if.in[") or key.startswith("net.if.out["):
        inbound = key.startswith("net.if.in[")
        direction, short = ("In", "RX") if inbound else ("Out", "TX")
        if ",dropped]" in key:
            return (
                f"Network {direction} Drops ({short})",
                f"Packets dropped by this interface on the {'inbound' if inbound else 'outbound'} "
                "side. Should normally stay at 0 - non-zero values point to buffer overruns, a "
                "saturated link, or a NIC/driver problem."
            )
        if ",errors]" in key:
            return (
                f"Network {direction} Errors ({short})",
                f"Hardware/driver-level errors (e.g. CRC/frame errors) on the "
                f"{'inbound' if inbound else 'outbound'} side of this interface. Should normally "
                "stay at 0."
            )
        if ",packets]" in key:
            return f"Network {direction} (Packets)", f"{'Inbound' if inbound else 'Outbound'} packet count on this interface."
        return f"Network {direction} (Interface)", f"{'Inbound' if inbound else 'Outbound'} traffic (bytes) on this interface."

    for pattern, label, explanation in METRIC_PATTERNS:
        if key.startswith(pattern):
            return label, explanation
    return None, "No standard explanation available for this metric - it's a custom or less common check."


def get_relevant_items(api_url, auth, hostid):
    """Numeric, enabled items for a host, with known network-adapter noise
    filtered out."""
    items = _call(api_url, "item.get", {
        "output": ["itemid", "name", "key_", "value_type", "units", "lastvalue", "lastclock", "status"],
        "hostids": [hostid],
    }, auth=auth)
    relevant = []
    for it in items:
        if it["status"] != "0" or it["value_type"] not in ("0", "3"):
            continue
        if any(noise in it["name"] for noise in _NOISY_NAME_FRAGMENTS):
            continue
        relevant.append(it)
    return relevant


def get_history(api_url, auth, item, time_from, time_till):
    history = _call(api_url, "history.get", {
        "output": "extend",
        "itemids": item["itemid"],
        "history": int(item["value_type"]),
        "time_from": time_from,
        "time_till": time_till,
        "sortfield": "clock",
        "sortorder": "ASC",
    }, auth=auth)
    return [(int(h["clock"]), float(h["value"])) for h in history]


# Business hours: 9:00 AM - 11:00 PM IST, every day - the only window that
# matters for these trading servers. IST has no DST, so this is a fixed UTC
# offset (+5:30) with no edge cases to worry about.
_BUSINESS_START_UTC_MIN = 9 * 60 - 330   # 9:00 IST -> 3:30 UTC
_BUSINESS_END_UTC_MIN = 23 * 60 - 330    # 23:00 IST -> 17:30 UTC


def _in_business_hours(clock):
    t = time.gmtime(clock)
    minutes = t.tm_hour * 60 + t.tm_min
    return _BUSINESS_START_UTC_MIN <= minutes < _BUSINESS_END_UTC_MIN


def _filter_business_hours(points):
    """Drops any history point outside 9 AM-11 PM IST, regardless of how wide
    the requested time range was - e.g. "last 6 hours" at 10 AM no longer
    reaches back into the overnight 4-9 AM dead zone, it just starts at 9 AM
    with less data."""
    return [(clock, value) for clock, value in points if _in_business_hours(clock)]


def format_window_label(hours):
    """e.g. 24 -> '24h', 1.5 -> '1.5h', 168 -> '7d'."""
    if hours >= 48:
        days = hours / 24
        return f"{days:.0f}d" if abs(days - round(days)) < 0.05 else f"{days:.1f}d"
    return f"{hours:.0f}h" if abs(hours - round(hours)) < 0.05 else f"{hours:.1f}h"


def format_metric_value(value, units):
    """Human-friendly formatting for a metric value: percentages get one
    decimal, large unit-less counters (raw byte/packet counts) get
    K/M/B-abbreviated so they don't overflow narrow report layouts."""
    units = (units or "").strip()
    if units == "%":
        return f"{value:.1f}%"
    if not units and abs(value) >= 10000:
        for threshold, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
            if abs(value) >= threshold:
                return f"{value / threshold:,.2f}{suffix}"
    if abs(value - round(value)) < 1e-6:
        formatted = f"{value:,.0f}"
    else:
        formatted = f"{value:,.2f}"
    return f"{formatted} {units}".strip()


def compute_stats(history_points):
    """Current/min/max/avg plus a simple spike flag (max value more than 2
    standard deviations above the 24h average)."""
    if not history_points:
        return None
    values = [v for _, v in history_points]
    n = len(values)
    avg = sum(values) / n
    variance = sum((v - avg) ** 2 for v in values) / n
    stddev = variance ** 0.5
    max_val = max(values)
    min_val = min(values)
    max_clock = next(c for c, v in history_points if v == max_val)

    spike = None
    if stddev > 1e-9 and max_val > avg + 2 * stddev:
        spike = {"value": max_val, "clock": max_clock}

    return {
        "current": values[-1],
        "min": min_val,
        "max": max_val,
        "avg": avg,
        "stddev": stddev,
        "spike": spike,
        "count": n,
    }


def _downsample(points, max_points=150):
    """Evenly-spaced downsampling so a chart never has to render thousands of
    points (and the page payload stays light) regardless of how long a window
    was requested. Always keeps the first and last point."""
    n = len(points)
    if n <= max_points:
        return points
    step = n / max_points
    indices = sorted({int(i * step) for i in range(max_points)} | {n - 1})
    return [points[i] for i in indices]


def build_report(api_url, username, password, target_ip, time_from=None, time_till=None, window_hours=24):
    """End-to-end: login, find host, pull + summarize every relevant metric's
    history over [time_from, time_till] (defaults to the last window_hours),
    logout. Raises ZabbixAPIError on any API/network failure. Returns None if
    the IP isn't a known Zabbix host."""
    now = int(time.time())
    if time_till is None:
        time_till = now
    if time_from is None:
        time_from = time_till - window_hours * 3600

    auth = login(api_url, username, password)
    try:
        host = find_host_by_ip(api_url, auth, target_ip)
        if not host:
            return None

        items = get_relevant_items(api_url, auth, host["hostid"])

        metrics = []
        for it in items:
            points = _filter_business_hours(get_history(api_url, auth, it, time_from, time_till))
            stats = compute_stats(points)
            if not stats:
                continue
            label, explanation = explain_metric(it["key_"])
            series = [[clock * 1000, value] for clock, value in _downsample(points)]
            metrics.append({
                "name": it["name"],
                "label": label or it["name"],
                "key": it["key_"],
                "units": it["units"],
                "explanation": explanation,
                "known": label is not None,
                "series": series,
                **stats,
            })

        # An interface with zero traffic for the entire window is virtual/
        # unused - drop it rather than clutter the report with duplicate
        # all-zero "Network In/Out" rows for adapters nobody uses.
        metrics = [
            m for m in metrics
            if not (m["label"] in ("Network In (Interface)", "Network Out (Interface)") and m["max"] == 0)
        ]

        metrics.sort(key=lambda m: (not m["known"], m["name"]))

        return {
            "host": host,
            "ip": target_ip,
            "metrics": metrics,
            "window_hours": round((time_till - time_from) / 3600, 1),
            "window_start": time_from,
            "window_end": time_till,
        }
    finally:
        logout(api_url, auth)
