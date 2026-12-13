#!/usr/bin/env python3
"""Hourly trend graphs of one node, from the log extract ``trends`` (slow operations: parser >= 1.10,
connections: parser >= 1.11).

For every trend bucket (one hour by default) the extract carries the CPU time and the storage bytes
read/written by slow operations, plus the three query hashes that used the most of each. This module turns
that into one PNG (three stacked-bar panels: CPU, disk read, disk written) and a Markdown appendix:

* each bar is the bucket total; the coloured segments are that bucket's top 3 query hashes, the grey
  segment is the rest of the slow operations;
* a hash keeps the same colour in every bar and every panel; the legend and the "Query hashes in the
  graph" table name each colour (short hash, namespace);
* a table gives, per bucket, the total and the top hash of each metric with its share.

A second PNG shows the connections created and closed per bucket (bars) and the highest open-connection count
logged in the bucket (line), with a table of the busiest buckets.

Time axis: one tick label per bucket with the hour only (HH, or HH:MM for buckets shorter than an hour); the
date is written once below the hours, at the first bucket and at every date change (dotted separator).

Safety: only query hashes, namespaces and numbers are shown. Hashes of namespaces under
admin/config/local, ``system.*`` collections and ``__mdb_internal*`` are not named: their cost stays in the
grey "rest" segment. matplotlib is imported lazily; without it the Markdown still has the tables.

CLI: ``trend_graphs.py extractionOccurence.json --md appendix.md [--png graph.png] [--title TEXT]``
"""
from __future__ import annotations

import argparse
import base64
import json
import math
import sys
import tempfile
from datetime import datetime
from pathlib import Path

MIN_PARSER = (1, 10)
MIN_CONN_PARSER = (1, 11)
CONN_BUSIEST_ROWS = 8      # busiest connection buckets in the table
CREATED_COLOUR = "#1f77b4"
CLOSED_COLOUR = "#ff7f0e"
OPEN_COLOUR = "#2b2b2b"
TOP = 3
MAX_COLOURED = 10          # distinct hashes with their own colour (tab10); others are hatched grey
MAX_TABLE_ROWS = 72        # three days of hourly buckets
PEAK_LABELS = 3            # buckets labelled with their total and top hash in each panel
REST_COLOUR = "#c8c8c8"
OTHER_COLOUR = "#8c8c8c"
PALETTE = ("#1f77b4", "#ff7f0e", "#2ca02c", "#d62728", "#9467bd", "#8c564b", "#e377c2", "#17becf",
           "#bcbd22", "#393b79")
COLOUR_NAMES = dict(zip(PALETTE, ("blue", "orange", "green", "red", "purple", "brown", "pink", "cyan", "olive",
                                  "navy")))
_EXCLUDED_PREFIXES = ("admin.", "config.", "local.")
_EXCLUDED_MARKERS = ("__mdb_internal", ".system.")


def _fmt_ns(ns: float) -> str:
    """CPU time: 850 ms, 4.2 s, 3m 05s, 1h 02m."""
    seconds = ns / 1e9
    if seconds < 1:
        return f"{ns / 1e6:.0f} ms"
    if seconds < 60:
        return f"{seconds:.1f} s"
    minutes, sec = divmod(int(round(seconds)), 60)
    if minutes < 60:
        return f"{minutes}m {sec:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def _fmt_bytes(value: float) -> str:
    for unit, size in (("GiB", 1024 ** 3), ("MiB", 1024 ** 2), ("KiB", 1024)):
        if value >= size:
            return f"{value / size:.1f} {unit}"
    return f"{value:.0f} B"


# key, panel title, bucket total field, bucket top list field, value field in the list, formatter, axis unit
METRICS = (
    ("cpu", "CPU time of slow operations", "slow_cpu_nanos_total", "top_cpu_query_hashes", "cpu_nanos",
     _fmt_ns, ("CPU s", 1e9)),
    ("read", "Disk read by slow operations", "slow_storage_bytes_read_total", "top_disk_read_query_hashes",
     "bytes_read", _fmt_bytes, ("MiB read", 1024 ** 2)),
    ("write", "Disk written by slow operations", "slow_storage_bytes_written_total", "top_disk_write_query_hashes",
     "bytes_written", _fmt_bytes, ("MiB written", 1024 ** 2)),
)


