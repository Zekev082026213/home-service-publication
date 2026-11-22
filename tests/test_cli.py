"""命令行与登记簿流程的端到端测试。"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "disclosure", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=300,
    )


class CliTests(unittest.TestCase):
    def test_review_publishable_exit_zero(self):
        result = run("review", "draft-a")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("2025-Q4", result.stdout)
        self.assertIn("person/p24", result.stdout)

    def test_review_json_contains_context(self):
        result = run("review", "draft-a", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        request = payload["requests"][0]
        self.assertEqual(request["quarter"], "2025-Q4")
        self.assertEqual(request["counting_unit"], "person")
        self.assertEqual(request["population_range"], "p24")
        self.assertIn("area", request)
        self.assertIn("count", request)

    def test_audit_reports_minimal_failure(self):
        result = run("audit")
        self.assertEqual(result.returncode, 2)
        self.assertIn("draft-a+draft-b", result.stdout)
        self.assertIn("PUB4", result.stdout)

    def test_audit_clean_subset(self):
        result = run("audit", "--groups", "draft-a,draft-d", "--json")
        payload = json.loads(result.stdout)
        self.assertTrue(payload["clean"])

    def test_published_lists_withdrawn(self):
        result = run("published", "--json")
        payload = json.loads(result.stdout)
        states = {row["id"]: row["state"] for row in payload}
        self.assertEqual(states["PUB2"], "withdrawn")
        self.assertTrue(all(row["still_known"] for row in payload))

    def test_cross_table_mask_uniform(self):
        result = run("cross-table", "p24", "--mask", "--json")
        payload = json.loads(result.stdout)
        self.assertIn("mask_rule", payload)
        values = {value for cell in payload["cells"] for value in cell["counts"].values()}
        self.assertIn("*", values)

    def test_rereview_after_another_group_approved(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = str(Path(directory) / "registry.json")
            self.assertEqual(run("--registry", registry, "approve", "draft-a").returncode, 0)
            # 自己的批准不改变自身指纹。
            own = json.loads(run("--registry", registry, "rereview", "draft-a", "--json").stdout)
            self.assertFalse(own["stale"])
            self.assertEqual(run("--registry", registry, "approve", "draft-d").returncode, 0)
            # 另一组成为公众可见内容后，draft-a 需要重审。
            other = json.loads(run("--registry", registry, "rereview", "draft-a", "--json").stdout)
            self.assertTrue(other["stale"])
            self.assertIn("other_approvals", other["changed"])

    def test_registry_changes_later_group(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = str(Path(directory) / "registry.json")
            run("--registry", registry, "approve", "draft-a")
            later = run("--registry", registry, "review", "draft-b", "--json")
            payload = json.loads(later.stdout)
            self.assertTrue(payload["publishable"])
            self.assertNotEqual(payload["chosen"]["Q3"]["kind"], "exact")

    def test_exposures_listing(self):
        result = run("exposures", "--json")
        payload = json.loads(result.stdout)
        self.assertIn("overtknown", payload)
        self.assertIn("PUB2", payload["overtknown"]["evidence"])

    def test_unknown_group_errors(self):
        result = run("review", "nope")
        self.assertEqual(result.returncode, 1)
        self.assertIn("错误", result.stderr)


if __name__ == "__main__":
    unittest.main()
