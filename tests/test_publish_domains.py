"""Exercise a real local push and reversal without contacting GitHub."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import publish_domains as publisher, source_repair as repair
from tools.patrol_all import read, write


class Publication(unittest.TestCase):
    def test_observation(self):
        with patch.object(repair, "history", return_value=[]), patch.object(repair, "git") as git:
            with self.assertRaises(ValueError):
                publisher.publish()
            git.assert_not_called()

    def test_publish(self):
        self.exercise(False)

    def test_publish_rules(self):
        self.exercise(True)

    def exercise(self, rules):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            remote = str(root / "remote.git")
            repo = root / "client"
            subprocess.run(["git", "init", "-q", "--bare", "-b", "main", remote], check=True)
            subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
            log = repo / "reports/repairs"
            name = "domains.json"
            domain = "new.example"
            result = dict(ok=True, domain=domain, configured=domain, attempted=[dict(ok=True, domain=domain)])
            report = dict(checked="2099-01-01", cases={"klmanga": dict(attempts=[result])})
            with patch.multiple(repair, ROOT=repo, LOG=log), patch.object(publisher, "URL", remote), \
                    patch.object(repair, "gate", return_value=report):
                git = repair.git
                git("config", "core.autocrlf", "false")
                git("remote", "add", "origin", remote)
                entry = dict(active_domain="old.example", seeds=["old.example", domain],
                             host_pattern="example", signature="fixture")
                doc = dict(schema_version=1, sources=dict(klmanga=entry))
                if rules:
                    from core.sources.online_rules import DEFAULTS
                    doc["rules_v1"] = json.loads(json.dumps(DEFAULTS))
                    report["cases"]["challenge"] = dict(attempts=[dict(ok=True)])
                old = json.dumps(doc).encode()
                (repo / name).write_bytes(old)
                git("add", name)
                repair.commit(name, "base")
                git("push", "origin", "main")
                base = repair.clean()
                record = dict(id="12345", file=name, case="klmanga", base=base)
                if rules:
                    record["case"] = "challenge"
                    doc["rules_v1"]["naverko"]["search_key"] = "newList"
                else:
                    entry["active_domain"] = domain
                new = json.dumps(doc).encode()
                (repo / name).write_bytes(new)
                repair.commit(name, "repair")
                record["commit"] = repair.clean()
                repair.event(record, "已应用")
                folder = log / record["id"]
                (folder / "before").write_bytes(old)
                (folder / "after").write_bytes(new)
                result["domain"] = "redirect.example"
                with self.assertRaises(ValueError):
                    publisher.publish()
                result["domain"] = domain
                if rules:
                    report["rules_v1"] = doc["rules_v1"]
                self.assertEqual(publisher.publish(), record["commit"])
                self.assertEqual(publisher.publish(), record["commit"])
                repair.rollback(record)
                self.assertEqual(publisher.publish(), repair.clean())
                self.assertEqual(read(folder / "published.json")["status"], "已回滚")
                self.assertEqual(git("--git-dir=" + remote, "show", "main:" + name), old)
                record["base"] = repair.clean()
                (repo / "extra").write_text("local only")
                git("add", "extra")
                git("-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "local")
                record["base"] = repair.clean()
                (repo / name).write_bytes(new)
                repair.commit(name, "second change")
                record["commit"] = repair.clean()
                repair.event(record, "已应用")
                with self.assertRaisesRegex(ValueError, "基线"):
                    publisher.publish()
                self.assertEqual(git("--git-dir=" + remote, "show", "main:" + name), old)


if __name__ == "__main__":
    unittest.main(verbosity=2)
