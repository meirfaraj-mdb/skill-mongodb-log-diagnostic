"""Build node reports, compare baselines, and summarize customer-impacting cluster issues."""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone

from . import diffing, finding_groups, freshness, offline_cve, priority_rules, query_shapes, report_parallel, summary_links
from . import summary_findings
from . import notifications as _notifications
from . import runtime_diagnostics as diag
from .common import Layout, browser_links, logger, shift
from .llm import ModelConnectionLost
from .skills import diagnostic_skill_dir

BASELINES = (("n-1", -1, "yesterday"), ("n-8", -7, "one week ago"))
# Model input budget when MONGODB_LOG_DIAG_REPORT_MAX_INPUT_CHARS / report_max_input_chars is not set.
DEFAULT_MAX_INPUT_CHARS = 80_000
# Resource investigation runs for the node: the whole report stays on the occurrence extract, plus the
# resource_investigation and concurrency_findings documents. 200k chars (~50-60k tokens) keeps the
# episode-window occurrences of a busy node; lower it with report_max_input_chars for small-context models.
DEFAULT_MAX_INPUT_CHARS_RESOURCE = 200_000


def resolve_max_input_chars(configured, resource_investigation: bool) -> int:
    """Explicit positive setting wins; otherwise 200k with resource investigation, 80k without."""
    if configured is not None and str(configured).strip():
        try:
            value = int(configured)
        except (TypeError, ValueError) as exc:
            raise ValueError("report_max_input_chars must be an integer") from exc
        if value > 0:
            return value
    return DEFAULT_MAX_INPUT_CHARS_RESOURCE if resource_investigation else DEFAULT_MAX_INPUT_CHARS


def _read_skill_text(rel: str) -> str:
    return (diagnostic_skill_dir() / rel).read_text(encoding="utf-8")


def build_system_prompt(rules: dict | None = None) -> str:
    rules = rules or priority_rules.load_rules()
    return "\n\n".join([
        "CVE and application-attribution safety rules OVERRIDE conflicting text in the base skill: "
        "The offline_driver_cves and offline_mongodb_server_cves documents are limited offline snapshots, not a web lookup. A matching "
        "customer-driver/version is a review candidate, never proof of exploitation or vulnerable use. "
        "Only name an application when the supplied evidence explicitly establishes customer ownership; "
        "an observed appName alone is not proof of ownership. Omit unverified app names, Atlas-managed "
        "application names, and findings whose only subject is Atlas-managed software. For topology and "
        "TLS errors without verified customer attribution, state that the source is not identified; do not "
        "speculate about internal or customer ownership. "
        "Never fabricate CVEs, upgrades, application impact, or universal server-driver compatibility. "
        "The offline overlay has precedence over base analysis-prompt.md.",
        "Customer-facing exclusion rule: do not include any discussion of internal Atlas components, "
        "services, agents, maintenance/platform operations, internal driver/CVE findings, or internal "
        "system namespaces. Do not name them, describe their behavior, say they are affected, or mention "
        "them as excluded/irrelevant/unknown. Omit those observations silently. If an independently "
        "supported customer symptom exists, report only that symptom and its evidence without attributing "
        "it to an internal component. If attribution is unavailable, say 'source not identified from the "
        "available evidence'. Never recommend a customer change to Atlas-managed software. Distinguish "
        "observed from plausible customer impact. A customer namespace alone does not prove client "
        "ownership. Index recommendations require query-shape metrics plus explain/index inventory (the index_review "
        "document: check existing indexes first and prefer replacing one over adding one); "
        "change streams and natural scans do not establish missing indexes.",
        "Query Shape Insights rule: when a query_shape_insights_status document is supplied, this node has no "
        "per-node Query Shape Insights shape for the day. State its explanation in one sentence (e.g. sharded "
        "cluster: shapes are collected on mongos, not on shard mongods) and do not present the absence of "
        "shapes as evidence that queries are healthy or that no index is needed. If it has scope 'cluster', "
        "the query_stats document holds the CLUSTER-WIDE list copied to this node: you may cite those shapes "
        "as cluster-wide workload, but never claim they ran on this node.",
        "You are running inside an automated pipeline. Follow the MongoDB Log Diagnostic skill exactly.",
        "Adapter note: the analysis prompt refers to `/home/user/extraction.json`; extraction files are "
        "supplied inline in labelled <document> tags. `current` is extractionOccurence.json; `n-1` and "
        "`n-8` are extractionshort.json baselines. Use exact numbers from `precomputed_diff`. "
        "You have no web access. MongoDB server CVEs: use only offline_mongodb_server_cves matches, in the "
        "section titled 'MongoDB server version and CVE review' placed immediately before the driver "
        "compatibility section; give the observed server version and its source, the catalog refreshed_at, "
        "each match (CVE, severity, summary, fixed_in, platform_note) and the highest fix release among the "
        "matches as a patch target to confirm. Report every match. If status is "
        "server_version_unknown/incomplete, say the server version was not available and do not list CVEs. "
        "Write the 'No match in the offline MongoDB server CVE snapshot' line ONLY when status is exactly "
        "no_match_in_snapshot and matches is empty. On Atlas, server patching follows the maintenance window: recommend "
        "confirming the version and scheduling maintenance, not a manual binary upgrade. "
        "Driver CVEs: report every offline_driver_cves match as a "
        "version-range review candidate with unverified application exposure; include catalog refreshed_at. "
        "All driver CVE information goes only inside the driver compatibility section; never add a separate "
        "top-level 'Driver CVE Status' section. Use the status exactly: no_match_in_snapshot -> one 'No match "
        "in the offline CVE snapshot refreshed <date>' line without claiming safety; not_covered_by_snapshot -> say the observed drivers are not covered by "
        "the snapshot (list drivers_not_covered_by_snapshot), never 'no match'. Also list "
        "drivers_not_covered_by_snapshot as a coverage gap whenever it is non-empty. Never invent CVEs. Output only Markdown.",
        "=== references/analysis-prompt.md ===\n" + _read_skill_text("references/analysis-prompt.md"),
        "=== references/extracted-signal-reference.md ===\n" + _read_skill_text("references/extracted-signal-reference.md"),
        "=== references/analysis-prompt.offline-cve-overlay.md ===\n" + _read_skill_text("references/analysis-prompt.offline-cve-overlay.md"),
        *_optional_skill_texts("references/resource-investigation-rules.md"),
        *_query_optimizer_texts(),
        # Node-report section order and titles (overrides the numbering of analysis-prompt.md).
        *_optional_skill_texts("references/node-report-structure.md"),
        # Last block: overrides the generic "Prioritize P0, P1, and P2 findings" of analysis-prompt.md.
        priority_rules.render_prompt(rules),
    ])


def _optional_skill_texts(*rels: str) -> list[str]:
    """Extra skill references loaded into the system prompt when the bundled skill ships them."""
    out = []
    for rel in rels:
        try:
            out.append(f"=== {rel} ===\n" + _read_skill_text(rel))
        except OSError as exc:
            logger.warning("Skill reference %s not readable (%s); not added to the system prompt",
                           rel, type(exc).__name__)
    return out


QUERY_OPTIMIZER_SKILL = "mongodb-query-optimizer"
# Upstream references (skills/mongodb-query-optimizer, copied from mongodb/agent-skills) then the pipeline overlay,
# which replaces the MCP tools by the index_review document and overrides conflicting upstream rules.
QUERY_OPTIMIZER_REFERENCES = ("references/core-indexing-principles.md", "references/antipattern-examples.md",
                              "references/aggregation-optimization.md", "references/update-query-examples.md",
                              "references/log-diagnostic-pipeline.md")


def _query_optimizer_texts() -> list[str]:
    """mongodb-query-optimizer references for slow-query fixes (missing file: warning, left out)."""
    from .skills import skills_dir
    base = skills_dir() / QUERY_OPTIMIZER_SKILL
    out = []
    for rel in QUERY_OPTIMIZER_REFERENCES:
        try:
            out.append(f"=== {QUERY_OPTIMIZER_SKILL}/{rel} ===\n" + (base / rel).read_text(encoding="utf-8"))
        except OSError as exc:
            logger.warning("Query optimizer reference %s/%s not readable (%s); not added to the system prompt",
                           QUERY_OPTIMIZER_SKILL, rel, type(exc).__name__)
    if out:
        out.insert(0, "Slow-query fixes (index or query changes) follow the mongodb-query-optimizer skill below: "
                      "use the index_review document (existing indexes and their usage, ESR candidate, indexes it "
                      "replaces) and state where each query runs (read preference, PRIMARY/SECONDARY). "
                      "references/log-diagnostic-pipeline.md overrides the upstream skill where they conflict.")
    return out


def _doc(label: str, meta: dict, body: str) -> str:
    attrs = " ".join(f'{k}="{v}"' for k, v in {"label": label, **meta}.items())
    return f"<document {attrs}>\n{body}\n</document>"


def _compact(payload: dict, max_groups: int = 60) -> dict:
    """Last-resort size reduction: keep aggregates, cap group arrays."""
    p = json.loads(json.dumps(payload))
    for path in (("error_scan", "groups"), ("slow", "operations")):
        node = p
        for key in path[:-1]:
            node = node.get(key, {})
        if isinstance(node.get(path[-1]), list):
            node[path[-1]] = node[path[-1]][:max_groups]
    p["slow_operations"] = (p.get("slow") or {}).get("operations", p.get("slow_operations"))
    p.pop("trends", None)
    p.setdefault("quality", {}).setdefault("notes", []).append(
        f"Pipeline note: file compacted to fit model context (groups capped at {max_groups}, trends removed).")
    return p


def _load_extract(store, layout: Layout, date: str, host_dir: str, log_name: str, name: str):
    from .common import extract_key, read_extract_text
    key = extract_key(store, layout.extract(date, host_dir, log_name, name))  # <name>.gz first, else plain
    if not store.exists(key):
        return None, key
    started = time.monotonic()
    text = read_extract_text(store, key)
    fetched = time.monotonic()
    doc = json.loads(text)  # one C call holding the GIL: ~0.6 s for 40 MB
    if len(text) > 5_000_000:
        logger.info("Diag large extract loaded node=%s file=%s chars=%d fetch_s=%.1f parse_s=%.1f rss_mb=%s",
                    host_dir, name, len(text), fetched - started, time.monotonic() - fetched,
                    diag.snapshot().get("rss_mb"))
    return doc, key


def discover_nodes(store, layout: Layout, log_date: str) -> list[tuple[str, str]]:
    day = layout.day(log_date) + "/"
    nodes = set()
    for key in store.list_keys(day):
        parts = key[len(day):].split("/")
        if len(parts) == 4 and parts[1] == "extracts" and parts[3] in ("extractionOccurence.json",
                                                                       "extractionOccurence.json.gz"):
            nodes.add((parts[0], parts[2]))
    return sorted(nodes)


def hosts_without_extract(store, layout: Layout, log_date: str, nodes) -> list[str]:
    """Node folders present for the day (raw logs / observability) that have no occurrence extract."""
    day = layout.day(log_date) + "/"
    with_extract = {h for h, _ in nodes}
    hosts = {k[len(day):].split("/")[0] for k in store.list_keys(day) if "/" in k[len(day):]}
    return sorted(h for h in hosts - with_extract if h != "cluster")


def _validate_offline_cves(markdown: str, allowed: set[str]) -> None:
    mentioned = {c.upper() for c in re.findall(r"\bCVE-\d{4}-\d{4,}\b", markdown, re.I)}
    extra = mentioned - {c.upper() for c in allowed}
    if extra:
        raise ValueError("Report contains CVE IDs not in the offline matches: " + ", ".join(sorted(extra)))


def _redact_unvetted_cves(markdown: str, allowed: set[str]) -> tuple[str, list[str]]:
    """Replace CVE IDs that are not in the offline matches instead of discarding the report."""
    allowed_up = {c.upper() for c in allowed}
    removed: list[str] = []

    def repl(m):
        if m.group(0).upper() in allowed_up:
            return m.group(0)
        removed.append(m.group(0).upper())
        return "[unverified CVE reference removed]"
    return re.sub(r"\bCVE-\d{4}-\d{4,}\b", repl, markdown, flags=re.I), sorted(set(removed))


def _load_metrics(store, layout, log_date: str, host_dir: str):
    """Return the node's metrics.json payload, or None when absent/unparsable/without data points."""
    from .resource_investigation import metrics_present
    key = layout.observability(log_date, host_dir, "metrics")
    if not store.exists(key):
        return None
    try:
        payload = json.loads(store.get_text(key))
    except (TypeError, ValueError):
        logger.warning("Metrics file unparsable node=%s; APPENDIX 1 (metrics graphs) and resource investigation skipped", host_dir)
        return None
    return payload if metrics_present(payload) else None


