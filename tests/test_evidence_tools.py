import asyncio
import io
import json
import shutil
import sys
import tempfile
import unittest
import zipfile
from contextlib import ExitStack
from pathlib import Path

from maa_analyzer.features.maa.agent_extensions import AgentToolContext
from maa_analyzer.features.maa.evidence_tools import EvidenceToolError, MaaEvidenceCLI
from maa_analyzer.features.maa.log_tools import LogArchiveTools


_FAKE_CLI = """
import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
assert os.environ['MAA_EVIDENCE_AUTO_UPDATE'] == '0'
assert os.environ['MAA_EVIDENCE_TELEMETRY'] == '0'
if args == ['wait']:
    time.sleep(30)
elif args == ['fail']:
    print('/hidden/stderr', file=sys.stderr)
    sys.exit(9)
elif args[:2] == ['mla', 'inspect']:
    root = Path(args[2])
    assert (root / 'sub' / 'maafw.log').is_file()
    assert not (root / '.env').exists()
    assert '--summary' in args and args[args.index('--format') + 1] == 'json'
    output = Path(args[args.index('--output') + 1])
    output.with_name('calls').open('a').write('inspect\\n')
    output.write_text('{}')
    # Exercise both separator styles even when the test runs on POSIX.
    locator = root.as_posix() + ('/sub/maafw.log' if '--from' in args else '/sub\\\\maafw.log')
    evidence = {'id': 'evidence-1', 'kind': 'mla.failure', 'source': {
        'path': locator, 'line': 7, 'timestamp': '2026-01-01T01:01:01',
    }}
    output.write_text(json.dumps({"schemaVersion": "maa-evidence/v1", "evidence": [evidence]}))
    if '--from' in args:
        if args[args.index('--from') + 1].startswith('2025-'):
            print('bad json')
            sys.exit()
        assert args[args.index('--from') + 1] == '2026-01-01T01:01:00Z'
    print(json.dumps({
        'schemaVersion': 'maa-evidence-summary/v1', 'kind': 'mla', 'notableEvidence': [evidence],
        'missingEvidence': [{'code': 'sample_gap', 'path': str(root)}],
    }))
elif args[0] in ('search', 'view'):
    evidence = json.loads(Path(args[args.index('--input') + 1]).read_text())['evidence'][0]
    if args[0] == 'search':
        assert args[args.index('--task') + 1] == 'Start & Stop'
        assert args[args.index('--limit') + 1] == '2'
        print(json.dumps({'schemaVersion': 'maa-evidence-search/v1', 'evidence': [evidence]}))
    else:
        assert args[args.index('--evidence-id') + 1] == evidence['id']
        print(json.dumps(evidence))
else:
    raise RuntimeError(args)
"""


def _make_zip(path: Path, contents: str, name: str = "sub/maafw.log") -> Path:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(name, contents)
        archive.writestr(".env", "credential")
    path.write_bytes(buffer.getbuffer())
    return path


class EvidenceToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        scratch = Path(directory.name)
        script = scratch / "fake_mek.py"
        script.write_text(_FAKE_CLI, encoding="utf-8")
        self.cli = MaaEvidenceCLI((sys.executable, str(script)))
        self.zip_path = _make_zip(scratch / "logs.zip", "example log contents")

    async def test_report_reuse_query_and_cleanup(self):
        logs = LogArchiveTools(str(self.zip_path))
        with ExitStack() as resources:
            resources.callback(logs.release)
            inspect, query = self.cli.tools(AgentToolContext("alpha", "analysis", logs, resources))
            turn = inspect.invoke.__self__
            self.assertIn("先用", await query.invoke({}))
            first = await inspect.invoke({})
            data = json.loads(first)
            self.assertEqual(data["notableEvidence"][0]["source"]["path"], "sub/maafw.log")
            self.assertEqual(data["missingEvidence"][0]["code"], "sample_gap")
            self.assertNotIn(str(logs.extract_dir), first)
            self.assertEqual(await inspect.invoke({"from": None}), first)
            dated = await inspect.invoke({"from": "2026-01-01T01:01:00Z"})
            self.assertEqual(dated, first)
            self.assertIn("无效 JSON", await inspect.invoke({"from": "2025-01-01"}))
            self.assertEqual(len(list(turn.directory.glob("inspection-*.json"))), 2)
            self.assertEqual((turn.directory / "calls").read_text().count("inspect"), 3)
            self.assertIn("无效", await query.invoke({"task": "--input"}))
            result = json.loads(await query.invoke({"task": "Start & Stop", "limit": 2}))
            evidence_id = data["notableEvidence"][0]["id"]
            self.assertTrue(evidence_id.startswith("mek-"))
            self.assertEqual(result["evidence"][0]["id"], evidence_id)
            self.assertIn("分开查询", await query.invoke({"evidence_id": evidence_id, "task": "Start & Stop"}))
            result = json.loads(await query.invoke({"evidence_id": evidence_id, "limit": 10}))
            self.assertEqual(result["source"]["path"], "sub/maafw.log")
            self.assertEqual(result["source"]["line"], 7)
            report_root, logs_root = turn.directory, logs.extract_dir
        self.assertFalse(report_root.exists())
        self.assertFalse(logs_root.exists())

    async def test_process_failure_timeout_and_cancel_release_slot(self):
        with self.assertRaisesRegex(EvidenceToolError, "退出码 9"):
            await self.cli.run("fail")
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(self.cli.run("wait"), 0.1)
        pending = asyncio.create_task(self.cli.run("wait"))
        await asyncio.sleep(0.1)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        with self.assertRaisesRegex(EvidenceToolError, "退出码 9"):
            await asyncio.wait_for(self.cli.run("fail"), 1)

    @unittest.skipUnless(shutil.which("maa-evidence"), "MaaEvidenceKit CLI is optional")
    async def test_real_cli_reports_missing_evidence(self):
        cli, _ = await MaaEvidenceCLI.probe("maa-evidence")
        empty = _make_zip(self.zip_path, "UI log only", "gui.txt")
        logs = LogArchiveTools(str(empty))
        with ExitStack() as resources:
            resources.callback(logs.release)
            inspect, _ = cli.tools(AgentToolContext("beta", "followup", logs, resources))
            summary = json.loads(await inspect.invoke({}))
            self.assertTrue(summary["missingEvidence"])
            self.assertEqual(summary["evidenceCount"], 0)
