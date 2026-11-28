# -*- coding: utf-8 -*-
"""Export a research-opportunity result JSON to CSV and DOCX.

Usage:
    python scripts/export_results.py results.json --out-dir out --formats csv,docx

The exporter intentionally uses only the Python standard library so the skill
works in a bare host environment. The DOCX is a minimal but valid OOXML
package with external hyperlinks for every source.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shutil
import sys
import zipfile
from datetime import date
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from xml.sax.saxutils import escape, quoteattr

STATUS_LABELS = {
    "meets": "明确满足",
    "conflicts": "明确冲突",
    "unknown": "未说明",
}
RECENCY_LABELS = {
    "not_yet_open": "尚未开放申请",
    "deadline_open": "明确有效期（未截止）",
    "quota_open": "本期名额已核实",
    "long_term": "长期接收",
    "posted_quota_tbd": "曾发布-当前名额待确认",
    "deadline_expired": "已截止",
    "none_found": "未找到本科生招募信息",
}
GROUP_LABELS = {
    "confirmed": "明确匹配",
    "pending": "资格待确认",
    "lead": "待核实线索",
}
GROUP_ORDER = ("confirmed", "pending", "lead")
MODE_LABELS = {
    "information": "信息展示",
    "matching": "匹配模式",
}
CONDITION_LABELS = {
    "direction": "研究方向",
    "undergrad": "本科生资格",
    "grade": "年级",
    "school": "校籍",
    "time": "时间",
    "major": "专业",
    "college": "院系",
    "current_open": "当期开放",
}
LEGACY_CSV_COLUMNS = [
    "name",
    "college",
    "lab",
    "title",
    "direction",
    "topic",
    "undergrad_statement",
    "direction_status",
    "undergrad_status",
    "grade_status",
    "school_status",
    "time_status",
    "recency_status",
    "unknowns",
    "group",
    "fit_notes",
    "recommendation",
    "sources",
    "notes",
    "query_mode",
    "coverage_statement",
    "checked_at",
]
CSV_COLUMNS = LEGACY_CSV_COLUMNS + [
    "kind",
    "deadline_at",
    "evidence",
    "opens_at",
    "application_quote",
    "application_source",
    "application_url",
    "application_checked_at",
]
CONDITION_FIELDS = ("direction", "undergrad", "grade", "school", "time")
COVERAGE_LABELS = {
    "scope": "检索范围", "discovered": "发现条目数", "read_in_depth": "精读条目数",
    "verified": "已核验条目数", "failed_pages": "未能核验的页面", "stop_reason": "停止原因",
}


def load_results(path: str) -> dict:
    try:
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON in {path}: {exc}") from exc
    validate_results(data)
    return data


# XML 1.0 forbids these characters even inside escaped text. Reject them before either export.
INVALID_XML_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def check_export_text(value, path):
    if isinstance(value, str) and INVALID_XML_TEXT.search(value):
        raise ValueError(f"{path}: contains a character unsupported in Word XML")
    if isinstance(value, dict):
        for key, item in value.items():
            check_export_text(key, path)
            check_export_text(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            check_export_text(item, f"{path}[{index}]")


def required_text(value, path):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{path}: expected non-empty text")


def iso_date(value, path):
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() == value:
            return parsed
    except (TypeError, ValueError):
        pass
    raise ValueError(f"{path}: expected a calendar date YYYY-MM-DD")


def check_url(value, path):
    required_text(value, path)
    try:
        parts = urlsplit(value)
        port = parts.port  # urllib validates the port only when accessed.
        if (parts.scheme in ("http", "https") and parts.hostname
                and port != 0
                and not any(c.isspace() for c in value)):
            return
    except ValueError:
        pass
    raise ValueError(f"{path}: expected a direct HTTP(S) URL")


def check_snapshot_date(value, path, snapshot):
    if snapshot is None:
        if not isinstance(value, str):
            raise ValueError(f"{path}: expected text")
        return
    iso_date(value, path)
    if value > snapshot:
        raise ValueError(f"{path}: cannot be later than query.checked_at ({snapshot})")


def validate_evidence(item, path, statuses, without_evidence, snapshot):
    if not isinstance(item, dict) or item.get("status") not in tuple(statuses):
        raise ValueError(f"{path}.status: expected one of {', '.join(statuses)}")
    required = item["status"] != without_evidence
    if required or (snapshot is not None and item.get("quote") is not None):
        required_text(item.get("quote"), f"{path}.quote")
    source = item.get("source")
    if required or (source is not None and (snapshot is not None or source != "")):
        check_url(source, f"{path}.source")
    if item.get("checked_at") is not None:
        check_snapshot_date(item["checked_at"], f"{path}.checked_at", snapshot)
    if snapshot is not None and item.get("published_at") is not None:
        required_text(item["published_at"], f"{path}.published_at")


def validate_window(recency, path, snapshot):
    """Check the published application window on the original query date."""
    status = recency["status"]
    opens = recency.get("opens_at")
    deadline = recency.get("deadline_at")
    if opens is not None or status == "not_yet_open":
        iso_date(opens, f"{path}.opens_at")
    if deadline is not None or status in ("deadline_open", "deadline_expired"):
        iso_date(deadline, f"{path}.deadline_at")
    if opens and deadline and opens > deadline:
        raise ValueError(f"{path}.deadline_at: cannot precede opens_at")
    if opens and opens > snapshot:
        expected = "not_yet_open"
    elif deadline:
        expected = "deadline_open" if snapshot <= deadline else "deadline_expired"
    elif status == "not_yet_open":
        raise ValueError(f"{path}.opens_at: opening must be after the query date")
    else:
        return
    if status != expected:
        raise ValueError(f"{path}.status: expected {expected} on {snapshot}")


def validate_candidate(result, path, query, target, snapshot):
    for key in ("college", "direction", "undergrad_statement"):
        required_text(result.get(key), f"{path}.{key}")
    group = result.get("group")
    if group not in GROUP_ORDER:
        raise ValueError(f"{path}.group: expected one of {', '.join(GROUP_ORDER)}")
    if (target == "project" or query.get("confirmed_only")) and group != "confirmed":
        raise ValueError(f"{path}.group: only confirmed results allowed for this query")

    conditions = result.get("conditions")
    if not isinstance(conditions, dict):
        raise ValueError(f"{path}.conditions: required object")
    hard = set(query.get("hard_conditions", []))
    required = set(CONDITION_FIELDS) | (hard - {"current_open"})
    missing = sorted(required - conditions.keys())
    if missing:
        raise ValueError(f"{path}.conditions.{missing[0]}: required")
    fields = conditions if snapshot is not None else CONDITION_FIELDS
    for key in fields:
        condition = conditions[key]
        field = f"{path}.conditions.{key}"
        validate_evidence(condition, field, STATUS_LABELS, "unknown", snapshot)
        status = condition["status"]
        if status == "conflicts" and (key in hard or group == "confirmed"):
            raise ValueError(f"{field}.status: conflict incompatible with this result")
        if group == "confirmed" and key in hard and status != "meets":
            raise ValueError(f"{field}.status: confirmed requires evidence for this hard condition")
    if target == "project" and conditions["undergrad"]["status"] != "meets":
        raise ValueError(f"{path}.conditions.undergrad: a project requires evidence of undergraduate eligibility")

    recency = result.get("recency")
    field = f"{path}.recency"
    validate_evidence(recency, field, RECENCY_LABELS, "none_found", snapshot)
    status = recency["status"]
    if snapshot is not None:
        validate_window(recency, field, snapshot)
    elif status in ("not_yet_open", "quota_open") or any(
        recency.get(key) is not None for key in ("opens_at", "deadline_at")
    ):
        raise ValueError(f"{field}: structured application windows require query.target and query.hard_conditions")
    if status == "quota_open":
        if recency.get("checked_at") != query["checked_at"]:
            raise ValueError(f"{field}.checked_at: current quota must be verified on the query date")
    if group == "confirmed" and "current_open" in hard and status not in ("deadline_open", "quota_open"):
        raise ValueError(f"{field}.status: current_open requires an open deadline or verified current quota")
    if status in ("deadline_expired", "not_yet_open") and "current_open" in hard:
        raise ValueError(f"{field}.status: {status} conflicts with hard condition current_open")
    if status == "deadline_expired" and group in ("confirmed", "pending"):
        raise ValueError(f"{path}.group: expired opportunity cannot be confirmed or pending")
    if status == "none_found" and (group == "confirmed" or conditions["undergrad"]["status"] == "meets"):
        raise ValueError(f"{field}.status: none_found incompatible with confirmed recruitment")
    unknowns = result.get("unknowns")
    if not isinstance(unknowns, list) or any(not isinstance(x, str) for x in unknowns):
        raise ValueError(f"{path}.unknowns: required array of strings")
    if "application" in result:
        application = result["application"]
        field = f"{path}.application"
        if not isinstance(application, dict):
            raise ValueError(f"{field}: expected object")
        required_text(application.get("quote"), f"{field}.quote")
        check_url(application.get("source"), f"{field}.source")
        if "url" in application:
            check_url(application["url"], f"{field}.url")
        if application.get("checked_at") is not None:
            check_snapshot_date(application["checked_at"], f"{field}.checked_at", snapshot)


def validate_results(data: dict) -> None:
    if not isinstance(data, dict) or not isinstance(data.get("query"), dict):
        raise ValueError("query: required object")
    check_export_text(data, "input")
    query = data["query"]
    if query.get("mode") not in tuple(MODE_LABELS):
        raise ValueError("query.mode: must be information or matching")
    required_text(query.get("checked_at"), "query.checked_at")
    legacy = "target" not in query and "hard_conditions" not in query
    snapshot = None if legacy else query["checked_at"]
    if snapshot is not None:
        iso_date(snapshot, "query.checked_at")
    coverage = query.get("coverage")
    if not isinstance(coverage, dict):
        raise ValueError("query.coverage: required object")
    required_text(coverage.get("statement"), "query.coverage.statement")
    for key in ("discovered", "read_in_depth", "verified"):
        if key in coverage and (type(coverage[key]) is not int or coverage[key] < 0):
            raise ValueError(f"query.coverage.{key}: expected a non-negative integer")
    for key in ("scope", "stop_reason"):
        if key in coverage and not isinstance(coverage[key], str):
            raise ValueError(f"query.coverage.{key}: expected text")
    failed = coverage.get("failed_pages", [])
    if not isinstance(failed, list) or any(not isinstance(page, str) for page in failed):
        raise ValueError("query.coverage.failed_pages: expected an array of page descriptions")
    if not isinstance(query.get("conditions", {}), dict):
        raise ValueError("query.conditions: expected object")
    results = data.get("results")
    if not isinstance(results, list):
        raise ValueError("results: required array")
    target = query.get("target")
    if not legacy and target not in ("mentor", "project", "mixed", "directions"):
        raise ValueError("query.target: set mentor, project, mixed or directions from the original request")
    hard = [] if legacy else query.get("hard_conditions")
    if not isinstance(hard, list) or any(not isinstance(k, str) or not k.strip() for k in hard):
        raise ValueError("query.hard_conditions: list the hard condition keys from the request; use [] for none")
    if len(hard) != len(set(hard)):
        raise ValueError("query.hard_conditions: duplicate keys")
    if not isinstance(query.get("confirmed_only", False), bool):
        raise ValueError("query.confirmed_only: expected boolean")
    if target == "directions" and (hard or query.get("confirmed_only")):
        raise ValueError("query.target: directions describes research topics; use mentor or project for eligibility filters")

    for index, result in enumerate(results):
        path = f"results[{index}]"
        if not isinstance(result, dict):
            raise ValueError(f"{path}: expected object")
        required_text(result.get("name"), f"{path}.name")
        if "checked_at" in result:
            check_snapshot_date(result["checked_at"], f"{path}.checked_at", snapshot)
        for key in ("lab", "title", "topic", "notes", "fit_notes", "recommendation"):
            if result.get(key) is not None and not isinstance(result[key], str):
                raise ValueError(f"{path}.{key}: expected text")
        if query["mode"] == "information" and (result.get("recommendation") or "").strip():
            raise ValueError(f"{path}.recommendation: only matching mode permits recommendations")
        sources = result.get("sources")
        if not isinstance(sources, list) or not sources:
            raise ValueError(f"{path}.sources: at least one source required")
        for i, source in enumerate(sources):
            field = f"{path}.sources[{i}]"
            if not isinstance(source, dict):
                raise ValueError(f"{field}: expected object")
            required_text(source.get("label"), f"{field}.label")
            check_url(source.get("url"), f"{field}.url")
            if source.get("checked_at") is not None:
                check_snapshot_date(source["checked_at"], f"{field}.checked_at", snapshot)
        if target == "directions":
            for key in ("explanation", "research_example", "first_question"):
                required_text(result.get(key), f"{path}.{key}")
        elif legacy:
            validate_candidate(result, path, query, None, snapshot)
        else:
            kind = result.get("kind", target)
            if kind not in ("mentor", "project") or target not in (kind, "mixed"):
                raise ValueError(f"{path}.kind: specify mentor or project consistent with query.target")
            validate_candidate(result, path, query, kind, snapshot)


def _status_label(result: dict, field: str) -> str:
    return STATUS_LABELS[result["conditions"][field]["status"]]


def _sources_text(sources: list) -> str:
    return "；".join(f"{s['label']}：{s['url']}" for s in sources)


DIRECTION_COLUMNS = [
    "name", "explanation", "research_example", "first_question", "sources",
    "fit_notes", "recommendation", "query_mode", "coverage_statement", "checked_at",
]
DIRECTION_LABELS = {
    "explanation": "研究什么", "research_example": "公开科研实例", "first_question": "可以从哪里入手",
}


def evidence_lines(result, query):
    """Yield the same label, text and direct link for both output formats."""
    conditions = result["conditions"]
    fields = conditions if "target" in query else CONDITION_FIELDS
    entries = [(CONDITION_LABELS.get(key, key), conditions[key], STATUS_LABELS) for key in fields]
    entries.append(("时效", result["recency"], RECENCY_LABELS))
    for label, entry, labels in entries:
        parts = [labels[entry["status"]]]
        if entry.get("quote"):
            parts.append(f"「{entry['quote']}」")
        if entry.get("opens_at"):
            parts.append(f"开放 {entry['opens_at']}")
        if entry.get("deadline_at"):
            parts.append(f"截止 {entry['deadline_at']}")
        if entry.get("published_at"):
            parts.append(f"发布 {entry['published_at']}")
        checked = entry.get("checked_at") or result.get("checked_at") or query["checked_at"]
        parts.append(f"核查 {checked}")
        yield label, " · ".join(parts), entry.get("source")


def write_csv(data: dict, path: str, *, legacy_columns: bool = False) -> None:
    validate_results(data)
    query = data["query"]
    coverage_statement = query["coverage"]["statement"]
    rows = []
    directions = query.get("target") == "directions"
    for result in data["results"]:
        if directions:
            row = {field: result.get(field, "") for field in DIRECTION_COLUMNS}
            row.update(
                sources=_sources_text(result["sources"]), query_mode=MODE_LABELS[query["mode"]],
                coverage_statement=coverage_statement, checked_at=result.get("checked_at") or query["checked_at"],
            )
            rows.append(row)
            continue
        application = result.get("application", {})
        rows.append(
            {
                "kind": result.get("kind", query.get("target")),
                "opens_at": result["recency"].get("opens_at"),
                "deadline_at": result["recency"].get("deadline_at"),
                "application_quote": application.get("quote"),
                "application_source": application.get("source"),
                "application_url": application.get("url"),
                "application_checked_at": (
                    application.get("checked_at") or result.get("checked_at") or query["checked_at"]
                ) if application else None,
                "evidence": "\n".join(
                    f"{label}：{summary} {url or ''}".rstrip()
                    for label, summary, url in evidence_lines(result, query)
                ),
                "name": result["name"],
                "college": result.get("college", ""),
                "lab": result.get("lab", ""),
                "title": result.get("title", ""),
                "direction": result.get("direction", ""),
                "topic": result.get("topic", ""),
                "undergrad_statement": result.get("undergrad_statement", ""),
                "direction_status": _status_label(result, "direction"),
                "undergrad_status": _status_label(result, "undergrad"),
                "grade_status": _status_label(result, "grade"),
                "school_status": _status_label(result, "school"),
                "time_status": _status_label(result, "time"),
                "recency_status": RECENCY_LABELS[result["recency"]["status"]],
                "unknowns": "；".join(result.get("unknowns") or []),
                "group": GROUP_LABELS[result["group"]],
                "fit_notes": result.get("fit_notes") or "",
                "recommendation": result.get("recommendation") or "",
                "sources": _sources_text(result["sources"]),
                "notes": result.get("notes") or "",
                "query_mode": MODE_LABELS[query["mode"]],
                "coverage_statement": coverage_statement,
                "checked_at": result.get("checked_at") or query["checked_at"],
            }
        )
    columns = LEGACY_CSV_COLUMNS if legacy_columns or "target" not in query else CSV_COLUMNS
    _write_csv_rows(path, DIRECTION_COLUMNS if directions else columns, rows)


def write_coverage(data: dict, path: str) -> None:
    """A single query-level record, including when the result list is empty."""
    validate_results(data)
    query = data["query"]
    coverage = query["coverage"]
    row = {
        "checked_at": query["checked_at"], "mode": MODE_LABELS[query["mode"]],
        "result_count": len(data["results"]), "statement": coverage["statement"],
        **{key: coverage.get(key) for key in COVERAGE_LABELS},
    }
    row["failed_pages"] = "\n".join(coverage.get("failed_pages", []))
    _write_csv_rows(path, list(row), [row])


def _write_csv_rows(path, columns, rows):
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            # Excel interprets formula prefixes even in a quoted CSV field.
            writer.writerow({
                key: "'" + value if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")) else value
                for key, value in row.items()
            })


def _run(text: str, bold: bool = False, size: int = 21, color: str | None = None,
         underline: bool = False) -> str:
    props = [
        '<w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:eastAsia="Microsoft YaHei"/>',
        f'<w:sz w:val="{size}"/><w:szCs w:val="{size}"/>',
    ]
    if bold:
        props.append("<w:b/><w:bCs/>")
    if color:
        props.append(f'<w:color w:val="{color}"/>')
    if underline:
        props.append('<w:u w:val="single"/>')
    return (
        "<w:r><w:rPr>" + "".join(props) + "</w:rPr>"
        f'<w:t xml:space="preserve">{escape(text)}</w:t></w:r>'
    )


def _paragraph(runs: str, space_after: int = 80, keep_next: bool = False) -> str:
    props = [f'<w:spacing w:after="{space_after}" w:line="300" w:lineRule="auto"/>']
    if keep_next:
        props.append("<w:keepNext/>")
    return f"<w:p><w:pPr>{''.join(props)}</w:pPr>{runs}</w:p>"


def _hyperlink(text: str, rel_id: str) -> str:
    return (
        f'<w:hyperlink r:id="{rel_id}">'
        + _run(text, color="0563C1", underline=True)
        + "</w:hyperlink>"
    )


def _build_docx_parts(data: dict) -> dict:
    query = data["query"]
    coverage = query.get("coverage", {})
    conditions = query.get("conditions", {})
    condition_text = "；".join(
        f"{CONDITION_LABELS.get(key, key)}：{value}"
        for key, value in conditions.items()
        if value is not None and str(value).strip()
    )
    mode = MODE_LABELS[query["mode"]]

    rels = []
    rel_id = 1

    def source_rel(url: str) -> str:
        nonlocal rel_id
        current = f"rIdSource{rel_id}"
        rel_id += 1
        rels.append(
            "<Relationship "
            f'Id="{current}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" '
            f"Target={quoteattr(url)} TargetMode=\"External\"/>"
        )
        return current

    body = []
    body.append(_paragraph(_run("本科生科研机会发现结果", bold=True, size=32), 200))
    body.append(_paragraph(_run(f"模式：{mode}", bold=True, size=23), 60))
    if condition_text:
        body.append(_paragraph(_run(f"检索条件：{condition_text}"), 60))
    body.append(_paragraph(_run(f"核查日期：{query['checked_at']}"), 60))
    if "target" not in query and data["results"]:
        text = "旧版结果快照。分组与招募时效沿用原记录。"
        body.append(_paragraph(_run(text), 60))
    if coverage.get("statement"):
        body.append(_paragraph(_run(f"覆盖说明：{coverage['statement']}"), 60))
    for key, label in COVERAGE_LABELS.items():
        value = coverage.get(key)
        if isinstance(value, list):
            value = "；".join(value)
        if value is not None and value != "":
            body.append(_paragraph(_run(f"{label}：{value}"), 60))
    body.append(_paragraph(_run("", size=10), 40))

    directions = query.get("target") == "directions"
    has_confirmed = any(result.get("group") == "confirmed" for result in data["results"])
    if directions:
        body.append(_paragraph(_run("方向探索" if data["results"] else "本轮未找到有来源的研究方向。", bold=True)))
    elif not data["results"]:
        body.append(_paragraph(_run("本轮没有明确匹配。", bold=True, size=24), 100))
        body.append(
            _paragraph(
                _run(
                    "零个明确匹配是有效结果；未用相似候选填充。"
                    "可以放宽非硬条件后重新搜索。",
                    size=21,
                ),
                100,
            )
        )
    elif not has_confirmed:
        body.append(_paragraph(_run("本轮没有明确匹配。", bold=True, size=24), 100))
        body.append(
            _paragraph(
                _run(
                    "以下为资格待确认/待核实线索，不代表已确认机会。",
                    size=21,
                ),
                100,
            )
        )

    for group in (("directions",) if directions else GROUP_ORDER):
        group_results = data["results"] if directions else [r for r in data["results"] if r["group"] == group]
        if not group_results:
            continue
        if not directions:
            title = f"{GROUP_LABELS[group]}（{len(group_results)}）"
            body.append(_paragraph(_run(title, bold=True, size=28), 100, keep_next=True))
        for number, result in enumerate(group_results, 1):
            heading = f"{number}. {result['name']}"
            if not directions:
                heading += f" · {result['college']}"
                if query.get("target") == "mixed":
                    heading += "（导师）" if result["kind"] == "mentor" else "（项目）"
            body.append(_paragraph(_run(heading, bold=True, size=24), 60, keep_next=True))
            if directions:
                details = [(label, result[key]) for key, label in DIRECTION_LABELS.items()]
            else:
                details = [
                    ("实验室", result.get("lab")), ("职称", result.get("title")),
                    ("研究方向", result["direction"]), ("具体课题", result.get("topic")),
                    ("本科生招募", result["undergrad_statement"]), ("待确认", "；".join(result["unknowns"])),
                ]
            details.extend([
                ("匹配说明", result.get("fit_notes", "")),
                ("推荐", result.get("recommendation") or ""),
                ("备注", result.get("notes", "")),
            ])
            for label, value in details:
                if value is not None and str(value).strip():
                    body.append(
                        _paragraph(
                            _run(f"{label}：", bold=True) + _run(str(value)),
                            40,
                        )
                    )
            if not directions:
                for label, summary, url in evidence_lines(result, query):
                    runs = _run(f"{label}：", bold=True) + _run(summary)
                    if url:
                        runs += _hyperlink(f"  {url}", source_rel(url))
                    body.append(_paragraph(runs, 40))
                if "application" in result:
                    app = result["application"]
                    checked = app.get("checked_at") or result.get("checked_at") or query["checked_at"]
                    runs = _run("申请说明：", bold=True) + _run(f"「{app['quote']}」 · 核查 {checked}  ")
                    runs += _hyperlink(f"公告原文：{app['source']}", source_rel(app["source"]))
                    body.append(_paragraph(runs, 40))
                    if app.get("url"):
                        link = _hyperlink(app["url"], source_rel(app["url"]))
                        body.append(_paragraph(_run("公告所列申请入口：", bold=True) + link, 40))
            source_runs = [_run("来源：", bold=True)]
            for index, source in enumerate(result["sources"]):
                if index:
                    source_runs.append(_run("；"))
                rid = source_rel(source["url"])
                source_runs.append(_hyperlink(f"{source['label']}：{source['url']}", rid))
            body.append(_paragraph("".join(source_runs), 120))
            body.append(
                _paragraph(
                    _run("—" * 24, size=16, color="BFBFBF"),
                    60,
                )
            )

    sect = (
        "<w:sectPr>"
        '<w:pgSz w:w="11906" w:h="16838"/>'
        '<w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440" '
        'w:header="708" w:footer="708" w:gutter="0"/>'
        "</w:sectPr>"
    )
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        "<w:body>"
        + "".join(body)
        + sect
        + "</w:body></w:document>"
    )
    document_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(rels)
        + "</Relationships>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    package_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/>'
        "</Relationships>"
    )
    return {
        "[Content_Types].xml": content_types,
        "_rels/.rels": package_rels,
        "word/document.xml": document,
        "word/_rels/document.xml.rels": document_rels,
    }


def write_docx(data: dict, path: str) -> None:
    validate_results(data)
    parts = _build_docx_parts(data)
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, content in parts.items():
            z.writestr(name, content.encode("utf-8"))


def publish_files(staged: list[Path], out: Path) -> None:
    """Serialize publishers and restore the previous set if an output is locked."""
    lock = out / ".results-export.lock"
    try:
        lock.mkdir()
    except FileExistsError:
        raise ValueError(f"{lock}: another export is active or an interrupted export needs recovery") from None

    published = []
    try:
        for file in staged:
            target = out / file.name
            if target.exists():
                shutil.copy2(target, lock / file.name)
        for file in staged:
            target = out / file.name
            file.replace(target)
            published.append(target)
    except OSError:
        try:
            for target in reversed(published):
                previous = lock / target.name
                if previous.exists():
                    previous.replace(target)
                else:
                    target.unlink()
        except OSError as recovery_error:
            raise OSError(f"restore failed; previous outputs are in {lock}: {recovery_error}") from recovery_error
        shutil.rmtree(lock)
        raise
    shutil.rmtree(lock)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", help="result JSON produced by the skill")
    parser.add_argument("--out-dir", default=".", help="output directory (default: .)")
    parser.add_argument(
        "--formats",
        default="csv,docx",
        help="comma-separated outputs: csv,docx,coverage (default: csv,docx)",
    )
    parser.add_argument("--check", action="store_true", help="validate input without writing files")
    parser.add_argument("--legacy-csv", action="store_true", help="use the original columns for candidate CSV")
    args = parser.parse_args(argv)
    outputs = {
        "csv": ("results.csv", partial(write_csv, legacy_columns=args.legacy_csv)),
        "docx": ("results.docx", write_docx),
        "coverage": ("coverage.csv", write_coverage),
    }
    formats = [item.strip().lower() for item in args.formats.split(",") if item.strip()]
    unknown = [item for item in formats if item not in outputs]
    if unknown:
        parser.error(f"unknown format(s): {', '.join(unknown)}")
    if not formats:
        parser.error("at least one format is required")

    try:
        data = load_results(args.input)
        if args.check:
            count = len(data["results"])
            suffix = ""
            if "target" not in data["query"] and count:
                suffix = " (legacy snapshot: original groups and recruitment status)"
            print(f"OK: {count} results{suffix}")
            return 0
        out = Path(args.out_dir)
        out.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=out) as temp:
            staged = []
            for fmt in dict.fromkeys(formats):
                filename, writer = outputs[fmt]
                file = Path(temp) / filename
                writer(data, str(file))
                staged.append(file)
            publish_files(staged, out)
            for file in staged:
                print(out / file.name)
    except (ValueError, OSError) as exc:
        parser.exit(2, f"error: {exc}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