def _metrics_appendix(payload: dict, host_dir: str) -> str | None:
    """Render the metrics as one A4 page embedded in the Markdown as a base64 PNG data URI.

    Returns None when no selected group has data (APPENDIX 1 is then omitted). Rendering
    failures never fail the report: the appendix states why the graph is unavailable.
    """
    import base64
    import tempfile
    from pathlib import Path
    from . import metrics_graphs

    panels, empty = metrics_graphs.plan_panels(metrics_graphs.load_series(payload))
    if not panels:
        return None
    window = payload.get("window", {}) if isinstance(payload, dict) else {}
    subtitle = " · ".join(x for x in (
        f"{str(window.get('since', ''))[:16].replace('T', ' ')} → {str(window.get('until', ''))[:16].replace('T', ' ')} UTC"
        if window else "", f"granularity {window['granularity']}" if window.get("granularity") else "",
        "solid = left axis, dashed = right axis") if x)
    points = sum(len(line["points"]) for panel in panels for line in panel["lines"])
    logger.info("Diag metrics graph render start node=%s panels=%d series=%d points=%d granularity=%s rss_mb=%s",
                host_dir, len(panels), sum(len(p["lines"]) for p in panels), points, window.get("granularity"),
                diag.snapshot().get("rss_mb"))
    render_started, render_cpu = time.monotonic(), time.process_time()
    try:
        with tempfile.TemporaryDirectory(prefix="metrics-graph-") as tmp:
            png = str(Path(tmp) / "metrics-appendix.png")
            metrics_graphs.render_one_page(panels, f"Node {host_dir} — metrics", png, None, subtitle=subtitle)
            data_uri = "data:image/png;base64," + base64.b64encode(Path(png).read_bytes()).decode("ascii")
        logger.info("Diag metrics graph render done node=%s wall_s=%.1f cpu_s=%.1f png_kb=%d rss_mb=%s", host_dir,
                    time.monotonic() - render_started, time.process_time() - render_cpu, len(data_uri) * 3 // 4096,
                    diag.snapshot().get("rss_mb"))
    except ImportError:
        return metrics_graphs.appendix_markdown(None, panels, empty, payload,
                                                unavailable_reason="matplotlib is not installed in this runtime")
    except Exception as exc:  # never let a graph break the report
        logger.warning("Metrics graph failed node=%s error_type=%s", host_dir, type(exc).__name__)
        return metrics_graphs.appendix_markdown(None, panels, empty, payload,
                                                unavailable_reason="graph rendering failed")
    return metrics_graphs.appendix_markdown(data_uri, panels, empty, payload)


def _advisor_appendix(store, layout, log_date: str, host_dir: str) -> str | None:
    """APPENDIX 2 body from the node's advisor/advisor.json; None when absent, unparsable or empty."""
    from . import advisor_appendix
    key = layout.observability(log_date, host_dir, "advisor")
    if not store.exists(key):
        return None
    try:
        payload = json.loads(store.get_text(key))
    except (TypeError, ValueError):
        logger.warning("Advisor file unparsable node=%s; APPENDIX 2 (Performance Advisor) skipped", host_dir)
        return None
    index_definitions = None
    idx_key = layout.observability(log_date, host_dir, "index_definitions")
    if store.exists(idx_key):
        try:
            index_definitions = json.loads(store.get_text(idx_key))
        except (TypeError, ValueError):
            index_definitions = None
    body = advisor_appendix.render(payload, index_definitions)
    if body is None:
        logger.info("Advisor file has no customer suggestion/shape node=%s; APPENDIX 2 omitted", host_dir)
    return body


def _trend_appendix(extract, host_dir: str) -> str | None:
    """APPENDIX 4 body (skills/log-trend-graphs): hourly CPU / disk read / disk write of slow operations with
    the top 3 query hashes per bucket, and connections created/closed per bucket. None when the extract has
    neither. Never raises."""
    if not isinstance(extract, dict):
        return None
    try:
        from . import skills
        skill = skills.load_skill_module("log-trend-graphs", "trend_graphs")
    except Exception as exc:  # noqa: BLE001 - a missing skill must not break the report
        logger.warning("Trend appendix skipped node=%s: log-trend-graphs skill not loadable error_type=%s error=%s",
                       host_dir, type(exc).__name__, str(exc)[:200])
        return None
    started = time.monotonic()
    try:
        out = skill.build_appendix(extract, f"Node {host_dir}")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Trend appendix failed node=%s error_type=%s error=%s", host_dir, type(exc).__name__,
                       str(exc)[:200])
        return None
    if out.get("reason"):
        logger.warning("Trend graph not rendered node=%s: %s (tables kept)", host_dir, out["reason"])
    logger.info("Trend appendix node=%s status=%s slow=%s connections=%s elapsed_s=%.1f", host_dir,
                out.get("status"), out.get("slow_status"), out.get("connections_status"), time.monotonic() - started)
    return out.get("markdown")


def _add_appendices(report_md: str, store, layout, log_date: str, host_dir: str, metrics_payload, config,
                    extract=None) -> str:
    """APPENDIX 1 (metrics), APPENDIX 2 (advisor) and APPENDIX 4 (log trends), each only when its data exists."""
    from .report_shape_mapping import append_advisor_appendix, append_metrics_appendix, append_trend_appendix
    if metrics_payload is not None and config.get("metrics_graphs_enabled", True):
        metrics_md = _metrics_appendix(metrics_payload, host_dir)
        if metrics_md:
            report_md = append_metrics_appendix(report_md, metrics_md)
    if config.get("advisor_appendix_enabled", True):
        advisor_md = _advisor_appendix(store, layout, log_date, host_dir)
        if advisor_md:
            report_md = append_advisor_appendix(report_md, advisor_md)
    if extract is not None and config.get("trend_graphs_enabled", True):
        trend_md = _trend_appendix(extract, host_dir)
        if trend_md:
            report_md = append_trend_appendix(report_md, trend_md)
    return report_md


RESOURCE_INSTRUCTIONS = (
    "Per-node metrics are supplied. Include a section titled exactly `## High resource usage investigation` "
    "(before any appendix) with subsections `### A — CPU`, `### B — Memory`, `### C — Disk`, `### D — Cache`. Base it on the "
    "`resource_investigation` document (deterministic rule results; thresholds inside) and on the "
    "occurrence_timestamps of `current` (extractionOccurence.json, UTC). Rules: A) normalized system CPU > 90%, "
    "or > 70% for more than 20 minutes; B) system memory used > 75% — explain using connections (about 1 MB "
    "each, outside the WiredTiger cache: always quote connections × 1 MB and its share of RAM from `at_peak`, "
    "see `memory.connection_memory_rule`), open cursors, global lock/operation queue, and errors/slow "
    "operations at the same time; C) disk "
    "pressure when DISK_QUEUE_DEPTH > 10 on several samples; D) WiredTiger cache at one of its three eviction "
    "triggers (fill 95%, dirty 20%, updates 10%): application threads then help with eviction. Read `evaluation_basis` and each episode's `basis`: "
    "with minute/second granularity every rule uses the average series (SYSTEM_NORMALIZED_CPU_*, DISK_QUEUE_DEPTH) "
    "and MAX_* is context only; with hourly/daily granularity (`coarse_granularity` true, old log days) the peak rules "
    "use the MAX_* series, each episode's `confidence` says whether an average spike confirms sustained load "
    "(`sustained_load`) or it is a `short_peak`, and `average_spikes` lists average-series spikes below the trigger; "
    "say that hourly data cannot time a peak within the hour. Use each episode's `workload` (OPCOUNTER_* incl. "
    "replication, DOCUMENT_METRICS_* versus the day median): `volume_increase` means more operations/documents "
    "explain the rise (name the increased counters, e.g. inserts or docs returned); `no_volume_change` means a "
    "higher cost per operation (scans, query targeting, cache) or contention, so rank query/plan causes first; a "
    "rise of docs returned per read op points to less selective reads. For each triggered rule give the episode window "
    "(UTC and project timezone), the peak, then the plausible causes ranked by evidence (namespace, log "
    "query hash, plan summary, occurrences in the window, duration/cpuNanos/docsExamined/storage bytes read, "
    "co-occurring errors) with confidence. Call causes plausible, never confirmed. If no occurrence falls in "
    "the window say 'source not identified from the available evidence'. For a rule not triggered write one "
    "line with the observed maximum; for status no_data say it was not evaluated and why. Every triggered "
    "rule is also a P0 row in the Prioritized findings table (rule high_resource_usage in priority_decisions). "
    "Before blaming "
    "CPU capacity or an individual query, read each episode's `contention`: when its verdict is "
    "hot_document_contention_likely the first-ranked cause is write contention on one document (conflict "
    "retries burn CPU and hold write tickets), so say so, refer to the write contention section, and do not "
    "recommend a larger tier or an index as the fix. `correlated.unsampled_active_groups` are capped groups "
    "that may have run in the window without a retained sample: mention them as a data limitation. "
    "Cache: the pipeline adds the table of the three limits to `### D — Cache`, so do not repeat it. When "
    "`cache.status` is triggered, investigate every entry of `limits.*.episodes` like a CPU episode and use `at_peak` "
    "(cache read/write rate, tickets, queue, iowait). Fill: look for the operations that read the most into the cache "
    "(scans, poor targeting, working set larger than the cache). Dirty and updates come from writes only: look at "
    "`docs_written_total` and `index_keys_written_total`, bulk loads, TTL deletes, long transactions and slow disk "
    "writes; a read is a victim there, not the cause. When it is not triggered, write one line; `near_episodes` are a "
    "warning, not a P0. A limit with status no_data was not measured: never call it healthy. Never propose changing "
    "the eviction triggers."
)


CONCURRENCY_INSTRUCTIONS = (
    "A `concurrency_findings` document is supplied: deterministic write-contention evaluation of the FULL "
    "occurrence extract (uncapped minute timeline and hot write targets), computed before any size reduction "
    "of `current`. It has precedence over slow-group occurrence samples for times and counts. When "
    "`contention_detected` is true, include a section titled exactly `## Write contention (hot document)` right "
    "after the executive summary: one P1 finding per incident window with verdict "
    "hot_document_contention_likely (start, peak and end UTC and project timezone; namespace, filter fields, "
    "hashed target id, writes, write conflicts and their share of the window, peak writes per minute, ratio "
    "of slow operations and slow-operation CPU versus baseline, apps and query hashes), the mechanism (each "
    "write conflict is a retry that burns CPU and holds a write ticket, so the whole node slows down) and "
    "application-side fixes. Rank it above CPU capacity, index and individual-query causes in the same "
    "window (a triggered high-resource-usage row stays P0 and names this contention as its cause) and say "
    "that a larger tier or an index will not remove it. Never try to reveal hashed target "
    "values. List `coverage.heavy_groups_without_samples_in_windows` as a data limitation. When status is "
    "not_extracted, say in one line that write conflicts were not extracted (older parser), never that "
    "there were none. When `conflict_documents` / `conflict_queries` are present (only when writeConflicts > 0 "
    "were logged), add a 'Conflicting documents' table: namespace, filter fields, hashed target id, query hash "
    "and operation, write conflicts, records with conflicts, max conflicts per record, and for each query the "
    "number of distinct conflicting documents. When they are absent, write no such table: a high write count "
    "or parallel writers without conflicts is not contention."
)
CONTENTION_SECTION_RE = re.compile(r"(?im)^#{1,3}\s*Write contention\b")


def _contention_graph(current: dict, findings: dict, host_dir: str) -> str | None:
    """Embedded (base64 PNG) contention timeline; None when there is no incident window."""
    import base64
    import tempfile
    from pathlib import Path
    from . import concurrency_graphs as cg
    if not (findings or {}).get("incident_windows"):
        return None
    try:
        with tempfile.TemporaryDirectory(prefix="contention-graph-") as tmp:
            png = str(Path(tmp) / "contention.png")
            if not cg.render_png(current, findings, png, f"Node {host_dir} — write contention (log)"):
                return None
            data_uri = "data:image/png;base64," + base64.b64encode(Path(png).read_bytes()).decode("ascii")
    except ImportError:
        return cg.section_markdown(None, findings, "matplotlib is not installed in this runtime")
    except Exception as exc:  # never let a graph break the report
        logger.warning("Contention graph failed node=%s error_type=%s", host_dir, type(exc).__name__)
        return cg.section_markdown(None, findings, "graph rendering failed")
    return cg.section_markdown(data_uri, findings)


def _insert_in_section(report_md: str, section_re, block: str) -> str | None:
    """Insert ``block`` at the end of the first section matching ``section_re`` (before the next
    heading of the same or higher level); None when the section is absent."""
    m = section_re.search(report_md)
    if not m:
        return None
    level = len(report_md[m.start():].split(" ", 1)[0])
    nxt = re.compile(r"(?m)^#{1,%d}\s" % level).search(report_md, m.end())
    pos = nxt.start() if nxt else len(report_md)
    return report_md[:pos].rstrip() + "\n\n" + block.rstrip() + "\n\n" + report_md[pos:].lstrip("\n")


def _add_contention_graph(report_md: str, current: dict, findings, host_dir: str, config: dict) -> str:
    """Optional graph inside `## Write contention` (else `## High resource usage investigation`)."""
    if not findings or not config.get("concurrency_graphs_enabled", True):
        return report_md
    from .resource_investigation import SECTION_RE
    for section_re in (CONTENTION_SECTION_RE, SECTION_RE):
        if section_re.search(report_md):
            block = _contention_graph(current, findings, host_dir)
            return (_insert_in_section(report_md, section_re, block) or report_md) if block else report_md
    return report_md


def _keep_windows(analysis, findings):
    """Occurrence windows kept in full while shrinking: resource episodes + contention incident windows."""
    from datetime import timedelta
    from . import resource_investigation as ri
    windows = ri.episode_windows(analysis) if analysis is not None else []
    for w in (findings or {}).get("incident_windows") or []:
        a, b = ri._ts(w["start_utc"]), ri._ts(w["end_utc"])
        if a and b:
            windows.append((a - timedelta(minutes=5), b + timedelta(minutes=6)))
    return windows


