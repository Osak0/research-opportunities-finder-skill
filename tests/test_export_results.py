"""Offline acceptance tests for the public CLI and the result contract."""
import codecs
import copy
import csv
import json
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from scripts.export_results import publish_files, validate_results


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "export_results.py"
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
UPSTREAM_CSV_HEADER = (
    "name, college, lab, title, direction, topic, undergrad_statement, "
    "direction_status, undergrad_status, grade_status, school_status, time_status, "
    "recency_status, unknowns, group, fit_notes, recommendation, sources, notes, "
    "query_mode, coverage_statement, checked_at"
).split(", ")


def example(name="mentors"):
    return json.loads((ROOT / "examples" / f"{name}.json").read_text(encoding="utf-8"))


def project():
    data = example()
    data["results"] = data["results"][:1]
    data["query"].update(target="project", hard_conditions=["school", "current_open"])
    return data


def legacy_snapshot():
    data = example("mentors")
    query = data["query"]
    del query["target"]
    del query["hard_conditions"]
    query["checked_at"] = "2026年11月28日"
    del data["results"][0]["recency"]["deadline_at"]
    data["results"][0]["recency"]["checked_at"] = query["checked_at"]
    data["results"][0]["conditions"]["major"] = "原始记录自定义备注"
    return data


class ContractTests(unittest.TestCase):
    def test_application_window_across_both_boundaries(self):
        data = example("projects")
        recency = data["results"][0]["recency"]
        recency["opens_at"] = "2026-11-29"
        with self.assertRaisesRegex(ValueError, "expected not_yet_open"):
            validate_results(data)
        recency["status"] = "not_yet_open"
        with self.assertRaisesRegex(ValueError, "current_open"):
            validate_results(data)
        data["query"]["hard_conditions"].remove("current_open")
        validate_results(data)
        for day in ("2026-11-29", "2026-11-30"):
            data["query"]["checked_at"] = day
            recency["status"] = "deadline_open"
            validate_results(data)
        data["query"]["checked_at"] = "2026-12-01"
        with self.assertRaisesRegex(ValueError, "expected deadline_expired"):
            validate_results(data)

    def test_known_opening_without_deadline(self):
        data = project()
        data["query"]["hard_conditions"] = []
        recency = data["results"][0]["recency"]
        del recency["deadline_at"]
        recency.update(status="not_yet_open", opens_at="2026-12-01")
        validate_results(data)
        data["query"]["checked_at"] = "2026-12-01"
        with self.assertRaisesRegex(ValueError, "opens_at"):
            validate_results(data)

    def test_window_rejects_reversed_or_invalid_dates(self):
        data = example("projects")
        recency = data["results"][0]["recency"]
        for opens, field in (("2026-12-01", "deadline_at"), ("2026-02-30", "opens_at")):
            with self.subTest(opens=opens), self.assertRaisesRegex(ValueError, field):
                recency["opens_at"] = opens
                validate_results(data)

    def test_future_intake_excluded_from_every_current_open_group(self):
        data = project()
        data["query"]["target"] = "mentor"
        result = data["results"][0]
        result["recency"].update(opens_at="2026-11-29", status="not_yet_open")
        for group in ("confirmed", "pending", "lead"):
            with self.subTest(group=group), self.assertRaisesRegex(ValueError, "current_open"):
                result["group"] = group
                validate_results(data)

    def test_application_fields_require_attribution(self):
        invalid_fields = (
            ("url", "portal"),
            ("url", "https://example.org:PORT/form"),
            ("url", "https://example.org:65536/form"),
            ("url", "https://example.org:0/form"),
            ("source", None),
            ("quote", " "),
            ("checked_at", "2026-12-01"),
        )
        for field, invalid in invalid_fields:
            with self.subTest(field=field, value=invalid), self.assertRaisesRegex(ValueError, rf"application\.{field}"):
                data = example("projects")
                data["results"][0]["application"][field] = invalid
                validate_results(data)

    def test_coverage_rejects_malformed_counts_and_pages(self):
        for key, value in (("discovered", True), ("verified", -1), ("read_in_depth", "6"), ("failed_pages", "x")):
            with self.subTest(field=key), self.assertRaisesRegex(ValueError, key):
                data = project()
                data["query"]["coverage"][key] = value
                validate_results(data)
    def test_project_requires_every_hard_condition(self):
        data = project()
        validate_results(data)
        result = data["results"][0]
        result["conditions"]["school"] = {"status": "unknown"}
        with self.assertRaisesRegex(ValueError, r"conditions\.school"):
            validate_results(data)
        result["group"] = "pending"
        with self.assertRaisesRegex(ValueError, "group"):
            validate_results(data)

    def test_hard_conflict_excluded_from_all_mentor_groups(self):
        data = project()
        data["query"]["target"] = "mentor"
        result = data["results"][0]
        result["conditions"]["school"]["status"] = "conflicts"
        for group in ("pending", "lead", "confirmed"):
            with self.subTest(group=group), self.assertRaisesRegex(ValueError, "school"):
                result["group"] = group
                validate_results(data)

    def test_mixed_list_preserves_project_rules(self):
        data = example()
        data["query"]["target"] = "mixed"
        data["results"][0]["kind"] = "project"
        data["results"][1]["kind"] = "mentor"
        validate_results(data)
        data["results"][1]["kind"] = "project"
        with self.assertRaisesRegex(ValueError, "group"):
            validate_results(data)

    def test_confirmation_only_excludes_pending_mentors(self):
        data = example()
        data["query"]["confirmed_only"] = True
        with self.assertRaisesRegex(ValueError, "group"):
            validate_results(data)

    def test_project_requires_undergraduate_evidence_even_without_filters(self):
        data = project()
        data["query"]["hard_conditions"] = []
        data["results"][0]["conditions"]["undergrad"] = {"status": "unknown"}
        with self.assertRaisesRegex(ValueError, "undergrad"):
            validate_results(data)

    def test_extra_hard_condition_needs_its_own_evidence(self):
        data = project()
        data["query"]["hard_conditions"].append("remote")
        with self.assertRaisesRegex(ValueError, "remote"):
            validate_results(data)
        data["results"][0]["conditions"]["remote"] = {
            "status": "meets", "quote": "Remote participation is welcome.", "source": "https://example.org/remote",
        }
        validate_results(data)

    def test_deadline_uses_query_snapshot_including_last_day(self):
        data = project()
        recency = data["results"][0]["recency"]
        data["query"]["checked_at"] = recency["deadline_at"]
        validate_results(data)
        data["query"]["checked_at"] = "2026-12-01"
        with self.assertRaisesRegex(ValueError, "deadline_expired"):
            validate_results(data)
        recency["status"] = "deadline_expired"
        with self.assertRaisesRegex(ValueError, "current_open|expired"):
            validate_results(data)
        historical = copy.deepcopy(data)
        historical["query"].update(target="mentor", hard_conditions=[])
        historical["results"][0]["group"] = "lead"
        validate_results(historical)

    def test_future_evidence_cannot_support_a_snapshot(self):
        for location in ("result", "condition", "recency", "source"):
            with self.subTest(location=location):
                data = project()
                result = data["results"][0]
                owner = {"result": result, "condition": result["conditions"]["school"],
                         "recency": result["recency"], "source": result["sources"][0]}[location]
                owner["checked_at"] = "2026-11-29"
                with self.assertRaisesRegex(ValueError, "later than query.checked_at"):
                    validate_results(data)

    def test_invalid_dates(self):
        for field, value in (("deadline_at", None), ("deadline_at", "2026-02-29"),
                             ("checked_at", None), ("checked_at", "20261128")):
            with self.subTest(field=field, value=value):
                data = project()
                obj = data["query"] if field == "checked_at" else data["results"][0]["recency"]
                obj[field] = value
                with self.assertRaisesRegex(ValueError, field):
                    validate_results(data)

    def test_current_open_requires_dated_call_or_current_quota(self):
        data = project()
        recency = data["results"][0]["recency"]
        del recency["deadline_at"]
        for status in ("long_term", "posted_quota_tbd"):
            recency["status"] = status
            with self.subTest(status=status), self.assertRaisesRegex(ValueError, "current_open"):
                validate_results(data)
        recency.update(status="quota_open", quote="This intake has one remaining place.")
        validate_results(data)
        recency["checked_at"] = "2026-11-27"
        with self.assertRaisesRegex(ValueError, "checked_at"):
            validate_results(data)

    def test_recommendations_require_matching_mode(self):
        for name in ("mentors", "directions"):
            with self.subTest(name=name):
                data = example(name)
                data["results"][0]["recommendation"] = "优先了解"
                with self.assertRaisesRegex(ValueError, "recommendation"):
                    validate_results(data)
                data["query"]["mode"] = "matching"
                validate_results(data)

    def test_new_contract_requires_both_query_fields(self):
        for field in ("target", "hard_conditions"):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, rf"query\.{field}"):
                data = example()
                del data["query"][field]
                validate_results(data)

    def test_structured_deadline_requires_new_query_fields(self):
        data = example()
        del data["query"]["target"]
        del data["query"]["hard_conditions"]
        with self.assertRaisesRegex(ValueError, "structured application windows"):
            validate_results(data)

    def test_malformed_field_reports_path(self):
        for field, value in (("name", None), ("unknowns", [None]), ("group", {})):
            with self.subTest(field=field):
                data = project()
                data["results"][0][field] = value
                with self.assertRaisesRegex(ValueError, field):
                    validate_results(data)
        data = project()
        data["results"][0]["recency"]["source"] = "not a source URL"
        with self.assertRaisesRegex(ValueError, r"recency.source"):
            validate_results(data)


class ExportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / "out"

    def cli(self, data, *args):
        path = self.root / "input.json"
        path.write_text(json.dumps(data), encoding="utf-8-sig")
        return subprocess.run([sys.executable, "-X", "utf8", str(CLI), str(path),
                               "--out-dir", str(self.out), *args],
                              capture_output=True, encoding="utf-8")

    def export(self, data):
        proc = self.cli(data)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        csv_path = self.out / "results.csv"
        self.assertTrue(csv_path.read_bytes().startswith(codecs.BOM_UTF8))
        with csv_path.open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        with zipfile.ZipFile(self.out / "results.docx") as z:
            doc = ET.fromstring(z.read("word/document.xml"))
            rels = ET.fromstring(z.read("word/_rels/document.xml.rels"))
        targets = {r.get("Id"): r.get("Target") for r in rels}
        return rows, doc, targets

    def test_original_cli_exports_nonempty_legacy_snapshot(self):
        data = legacy_snapshot()
        rows, doc, targets = self.export(data)
        self.assertEqual(list(rows[0]), UPSTREAM_CSV_HEADER)
        self.assertEqual([row["group"] for row in rows], ["明确匹配", "资格待确认"])
        self.assertEqual(rows[0]["recency_status"], "明确有效期（未截止）")
        self.assertEqual(rows[0]["checked_at"], data["query"]["checked_at"])
        self.assertIn("旧版结果快照", "".join(doc.itertext()))
        self.assertIn("https://example.org/team", targets.values())

    def test_original_header_only_for_legacy_empty_export(self):
        data = legacy_snapshot()
        data["results"] = []
        proc = self.cli(data, "--formats", "csv")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with (self.out / "results.csv").open(encoding="utf-8-sig", newline="") as f:
            self.assertEqual(list(csv.reader(f)), [UPSTREAM_CSV_HEADER])

    def test_fixed_column_consumers_can_read_new_candidate_results(self):
        data = example("projects")
        proc = self.cli(data, "--legacy-csv", "--formats", "csv,docx")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with (self.out / "results.csv").open(encoding="utf-8-sig", newline="") as f:
            self.assertEqual(csv.DictReader(f).fieldnames, UPSTREAM_CSV_HEADER)
        with zipfile.ZipFile(self.out / "results.docx") as doc:
            self.assertIn(data["results"][0]["application"]["url"],
                          doc.read("word/_rels/document.xml.rels").decode())

    def test_open_external_undergraduate_project_exports_proof(self):
        data = project()
        result = data["results"][0]
        school = result["conditions"]["school"]
        school.update(quote='外校本科生可申请, 须提交"意向书"。', source="https://example.org/?a=1&b=2",
                      checked_at="2026-11-26", published_at="2026-11-01")
        rows, doc, targets = self.export(data)
        self.assertEqual([r["name"] for r in rows], [result["name"]])
        self.assertEqual(rows[0]["deadline_at"], result["recency"]["deadline_at"])
        for e in (school, result["recency"]):
            paras = [p for p in doc.iter(W + "p") if e["quote"] in "".join(p.itertext())]
            self.assertEqual(len(paras), 1)
            links = [targets[h.get(R + "id")] for h in paras[0].iter(W + "hyperlink")]
            self.assertIn(e["source"], links)
            for value in (e["quote"], e["source"], e["checked_at"], e["published_at"]):
                self.assertIn(value, rows[0]["evidence"])
                self.assertIn(value, "".join(paras[0].itertext()))

    def test_project_application_and_window_survive_both_exports(self):
        data = example("projects")
        result = data["results"][0]
        app = result["application"]
        app["url"] = "https://example.org:8443/application?program=demo&round=1"
        rows, doc, targets = self.export(data)
        self.assertEqual(rows[0]["opens_at"], result["recency"]["opens_at"])
        self.assertEqual(rows[0]["application_quote"], app["quote"])
        self.assertEqual(rows[0]["application_url"], app["url"])
        self.assertEqual(rows[0]["application_source"], app["source"])
        self.assertEqual(rows[0]["application_checked_at"], app["checked_at"])
        parents = [p for p in doc.iter(W + "p") if app["quote"] in "".join(p.itertext())]
        self.assertEqual(len(parents), 1)
        self.assertIn(app["source"], [targets[h.get(R + "id")] for h in parents[0].iter(W + "hyperlink")])
        self.assertIn(app["url"], targets.values())
        self.assertIn(result["recency"]["opens_at"], "".join(doc.itertext()))

    def test_mail_application_with_no_form(self):
        data = example("projects")
        app = data["results"][0]["application"]
        app.pop("url")
        app.pop("checked_at")
        app["quote"] = "将个人简历发送至公告列出的邮箱。"
        rows, doc, _ = self.export(data)
        self.assertEqual(rows[0]["application_url"], "")
        self.assertEqual(rows[0]["application_checked_at"], data["query"]["checked_at"])
        self.assertIn(app["quote"], "".join(doc.itertext()))
        self.assertNotIn("公告所列申请入口", "".join(doc.itertext()))

    def test_zero_results_preserve_query_level_coverage(self):
        data = example("projects")
        data["results"] = []
        coverage = data["query"]["coverage"]
        coverage["verified"] = 0
        del coverage["read_in_depth"]
        rows, doc, _ = self.export(data)
        self.assertEqual(rows, [])
        self.assertFalse((self.out / "coverage.csv").exists())
        word = "".join(doc.itertext())
        for value in (coverage["scope"], coverage["failed_pages"][0], coverage["stop_reason"], "已核验条目数：0"):
            self.assertIn(value, word)
        proc = self.cli(data, "--formats", "coverage")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with (self.out / "coverage.csv").open(encoding="utf-8-sig", newline="") as f:
            (row,) = csv.DictReader(f)
        self.assertEqual(row["result_count"], "0")
        self.assertEqual(row["verified"], "0")
        self.assertEqual(row["read_in_depth"], "")
        self.assertEqual(row["failed_pages"], coverage["failed_pages"][0])

    def test_directions_are_research_cards(self):
        data = example("directions")
        rows, doc, targets = self.export(data)
        result = data["results"][0]
        for key in ("explanation", "research_example", "first_question"):
            self.assertEqual(rows[0][key], result[key])
            self.assertIn(result[key], "".join(doc.itertext()))
        self.assertIn(result["sources"][0]["url"], targets.values())
        self.assertNotIn("group", rows[0])
        self.assertNotIn("本轮没有明确匹配", "".join(doc.itertext()))

    def test_csv_renders_formula_like_input_as_text(self):
        data = project()
        data["results"][0]["name"] = "=1+1"
        rows, doc, _ = self.export(data)
        self.assertEqual(rows[0]["name"], "'=1+1")
        self.assertIn("=1+1", "".join(doc.itertext()))

    def test_unrepresentable_text_rejected_before_writing(self):
        data = project()
        data["results"][0]["notes"] = "line\x0b two"
        proc = self.cli(data)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("results[0].notes", proc.stderr)
        self.assertFalse(self.out.exists())

    def test_zero_results_still_readable(self):
        data = project()
        data["results"] = []
        rows, doc, _ = self.export(data)
        self.assertEqual(rows, [])
        self.assertIn("本轮没有明确匹配", "".join(doc.itertext()))

    def test_failed_second_replacement_restores_previous_set(self):
        staged = [self.root / "results.csv", self.root / "results.docx"]
        self.out.mkdir()
        for f in staged:
            f.write_bytes(b"new")
            (self.out / f.name).write_bytes(b"old")
        original_replace = Path.replace

        def simulate_word_lock(file, target):
            if file == staged[1]:
                raise PermissionError("file in use")
            return original_replace(file, target)

        with patch.object(Path, "replace", simulate_word_lock), self.assertRaises(PermissionError):
            publish_files(staged, self.out)
        self.assertEqual({p.name: p.read_bytes() for p in self.out.iterdir()},
                         {"results.csv": b"old", "results.docx": b"old"})
        staged[0].write_bytes(b"new")
        publish_files(staged, self.out)
        self.assertTrue(all(p.read_bytes() == b"new" for p in self.out.iterdir()))

    def test_incomplete_or_active_export_cannot_be_overwritten(self):
        self.out.mkdir()
        (self.out / ".results-export.lock").mkdir()
        (self.out / "results.csv").write_bytes(b"previous")
        proc = self.cli(project())
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("another export", proc.stderr)
        self.assertEqual((self.out / "results.csv").read_bytes(), b"previous")

    def test_check_and_rejected_input_leave_outputs_alone(self):
        data = project()
        self.assertEqual(self.cli(data, "--check").returncode, 0)
        self.assertFalse(self.out.exists())
        self.export(data)
        before = {f.name: f.read_bytes() for f in self.out.iterdir()}
        data["results"][0]["conditions"]["school"] = {"status": "unknown"}
        proc = self.cli(data)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("conditions.school", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(before, {f.name: f.read_bytes() for f in self.out.iterdir()})


if __name__ == "__main__":
    unittest.main()