def available() -> bool:
    try:
        import matplotlib  # noqa: F401
    except ImportError:
        return False
    return True


def is_excluded_namespace(namespace) -> bool:
    ns = str(namespace or "")
    return ns.startswith(_EXCLUDED_PREFIXES) or any(m in ns for m in _EXCLUDED_MARKERS)


def _num(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return 0.0
    return float(value) if value > 0 else 0.0


def _version(extract: dict):
    raw = str((extract.get("metadata") or {}).get("parser_version") or extract.get("schema_version") or "")
    try:
        return tuple(int(x) for x in raw.split(".")[:2]), raw
    except ValueError:
        return None, raw


def short_hash(query_hash) -> str:
    h = str(query_hash or "")
    return h if len(h) <= 12 else h[:12] + "…"


def _label(entry: dict) -> str:
    h = entry.get("query_hash")
    return (short_hash(h) if h else "no hash") + " · " + str(entry.get("namespace") or "?")


def plan(extract: dict, top: int = TOP) -> dict:
    """Graph/table plan. ``status``: ok | not_extracted (parser < 1.10) | no_data (no slow-operation cost)."""
    version, raw = _version(extract if isinstance(extract, dict) else {})
    trends = [b for b in (extract or {}).get("trends") or [] if isinstance(b, dict) and b.get("bucket_start")]
    has_fields = any(m[2] in b or m[3] in b for b in trends for m in METRICS)
    if not has_fields:
        status = "not_extracted" if version is None or version < MIN_PARSER else "no_data"
        return {"status": status, "parser_version": raw}
    minutes = (extract.get("metadata") or {}).get("bucket_minutes") or 60
    buckets, day_totals = [], {}
    for b in sorted(trends, key=lambda x: str(x["bucket_start"])):
        row = {"start": str(b["bucket_start"]), "slow_operations": int(_num(b.get("slow_operations"))),
               "totals": {}, "top": {}, "rest": {}}
        for key, _, total_field, list_field, value_field, _, _ in METRICS:
            total = _num(b.get(total_field))
            shown = []
            for entry in (b.get(list_field) or [])[:top]:
                if not isinstance(entry, dict) or is_excluded_namespace(entry.get("namespace")):
                    continue
                value = _num(entry.get(value_field))
                if value:
                    ident = f"{entry.get('query_hash') or ''}|{entry.get('namespace') or ''}"
                    shown.append({"id": ident, "query_hash": entry.get("query_hash"),
                                  "namespace": entry.get("namespace"), "label": _label(entry),
                                  "value": value, "count": int(_num(entry.get("count")))})
                    day = day_totals.setdefault(ident, {"id": ident, "query_hash": entry.get("query_hash"),
                                                        "namespace": entry.get("namespace"),
                                                        "label": _label(entry), "cpu": 0.0, "read": 0.0, "write": 0.0})
                    day[key] += value
            total = max(total, sum(e["value"] for e in shown))
            row["totals"][key] = total
            row["top"][key] = shown
            row["rest"][key] = max(total - sum(e["value"] for e in shown), 0.0)
        buckets.append(row)
    metrics = [m[0] for m in METRICS if any(r["totals"][m[0]] for r in buckets)]
    if not metrics:
        return {"status": "no_data", "parser_version": raw}

    # One colour per hash, the same in every panel: hashes ranked by their largest share of a metric's day.
    def weight(d):
        return max(d[k] / (sum(r["totals"][k] for r in buckets) or 1) for k in metrics)
    ranked = sorted(day_totals.values(), key=lambda d: (-weight(d), d["id"]))
    colours = {d["id"]: PALETTE[i] for i, d in enumerate(ranked[:MAX_COLOURED])}
    return {"status": "ok", "parser_version": raw, "bucket_minutes": int(minutes), "metrics": metrics,
            "buckets": buckets, "hashes": ranked, "colours": colours}


def _x_labels(buckets) -> list[str]:
    """Table labels: HH:MM, prefixed with MM-DD when the buckets span several dates."""
    days = {b["start"][:10] for b in buckets}
    return [b["start"][11:16] if len(days) == 1 else b["start"][5:10] + " " + b["start"][11:16] for b in buckets]


def _tick_step(count: int) -> int:
    """Label every bucket up to 60 (two and a half days of hours), then every 2nd, 3rd... so labels never overlap."""
    return max(1, math.ceil(count / 60))


def _time_axis(ax, starts: list[str], minutes: int, date_labels: bool = True) -> None:
    """Hours only under each bar; the date once below them, at the first bucket and at each date change.

    ``starts`` are bucket_start strings (YYYY-MM-DDTHH:MM...). A dotted line separates two dates.
    """
    step = _tick_step(len(starts))
    hour = (lambda t: t[11:13]) if minutes >= 60 else (lambda t: t[11:16])
    ax.set_xticks(range(len(starts)))
    ax.set_xticklabels([hour(t) if i % step == 0 else "" for i, t in enumerate(starts)], fontsize=7, rotation=0)
    ax.set_xlim(-0.6, len(starts) - 0.4)
    previous = None
    for i, t in enumerate(starts):
        day = t[:10]
        if day == previous:
            continue
        if previous is not None:
            ax.axvline(i - 0.5, color="#9a9a9a", linestyle=":", linewidth=0.9, zorder=0)
        previous = day
        if date_labels:
            ax.annotate(day, xy=(i - 0.4, 0), xycoords=("data", "axes fraction"), xytext=(0, -14),
                        textcoords="offset points", ha="left", va="top", fontsize=7, fontweight="bold",
                        color="#333333", annotation_clip=False)


def render_png(p: dict, png_path: str, title: str) -> bool:
    """Write the graph PNG; False when there is nothing to draw. Raises ImportError without matplotlib."""
    if p.get("status") != "ok":
        return False
    import matplotlib
    matplotlib.use("Agg")
    from matplotlib import pyplot as plt
    from matplotlib.patches import Patch

    buckets, metrics = p["buckets"], p["metrics"]
    spec = {m[0]: m for m in METRICS}
    xs = list(range(len(buckets)))
    fig, axes = plt.subplots(len(metrics), 1, figsize=(11.5, 2.85 * len(metrics) + 0.9), squeeze=False)
    used = {}
    for row, key in enumerate(metrics):
        ax = axes[row][0]
        _, panel_title, _, _, _, fmt, (unit, scale) = spec[key]
        bottoms = [0.0] * len(buckets)
        for rank in range(TOP):  # segment 1 = the bucket's top hash, at the bottom of the bar
            heights, colours, hatches = [], [], []
            for b in buckets:
                entries = b["top"][key]
                e = entries[rank] if rank < len(entries) else None
                heights.append(e["value"] / scale if e else 0.0)
                colour = p["colours"].get(e["id"]) if e else None
                colours.append(colour or OTHER_COLOUR)
                hatches.append("" if colour or not e else "//")
                if e:
                    used.setdefault(e["id"], (colour, e["label"]))
            bars = ax.bar(xs, heights, bottom=bottoms, color=colours, width=0.8, edgecolor="white", linewidth=0.4)
            for bar, hatch in zip(bars, hatches):
                bar.set_hatch(hatch)
            bottoms = [a + h for a, h in zip(bottoms, heights)]
        rest = [b["rest"][key] / scale for b in buckets]
        ax.bar(xs, rest, bottom=bottoms, color=REST_COLOUR, width=0.8, edgecolor="white", linewidth=0.4)
        totals = [b["totals"][key] for b in buckets]
        peak = max(totals) or 1
        # Label the PEAK_LABELS highest buckets only (value + its top hash), so the busy hours stand out.
        labelled: list[int] = []
        for x in sorted(xs, key=lambda i: (-totals[i], i)):
            if len(labelled) >= PEAK_LABELS or not totals[x]:
                break
            if any(abs(x - other) <= 1 for other in labelled):  # neighbouring labels would overlap
                continue
            labelled.append(x)
            first = (buckets[x]["top"][key] or [None])[0]
            text = fmt(totals[x]) + (f"\n{short_hash(first['query_hash'])}" if first and first["query_hash"] else "")
            ax.annotate(text, (x, totals[x] / scale), xytext=(0, 2), textcoords="offset points", ha="center",
                        va="bottom", fontsize=7, fontweight="bold")
        ax.set_ylim(0, peak / scale * 1.3)
        ax.set_ylabel(unit, fontsize=8)
        ax.set_title(f"{panel_title} — day total {fmt(sum(totals))}", fontsize=9, loc="left")
        _time_axis(ax, [b["start"] for b in buckets], p["bucket_minutes"])
        ax.grid(axis="y", alpha=0.25)
        ax.set_axisbelow(True)
    handles = [Patch(facecolor=c, label=l) for c, l in [v for v in used.values() if v[0]]]
    if any(not v[0] for v in used.values()):
        handles.append(Patch(facecolor=OTHER_COLOUR, hatch="//", label="other hash in the hour's top 3"))
    handles.append(Patch(facecolor=REST_COLOUR, label="rest of the slow operations"))
    fig.suptitle(title + f" — slow operations per {p['bucket_minutes']}-minute bucket (UTC). Segments from the "
                 "bottom: the bucket's top 1, 2, 3 query hashes; grey: the rest", fontsize=9.5, x=0.01, ha="left")
    legend_rows = math.ceil(len(handles) / 3)
    height = fig.get_figheight()
    bottom = (0.2 * legend_rows + 0.15) / height
    fig.tight_layout(rect=(0, bottom, 1, 1 - 0.3 / height))
    fig.legend(handles=handles, loc="upper center", bbox_to_anchor=(0.5, bottom), ncol=3, fontsize=7.5,
               frameon=False)
    fig.savefig(png_path, dpi=110)
    plt.close(fig)
    _shrink_png(png_path)
    return True


def connection_plan(extract: dict) -> dict:
    """Connections per bucket. ``status``: ok | not_extracted (parser < 1.11) | no_data (no connection record)."""
    version, raw = _version(extract if isinstance(extract, dict) else {})
    trends = [b for b in (extract or {}).get("trends") or [] if isinstance(b, dict) and b.get("bucket_start")]
    fields = ("connections_created", "connections_closed", "connections_open_max")
    if not any(f in b for b in trends for f in fields):
        status = "not_extracted" if version is None or version < MIN_CONN_PARSER else "no_data"
        return {"status": status, "parser_version": raw}
    minutes = int((extract.get("metadata") or {}).get("bucket_minutes") or 60)
    buckets = []
    for b in sorted(trends, key=lambda x: str(x["bucket_start"])):
        open_max = b.get("connections_open_max")
        buckets.append({"start": str(b["bucket_start"]), "created": int(_num(b.get("connections_created"))),
                        "closed": int(_num(b.get("connections_closed"))),
                        "open_max": int(open_max) if isinstance(open_max, (int, float))
                        and not isinstance(open_max, bool) and math.isfinite(open_max) else None})
    if not any(b["created"] or b["closed"] for b in buckets):
        return {"status": "no_data", "parser_version": raw}
    peak = max((b for b in buckets if b["open_max"] is not None), key=lambda b: b["open_max"], default=None)
    return {"status": "ok", "parser_version": raw, "bucket_minutes": minutes, "buckets": buckets,
            "created": sum(b["created"] for b in buckets), "closed": sum(b["closed"] for b in buckets),
            "peak_open": peak["open_max"] if peak else None, "peak_open_at": peak["start"] if peak else None}


def render_connections_png(c: dict, png_path: str, title: str) -> bool:
    """Bars: connections created / closed per bucket; line: highest open-connection count in the bucket."""
    if c.get("status") != "ok":
        return False
    import matplotlib
    matplotlib.use("Agg")
    from matplotlib import pyplot as plt
    from matplotlib.lines import Line2D
    from matplotlib.patches import Patch

    buckets = c["buckets"]
    xs = list(range(len(buckets)))
    created = [b["created"] for b in buckets]
    closed = [b["closed"] for b in buckets]
    fig, ax = plt.subplots(1, 1, figsize=(11.5, 3.6))
    width = 0.4
    ax.bar([x - width / 2 for x in xs], created, width=width, color=CREATED_COLOUR, edgecolor="white", linewidth=0.3)
    ax.bar([x + width / 2 for x in xs], closed, width=width, color=CLOSED_COLOUR, edgecolor="white", linewidth=0.3)
    # The PEAK_LABELS highest bars of each series get their value ("+N" created, "-N" closed) above the bar.
    for values, offset, sign, colour in ((created, -width / 2, "+", CREATED_COLOUR), (closed, width / 2, "−", CLOSED_COLOUR)):
        labelled: list[int] = []
        for x in sorted(xs, key=lambda i: (-values[i], i)):
            if len(labelled) >= PEAK_LABELS or not values[x]:
                break
            if any(abs(x - other) <= 1 for other in labelled):
                continue
            labelled.append(x)
            ax.annotate(f"{sign}{values[x]:,}", (x + offset, values[x]), xytext=(0, 2), textcoords="offset points",
                        ha="center", va="bottom", fontsize=7, fontweight="bold", color=colour, zorder=5,
                        bbox=dict(boxstyle="round,pad=0.1", fc="white", ec="none", alpha=0.85))
    ax.set_ylim(0, (max(max(created), max(closed)) or 1) * 1.3)
    ax.set_ylabel("connections per bucket", fontsize=8)
    ax.grid(axis="y", alpha=0.25)
    ax.set_axisbelow(True)
    _time_axis(ax, [b["start"] for b in buckets], c["bucket_minutes"])
    handles = [Patch(facecolor=CREATED_COLOUR, label="created (Connection accepted)"),
               Patch(facecolor=CLOSED_COLOUR, label="closed (Connection ended)")]
    opens = [b["open_max"] for b in buckets]
    if any(v is not None for v in opens):
        ax2 = ax.twinx()
        ax2.plot([x for x, v in zip(xs, opens) if v is not None], [v for v in opens if v is not None],
                 color=OPEN_COLOUR, marker="o", markersize=2.5, linewidth=1.1, alpha=0.8)
        ax.set_zorder(ax2.get_zorder() + 1)  # bars and their labels above the line
        ax.patch.set_visible(False)
        ax2.set_ylim(0, (max(v for v in opens if v is not None) or 1) * 1.3)
        ax2.set_ylabel("open connections (peak logged)", fontsize=8)
        ax2.tick_params(axis="y", labelsize=7)
        handles.append(Line2D([0], [0], color=OPEN_COLOUR, marker="o", markersize=3,
                              label="highest open-connection count logged in the bucket"))
    peak = (f"; peak open {c['peak_open']:,} at {c['peak_open_at'][:10]} {c['peak_open_at'][11:16]} UTC"
            if c.get("peak_open") is not None else "")
    ax.set_title(f"Connections per {c['bucket_minutes']}-minute bucket (UTC) — created {c['created']:,}, "
                 f"closed {c['closed']:,}{peak}", fontsize=9, loc="left")
    fig.suptitle(title, fontsize=9.5, x=0.01, ha="left")
    fig.tight_layout(rect=(0, 0.1, 1, 0.96))
    fig.legend(handles=handles, loc="upper center", bbox_to_anchor=(0.5, 0.1), ncol=3, fontsize=7.5, frameon=False)
    fig.savefig(png_path, dpi=110)
    plt.close(fig)
    _shrink_png(png_path)
    return True


def connections_markdown(c: dict, data_uri: str | None, title: str, unavailable_reason: str | None = None) -> str | None:
    """Markdown block of the connection graph and its busiest-bucket table; None when there is no data."""
    if c.get("status") == "not_extracted":
        return ("#### Connections created and closed\n\nConnection counts per bucket are not in this extract "
                f"(parser {c.get('parser_version') or 'unknown'}; they need parser 1.11 or later). Re-extract the "
                "day to get this graph.")
    if c.get("status") != "ok":
        return None
    peak = (f" The highest open-connection count logged was **{c['peak_open']:,}** "
            f"({c['peak_open_at'][:10]} {c['peak_open_at'][11:16]} UTC)." if c.get("peak_open") is not None else "")
    lines = ["#### Connections created and closed", "",
             f"Connections opened (\"Connection accepted\") and closed (\"Connection ended\") on this node per "
             f"{c['bucket_minutes']}-minute bucket (UTC), from the log: **{c['created']:,}** created and "
             f"**{c['closed']:,}** closed.{peak} Many more created than closed in a bucket means the open-connection "
             "count is rising; both high at once means connection churn (short-lived connections).", ""]
    if data_uri:
        lines += [f"![{title} — connections created and closed per bucket]({data_uri})", ""]
    elif unavailable_reason:
        lines += [f"_Graph not available: {unavailable_reason}._", ""]
    busiest = sorted((b for b in c["buckets"] if b["created"] or b["closed"]),
                     key=lambda b: (-(b["created"] + b["closed"]), b["start"]))[:CONN_BUSIEST_ROWS]
    labels = dict(zip([b["start"] for b in c["buckets"]], _x_labels(c["buckets"])))
    lines += ["Busiest buckets (created + closed):", "",
              "| Bucket (UTC) | Created | Closed | Net | Peak open |", "|---|---|---|---|---|"]
    for b in sorted(busiest, key=lambda b: b["start"]):
        net = b["created"] - b["closed"]
        lines.append(f"| {labels[b['start']]} | {b['created']:,} | {b['closed']:,} | {net:+,} | "
                     f"{b['open_max']:,} |" if b["open_max"] is not None else
                     f"| {labels[b['start']]} | {b['created']:,} | {b['closed']:,} | {net:+,} | – |")
    return "\n".join(lines).rstrip()


def _shrink_png(path: str) -> None:
    """Palette-compress (about 3-4x smaller) when Pillow is installed; keep the original otherwise."""
    try:
        from PIL import Image
        with Image.open(path) as im:
            small = im.convert("RGB").quantize(colors=64, method=Image.Quantize.MEDIANCUT)
        small.save(path, optimize=True)
    except Exception:  # noqa: BLE001 - an uncompressed PNG is still valid
        pass


def _top_cell(b: dict, key: str, fmt) -> str:
    total = b["totals"][key]
    if not total:
        return "–"
    first = (b["top"][key] or [None])[0]
    if not first:
        return fmt(total)
    share = first["value"] / total
    return f"{fmt(total)} — `{short_hash(first['query_hash'])}` {share:.0%}" if first["query_hash"] else \
        f"{fmt(total)} — no hash ({first['namespace']}) {share:.0%}"


def appendix_markdown(p: dict, data_uri: str | None, title: str, unavailable_reason: str | None = None) -> str | None:
    """Markdown body of the appendix (without its heading); None when the plan has no data."""
    if p.get("status") == "not_extracted":
        return ("Hourly slow-operation costs are not in this extract (parser "
                f"{p.get('parser_version') or 'unknown'}; they need parser 1.10 or later). Re-extract the day "
                "to get this appendix.")
    if p.get("status") != "ok":
        return None
    spec = {m[0]: m for m in METRICS}
    lines = ["#### Slow operations: CPU and disk", "",
             f"Slow operations of this node per {p['bucket_minutes']}-minute bucket (UTC), from the log: CPU time, "
             "bytes read from and written to disk, and the query hashes that used the most in each bucket. "
             "Only operations logged as slow are counted, not the whole workload. Hashes of system databases "
             "are not named; their share stays in the rest.", ""]
    if data_uri:
        lines += [f"![{title} — hourly slow-operation trends]({data_uri})", "",
                  "Each bar is the bucket total. Coloured segments, from the bottom, are the bucket's top 1, 2 "
                  "and 3 query hashes (same colour for the same hash everywhere); grey is the rest.", ""]
    elif unavailable_reason:
        lines += [f"_Graph not available: {unavailable_reason}._", ""]
    metrics = p["metrics"]
    rows = [b for b in p["buckets"] if any(b["totals"][k] for k in metrics)]
    header = ["Bucket (UTC)", "Slow ops"] + [{"cpu": "CPU — top hash", "read": "Disk read — top hash",
                                               "write": "Disk written — top hash"}[k] for k in metrics]
    lines += ["#### Top query hash per bucket", "", "| " + " | ".join(header) + " |",
              "|" + "---|" * len(header)]
    labels = dict(zip([b["start"] for b in p["buckets"]], _x_labels(p["buckets"])))
    for b in rows[:MAX_TABLE_ROWS]:
        cells = [labels[b["start"]], f"{b['slow_operations']:,}"] + [_top_cell(b, k, spec[k][5]) for k in metrics]
        lines.append("| " + " | ".join(cells) + " |")
    if len(rows) > MAX_TABLE_ROWS:
        lines.append(f"\n_{len(rows) - MAX_TABLE_ROWS} later bucket(s) not listed; they are in the graph._")
    if p["hashes"]:
        lines += ["", "#### Query hashes in the graph", "",
                  "Sum of the hash's values in the buckets where it is in the top 3 (a lower bound of its day "
                  "total).", "",
                  "| Colour | Query hash | Namespace | " + " | ".join(
                      {"cpu": "CPU", "read": "Disk read", "write": "Disk written"}[k] for k in metrics) + " |",
                  "|" + "---|" * (3 + len(metrics))]
        for d in p["hashes"][:20]:
            colour = p["colours"].get(d["id"])
            colour_cell = COLOUR_NAMES.get(colour, colour) if colour else "dark grey (hatched)"
            hash_cell = f"`{d['query_hash']}`" if d["query_hash"] else "no hash"
            values = [spec[k][5](d[k]) if d[k] else "–" for k in metrics]
            lines.append(f"| {colour_cell} | {hash_cell} | {d['namespace'] or '?'} | " + " | ".join(values) + " |")
    return "\n".join(lines).rstrip()


def build_appendix(extract: dict, title: str, embed: bool = True, png_path: str | None = None) -> dict:
    """{"status": rendered | tables_only | not_extracted | no_data, "markdown": str | None, "reason": str | None,
    "slow_status", "connections_status"}: the slow-operation part (parser >= 1.10) and the connections part
    (parser >= 1.11) are built independently; each is skipped when its data is missing.

    ``embed``: the PNG goes into the Markdown as a base64 data URI (the report stays one file).
    Never raises for missing matplotlib or a rendering error: the tables are kept and the reason is returned.
    """
    p = plan(extract)
    c = connection_plan(extract)

    def draw(render, data, default_name, path):
        """(data URI or None, reason or None) for one graph."""
        if data.get("status") != "ok":
            return None, None
        try:
            with tempfile.TemporaryDirectory(prefix="trend-graph-") as tmp:
                target = path or str(Path(tmp) / default_name)
                if render(data, target, title) and embed:
                    uri = "data:image/png;base64," + base64.b64encode(Path(target).read_bytes()).decode("ascii")
                    return uri, None
                return None, None
        except ImportError:
            return None, "matplotlib is not installed in this runtime"
        except Exception as exc:  # noqa: BLE001 - the tables are still useful
            return None, f"graph rendering failed ({type(exc).__name__})"

    conn_png = None
    if png_path:
        conn_png = str(Path(png_path).with_name(Path(png_path).stem + "-connections" + Path(png_path).suffix))
    slow_uri, slow_reason = draw(render_png, p, "trend-graph.png", png_path)
    conn_uri, conn_reason = draw(render_connections_png, c, "connections.png", conn_png)
    parts = [m for m in (appendix_markdown(p, slow_uri, title, slow_reason),
                         connections_markdown(c, conn_uri, title, conn_reason)) if m]
    reason = slow_reason or conn_reason
    if p.get("status") == "ok" or c.get("status") == "ok":
        status = "tables_only" if reason else "rendered"
    else:
        status = "not_extracted" if "not_extracted" in (p["status"], c["status"]) else "no_data"
    return {"status": status, "markdown": "\n\n".join(parts) if parts else None, "reason": reason,
            "slow_status": p["status"], "connections_status": c["status"]}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("extract", type=Path, help="extractionOccurence.json or extractionshort.json")
    ap.add_argument("--md", type=Path, help="write the appendix Markdown here (default: stdout)")
    ap.add_argument("--png", type=Path, help="also write the graph PNG here")
    ap.add_argument("--title", default="Node")
    args = ap.parse_args(argv)
    extract = json.loads(args.extract.read_text(encoding="utf-8"))
    out = build_appendix(extract, args.title, embed=args.md is not None,
                         png_path=str(args.png) if args.png else None)
    text = (out["markdown"] or f"No slow-operation cost or connection count in the trend buckets "
                                f"({out['status']}).") + "\n"
    if args.md:
        args.md.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    print(f"status={out['status']}" + (f" reason={out['reason']}" if out["reason"] else ""), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