def _observability_analysis(store, layout, log_date, host_dir, config: dict) -> dict | None:
    """Deterministic node observability analysis (index usage, top workload queries, storage growth).

    None when disabled, when no table-producing artifact (index stats, advisor, query stats, coll stats)
    exists for the node and day, or on any error: it must never block the node report.
    """
    if not config.get("observability_analysis_enabled", True):
        return None
    from . import observability_analysis as oa
    try:
        evidence, history, issues = oa.load_evidence(store, layout, log_date, host_dir,
                                                     history_days=int(config.get("observability_history_days", 2)))
        if not evidence:
            return None
        result = oa.build_analysis(evidence, history, issues)
    except Exception as exc:  # noqa: BLE001 - optional evidence
        logger.warning("Observability analysis node=%s failed error_type=%s error=%s; report written without it",
                       host_dir, type(exc).__name__, str(exc)[:200])
        return None
    if not oa.has_tables(result):
        logger.info("Observability analysis node=%s skipped: available=%s has no index/query/collection data",
                    host_dir, result["available"])
        return None
    logger.info("Observability analysis node=%s available=%s indexes=%d top_queries=%d excluded_tooling=%d "
                "collections=%d missing_index_candidates=%d history=%s issues=%d query_stats_scope=%s", host_dir,
                result["available"], len(result["indexes"]), len(result["top_queries"]),
                result["excluded_tooling_queries"], len(result["collections"]),
                len(result["missing_index_candidates"]), sorted(history), len(issues), result["query_stats_scope"])
    return result


def report_node(store, layout, llm, system_prompt, log_date, host_dir, log_name, max_chars,
                config: dict | None = None, rules: dict | None = None) -> dict:
    steps = diag.Steps("node_report", node=host_dir)
    steps.mark("prepare")
    ctx = prepare_node_report(store, layout, log_date, host_dir, log_name, max_chars, config=config, rules=rules)
    steps.mark("model_call", prompt_chars=len(ctx["user"]))
    answer = llm.generate(system_prompt, ctx["user"])
    return finish_node_report(store, layout, ctx, answer, steps=steps)


def prepare_node_report(store, layout, log_date, host_dir, log_name, max_chars,
                        config: dict | None = None, rules: dict | None = None) -> dict:
    """Everything before the model call: evidence, deterministic decisions and the bounded user prompt.

    Split from finish_node_report so a run can send every node prompt in one Batch API request.
    """
    current, cur_key = _load_extract(store, layout, log_date, host_dir, log_name, "extractionOccurence.json")
    if current is None:
        raise FileNotFoundError(cur_key)
    inputs = freshness.report_inputs(store, layout, log_date, host_dir, log_name)
    current_file = "extractionOccurence.json"
    config = config or {}
    rules = rules or priority_rules.load_rules(config)
    from . import resource_investigation as ri
    metrics_payload = _load_metrics(store, layout, log_date, host_dir)
    analysis = None
    if metrics_payload is not None and config.get("resource_investigation_enabled", True):
        analysis = ri.analyze(metrics_payload, current, config)
        logger.info("Resource investigation node=%s triggered=%s cache=%s not_evaluated=%s", host_dir,
                    analysis["triggered"], analysis["cache"]["level"], analysis["cache"]["limits_not_evaluated"])
    findings = None
    if config.get("concurrency_findings_enabled", True):
        from . import concurrency_findings
        # Computed on the FULL extract: the reduction ladder below drops the minute timeline and samples.
        findings = concurrency_findings.summarize(current, config)
        if findings and findings.get("status") == "ok":
            logger.info("Concurrency findings node=%s contention_detected=%s windows=%d hot_documents=%d",
                        host_dir, findings["contention_detected"], len(findings["incident_windows"]),
                        len(findings["hot_documents"]))
    configured_max = max_chars
    max_chars = resolve_max_input_chars(configured_max, analysis is not None)
    logger.info("Report input limit node=%s max_chars=%d (%s)", host_dir, max_chars,
                "configured" if max_chars == configured_max else
                "default with resource investigation" if analysis is not None else "default")
    offline_cves = offline_cve.check(current)
    # Server-version CVEs (offline NVD snapshot); version from the log buildInfo, else config fallback.
    offline_server_cves = offline_cve.check_server(current, fallback_version=config.get("mongodb_server_version"))
    logger.info("Offline MongoDB server CVE check node=%s version=%s status=%s matches=%d", host_dir,
                (offline_server_cves.get("observed_server") or {}).get("version"), offline_server_cves.get("status"),
                offline_server_cves.get("match_count", 0))
    logger.info("Offline driver CVE check node=%s status=%s matches=%d not_covered=%d", host_dir,
                offline_cves.get("status"), offline_cves.get("match_count", 0),
                len(offline_cves.get("drivers_not_covered_by_snapshot") or []))
    baselines, diffs = [], []
    for label, offset, desc in BASELINES:
        bdate = shift(log_date, offset)
        base, bkey = _load_extract(store, layout, bdate, host_dir, log_name, "extractionshort.json")
        if base is None:
            logger.info("No %s baseline for %s/%s at %s", label, host_dir, log_name, bkey)
            continue
        baselines.append((label, bdate, desc, base))
        diffs.append(diffing.compare(current, base, label, bdate))
    diff_doc = {"node": host_dir, "log_name": log_name, "current_date": log_date,
                "baselines_available": [d["label"] for d in diffs],
                "baselines_missing": [l for l, _, _ in BASELINES if l not in {d["label"] for d in diffs}],
                "comparisons": diffs}
    # Deterministic priorities, evaluated on the FULL extract before any size reduction.
    decisions = priority_rules.evaluate(current, rules, diffs, findings, analysis)
    logger.info("Priority rules node=%s version=%s slow=%d auth=%s storage_stats_timeouts=%s contention=%d "
                "high_usage=%s", host_dir,
                decisions.get("rules_version"), len(decisions["slow_operations"]),
                [(a["type"], a["count"], a["priority"] or a["placement"]) for a in decisions["auth_failures"]],
                [(a["type"], a["count"], a["priority"] or a["placement"])
                 for a in decisions.get("storage_stats_timeouts", [])],
                len(decisions["hot_document_contention"]),
                [(d["resource"], d["priority"]) for d in decisions.get("high_resource_usage", [])])

    from . import index_review
    try:  # existing indexes + usage + ESR candidate per slow query, on the FULL extract (small, never reduced)
        review = index_review.document(store, layout, log_date, host_dir, log_name, current, decisions, config)
    except Exception as exc:  # noqa: BLE001 - an index review must never block the node report
        logger.warning("Index review node=%s failed (%s: %s); report written without it", host_dir,
                       type(exc).__name__, str(exc)[:200])
        review = None
    review_json = json.dumps(review, separators=(",", ":"), default=str) if review is not None else None
    observability = _observability_analysis(store, layout, log_date, host_dir, config)
    if observability is not None:
        from . import observability_analysis as oa
        observability_json = json.dumps(oa.prompt_view(observability), separators=(",", ":"), default=str)
        observability_prompt = oa.NODE_PROMPT.strip()

    raw_docs = {"enabled": True}

    def assemble(cur_payload, cur_name, base_payloads):
        docs = [_doc("current", {"date": log_date, "node": host_dir, "log": log_name, "file": cur_name},
                     json.dumps(cur_payload, separators=(",", ":")))]
        for label, bdate, desc, payload in base_payloads:
            docs.append(_doc(label, {"date": bdate, "meaning": desc, "node": host_dir,
                                     "file": "extractionshort.json"},
                             json.dumps(payload, separators=(",", ":"))))
        if diffs:
            docs.append(_doc("precomputed_diff", {}, json.dumps(diff_doc, separators=(",", ":"))))
        docs.append(_doc("offline_mongodb_server_cves", {}, json.dumps(offline_server_cves, separators=(",", ":"))))
        docs.append(_doc("offline_driver_cves", {}, json.dumps(offline_cves, separators=(",", ":"))))
        docs.append(_doc("priority_decisions", {"rules_version": decisions.get("rules_version")},
                         json.dumps(decisions, separators=(",", ":"), default=str)))
        if review_json is not None:
            docs.append(_doc(index_review.DOC_LABEL, {"node": host_dir}, review_json))
        if analysis is not None:
            docs.append(_doc("resource_investigation", {"node": host_dir},
                             json.dumps(analysis, separators=(",", ":"), default=str)))
        if findings is not None:
            docs.append(_doc("concurrency_findings", {"node": host_dir},
                             json.dumps(findings, separators=(",", ":"), default=str)))
        if observability is not None and raw_docs["enabled"]:
            docs.append(_doc("observability_analysis", {"node": host_dir}, observability_json))
        for label, key in (("index_stats", layout.index_stats(log_date, host_dir)),
                           ("query_stats", layout.query_stats(log_date, host_dir))):
            if raw_docs["enabled"] and store.exists(key):
                docs.append(_doc(label, {"node": host_dir}, store.get_text(key)))
        qs_key = layout.query_stats(log_date, host_dir)
        if store.exists(qs_key):
            try:
                qs_data = json.loads(store.get_text(qs_key))
                if not _rank_shapes(qs_data) or (isinstance(qs_data, dict) and qs_data.get("scope") == "cluster"):
                    status = query_stats_status(qs_data) or {
                        "explanation": "Query Shape Insights returned no shape for this node in the log-day window."}
                    docs.append(_doc("query_shape_insights_status", {"node": host_dir},
                                     json.dumps(status, separators=(",", ":"))))
            except (ValueError, TypeError):
                pass
        header = (f"Generate the MongoDB Log Diagnostic report for node `{host_dir}` ({log_name} log), "
                  f"log day {log_date} (Atlas project timezone day). Baselines supplied: "
                  f"{', '.join(d['label'] for d in diffs) or 'none -- omit historical-comparison claims'}.")
        if analysis is not None:
            header += "\n\n" + RESOURCE_INSTRUCTIONS
        if findings is not None:
            header += "\n\n" + CONCURRENCY_INSTRUCTIONS
        if observability is not None and raw_docs["enabled"]:
            header += "\n\n" + observability_prompt
        return header + "\n\n" + "\n\n".join(docs)

    user = assemble(current, current_file, baselines)
    if analysis is not None:
        # Metrics present: the whole report stays on the occurrence extract (never extractionshort.json).
        # Shrink by trimming occurrences outside the high-resource episode windows first.
        windows = _keep_windows(analysis, findings)
        for keep in (200, 50, 10, 0):
            if len(user) <= max_chars:
                break
            current_file = f"extractionOccurence.json (occurrences outside resource episodes capped at {keep}/group)"
            reduced = ri.trim_occurrences(current, windows, keep)
            user = assemble(reduced, current_file, baselines)
        if len(user) > max_chars:
            current_file = "extractionOccurence.json (episode occurrences only, groups capped at 60)"
            reduced = ri.trim_occurrences(current, windows, 0, max_groups=60)
            user = assemble(reduced, current_file, baselines)
        if len(user) > max_chars and baselines:
            baselines = [(l, d, s_, _compact(p)) for l, d, s_, p in baselines]
            user = assemble(reduced, current_file, baselines)
        if len(user) > max_chars and baselines:
            logger.warning("Report input node=%s still %d chars (limit %d); dropping baselines",
                           host_dir, len(user), max_chars)
            baselines = []
            user = assemble(reduced, current_file + ", baselines dropped", [])
    else:
        if len(user) > max_chars:
            short, _ = _load_extract(store, layout, log_date, host_dir, log_name, "extractionshort.json")
            current_file = "extractionshort.json"
            user = assemble(short or current, current_file, baselines)
        if len(user) > max_chars:
            current_file = "extractionshort.json (compacted)"
            user = assemble(_compact(short or current), current_file,
                            [(l, d, s_, _compact(p)) for l, d, s_, p in baselines])
        if len(user) > max_chars and baselines:
            logger.warning("Report input node=%s still %d chars after compaction (limit %d); dropping baselines",
                           host_dir, len(user), max_chars)
            current_file = "extractionshort.json (compacted, baselines dropped)"
            baselines = []
            user = assemble(_compact(short or current), current_file, [])
    if len(user) > max_chars:
        # Raw index/query stats are unbounded; APPENDIX 3 still maps hashes from the stored file. The
        # observability_analysis document goes too: its tables are appended to the report regardless.
        logger.warning("Report input node=%s still %d chars (limit %d); dropping raw index_stats/query_stats "
                       "and observability_analysis",
                       host_dir, len(user), max_chars)
        raw_docs["enabled"] = False
        current_file += ", raw index/query stats omitted"
        base_payloads = [(l, d, s_, _compact(p)) for l, d, s_, p in baselines]
        if analysis is not None:
            user = assemble(ri.trim_occurrences(current, _keep_windows(analysis, findings), 0, max_groups=60),
                            current_file, base_payloads)
        else:
            user = assemble(_compact(_load_extract(store, layout, log_date, host_dir, log_name,
                                                   "extractionshort.json")[0] or current),
                            current_file, base_payloads)
    for groups in (30, 15):
        if len(user) <= max_chars:
            break
        logger.warning("Report input node=%s still %d chars (limit %d); capping groups at %d",
                       host_dir, len(user), max_chars, groups)
        baselines = []
        current_file = f"{current_file.split(' (')[0]} (groups capped at {groups}, baselines and raw stats omitted)"
        if analysis is not None:
            reduced = ri.trim_occurrences(current, _keep_windows(analysis, findings), 0, max_groups=groups)
        else:
            reduced = _load_extract(store, layout, log_date, host_dir, log_name, "extractionshort.json")[0] or current
        user = assemble(_compact(reduced, max_groups=groups), current_file, [])
    if len(user) > max_chars:
        # Bounded last resort: shrink every document (never truncate JSON) instead of failing the node.
        from .report_budget import fit_prompt
        user, budget = fit_prompt(user, max_chars)
        current_file += " (budget-reduced)"
        logger.warning("Report input node=%s reduced %d -> %d chars (limit %d) levels=%s dropped=%s "
                       "largest_before=%s", host_dir, budget["before_chars"], budget["after_chars"],
                       max_chars, budget.get("levels"), budget.get("dropped"), budget["sizes_before"][:4])
    logger.info("Report input node=%s chars=%d current_file=%s baselines=%s",
                host_dir, len(user), current_file, [b[0] for b in baselines])
    return {"user": user, "host_dir": host_dir, "log_name": log_name, "log_date": log_date, "config": config,
            "rules": rules, "current": current, "current_file": current_file, "max_chars": max_chars,
            "baselines": baselines, "diffs": diffs, "diff_doc": diff_doc, "decisions": decisions,
            "analysis": analysis, "findings": findings, "metrics_payload": metrics_payload,
            "offline_cves": offline_cves, "offline_server_cves": offline_server_cves,
            "observability": observability, "inputs": inputs}


