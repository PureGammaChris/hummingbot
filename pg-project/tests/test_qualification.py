import copy
import importlib.util
import json
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

spec = importlib.util.spec_from_file_location("qualification", Path(__file__).resolve().parents[1] /
                                              "ops" / "verify_qualification.py")
q = importlib.util.module_from_spec(spec)
spec.loader.exec_module(q)


class QualificationTests(unittest.TestCase):
    def setUp(self):
        self.sha = "a" * 40
        self.now = datetime(2026, 1, 5, tzinfo=UTC)
        self.data = dict(schema="pg-qualification/v1", commit=self.sha, issued_at="2026-01-04T00:00:00Z",
                         expires_at="2099-01-01T00:00:00Z", connector_sha256="1"*64,
                         deployment_sha256="2"*64, risk_policy_sha256="3"*64,
                         findings=dict.fromkeys(q.ZERO_FINDINGS, 0))
        for name, cases, day in (("uat", q.UAT, 1), ("canary", q.LIVE, 2)):
            checks = {s: dict(passed=True, observations=1, evidence_sha256="4"*64) for s in cases}
            self.data[name] = dict(start=f"2026-01-0{day}T01:00:00Z", end=f"2026-01-0{day}T02:00:00Z",
                                   checks=checks)

    def test_reject_wrong_revision_open_break_or_missing_canary(self):
        q.validate(self.data, self.sha, self.now)
        invalid = copy.deepcopy(self.data)
        invalid["findings"]["unknown_orders"] = 1
        for data, sha in ((invalid, self.sha), (self.data, "b"*40), (self.data | {"canary": {}}, self.sha)):
            with self.assertRaises(ValueError):
                q.validate(data, sha, self.now)

    def test_expiry_and_empty_observation(self):
        with self.assertRaises(ValueError):
            q.validate(self.data | {"expires_at": "2026-01-05T00:00:00Z"}, self.sha, self.now)
        self.data["uat"]["checks"]["operator_drain"]["observations"] = 0
        with self.assertRaises(ValueError):
            q.validate(self.data, self.sha, self.now)

    def test_signature_and_exact_payload(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            priv, pub, evidence, sig = [root / s for s in ("private", "public", "report", "sig")]
            evidence.write_text(json.dumps(self.data))
            for args in (["genpkey", "-algorithm", "ed25519", "-out", priv],
                         ["pkey", "-in", priv, "-pubout", "-out", pub],
                         ["pkeyutl", "-sign", "-rawin", "-inkey", priv, "-in", evidence, "-out", sig]):
                subprocess.run(["openssl", *args], check=True, capture_output=True)
            q.verify(self.sha, evidence, sig, pub)
            evidence.write_bytes(evidence.read_bytes() + b" ")
            with self.assertRaisesRegex(ValueError, "signature"):
                q.verify(self.sha, evidence, sig, pub)