def finish_node_report(store, layout, ctx: dict, report_md: str, steps=None) -> dict:
    """Deterministic post-processing and uploads of one generated node report.

    Each step is marked (agent/runtime_diagnostics.py) so the last ``Diag step start`` line before a
    worker death names the step that was running; nothing is uploaded until the end.
    """
    from . import resource_investigation as ri
    host_dir, log_name, log_date = ctx["host_dir"], ctx["log_name"], ctx["log_date"]
    steps = steps or diag.Steps("node_report", node=host_dir)
    steps.mark("priority_rules", answer_chars=len(report_md or ""))
    config, rules, decisions = ctx["config"], ctx["rules"], ctx["decisions"]
    analysis, findings, current = ctx["analysis"], ctx["findings"], ctx["current"]
    offline_cves, offline_server_cves = ctx["offline_cves"], ctx["offline_server_cves"]
    metrics_payload, diffs, diff_doc = ctx["metrics_payload"], ctx["diffs"], ctx["diff_doc"]
    current_file, max_chars, baselines = ctx["current_file"], ctx["max_chars"], ctx["baselines"]
    report_md, rule_result = priority_rules.apply(report_md, decisions, rules)
    # Section numbers are added back by report_order.apply at the end: the section checks below
    # (SECTION_RE, CONTENTION_SECTION_RE) expect un-numbered titles.
    from . import report_order
    report_md = report_order.strip_numbers(report_md)
    if rule_result["removed"]:
        logger.info("Priority rules removed %d finding/action line(s) node=%s", rule_result["removed"], host_dir)
    for fix in rule_result["corrected"]:
        logger.warning("Priority rule corrected node=%s: %s", host_dir, fix)
    for warning in rule_result["warnings"]:
        logger.warning("Priority rule mismatch node=%s: %s", host_dir, warning)
    steps.mark("fallback_sections")
    if analysis is not None and not ri.SECTION_RE.search(report_md):
        logger.warning("Model omitted the resource investigation section node=%s; adding deterministic fallback",
                       host_dir)
        report_md = report_md.rstrip() + "\n\n" + ri.render_markdown(analysis)
    elif analysis is not None:
        report_md = ri.set_cache_section(report_md, analysis)  # computed limits + investigation
    if findings and findings.get("contention_detected") and not CONTENTION_SECTION_RE.search(report_md):
        from . import concurrency_findings
        logger.warning("Model omitted the write contention section node=%s; adding deterministic fallback", host_dir)
        report_md = report_md.rstrip() + "\n\n" + concurrency_findings.render_markdown(findings)
    observability = ctx.get("observability")
    steps.mark("observability_sections", enabled=observability is not None)
    if observability is not None:
        # Deterministic tables win: drop any model-written copy, then append (before the internal-content
        # filter, which removes rows for system namespaces / internal tooling).
        from . import observability_analysis as oa
        report_md, removed_obs = oa.strip_sections(report_md)
        if removed_obs:
            logger.warning("Removed %d model-written observability section(s) node=%s; replaced by the "
                           "deterministic tables", removed_obs, host_dir)
        report_md = oa.append_sections(report_md, observability)
    steps.mark("reported_shapes")
    from .report_shape_mapping import append_reported_shapes
    stats_key = layout.query_stats(log_date, host_dir)
    report_md = append_reported_shapes(
        report_md, current, store.get_text(stats_key) if store.exists(stats_key) else None)
    steps.mark("internal_filter", chars=len(report_md))
    report_md, removed_internal = _strip_internal_content(report_md)
    if removed_internal:
        logger.info("Removed %d internal-only content block(s) from node report", removed_internal)
    steps.mark("cve_status")
    from .report_cve_section import enforce_cve_status, relocate_standalone_cve_status
    report_md, cve_fixes = enforce_cve_status(report_md, offline_server_cves, offline_cves)
    if cve_fixes:
        logger.warning("Corrected CVE status in the report node=%s: %s", host_dir, "; ".join(cve_fixes))
    report_md, relocated_cve = relocate_standalone_cve_status(report_md)
    if relocated_cve:
        logger.info("Removed %d standalone driver-CVE status block(s); CVE details stay in the driver "
                    "section node=%s", relocated_cve, host_dir)
    # APPENDIX 1 (metrics graphs) and APPENDIX 2 (Performance Advisor) only when their data exist;
    # placed ahead of APPENDIX 3 (query forms), after the internal-content filter so the embedded
    # base64 image is never altered (the advisor renderer already omits system namespaces).
    steps.mark("appendices_metrics_graph_and_advisor", metrics=metrics_payload is not None,
               graphs_enabled=config.get("metrics_graphs_enabled", True))
    report_md = _add_appendices(report_md, store, layout, log_date, host_dir, metrics_payload, config,
                                extract=current)
    # Optional write-contention graph (base64 PNG) inside its section, also after the internal filter.
    steps.mark("contention_graph", incident_windows=len((findings or {}).get("incident_windows") or []),
               graphs_enabled=config.get("concurrency_graphs_enabled", True))
    report_md = _add_contention_graph(report_md, current, findings, host_dir, config)
    steps.mark("cve_redact", chars=len(report_md))
    report_md, removed_cves = _redact_unvetted_cves(report_md, {m["cve"] for m in offline_cves["matches"]}
                                                    | {m["cve"] for m in offline_server_cves.get("matches") or []})
    if removed_cves:
        logger.warning("Removed %d CVE ID(s) not in the offline matches node=%s: %s",
                       len(removed_cves), host_dir, ", ".join(removed_cves))
    report_md = browser_links(report_md)  # gs:// links do not open: https://storage.cloud.google.com/
    steps.mark("tracked_issues")  # issues on the way or ignored leave the main findings (plain code, no prompt)
    from . import track
    report_md, tracked = track.apply_node(report_md, config.get("_tracked") or {}, host_dir)
    if tracked:
        logger.info("Tracked issues node=%s: %s", host_dir,
                    ", ".join(f"{'+'.join(i['ids'])}={i['status']}" for i in tracked))
    steps.mark("report_order")
    report_md, order_info = report_order.apply(report_md, findings, config)
    logger.info("Node report sections ordered node=%s moved=%s dropped=%s write_conflicts=%s query_hash_rows=%d",
                host_dir, order_info["moved"], order_info["dropped"], order_info["write_conflicts_total"],
                order_info["query_hash_rows"])
    steps.mark("upload", chars=len(report_md))
    uploads = {"report": store.put_text(layout.report(log_date, host_dir, log_name, "report.md"),
                                        report_md, "text/markdown; charset=utf-8")}
    if analysis is not None:
        uploads["resource_investigation"] = store.put_text(
            layout.report(log_date, host_dir, log_name, "resource-investigation.json"),
            json.dumps(analysis, indent=2, default=str), "application/json")
    if findings is not None:
        uploads["concurrency_findings"] = store.put_text(
            layout.report(log_date, host_dir, log_name, "concurrency-findings.json"),
            json.dumps(findings, indent=2, default=str), "application/json")
    if diffs:
        uploads["diff"] = store.put_text(layout.report(log_date, host_dir, log_name, "diff.json"),
                                         json.dumps(diff_doc, indent=2), "application/json")
    uploads["priority_decisions"] = store.put_text(
        layout.report(log_date, host_dir, log_name, "priority-decisions.json"),
        json.dumps({**decisions, "enforcement": rule_result}, indent=2, default=str), "application/json")
    track.save_items(store, layout.report(log_date, host_dir, log_name, track.FILE), tracked)
    if ctx.get("inputs"):  # after the report: a run stopped in between writes it again, never keeps an old one
        store.put_text(layout.report(log_date, host_dir, log_name, freshness.REPORT_INPUTS),
                       json.dumps(ctx["inputs"], indent=2), "application/json")
    steps.done()
    logger.info("Node report stored node=%s/%s uri=%s", host_dir, log_name, uploads["report"])
    return {"node": host_dir, "log_name": log_name, "current_file": current_file, "max_input_chars": max_chars,
            "baselines": [b[0] for b in baselines], "offline_driver_cves": offline_cves,
            "offline_mongodb_server_cves": offline_server_cves,
            "resource_investigation": analysis["triggered"] if analysis is not None else None,
            "contention_detected": bool(findings and findings.get("contention_detected")),
            "priority_rules_version": decisions.get("rules_version"),
            "priority_rule_corrections": rule_result["corrected"],
            "priority_rule_warnings": rule_result["warnings"],
            "uploads": uploads, "report_md": report_md, "priority_decisions": decisions, "tracked": tracked}


# Only include aggregated shape metrics; never pass query filters or literal values to the model.
_SHAPE_FIELDS = ("namespace", "ns", "database", "collection", "command", "queryShapeHash",
                 "queryHash", "execCount", "avgWorkingMillis", "docsExaminedRatio", "docsExamined",
                 "docsReturned", "keysExamined", "bytesRead", "totalExecMicros")
_METRIC_FIELDS = ("sum", "avg", "max", "total", "value")


def _safe_scalar(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str) and len(value) < 160 and not any(c in value for c in "{}\n\r"):
        return value
    return None


def _shape_records(obj, depth=0):
    if depth > 8:
        return
    if isinstance(obj, list):
        for item in obj:
            yield from _shape_records(item, depth + 1)
    elif isinstance(obj, dict):
        if any(k in obj for k in ("queryShapeHash", "docsExaminedRatio", "avgWorkingMillis")) or (
                "metrics" in obj and ("key" in obj or "namespace" in obj)):
            yield obj
            return
        for value in obj.values():
            if isinstance(value, (list, dict)):
                yield from _shape_records(value, depth + 1)


def _shape(record):
    result = {}
    sources = [record]
    if isinstance(record.get("key"), dict):
        sources += [record["key"], record["key"].get("queryShape", {})]
    if isinstance(record.get("metrics"), dict):
        sources.append(record["metrics"])
    for source in sources:
        if not isinstance(source, dict):
            continue
        for field in _SHAPE_FIELDS:
            value = source.get(field)
            if field in ("namespace", "ns", "database", "collection", "command", "queryShapeHash", "queryHash"):
                value = _safe_scalar(value)
            elif isinstance(value, dict):
                value = {k: value[k] for k in _METRIC_FIELDS
                         if isinstance(value.get(k), (int, float)) and not isinstance(value[k], bool)}
            elif isinstance(value, bool) or not isinstance(value, (int, float)):
                value = None
            if value is not None and field not in result:
                result[field] = value
    return result


def _metric_number(value):
    if isinstance(value, dict):
        return max((v for v in value.values() if isinstance(v, (int, float))), default=0)
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def _rank_shapes(data):
    shapes = [_shape(r) for r in _shape_records(data)]
    shapes = [s for s in shapes if s]
    shapes.sort(key=lambda s: (_metric_number(s.get("docsExaminedRatio")),
                               _metric_number(s.get("avgWorkingMillis")),
                               _metric_number(s.get("execCount"))), reverse=True)
    return shapes


def query_stats_status(data) -> dict:
    """Compact, deterministic explanation of an empty Query Shape Insights file."""
    if not isinstance(data, dict):
        return {}
    diagnostics = data.get("diagnostics") if isinstance(data.get("diagnostics"), dict) else {}
    payload = data.get("data") if isinstance(data.get("data"), dict) else {}
    collection = payload.get("queryStatsCollection") if isinstance(payload.get("queryStatsCollection"), dict) else {}
    out = {k: diagnostics[k] for k in ("reason", "explanation", "per_process_summaries", "cluster_wide_summaries",
                                         "process_type", "fallback") if diagnostics.get(k) is not None}
    if data.get("scope") == "cluster":
        out["scope"] = "cluster"
        out["attribution_note"] = data.get("attribution_note") or (
            "Cluster-wide Query Shape Insights: not attributable to a single node.")
    if collection:
        out["collection_mode"] = collection.get("mode")
        if collection.get("rateLimitPerSecond") is not None:
            out["rate_limit_per_second"] = collection["rateLimitPerSecond"]
    return out


def summarize_query_stats(store, layout, log_date, nodes, limit=15):
    output = []
    cluster_copy = None
    for host in sorted({host for host, _ in nodes}):
        key = layout.query_stats(log_date, host)
        index_available = store.exists(layout.index_stats(log_date, host))
        if not store.exists(key):
            output.append({"node": host, "status": "not_collected", "index_stats_available": index_available})
            continue
        try:
            data = json.loads(store.get_text(key))
            shapes = _rank_shapes(data)
            if isinstance(data, dict) and data.get("scope") == "cluster":
                # Same cluster-wide list copied to every node: listed once under node "cluster".
                item = {"node": host, "status": "cluster_wide_copy", "index_stats_available": index_available,
                        "shapes_found": len(shapes), **query_stats_status(data)}
                if cluster_copy is None and shapes:
                    cluster_copy = shapes
            else:
                item = {"node": host, "status": "available" if shapes else "empty",
                        "index_stats_available": index_available,
                        "shapes_found": len(shapes), "top_shapes": shapes[:limit]}
                if not shapes:
                    item.update(query_stats_status(data))
            output.append(item)
        except (ValueError, TypeError) as exc:
            output.append({"node": host, "status": "invalid_query_stats",
                           "index_stats_available": index_available, "error_type": type(exc).__name__})
    cluster_key = getattr(layout, "cluster_query_stats", None)
    cluster_key = cluster_key(log_date) if cluster_key else None
    if cluster_key and store.exists(cluster_key):
        try:
            shapes = _rank_shapes(json.loads(store.get_text(cluster_key)))
            output.append({"node": "cluster", "scope": "cluster", "status": "available" if shapes else "empty",
                           "note": "Cluster-wide Query Shape Insights (on sharded clusters collected on mongos); "
                                   "not attributable to a single shard node.",
                           "shapes_found": len(shapes), "top_shapes": shapes[:limit]})
        except (ValueError, TypeError) as exc:
            output.append({"node": "cluster", "scope": "cluster", "status": "invalid_query_stats",
                           "error_type": type(exc).__name__})
    elif cluster_copy:
        output.append({"node": "cluster", "scope": "cluster", "status": "available",
                       "note": "Cluster-wide Query Shape Insights (copied to the node files); "
                               "not attributable to a single node.",
                       "shapes_found": len(cluster_copy), "top_shapes": cluster_copy[:limit]})
    return output


# Remove internal-only material from customer-facing Markdown even if the model emits it.
# The filter intentionally targets known Atlas-managed component names, internal markers, and
# system namespaces; it does not broadly remove ordinary mentions of MongoDB Atlas or customer software.
_INTERNAL_REPORT_RE = re.compile(
    r"\binternal\b|"
    r"\batlas[\s-]+managed\b|"
    r"\bplatform[\s-]+operations?\b|\bsystem[\s-]+namespaces?\b|"
    r"\b(?:mongot|automation[\s-]+agent|monitoring[\s-]+module)\b|"
    r"\batlas[\s-]+(?:automation|monitoring)(?:[\s-]+(?:agent|module|client|service))?\b|"
    r"\batlas[\s-]+search[\s-]+(?:java[\s-]+)?driver\b|"
    r"__mdb_internal(?:_[\w.$-]*)?|"
    r"(?:^|[\s`])(?:admin|config)\.system(?:\.[\w.$-]+)?|"
    r"(?:^|[\s`])local\.oplog\.rs\b",
    re.I,
)
_HEADING_RE = re.compile(r"^\s*(#{1,6})\s+.*$")
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]\s+|\d+[.)]\s+)")


def _strip_internal_content(markdown: str) -> tuple[str, int]:
    """Drop internal-only paragraphs, list items, table rows, and titled sections."""
    blocks = re.split(r"\n[ \t]*\n", markdown.strip()) if markdown.strip() else []
    kept: list[str] = []
    removed = 0
    skip_heading_level: int | None = None

    for block in blocks:
        lines = block.splitlines()
        if not lines:
            continue
        first_heading = _HEADING_RE.match(lines[0])
        if skip_heading_level is not None:
            if first_heading and len(first_heading.group(1)) <= skip_heading_level:
                skip_heading_level = None
            else:
                removed += 1
                continue
        if first_heading and _INTERNAL_REPORT_RE.search(lines[0]):
            skip_heading_level = len(first_heading.group(1))
            removed += 1
            continue

        # Preserve valid tables while removing only rows containing internal-only content.
        if len(lines) >= 2 and all(line.lstrip().startswith("|") for line in lines):
            table_lines = []
            for idx, line in enumerate(lines):
                if idx < 2 and _INTERNAL_REPORT_RE.search(line):
                    table_lines = []
                    removed += 1
                    break
                if idx >= 2 and _INTERNAL_REPORT_RE.search(line):
                    removed += 1
                    continue
                table_lines.append(line)
            if table_lines and len(table_lines) > 2:
                kept.append("\n".join(table_lines))
            elif table_lines:
                removed += 1
            continue

        # Drop offending bullets independently so unrelated customer findings survive.
        if _LIST_ITEM_RE.match(lines[0]):
            items: list[list[str]] = []
            for line in lines:
                if _LIST_ITEM_RE.match(line) or not items:
                    items.append([line])
                else:
                    items[-1].append(line)
            safe_items = []
            for item in items:
                text = "\n".join(item)
                if _INTERNAL_REPORT_RE.search(text):
                    removed += 1
                else:
                    safe_items.append(text)
            if safe_items:
                kept.append("\n".join(safe_items))
            continue

        # Preserve supported customer facts in a paragraph while dropping only the
        # sentence that names an internal component or makes an internal-only claim.
        sentences = re.split(r"(?<=[.!?])\s+", block)
        safe_sentences = []
        dropped_sentences = 0
        for sentence in sentences:
            if _INTERNAL_REPORT_RE.search(sentence):
                dropped_sentences += 1
            elif sentence.strip():
                safe_sentences.append(sentence.strip())
        if dropped_sentences:
            removed += dropped_sentences
            if safe_sentences:
                kept.append(" ".join(safe_sentences))
            continue
        kept.append(block)

    result = "\n\n".join(kept).strip()
    if not result:
        result = "No customer-facing findings could be substantiated from the supplied evidence."
    return result + "\n", removed


_DATA_URI_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(data:image/[a-z+]+;base64,[A-Za-z0-9+/=]+\)")


def _summary_input(report_md: str) -> str:
    """Node report given to the cluster model: no embedded image, no issue the team already tracks."""
    from . import track
    return track.without_sections(_without_embedded_images(report_md))


def _without_embedded_images(markdown: str) -> str:
    """Replace base64-embedded images (APPENDIX 1) by a placeholder before sending a report to a model."""
    return _DATA_URI_IMAGE_RE.sub(lambda m: f"[embedded image omitted: {m.group(1)[:120]}]", markdown)


_CVE_ID_RE = re.compile(r"\bCVE-\d{4}-\d{4,}\b", re.I)


def _report_cves(reports) -> set[str]:
    """CVE IDs present in the node reports. Those reports were already restricted to the offline
    server/driver matches (_redact_unvetted_cves), so they are the only CVEs a cluster summary may cite."""
    return {c.upper() for r in reports for c in _CVE_ID_RE.findall(r.get("report_md") or "")}


def _validate_customer_summary(text: str, allowed: set[str] | None = None) -> str:
    """Keep CVE IDs that come from the node reports; replace any other CVE ID instead of failing.

    A CVE that no node report contains was invented or taken from outside the offline matches.
    """
    summary, removed = _redact_unvetted_cves(text, allowed or set())
    if removed:
        logger.warning("Removed %d CVE ID(s) from the cluster summary that no node report contains: %s",
                       len(removed), ", ".join(removed))
    return summary


CLUSTER_LAYOUT = (
    "LAYOUT: the cluster summary has exactly two sections: `## Executive summary` then `## Prioritized "
    "findings` (the findings table). Write no other section: no software or driver version compatibility, "
    "no CVE review, no resource and capacity review, no query/latency analysis, no action plan and no "
    "appendix; the details stay in the node reports. Every finding (slow query, error, resource, CVE, "
    "version or capacity issue) is one row of the findings table. The pipeline adds the trend, index-health, "
    "related-documents, notification-preview and query-shape sections itself. "
)

CLUSTER_PROMPT = (
    "Begin with a short ## Executive summary before the findings table: "
    "three observed or plausible customer risks, the top immediate actions, "
    "and the main uncertainty or missing evidence. Do not assert unverified impact. "
    "Never list P3 (low urgency) findings in the executive summary: the pipeline shows only their count. "
    + CLUSTER_LAYOUT +
    "Write a concise customer-facing Markdown cluster summary. Prioritize confirmed or plausible "
    "customer-facing availability, application query latency, query-shape regressions, and indexing "
    "candidates. Completely omit Atlas-internal or Atlas-managed components, services, agents, platform "
    "operations, their names, and their driver/CVE findings, even as exclusions or uncertain hypotheses. "
    "If logs show a customer-relevant symptom but its source is unknown, report only the symptom and say "
    "the source is not identified; do not speculate about internal systems. Keep every table row short "
    "and clear: the issue and the proposed action briefly, the key evidence (node/namespace/metric), impact, "
    "affected customer application if attributable (otherwise say application attribution unknown) and "
    "confidence. The detailed analysis stays in the node reports: do not copy "
    "their explanations. Query Shape Insights may use a recent lookback rather than the "
    "log day: don't claim same-day timing without timestamps. Rank customer query shapes by work, "
    "latency, volume and documents examined per returned document. For each slow-query item keep from the node "
    "reports where it runs (read preference and PRIMARY/SECONDARY) and whether the proposed index replaces an "
    "existing one; never propose two indexes for one query shape across nodes. Treat high scan ratio as an index "
    "candidate, not proof of missing index; require explain and index inventory before asserting an "
    "index is missing or naming a key order. Change streams, $natural, oplog, admin, and "
    "__mdb_internal_search are not evidence of a missing customer index. If shapes/indexStats are "
    "inconclusive, say 'No index gap verified from available evidence' and say what to collect. "
    "Memory findings: keep the connection memory cost from the node reports (connections × about 1 MB each, "
    "outside the WiredTiger cache, and its share of RAM); never recommend more RAM or a larger tier for high "
    "memory without stating it. "
    "GROUP ACROSS NODES: one issue is one item, however many nodes report it. The same query shape (query "
    "hash), error code/type, resource alert, contention window, index or CVE seen on several nodes is ONE "
    "priority item and ONE findings-table row whose Nodes lists every affected node, with the highest "
    "priority among them and the per-node numbers in its evidence (e.g. 'node-a: 6,120; node-b: 4,310'); "
    "never write one item or row per node for the same issue. Keep a finding attributed to its node only "
    "when it is seen on that node alone. "
"Use only supplied node reports and bounded query evidence; do not invent metrics or CVEs. "
    "CVEs: cite only CVE IDs that appear in the node reports, with the node report's wording. MongoDB "
    "server CVE matches go in one consolidated table row: CVE, severity, the server version(s) and nodes "
    "matched, and the patch target to confirm (on Atlas: confirm the version and schedule the maintenance "
    "window); call them version-range matches, never proof of exploitation. Driver CVE matches: only as "
    "the node report states them, with application attribution only when the node report verifies it. "
    "Do not instruct customers to change vendor-managed platform components. State n-1/n-8 trends only if "
    "present. Do not fill a quota of actions. Never expose credentials, IPs or query literals. "
    "Query-shape evidence with status 'empty' is not proof of a healthy workload: state its reason/explanation "
    "in one sentence. An item with scope 'cluster' holds cluster-wide (mongos) shapes; use it for query-shape "
    "conclusions without attributing those shapes to a specific shard node. "
) + _notifications.TABLE_INSTRUCTIONS

TREND_INSTRUCTIONS = (
    "A `trend_alerts` document lists, deterministically, problems that are new versus BOTH n-1 and n-8 or "
    "at least +{pct:g}% above n-1 or n-8: unindexed (COLLSCAN) or poorly indexed queries, in-memory sorts, "
    "error groups and aggregate signals. The pipeline inserts the section `## New or sharply increasing "
    "issues (vs n-1 and n-8)` with the exact table right after your executive summary: do not write that "
    "section or repeat its table. Mention the most important new or increasing items in the executive "
    "summary and the priorities with their exact numbers; call them changes versus the baselines, not "
    "proven causes, and keep index wording as candidates to validate."
)


CLUSTER_SUMMARY_SOURCES = ("extract", "node_reports", "both")
NODE_REPORTS_SUMMARY_FILE = "cluster-summary.from-node-reports.md"

NODE_REPORTS_ONLY_INSTRUCTIONS = (
    "SOURCE RESTRICTION: this summary is built ONLY from the per-node report Markdown files below "
    "(each already analysed its extract, n-1/n-8 baselines, query statistics and metrics). No raw "
    "extraction, trend table or separate query-shape evidence is supplied. Consolidate across nodes: "
    "merge findings that appear on several nodes into one cluster-level item and list the nodes, keep "
    "node-specific findings attributed to their node, and resolve or flag contradictions between "
    "reports. Copy numbers exactly as the node reports state them; never recompute, add up or "
    "extrapolate. Mention n-1/n-8 changes only where a node report states them. Do not "
    "repeat appendices; refer to them by node."
)


def _run_notifications(config: dict, log_date: str, store) -> dict | None:
    """P0 -> Jira / P1 -> Slack after the cluster reports exist. Never fails the report stage."""
    from . import notifications
    if not notifications.enabled(config):
        notifications.log_slack_skip_for_config(
            config, log_date, "notifications_disabled",
            "Notifications are disabled (MONGODB_LOG_DIAG_JIRA_MODE=off and MONGODB_LOG_DIAG_SLACK_MODE=off): "
            "the notification step is not run")
        return None
    if not config.get("notify_after_report", True):
        notifications.log_slack_skip_for_config(
            config, log_date, "notify_after_report_off",
            "MONGODB_LOG_DIAG_NOTIFY_AFTER_REPORT=false: notifications are not run after the report; "
            "run the notify stage (stage=notify) to send them")
        return None
    try:
        # The report stage exports the PDFs itself, once, after Related documents (last write of the day).
        result = notifications.run({**config, "_pdf_export_after_notify": False}, log_date, store=store)
    except Exception as exc:
        logger.exception("Notifications failed")
        notifications.log_slack_skip_for_config(config, log_date, "notifications_failed",
                                                f"Notification step failed: {str(exc)[:300]}")
        return {"status": "failed", "error": str(exc)[:500]}
    return {k: result.get(k) for k in ("status", "environment", "jira_mode", "slack_mode", "uri")}


def _refresh_related(config: dict, store, layout, log_date: str, notified: dict | None = None) -> None:
    """(Re)write the Related documents section of the stored cluster summaries (never the node reports).

    Always runs when the day has a cluster summary, whatever the notification settings or result and
    whatever ``CLUSTER_SUMMARY_LINKS`` (which only controls the small numbered links in the text): the
    section lists the node reports and the notification files, or says why there is none.
    Idempotent (a summary is rewritten only when the section changes)."""
    try:
        failed = notified if (notified or {}).get("status") == "failed" else None
        summary_links.update_related_documents(store, layout, log_date, failed)
    except Exception as exc:
        logger.warning("Related documents section skipped error_type=%s", type(exc).__name__)


def _export_pdf(config: dict, store, log_date: str, manifest: dict | None = None) -> None:
    """PDF copies of the day's reports under cluster/reports/pdf/ (MONGODB_LOG_DIAG_PDF_EXPORT, default on)."""
    from . import report_pdf_export
    if not report_pdf_export.enabled(config):
        return
    result = report_pdf_export.run_safely(config, log_date, store=store)
    if isinstance(manifest, dict) and result:
        manifest["pdf_export"] = {k: v for k, v in result.items() if k != "skipped"}


def _cluster_summary_source(config: dict) -> str:
    value = str(config.get("cluster_summary_source") or "extract").strip().lower().replace("-", "_")
    if value not in CLUSTER_SUMMARY_SOURCES:
        logger.warning("Unknown cluster_summary_source=%r; using 'extract'", value)
        return "extract"
    return value


def _priority_context(results, rules: dict | None) -> tuple[dict | None, str, str]:
    """Merged node decisions + the rules text and document for a cluster-summary prompt."""
    if not rules:
        return None, "", ""
    merged = priority_rules.merge_decisions([r.get("priority_decisions") for r in results], rules)
    if not (merged["slow_operations"] or merged["auth_failures"] or merged.get("storage_stats_timeouts")
            or merged["hot_document_contention"]
            or merged["high_resource_usage"]):
        return None, "", ""
    return (merged, "\n\n" + priority_rules.render_prompt(rules),
            "\n\n" + _doc("priority_decisions", {"scope": "cluster"},
                          json.dumps(merged, separators=(",", ":"), default=str)))


def _link_context(config: dict, results) -> tuple["summary_links.SectionIndex | None", str, str]:
    """Node report section ids for the cluster-summary prompt (small numbered links to the detail)."""
    if not summary_links.enabled(config):
        return None, "", ""
    from . import track
    index = summary_links.SectionIndex([{**r, "report_md": track.without_sections(r["report_md"])} for r in results])
    if not index.sections:
        return index, "", ""
    return (index, " " + summary_links.INSTRUCTIONS,
            "\n\n" + _doc("node_report_sections", {"ids": f"R1-R{len(index.sections)}"}, index.prompt_doc()))


# Executive-summary heading forms the model really writes. The node reports it reads use the numbered
# "## 1. Executive summary"; the former strict check (only "#"/"## Executive summary" in the first 1200
# chars) rejected that twice and raised, which aborted the whole report stage right after "Trend alerts".
_EXEC_SUMMARY_ANY = re.compile(
    r"(?im)^[ \t]{0,3}(?:#{1,6}[ \t]*(?:\*\*|__)?|\*\*|__)[ \t]*(?:\d+[.)][ \t]*)?Executive[ \t]+summary\b[^\n]*$")
_EXEC_SUMMARY_PREFIX = re.compile(
    r"(?i)^[ \t]*(?:#{1,6}[ \t]*)?(?:\*\*|__)?[ \t]*(?:\d+[.)][ \t]*)?Executive[ \t]+summary[ \t]*:?[ \t]*(?:\*\*|__)?[ \t]*:?[ \t]*")
_EXEC_SUMMARY_WINDOW = 4000
MISSING_EXEC_SUMMARY = ("## Executive summary\n\n_The model did not write an executive summary for this run; "
                        "see the prioritized findings below and the node reports._\n\n")


def _strip_outer_fence(text: str) -> str:
    """A whole answer wrapped in ```markdown ... ``` (Gemini does it now and then) loses the fence."""
    m = re.match(r"\s*```(?:markdown|md)?[ \t]*\n(.*?)\n?```\s*$", text, re.S | re.I)
    return m.group(1) if m and "```" not in m.group(1) else text


def _headings(text: str, limit: int = 8) -> list[str]:
    """First Markdown headings (truncated) for logs: shows what the model wrote instead of the expected one."""
    return [h[:60] for h in re.findall(r"(?m)^[ \t]{0,3}#{1,6}[^\n]*", text or "")[:limit]]


def normalize_executive_summary(text: str) -> tuple[str, str | None]:
    """(text, how) with a canonical ``## Executive summary`` heading near the top, or (text, None).

    ``how`` is ``exact`` (already canonical), ``normalized`` (numbered, H3+, bold... rewritten) or None.
    """
    text = _strip_outer_fence(text or "")
    if _SUMMARY_HEADING.search(text[:_EXEC_SUMMARY_WINDOW]):
        return text, "exact"
    m = _EXEC_SUMMARY_ANY.search(text[:_EXEC_SUMMARY_WINDOW])
    if not m:
        return text, None
    line = m.group(0)
    rest = _EXEC_SUMMARY_PREFIX.sub("", line, count=1).strip()
    if line.lstrip().startswith("#") or not rest:
        heading = "## Executive summary"  # a heading suffix ("— cluster x") is dropped
    else:
        heading = "## Executive summary\n\n" + rest  # "**Executive summary:** text" keeps its text
    return text[:m.start()] + heading + text[m.end():], "normalized"


# Model-written sections of the cluster summary (CLUSTER_LAYOUT); the pipeline adds its own sections later.
_SUMMARY_KEEP_RE = re.compile(r"executive summary|prioritized findings|prioritised findings", re.I)


def _keep_summary_sections(summary: str) -> tuple[str, list[str]]:
    """Drop every model-written H2 section except the executive summary and the prioritized findings.

    Kept unchanged when no ``Prioritized findings`` section holds a table: the notification parser then
    needs the P0-P3 headings/bullets wherever the model wrote them. Returns (markdown, dropped titles)."""
    lines = summary.splitlines()
    heads = [(i, m.group(2).strip()) for i, line in enumerate(lines)
             if (m := re.match(r"^(#{1,2})\s+(.*?)\s*#*\s*$", line)) and len(m.group(1)) == 2]
    findings = [i for i, t in heads if re.search(r"prioriti[sz]ed findings", t, re.I)]
    if not findings:
        return summary, []
    end_of = {i: (heads[k + 1][0] if k + 1 < len(heads) else len(lines)) for k, (i, _) in enumerate(heads)}
    if not any("|" in ln for i in findings for ln in lines[i:end_of[i]]):
        return summary, []
    out, dropped, skip, fence = [], [], False, False
    starts = dict(heads)
    for i, line in enumerate(lines):
        if line.lstrip().startswith(("```", "~~~")):
            fence = not fence
        if not fence and i in starts:
            skip = not _SUMMARY_KEEP_RE.search(starts[i])
            if skip:
                dropped.append(starts[i][:80])
        if not skip:
            out.append(line)
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).rstrip() + "\n"
    return text, dropped


def _finish_cluster_summary(llm, system: str, user: str, trend_md: str | None = None,
                            allowed_cves: set[str] | None = None, decisions: dict | None = None,
                            rules: dict | None = None, links=None, variant: str = "extract",
                            require_exec_summary: bool = False, steps=None, reports=None,
                            p3_count: bool = False, tracked=None) -> str:
    """Shared generation, executive-summary retry and customer-safety validation.

    ``p3_count`` (CLUSTER_SUMMARY_P3=count, the default of the report stage) replaces the P3 rows of the
    findings table by one count line before the query-shape appendix, so P3 shapes are not appended either.

    Without an executive summary after one retry, a placeholder section is added (logged as a warning)
    instead of failing the report stage; ``require_exec_summary`` (MONGODB_LOG_DIAG_CLUSTER_SUMMARY_REQUIRE_
    EXEC_SUMMARY=true) restores the former ValueError.
    """
    from . import trend_alerts
    steps = steps or diag.Steps("cluster_summary", node=variant)
    steps.mark("model_call", system_chars=len(system), user_chars=len(user))
    started = time.monotonic()
    summary, how = normalize_executive_summary(llm.generate(system, user))
    logger.info("Cluster summary model answer variant=%s attempt=1 chars=%d elapsed_s=%.1f executive_summary=%s "
                "headings=%s", variant, len(summary), time.monotonic() - started, how or "missing", _headings(summary))
    if how is None:
        logger.warning("Cluster summary variant=%s has no executive summary heading in its first %d chars: "
                       "retrying once", variant, _EXEC_SUMMARY_WINDOW)
        steps.mark("model_call_retry", reason="no_executive_summary")
        started = time.monotonic()
        summary, how = normalize_executive_summary(llm.generate(
            system + " REQUIRE the heading ## Executive summary at the top. "
            "Keep all conclusions grounded in the same supplied evidence.", user))
        logger.info("Cluster summary model answer variant=%s attempt=2 chars=%d elapsed_s=%.1f executive_summary=%s "
                    "headings=%s", variant, len(summary), time.monotonic() - started, how or "missing",
                    _headings(summary))
    if how is None:
        if require_exec_summary:
            raise ValueError("Cluster summary omitted its required executive summary")
        logger.warning("Cluster summary variant=%s still has no executive summary after the retry: adding a "
                       "placeholder section (MONGODB_LOG_DIAG_CLUSTER_SUMMARY_REQUIRE_EXEC_SUMMARY=true fails "
                       "instead)", variant)
        summary = MISSING_EXEC_SUMMARY + summary.lstrip()
    elif how == "normalized":
        logger.info("Cluster summary variant=%s executive summary heading normalized to '## Executive summary'",
                    variant)
    summary, dropped = _keep_summary_sections(summary)
    if dropped:
        logger.info("Cluster summary variant=%s kept only the executive summary and the findings table; "
                    "dropped %d section(s): %s", variant, len(dropped), "; ".join(dropped))
    elif not re.search(r"(?im)^##\s+prioriti[sz]ed findings", summary):
        logger.warning("Cluster summary variant=%s has no '## Prioritized findings' section: other sections kept",
                       variant)
    if trend_md:
        steps.mark("trend_section")
        summary = trend_alerts.place_section(summary, trend_md)
    if decisions and rules:
        steps.mark("priority_rules")
        # The cluster summary feeds P0 -> Jira / P1 -> Slack: never trust the model's priority here.
        summary, res = priority_rules.apply(summary, decisions, rules)
        for fix in res["corrected"]:
            logger.warning("Priority rule corrected cluster summary: %s", fix)
        for warning in res["warnings"]:
            logger.warning("Priority rule mismatch in cluster summary: %s", warning)
    steps.mark("group_findings")
    # One row per issue: the same finding seen on several nodes becomes one row listing all its nodes.
    summary, grouped = finding_groups.group_rows(summary)
    for group in grouped:
        logger.info("Cluster summary grouped %d rows of one issue priority=%s nodes=%s identity=%s",
                    group["rows"], group["priority"], ",".join(group["nodes"]), group["identity"])
    if tracked is not None:
        steps.mark("tracked_issues")
        summary = tracked.take_out(summary, decisions)
    steps.mark("actions")
    summary, filled = summary_findings.ensure_actions(summary)
    for fix in filled:
        logger.info("Cluster summary %s row had no clear action (%r): default %s action added",
                    fix["priority"], fix["was"][:80], fix["kind"])
    if p3_count:
        steps.mark("p3_count")
        summary, removed = summary_findings.collapse_p3(summary)
        if removed:
            logger.info("Cluster summary variant=%s: %d P3 row(s) replaced by their count "
                        "(MONGODB_LOG_DIAG_CLUSTER_SUMMARY_P3=rows lists them)", variant, removed)
    steps.mark("internal_filter", chars=len(summary))
    summary, removed_internal = _strip_internal_content(summary)
    if removed_internal:
        logger.info("Removed %d internal-only content block(s) from cluster summary", removed_internal)
    steps.mark("cve_validate")
    summary = _validate_customer_summary(summary, allowed_cves)
    if reports:
        steps.mark("query_shapes")
        summary = _add_query_shapes(summary, reports, variant)
    if links is not None:
        steps.mark("links")
        summary, linked = summary_links.add_links(summary, links)
        logger.info("Cluster summary node-report links=%d", linked)
    if tracked is not None:
        summary = tracked.add_section(summary)
    steps.mark("upload", chars=len(summary))
    return summary


def _p3_count(config: dict) -> bool:
    """P3 findings shown as a count in the cluster summary, unless listed on purpose or notified."""
    reason = summary_findings.keep_p3_rows(config)
    if reason:
        logger.info("Cluster summary lists every P3 row: %s", reason)
    return reason is None


def _add_query_shapes(summary: str, reports, variant: str) -> str:
    """``## Query shapes of the findings``: the redacted forms (APPENDIX 3 of the node reports) of the query hashes
    the summary cites. Never fails the summary."""
    try:
        shapes = query_shapes.collect(reports)
        summary, listed = query_shapes.apply(
            summary, shapes, exclude=lambda e: bool(_INTERNAL_REPORT_RE.search(" " + e.get("namespace", ""))))
        logger.info("Cluster summary query shapes variant=%s listed=%d known=%d", variant, listed, len(shapes))
    except Exception as exc:  # noqa: BLE001 - optional section
        logger.warning("Cluster summary query shapes skipped variant=%s error_type=%s", variant, type(exc).__name__)
    return summary


def cluster_summary_from_node_reports(store, layout, llm, config: dict, log_date: str, results,
                                      rules: dict | None = None,
                                      link_context=None, tracked=None) -> str:
    """Alternative cluster summary whose only input is the stored node report.md files.

    Written next to cluster-summary.md so both versions can be compared; no extract, trend or
    query-stats file is read.
    """
    body = "\n\n".join(_doc("node_report", {"node": r["node"], "log": r["log_name"]},
                            _summary_input(r["report_md"])) for r in results)
    user = (f"Cluster `{config['cluster_name']}`, day {log_date}. Inputs: {len(results)} node reports "
            "(no extracts).\n\n" + body)
    merged, rules_text, decisions_doc = _priority_context(results, rules)
    links, links_text, links_doc = link_context or _link_context(config, results)
    summary = _finish_cluster_summary(llm, CLUSTER_PROMPT + " " + NODE_REPORTS_ONLY_INSTRUCTIONS
                                      + rules_text + links_text, user + decisions_doc + links_doc,
                                      allowed_cves=_report_cves(results), decisions=merged, rules=rules,
                                      links=links, variant="node_reports",
                                      require_exec_summary=bool(config.get("cluster_summary_require_exec_summary")),
                                      reports=results, p3_count=_p3_count(config),
                                      tracked=tracked)
    header = (f"<!-- cluster summary variant: node_reports (built only from {len(results)} node report.md "
              "files; compare with cluster-summary.md, which also uses extract-based trend alerts and "
              "query-shape evidence) -->\n")
    summary = browser_links(summary)  # gs:// links do not open: https://storage.cloud.google.com/
    uri = store.put_text(layout.cluster_report(log_date, NODE_REPORTS_SUMMARY_FILE),
                         header + summary, "text/markdown; charset=utf-8")
    logger.info("Cluster summary (node_reports) nodes=%d chars=%d uri=%s", len(results), len(summary), uri)
    return uri


def _trend_alerts(store, layout, log_date: str, nodes, config) -> dict | None:
    """Per-node comparison with n-1 and n-8 (only nodes with both baselines are compared)."""
    from . import trend_alerts
    per_node = []
    for host, name in nodes:
        current, _ = _load_extract(store, layout, log_date, host, name, "extractionshort.json")
        if current is None:
            current, _ = _load_extract(store, layout, log_date, host, name, "extractionOccurence.json")
        if current is None:
            continue
        baselines = {}
        for label, offset, _desc in BASELINES:
            bdate = shift(log_date, offset)
            payload, _ = _load_extract(store, layout, bdate, host, name, "extractionshort.json")
            baselines[label] = (bdate, payload)
        per_node.append(trend_alerts.node_alerts(host, name, current, baselines, config))
    return trend_alerts.cluster_alerts(per_node, config) if per_node else None


PARTIAL_REPORT_MARKER = "> **Partial report.**"


def write_fallback_report(store, layout, log_date, host_dir, log_name, error, config=None) -> dict:
    """Always leave one report per node: deterministic content when the model-based report failed."""
    config = config or {}
    lines = [f"# MongoDB Log Diagnostic — node `{host_dir}` ({log_name} log), {log_date}", "",
             f"{PARTIAL_REPORT_MARKER} The model-based report could not be generated for this node "
             f"(`{type(error).__name__}`: {str(error)[:300]}). The sections below are produced "
             "deterministically from the extract and metrics; rerun `--stage report` after fixing the cause.", ""]
    current, _ = _load_extract(store, layout, log_date, host_dir, log_name, "extractionOccurence.json")
    metrics_payload = None
    analysis = None
    try:
        metrics_payload = _load_metrics(store, layout, log_date, host_dir)
        if metrics_payload is not None and current is not None and config.get("resource_investigation_enabled", True):
            from . import resource_investigation as ri
            analysis = ri.analyze(metrics_payload, current, config)
            lines += [ri.render_markdown(analysis), ""]
    except Exception as exc:  # fallback must never fail
        logger.warning("Fallback resource investigation failed node=%s error_type=%s", host_dir, type(exc).__name__)
    report_md = "\n".join(lines)
    try:
        if current is not None:
            from .report_shape_mapping import append_reported_shapes
            stats_key = layout.query_stats(log_date, host_dir)
            report_md = append_reported_shapes(
                report_md, current, store.get_text(stats_key) if store.exists(stats_key) else None)
        report_md = _add_appendices(report_md, store, layout, log_date, host_dir, metrics_payload, config,
                                    extract=current)
    except Exception as exc:
        logger.warning("Fallback appendix failed node=%s error_type=%s", host_dir, type(exc).__name__)
    report_md = browser_links(report_md)
    uri = store.put_text(layout.report(log_date, host_dir, log_name, "report.md"),
                         report_md, "text/markdown; charset=utf-8")
    logger.warning("Wrote partial fallback report node=%s uri=%s", host_dir, uri)
    return {"node": host_dir, "log_name": log_name, "current_file": "extractionOccurence.json (fallback)",
            "baselines": [], "partial": True, "error": str(error)[:1000],
            "resource_investigation": analysis["triggered"] if analysis else None,
            "uploads": {"report": uri}, "report_md": report_md}


def _stored_node_result(store, layout, log_date: str, host: str, name: str, status: str | None = None) -> dict:
    """A node result built from the stored report.md (and its priority decisions when present)."""
    from . import track
    key = layout.report(log_date, host, name, "report.md")
    decisions_key = layout.report(log_date, host, name, "priority-decisions.json")
    decisions = None
    if store.exists(decisions_key):
        try:
            decisions = json.loads(store.get_text(decisions_key))
        except (TypeError, ValueError):
            logger.warning("Unparsable %s; cluster priorities not enforced for this node", decisions_key)
    result = {"node": host, "log_name": name, "report_md": store.get_text(key),
              "uploads": {"report": store.uri(key)}, "priority_decisions": decisions,
              "tracked": track.load_items(store, layout.report(log_date, host, name, track.FILE))}
    if status:
        result["status"] = status
    return result


def node_report_state(store, layout, log_date: str, host: str, name: str) -> tuple[dict | None, str]:
    """(stored result to reuse, reason). Checked node by node before any skip.

    Only a complete report is reused (reason ``complete``). Anything else is regenerated:
    ``missing``, ``unreadable``, ``empty``, ``partial`` (the deterministic fallback written after a
    model error, recognised by its ``Partial report.`` marker), or out of date (:func:`freshness.report_stale`).
    """
    key = layout.report(log_date, host, name, "report.md")
    if not store.exists(key):
        return None, "missing"
    try:
        result = _stored_node_result(store, layout, log_date, host, name, "skipped_existing")
    except Exception as exc:  # unreadable object, bad encoding...
        logger.warning("Stored node report unreadable node=%s/%s error_type=%s", host, name, type(exc).__name__)
        return None, "unreadable"
    text = result.get("report_md") or ""
    if not text.strip():
        return None, "empty"
    if PARTIAL_REPORT_MARKER in text[:5000]:
        return None, "partial"
    stale = freshness.report_stale(store, layout, log_date, host, name)
    if stale:
        return None, stale
    return result, "complete"


def existing_node_report(store, layout, log_date: str, host: str, name: str) -> dict | None:
    """Stored complete node report to reuse, or None. A partial fallback report is always regenerated."""
    return node_report_state(store, layout, log_date, host, name)[0]


SUMMARY_INPUTS_FILE = "summary-inputs.json"
_SUMMARY_HEADING = re.compile(r"(?im)^#{1,2}\s*Executive summary\b")


def _summary_inputs(results) -> dict:
    """Fingerprint of the node reports a cluster summary is built from (node/log -> sha256)."""
    import hashlib
    return {f"{r['node']}/{r['log_name']}": hashlib.sha256((r.get("report_md") or "").encode("utf-8")).hexdigest()
            for r in results}


def _summary_state(store, layout, log_date: str, name: str, inputs: dict, regenerated: int) -> str:
    """``current`` when a stored cluster summary can be kept, else why it must be (re)generated.

    Kept only when it exists, is complete (has its executive summary), and was built from exactly the
    node reports of this run: no node report regenerated now, and the same nodes with the same content
    as recorded when it was written (``summary-inputs.json``; a summary from an older version without
    that file is trusted). This also catches a summary left stale by a run that stopped after
    regenerating node reports but before rebuilding the summary.
    """
    key = layout.cluster_report(log_date, name)
    if not store.exists(key):
        return "missing"
    try:
        text = store.get_text(key) or ""
    except Exception:
        return "unreadable"
    if not text.strip() or not _SUMMARY_HEADING.search(text[:1500]):
        return "incomplete"
    if PARTIAL_REPORT_MARKER in text[:5000]:
        return "partial"
    if regenerated:
        return "node_reports_regenerated"
    stored = None
    inputs_key = layout.cluster_report(log_date, SUMMARY_INPUTS_FILE)
    if store.exists(inputs_key):
        try:
            stored = (json.loads(store.get_text(inputs_key)) or {}).get(name)
        except (TypeError, ValueError):
            stored = None
    if stored is None:
        return "current"
    if set(stored) != set(inputs):
        return "different_nodes"
    if stored != inputs:
        return "node_reports_changed"
    return "current"


def _record_summary_inputs(store, layout, log_date: str, name: str, inputs: dict) -> None:
    key = layout.cluster_report(log_date, SUMMARY_INPUTS_FILE)
    data = {}
    if store.exists(key):
        try:
            data = json.loads(store.get_text(key)) or {}
        except (TypeError, ValueError):
            data = {}
    data[name] = inputs
    store.put_text(key, json.dumps(data, indent=2, sort_keys=True), "application/json")


def _notifications_missing(config: dict, store, layout, log_date: str) -> bool:
    """No up-to-date notifications.json for the day (missing, failed, or made with other settings)."""
    from . import notifications
    reason = notifications.needs_run(config, store, layout, log_date)
    if reason:
        logger.info("Notifications to (re)run for %s: %s", log_date, reason)
    return bool(reason)


def _node_failure(store, layout, log_date, host, name, error, config, failed) -> dict | None:
    """Record a failed node report and store its fallback report (None when that fails too)."""
    if isinstance(error, ModelConnectionLost):
        logger.warning("Report of %s/%s not finished: %s", host, name, error)
    else:
        logger.error("Report failed for %s/%s", host, name, exc_info=error)
    failed.append({"node": host, "log_name": name, "error": str(error)[:1000]})
    try:
        return write_fallback_report(store, layout, log_date, host, name, error, config)
    except Exception:
        logger.exception("Fallback report failed for %s/%s", host, name)
        return None


def _extract_cluster_summary(store, layout, llm, config: dict, log_date: str, nodes, results, rules,
                             link_context, inputs: dict, summary_only: bool, steps,
                             tracked=None) -> tuple:
    """cluster-summary.md: node reports + extract trend alerts + query-shape evidence. (cluster_uri, trend_uri)."""
    trend_uri = None
    steps.mark("query_stats")
    evidence = summarize_query_stats(store, layout, log_date, nodes)
    logger.info("Cluster summary inputs nodes=%d query_stats=%s summary_only=%s",
                len(nodes), [(x["node"], x["status"], x.get("shapes_found")) for x in evidence],
                summary_only)
    body = "\n\n".join(_doc("node_report", {"node": r["node"], "log": r["log_name"]},
                            _summary_input(r["report_md"])) for r in results)
    from . import trend_alerts
    steps.mark("trend_alerts")
    alerts, shown, trend_md = None, None, None
    try:
        alerts = _trend_alerts(store, layout, log_date, [(r["node"], r["log_name"]) for r in results], config)
        shown = tracked.without_known(alerts) if tracked is not None else alerts
        trend_md = trend_alerts.render_markdown(shown) if shown else None
    except Exception as exc:  # trends must never block the cluster summary
        logger.warning("Trend comparison failed error_type=%s error=%s", type(exc).__name__, str(exc)[:300])
    if alerts:
        trend_uri = store.put_text(layout.cluster_report(log_date, "trend-alerts.json"),
                                   json.dumps(alerts, indent=2, default=str), "application/json")
        logger.info("Trend alerts status=%s nodes_compared=%s items=%d uri=%s", alerts["status"],
                    alerts["nodes_compared"], sum(len(n.get("items", [])) for n in alerts["nodes"]), trend_uri)
    steps.mark("prompt")
    merged, rules_text, decisions_doc = _priority_context(results, rules)
    system = CLUSTER_PROMPT + rules_text
    user = (f"Cluster `{config['cluster_name']}`, day {log_date}.\n\n"
            + _doc("query_shape_insights", {"date": log_date}, json.dumps(evidence)) + decisions_doc)
    if trend_md:
        system += " " + TREND_INSTRUCTIONS.format(pct=alerts["thresholds"]["increase_pct"])
        user += "\n\n" + _doc("trend_alerts", {"date": log_date, "baselines": "n-1,n-8"},
                              json.dumps(trend_alerts.model_view(shown), default=str))
    user += "\n\n" + body + link_context[2]
    logger.info("Cluster summary prompt variant=extract system_chars=%d user_chars=%d node_reports=%d "
                "node_report_chars=%d query_stats_chars=%d trend_section=%s priority_decisions=%s links=%s",
                len(system + link_context[1]), len(user), len(results), len(body), len(json.dumps(evidence)),
                bool(trend_md), merged is not None, link_context[0] is not None)
    summary = _finish_cluster_summary(llm, system + link_context[1], user, trend_md,
                                      allowed_cves=_report_cves(results), decisions=merged, rules=rules,
                                      links=link_context[0], variant="extract",
                                      require_exec_summary=bool(config.get("cluster_summary_require_exec_summary")),
                                      steps=steps, reports=results, p3_count=_p3_count(config),
                                      tracked=tracked)
    summary = browser_links(summary)  # gs:// links do not open: https://storage.cloud.google.com/
    cluster_uri = store.put_text(layout.cluster_report(log_date, "cluster-summary.md"),
                                 summary, "text/markdown; charset=utf-8")
    _record_summary_inputs(store, layout, log_date, "cluster-summary.md", inputs)
    logger.info("Cluster summary stored variant=extract chars=%d uri=%s", len(summary), cluster_uri)
    return cluster_uri, trend_uri


def _generate_node_reports(store, layout, llm, new_llm, system_prompt, log_date: str, pending, max_chars, config,
                           rules, failed: list) -> dict[int, dict | None]:
    """Reports of the ``pending`` (index, host, log) nodes, several model calls at a time (report_parallel).

    Same prompts, same post-processing and same result order as one node after the other."""
    from concurrent.futures import ThreadPoolExecutor
    limit = report_parallel.calls(config)

    def one(node, node_llm):
        index, host, name = node
        errors: list = []
        try:
            result = report_node(store, layout, node_llm, system_prompt, log_date, host, name, max_chars,
                                 config=config, rules=rules)
        except Exception as error:
            result = _node_failure(store, layout, log_date, host, name, error, config, errors)
        return index, result, errors

    def in_thread(node):
        with report_parallel.slots.take(limit, memory=True), report_parallel.turn.hold():
            return one(node, report_parallel.Overlapping(new_llm()))  # one HTTP session per node

    if limit < 2:
        done = [one(node, llm) for node in pending]
    else:
        logger.info("Node reports: %d to generate, up to %d model calls at a time", len(pending), limit)
        with report_parallel.turn.released(), \
                ThreadPoolExecutor(min(limit, len(pending)), thread_name_prefix="report-node") as pool:
            done = list(pool.map(in_thread, pending))
    for _, _, errors in done:
        failed.extend(errors)
    return {index: result for index, result, _ in done}


def run(config: dict, log_date: str, store=None, llm=None, summary_only: bool = False) -> dict:
    with report_parallel.turn.hold():
        return _run(config, log_date, store, llm, summary_only)


def _run(config: dict, log_date: str, store, llm, summary_only: bool) -> dict:
    from .providers import get_llm, get_store
    layout = Layout.from_config(config)
    store = store or get_store(config)
    from . import track
    marks = track.sync(config, store)  # once per run: marks of the team and current Jira tickets
    config = {**config, "_tracked": marks}
    given = llm
    llm = given or get_llm(config)
    new_llm = lambda: given or get_llm(config)  # noqa: E731
    nodes = discover_nodes(store, layout, log_date)
    if not nodes:
        raise RuntimeError(f"No extractions found for {log_date}")
    expected = int(config.get("expected_node_count", 3))
    logger.info("Report nodes for %s: %s", log_date, [f"{h}/{n}" for h, n in nodes])
    if len(nodes) != expected:
        logger.warning("Found %d node extracts for %s (expected %d); node folders without "
                       "extractionOccurence.json: %s", len(nodes), log_date, expected,
                       hosts_without_extract(store, layout, log_date, nodes) or "none")
    results, failed = [], []
    # Like downloads, extracts and observability files: reports already stored are kept unless forced.
    skip_existing = config.get("report_skip_existing", True)
    # The cluster-summary stages never force node reports: --force-report there rebuilds the summaries only.
    node_skip_existing = True if summary_only else skip_existing
    regenerated = 0  # node reports (re)generated in this run
    regenerate_reasons: dict[str, str] = {}
    rules = priority_rules.load_rules(config)
    if summary_only and len(nodes) < 2:
        raise RuntimeError("Cluster summary requires at least two node extracts")
    # None -> per-node default: 60k chars, 90k when resource investigation runs for the node.
    max_chars = config.get("report_max_input_chars")
    system_prompt = build_system_prompt(rules)
    # Batch API (opt-in): every node prompt goes in ONE batch; results keep the node order.
    batch = getattr(llm, "batch", False) is True and hasattr(llm, "generate_many")
    slots: dict[int, dict | None] = {}
    prepared: list[tuple[int, str, str, dict]] = []
    pending: list[tuple[int, str, str]] = []
    # Checked one node at a time: a complete stored report is kept, anything else is regenerated.
    for index, (host, name) in enumerate(nodes):
        stored, reason = node_report_state(store, layout, log_date, host, name) if node_skip_existing \
            else (None, "forced")
        if stored is not None:
            logger.info("Node report already present node=%s/%s: skipped (--force-report regenerates)",
                        host, name)
            slots[index] = stored
            continue
        logger.info("Node report to generate node=%s/%s reason=%s (%d/%d) %s", host, name, reason, index + 1,
                    len(nodes), diag.fmt(diag.snapshot()))
        regenerate_reasons[f"{host}/{name}"] = reason
        regenerated += 1
        if not batch:
            pending.append((index, host, name))
            continue
        try:
            prepared.append((index, host, name, prepare_node_report(
                store, layout, log_date, host, name, max_chars, config=config, rules=rules)))
        except Exception as error:
            slots[index] = _node_failure(store, layout, log_date, host, name, error, config, failed)
    if pending:
        slots.update(_generate_node_reports(store, layout, llm, new_llm, system_prompt, log_date, pending, max_chars,
                                            config, rules, failed))
    if prepared:
        logger.info("Node reports via the Batch API nodes=%d", len(prepared))
        answers = llm.generate_many(system_prompt, [ctx["user"] for _, _, _, ctx in prepared])
        for (index, host, name, ctx), answer in zip(prepared, answers):
            try:
                if isinstance(answer, Exception):
                    raise answer
                slots[index] = finish_node_report(store, layout, ctx, answer)
            except Exception as error:
                slots[index] = _node_failure(store, layout, log_date, host, name, error, config, failed)
    results.extend(slots[i] for i in sorted(slots) if slots[i] is not None)
    if report_parallel.calls(config) > 1:  # other clusters go on while this one waits for its summary
        llm = report_parallel.Overlapping(llm, report_parallel.calls(config))
    cluster_uri, trend_uri, node_reports_uri = None, None, None
    source = _cluster_summary_source(config)
    want_summary = bool(results) and config.get("cluster_summary", True) and len(results) > 1
    if not want_summary:
        logger.info("Cluster summary not generated: reason=%s node_reports=%d",
                    "no_node_report" if not results else
                    "cluster_summary_disabled (MONGODB_LOG_DIAG_CLUSTER_SUMMARY=false)"
                    if not config.get("cluster_summary", True) else
                    "single_node_report (a cluster summary needs at least 2 node reports)",
                    len(results))
    tracked = track.Summary(marks, results)
    # A stored summary is kept only when it is complete and built from these exact node reports;
    # each variant is checked on its own, so only what is missing or stale is generated.
    kept_summaries: dict[str, str] = {}
    summary_reasons: dict[str, str] = {}
    inputs = _summary_inputs(results)
    if want_summary and skip_existing:
        for variant, name in (("extract", "cluster-summary.md"), ("node_reports", NODE_REPORTS_SUMMARY_FILE)):
            if source not in (variant, "both"):
                continue
            state = _summary_state(store, layout, log_date, name, inputs, regenerated)
            if state == "current":
                kept_summaries[variant] = store.uri(layout.cluster_report(log_date, name))
                logger.info("Cluster summary already present file=%s: skipped (--force-report regenerates)", name)
            else:
                summary_reasons[name] = state
                logger.info("Cluster summary to generate file=%s reason=%s", name, state)
        if kept_summaries and all(v in kept_summaries for v in (("extract", "node_reports") if source == "both"
                                                                 else (source,))):
            want_summary = False
            logger.info("Cluster summary not generated: reason=already_present source=%s kept=%s",
                        source, sorted(kept_summaries))
    link_context = _link_context(config, results) if want_summary else (None, "", "")
    summary_errors: dict[str, str] = {}
    if want_summary and source in ("extract", "both") and "extract" not in kept_summaries:
        steps = diag.Steps("cluster_summary", node="extract")
        try:
            cluster_uri, trend_uri = _extract_cluster_summary(store, layout, llm, config, log_date, nodes, results,
                                                              rules, link_context, inputs,
                                                              summary_only, steps, tracked)
        except Exception as exc:
            summary_errors["extract"] = f"{type(exc).__name__}: {str(exc)[:500]}"
            logger.error("Cluster summary (extract) failed step=%s error_type=%s error=%s source=%s",
                         steps.name, type(exc).__name__, str(exc)[:300], source,
                         exc_info=not isinstance(exc, ModelConnectionLost))
            if source == "extract":
                raise
        finally:
            steps.done()
    if want_summary and source in ("node_reports", "both") and "node_reports" not in kept_summaries:
        try:
            node_reports_uri = cluster_summary_from_node_reports(store, layout, llm, config, log_date, results,
                                                                 rules=rules,
                                                                 link_context=link_context, tracked=tracked)
            if node_reports_uri:
                _record_summary_inputs(store, layout, log_date, NODE_REPORTS_SUMMARY_FILE, inputs)
        except Exception as exc:
            summary_errors["node_reports"] = f"{type(exc).__name__}: {str(exc)[:500]}"
            if source == "node_reports":
                raise
            logger.error("Node-report cluster summary failed error_type=%s error=%s", type(exc).__name__,
                         str(exc)[:300], exc_info=not isinstance(exc, ModelConnectionLost))
    generated = bool(regenerated or cluster_uri or node_reports_uri)
    if cluster_uri or node_reports_uri:
        track.save_items(store, layout.cluster_report(log_date, track.FILE), tracked.items)
    if generated and marks:
        track.record_seen(config, store, log_date, tracked.items)
    # After the summaries: manifest, notifications, related documents, PDF (SIGTERM / keep-alive show the step).
    finish = diag.Steps("report_finish", node=log_date)
    manifest_key = layout.cluster_report(log_date, "manifest.json")
    # Kept summaries whose notification result is missing, failed or out of date are notified now.
    from . import notifications as _notifications
    notify_missing = (not generated and bool(kept_summaries) and _notifications.enabled(config)
                      and config.get("notify_after_report", True) and _notifications_missing(config, store, layout, log_date))
    if not generated and results and store.exists(manifest_key) and not notify_missing:
        # Nothing regenerated: keep the stored manifest and notifications; only refresh Related documents.
        try:
            manifest = json.loads(store.get_text(manifest_key))
        except (TypeError, ValueError):
            manifest = None
        if isinstance(manifest, dict):
            finish.mark("related")
            _refresh_related(config, store, layout, log_date)
            finish.mark("pdf")
            _export_pdf(config, store, log_date, manifest)
            if _notifications.enabled(config):
                _notifications.log_slack_skip_for_config(
                    config, log_date, "notifications_already_done",
                    "Reports and notifications already present for this day: nothing regenerated, notifications "
                    "not re-run (stage=notify or --force-report to run them again; the ledger still prevents "
                    "re-sending the same finding)", level="info")
            logger.info("Reports already present for %s: nothing regenerated (use --force-report or "
                        "MONGODB_LOG_DIAG_REPORT_SKIP_EXISTING=false)", log_date)
            finish.done()
            return {**manifest, "status": "skipped_existing",
                    "skipped_existing": [f"{r['node']}/{r['log_name']}" for r in results]}
    cluster_uri = cluster_uri or kept_summaries.get("extract")
    node_reports_uri = node_reports_uri or kept_summaries.get("node_reports")
    catalog = offline_cve.load_catalog()
    manifest = {
        "cluster": config["cluster_name"], "log_date": log_date, "cloud": config.get("cloud"),
        "storage": store.uri(layout.day(log_date)),
        "cluster_reports": store.uri(layout.cluster_report(log_date, "")),
        "llm_provider": config.get("llm_provider"),
        "offline_driver_cve_catalog": {k: catalog.get(k) for k in
                                       ("catalog_name", "catalog_version", "refreshed_at", "coverage_note")},
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "node_count": len(nodes), "expected_node_count": expected,
        "priority_rules_version": rules.get("version"),
        "reports": [{k: v for k, v in r.items() if k not in {"report_md", "priority_decisions", "tracked"}} for r in results],
        "cluster_summary": cluster_uri, "cluster_summary_source": source,
        "cluster_summary_from_node_reports": node_reports_uri, "failed": failed,
        "trend_alerts": trend_uri,
        **({"cluster_summary_errors": summary_errors} if summary_errors else {}),
        "skipped_existing": [f"{r['node']}/{r['log_name']}" for r in results if r.get("status") == "skipped_existing"]
                            + [f"cluster/{v}" for v in kept_summaries],
        "regenerated": {"node_reports": regenerate_reasons, "cluster_summaries": summary_reasons},
    }
    finish.mark("manifest")
    store.put_text(layout.cluster_report(log_date, "manifest.json"),
                   json.dumps(manifest, indent=2), "application/json")
    notified = None
    if not (cluster_uri or node_reports_uri) and _notifications.enabled(config) \
            and not config.get("cluster_summary_deferred"):
        _notifications.log_slack_skip_for_config(
            config, log_date, "no_cluster_summary",
            "No cluster summary was generated for this day (disabled or failed): notifications are not run")
    if (cluster_uri or node_reports_uri) and (generated or notify_missing):
        if notify_missing:
            logger.info("Notifications missing, failed or out of date for %s: running them on the kept cluster summary", log_date)
        finish.mark("notifications")
        notified = _run_notifications(config, log_date, store)
        if notified is not None:
            manifest["notifications"] = notified
            store.put_text(layout.cluster_report(log_date, "manifest.json"),
                           json.dumps(manifest, indent=2), "application/json")
    if cluster_uri or node_reports_uri:  # after notifications, so the tickets of the day are listed (or why not)
        finish.mark("related")
        _refresh_related(config, store, layout, log_date, notified)
    finish.mark("pdf")
    _export_pdf(config, store, log_date, manifest)
    finish.done()
    if summary_only and not (cluster_uri or node_reports_uri):
        raise RuntimeError("Cluster summary generation disabled or failed")
    if not results:
        raise RuntimeError(json.dumps(manifest))
    return manifest
