"""Offline tests for the DISA STIG Conversion Tool. Standard library only, no network.

    python -m unittest discover -s apps/disa-stig-conversion-tool -p "test_*.py"

The SWIS client is replaced by FakeSwis, an in-memory stand-in for the parts of
Cirrus.PolicyReports and Orion.PolicyEngine.Policy the tool touches. It honours the
same query()/invoke() surface SwisClient exposes, so every command runs end to end
against it. FakeSwis models only what the tests need; it is not evidence of how a
real server behaves (for example, whether AddPolicyRule keeps a submitted RuleId is
Unverified, and the fake simply keeps it).

When Windows PowerShell (or pwsh) is on PATH, the PowerShell edition is also parsed,
its own test script is run, and both editions convert the same inputs so their
RuleIds, PolicyIds, SCM uniqueIds, report names and payloads can be compared.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import http.client
import http.server
import io
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
import zipfile
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import disa_stig_tool as tool  # noqa: E402

POWERSHELL = shutil.which("powershell") or shutil.which("pwsh")
PS_TOOL = os.path.join(HERE, "disa_stig_tool.ps1")
PS_TEST = os.path.join(HERE, "test_disa_stig_tool.ps1")
PY_TOOL = os.path.join(HERE, "disa_stig_tool.py")

# The log line contract both editions follow (test_disa_stig_tool.ps1 uses the same
# expression): UTC ISO-8601 with milliseconds and Z, level padded to 5, component
# padded to 6, then the message on one line.
LOG_LINE_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z (DEBUG|INFO |WARN |ERROR) "
    r"(main  |parse |route |scope |build |swis  |import|verify|rollbk|remove|scm   "
    r"|file  |gui   ) .*$")

XXE_XML = (b'<?xml version="1.0" encoding="UTF-8"?>\n'
           b'<!DOCTYPE Benchmark [<!ENTITY xxe SYSTEM "file:///C:/Windows/win.ini">]>\n'
           b'<Benchmark xmlns="http://checklists.nist.gov/xccdf/1.1" id="XXE_STIG">'
           b'<title>&xxe;</title><version>1</version></Benchmark>\n')
DTD_ONLY_XML = (b'<?xml version="1.0"?>\n<!DOCTYPE Benchmark [<!ENTITY a "aaaaaaaaaa">]>\n'
                b'<Benchmark xmlns="http://checklists.nist.gov/xccdf/1.1" id="DTD_STIG">'
                b'<title>&a;</title></Benchmark>\n')
NASTY_VULN = "V-77$(Remove-Item C:\\x)`\"'\u2019"


def read_log_lines(path):
    with open(path, encoding="utf-8", newline="") as fh:
        text = fh.read()
    assert "\r" not in text, "log lines must end in LF only"
    return [line for line in text.split("\n") if line]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def make_rule(n, severity="medium", check="", oval="", title=None, fix="Configure it."):
    return {
        "vuln_id": f"V-{n}", "rule_id": f"SV-{n}r1_rule", "stig_id": f"TEST-ND-{n:06d}",
        "severity": severity, "title": title or f"Rule {n} must hold.",
        "discussion": f"Discussion {n}.", "check_content": check, "oval_ref": oval,
        "fix_text": fix, "ccis": [f"CCI-{n:06d}"],
    }


def reg_check(value="0x00000001 (1)", hive="HKEY_LOCAL_MACHINE", path="\\SOFTWARE\\Policies\\Test\\",
              name="TestValue", kind="REG_DWORD", extra=""):
    """A STIG check text in DISA's registry layout (CRLF and trailing spaces included)."""
    return ("If the following registry value does not exist or is not configured as specified, "
            f"this is a finding:\r\n\r\nRegistry Hive: {hive} \r\nRegistry Path: {path}\r\n\r\n"
            f"Value Name: {name}\r\n\r\nValue Type: {kind}\r\nValue: {value}\r\n{extra}")


# (check text, expected scm_registry_check result or None). Used by the unit test and,
# as REG_CASES, by the edition parity test.
REG_EXPECTED = [
    (reg_check(), {"key": "HKEY_LOCAL_MACHINE\\SOFTWARE\\Policies\\Test\\", "name": "TestValue",
                   "expected": 1, "allow_missing": False}),
    (reg_check("0"), {"key": "HKEY_LOCAL_MACHINE\\SOFTWARE\\Policies\\Test\\", "name": "TestValue",
                      "expected": 0, "allow_missing": False}),
    (reg_check("0x0000000f (15)", path="SYSTEM\\CurrentControlSet\\Services\\X {1}\\Parameters"),
     {"key": "HKEY_LOCAL_MACHINE\\SYSTEM\\CurrentControlSet\\Services\\X {1}\\Parameters\\",
      "name": "TestValue", "expected": 15, "allow_missing": False}),
    (reg_check("0x00000003 (3) (or if the Value Name does not exist)"),
     {"key": "HKEY_LOCAL_MACHINE\\SOFTWARE\\Policies\\Test\\", "name": "TestValue",
      "expected": 3, "allow_missing": True}),
    (reg_check("0 (or if the Value Name does not exist)").replace("Value Type:", "Type:"),
     {"key": "HKEY_LOCAL_MACHINE\\SOFTWARE\\Policies\\Test\\", "name": "TestValue",
      "expected": 0, "allow_missing": True}),
    (reg_check("0x00000002 (3)"), None),                       # hex and decimal disagree
    (reg_check("0x00000001 (1) (or greater)"), None),          # a range
    (reg_check("1 (Secure Boot only) or 3 (Secure Boot and DMA Protection)"), None),
    (reg_check("99999999999"), None),                          # not a DWORD
    (reg_check(hive="HKEY_CURRENT_USER"), None),               # not the machine hive
    (reg_check(kind="REG_SZ"), None),
    (reg_check(extra="\r\nValue Name: Second\r\nValue: 1\r\n"), None),   # two values
    (reg_check(path="\\SOFTWARE\\Bad\"Quote\\"), None),
    (reg_check(path="\\SOFTWARE\\\\Double\\"), None),
    (reg_check(name="Bad$(x)"), None),
    (reg_check(path="\\"), None),
    # An applicability condition: one registry read cannot tell which group the node is in.
    ("This applies to domain controllers. It is NA for other systems.\r\n\r\n" + reg_check(), None),
    ("This is not applicable for Domain Controllers.\r\n\r\n" + reg_check(), None),
    (reg_check(extra="\r\nUAC requirements are Not Applicable for Server Core installations."), None),
    # "NA" inside a longer word is not an applicability clause.
    ("Verify the NAS and DNA settings.\r\n\r\n" + reg_check(),
     {"key": "HKEY_LOCAL_MACHINE\\SOFTWARE\\Policies\\Test\\", "name": "TestValue",
      "expected": 1, "allow_missing": False}),
    ("Verify the setting in the Local Security Policy. If it is not set, this is a finding.", None),
    ("", None),
]
REG_CASES = [text for text, _expected in REG_EXPECTED]


def make_benchmark(bid, rules, title=None, source="test-xccdf.xml"):
    return {
        "source": source, "benchmark_id": bid, "title": title or f"Benchmark {bid}",
        "version": "3", "release": "Release: 8 Benchmark Date: 01 Jul 2026",
        "status_date": "2026-07-01", "edition": "manual", "rules": rules,
    }


def xccdf_xml(bid, title, groups):
    """A minimal XCCDF 1.1 benchmark. groups: (vuln, rule, severity, check, oval, fix)."""
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<Benchmark xmlns="http://checklists.nist.gov/xccdf/1.1"'
        + (f' id="{bid}"' if bid else "") + ' xml:lang="en">',
        '  <status date="2026-07-01">accepted</status>',
        f"  <title>{title}</title>",
        '  <plain-text id="release-info">Release: 8 Benchmark Date: 01 Jul 2026</plain-text>',
        "  <version>3</version>",
    ]
    for vuln, rule, severity, check, oval, fix in groups:
        check_xml = ""
        if check:
            check_xml = f'<check system="C-1"><check-content>{check}</check-content></check>'
        elif oval:
            check_xml = (f'<check system="http://oval.mitre.org/XMLSchema/oval-definitions-5">'
                         f'<check-content-ref name="{oval}" href="oval.xml"/></check>')
        parts.append(
            f'  <Group id="{vuln}"><title>SRG-NET-000001</title>'
            f'<Rule id="{rule}" severity="{severity}"><version>CISC-{vuln}</version>'
            f"<title>The device must satisfy {vuln} &amp; keep &quot;quotes&quot;.</title>"
            f"<description>&lt;VulnDiscussion&gt;Why {vuln} matters.&lt;/VulnDiscussion&gt;</description>"
            f'<ident system="http://cyber.mil/cci">CCI-00{vuln[2:]}</ident>'
            f'<fixtext fixref="F-1">{fix}</fixtext>{check_xml}</Rule></Group>')
    parts.append("</Benchmark>")
    return "\n".join(parts)


NDM_GROUPS = [
    ("V-1001", "SV-1001r1_rule", "high",
     "Review the configuration:\nip http server\nIf it is present, this is a finding.", "",
     "Configure:\nno ip http server"),
    ("V-1002", "SV-1002r2_rule", "medium",
     "Verify logging:\nlogging host 10.1.1.*\nIf missing, this is a finding.", "",
     "logging host 10.1.1.5"),
    ("V-1003", "SV-1003r1_rule", "low", "", "oval:mil.disa.stig.cisco:def:1003",
     "Apply the fix."),
]
RTR_GROUPS = [
    ("V-2001", "SV-2001r1_rule", "medium", "Check:\ninterface Loopback0\nOtherwise a finding.",
     "", "interface Loopback0"),
]


def capture():
    """Collect log lines from the tool's log= callbacks."""
    lines = []
    return lines, lines.append


# ---------------------------------------------------------------------------
# FakeSwis: an in-memory NCM / SCM stand-in with the SwisClient surface
# ---------------------------------------------------------------------------

def _n(value):
    return tool._norm_id(value)


class FakeRequestsTimeout(OSError):
    """Shaped like requests.exceptions.ReadTimeout, whose bases end in IOError."""


FakeRequestsTimeout.__module__ = "requests.exceptions"
FakeRequestsTimeout.__name__ = FakeRequestsTimeout.__qualname__ = "ReadTimeout"

DOCUMENTED_400S = ("HTTP 400 from AddPolicyRule\nValue cannot be null. Parameter name: input",
                   "HTTP 400 from AddPolicy\nVerb Cirrus.PolicyReports.AddPolicy cannot "
                   "unpackage parameter 0")
UNDOCUMENTED_400 = "HTTP 400 from AddPolicyRule\nRule name must not be empty."
FORBIDDEN_403 = "HTTP 403 from Invoke/Cirrus.PolicyReports/StartCaching\nAccess is denied."


class FakeSwis:
    """In-memory Cirrus.PolicyReports / Orion.PolicyEngine.Policy.

    Knobs for the failure paths (all off by default):
      fail[verb] = exception, or (exception, n) to let n calls succeed first, or a list
                   with one entry per call (None lets that call through); "query"
                   fails queries the same way
      results[verb] = a value returned instead of the modelled one (e.g. a string)
      reject_items: every per-item AddPolicyRule is refused with a documented 400
      nested: None (the nested console-XML AddPolicyReport is refused with a documented
              400), "report-only" (it stores only the report row, as one server was
              observed doing), or "full" (it stores the whole tree)
      in_ids_broken: every IN @ids query returns no rows
      drop_rule_on_readback: GetPolicyReport leaves the last rule of each policy out
      nodes: (Vendor, MachineType) rows of Orion.Nodes for the scope preflight
      explicit_scope_count: the count an explicit --node-where query returns, or an
                            exception to raise (NCM SQL that is not valid SWQL)

    evaluate (2.4.0) reads these, keyed as the tool's queries bind them:
      scm_nodes: NodeID -> (Caption, MachineType, ObjectSubType)
      scm_assigned: PolicyID -> [NodeID as the string AssignedPolicy.EntityIDs holds];
                    the TOP 100 list query returns the first 100 as the server does, the
                    one-node and COUNT queries see them all
      scm_count: PolicyID -> the COUNT query's N instead of the real count (NO_ROW for no
                 row, None for a null N)
      scm_rows: (PolicyID, NodeID string) -> AssignedRule/Rule join rows
      scm_last: (PolicyID, NodeID string) -> the MAX(LastUpdate) each query returns in
                turn, the last one repeating; NO_ROW stands for a query with no row
      scm_errors: (PolicyID, NodeID string) -> AssignedRuleError title/count rows
      scm_polling: NodeID -> NodesPollingErrors rows
    """

    NO_ROW = object()

    def __init__(self, tree_has_policy_ids=True):
        self.reports = {}      # id -> {"Name", "policies": [ids], "ReportStatus": bool}
        self.policies = {}     # id -> {"PolicyName", "rules": [ids]}
        self.rules = {}        # id -> RuleName
        self.scm = []          # SCM policy rows
        self.calls = []
        self.tree_has_policy_ids = tree_has_policy_ids
        self.fail_add_report = set()   # report names whose AddPolicyReport fails (HTTP 500)
        self.reject_all_after = None   # after N reports exist, every write is HTTP 400
        self.next_scm_id = 100
        self.fail = {}
        self.results = {}
        self.reject_items = False
        self.nested = None
        self.in_ids_broken = False
        self.drop_rule_on_readback = False
        self.nodes = [("Cisco", "Cisco IOS Software C2960"), ("Cisco", "Cisco IOS-XE C9300"),
                      ("Juniper", "Juniper SRX 340")]
        self.explicit_scope_count = 1
        self.scm_rule_ids = set()
        self.scm_nodes = {}
        self.scm_assigned = {}
        self.scm_count = {}
        self.scm_rows = {}
        self.scm_last = {}
        self.scm_errors = {}
        self.scm_polling = {}

    # -- helpers ------------------------------------------------------------
    @staticmethod
    def node_uri(node_id):
        return f"swis://orion.example.com/Orion/Orion.Nodes/NodeID={node_id}"

    def _evaluate_query(self, swql, p):
        """The evaluate reads, matched on the tool's exact query text; None when the
        query is not one of them."""
        if swql in (tool.EVAL_POLICY_BY_ID, tool.EVAL_POLICY_BY_NAME):
            key, value = ("PolicyID", p["id"]) if "@id" in swql else ("Name", p["n"])
            return [{"PolicyID": r["PolicyID"], "Name": r["Name"],
                     "PluginName": r.get("PluginName"), "BuiltIn": r.get("BuiltIn", False)}
                    for r in self.scm if r[key] == value]
        if swql == tool.EVAL_ASSIGNED:
            # SELECT TOP 100: the server lists no more than 100 rows.
            return [{"EntityIDs": n, "UnknownRulesCount": 0, "PassedRulesCount": 0,
                     "FailedRulesCount": 0, "EvaluatedRulesCount": 0}
                    for n in self.scm_assigned.get(p["p"], [])[:100]]
        if swql == tool.EVAL_ASSIGNED_ONE:
            return [{"EntityIDs": n} for n in self.scm_assigned.get(p["p"], [])
                    if n == p["n"]][:1]
        if swql == tool.EVAL_ASSIGNED_COUNT:
            count = self.scm_count.get(p["p"], len(self.scm_assigned.get(p["p"], [])))
            return [] if count is self.NO_ROW else [{"N": count}]
        if swql == tool.EVAL_NODE:
            node = self.scm_nodes.get(p["id"])
            return [] if node is None else [{"NodeID": p["id"], "Caption": node[0],
                                             "MachineType": node[1], "ObjectSubType": node[2],
                                             "Uri": self.node_uri(p["id"])}]
        if swql == tool.EVAL_LAST_UPDATE:
            queue = self.scm_last.get((p["p"], p["n"]), [self.NO_ROW])
            value = queue.pop(0) if len(queue) > 1 else queue[0]
            return [] if value is self.NO_ROW else [{"LastUpdate": value}]
        if swql == tool.EVAL_RULES:
            return list(self.scm_rows.get((p["p"], p["n"]), []))
        if swql == tool.EVAL_ERRORS:
            return list(self.scm_errors.get((p["p"], p["n"]), []))
        if swql == tool.EVAL_POLLING_ERRORS:
            return list(self.scm_polling.get(p["id"], []))
        return None

    # -- helpers ------------------------------------------------------------
    def add_report(self, name, policies, report_id=None):
        rid = report_id or str(uuid.uuid4())
        self.reports[rid] = {"Name": name, "policies": list(policies), "ReportStatus": True}
        return rid

    def add_policy(self, pid, rules, name=None):
        self.policies[pid] = {"PolicyName": name or f"Policy {pid}", "rules": list(rules)}
        for r in rules:
            self.rules.setdefault(r, f"Rule {r}")

    def verbs(self, name=None):
        out = [c for c in self.calls if c[0] == "invoke"]
        return [c for c in out if c[1] == name] if name else out

    def _rejecting(self):
        return self.reject_all_after is not None and len(self.reports) >= self.reject_all_after

    def _maybe_fail(self, key):
        spec = self.fail.get(key)
        if spec is None:
            return
        if isinstance(spec, list):          # one entry per call; None lets that call through
            exc = spec.pop(0) if spec else None
            if exc is not None:
                raise exc
            return
        exc, skip = spec if isinstance(spec, tuple) else (spec, 0)
        if skip > 0:
            self.fail[key] = (exc, skip - 1)
            return
        raise exc

    # -- SwisClient surface -------------------------------------------------
    def query(self, swql, parameters=None):
        self.calls.append(("query", swql, parameters))
        self._maybe_fail("query")
        p = parameters or {}
        ids = {_n(i) for i in p.get("ids", [])}
        if "IN @ids" in swql and self.in_ids_broken:
            return []
        rows = self._evaluate_query(swql, p)
        if rows is not None:
            return rows
        if swql.startswith("SELECT COUNT(NodeID) AS N FROM Orion.Nodes WHERE "):
            if "@vendor" not in swql:
                if isinstance(self.explicit_scope_count, Exception):
                    raise self.explicit_scope_count
                return [{"N": self.explicit_scope_count}]
            like = re.compile("^" + ".*".join(map(re.escape, p.get("machineType", "%").split("%")))
                              + "$", re.IGNORECASE)
            return [{"N": sum(1 for v, m in self.nodes if v == p["vendor"] and like.match(m))}]
        if swql == tool.SCOPE_SAMPLE_SWQL:
            counts = {}
            for v, m in self.nodes:
                if v == p["vendor"]:
                    counts[m] = counts.get(m, 0) + 1
            return [{"Vendor": p["vendor"], "MachineType": m, "N": n} for m, n in sorted(counts.items())]
        if " WHERE Name LIKE @p" in swql:
            prefix = re.compile("^" + ".*".join(map(re.escape, p["p"].split("%"))), re.DOTALL)
            if "Cirrus.PolicyReports" in swql:
                names = [v["Name"] for v in self.reports.values()]
                return [{"PolicyReportID": k, "Name": v["Name"]} for k, v in self.reports.items()
                        if prefix.match(v["Name"])]
            if "Orion.PolicyEngine.Policy" in swql:
                return [{"PolicyID": row["PolicyID"], "Name": row["Name"]} for row in self.scm
                        if prefix.match(row["Name"])]
            names = [v["PolicyName"] for v in self.policies.values()]
            return [{"Name": n} for n in names if prefix.match(n)]
        if swql == "SELECT PolicyID, Name FROM Cirrus.Policies WHERE Name = @n":
            return [{"PolicyID": k, "Name": v["PolicyName"]} for k, v in self.policies.items()
                    if v["PolicyName"] == p["n"]]
        if swql == "SELECT TOP 1 UniqueId FROM Orion.PolicyEngine.Rule":
            return [{"UniqueId": u} for u in sorted(self.scm_rule_ids)[:1]]
        if "FROM Orion.PolicyEngine.Rule WHERE UniqueId IN @ids" in swql:
            return [{"UniqueId": u} for u in self.scm_rule_ids if _n(u) in ids]
        if swql == "SELECT TOP 1 PolicyRuleID FROM Cirrus.PolicyRules":
            return [{"PolicyRuleID": k} for k in list(self.rules)[:1]]
        if swql == "SELECT TOP 1 PolicyID FROM Cirrus.Policies":
            return [{"PolicyID": k} for k in list(self.policies)[:1]]
        if swql == "SELECT TOP 1 PolicyReportID FROM Cirrus.PolicyReports":
            return [{"PolicyReportID": k} for k in list(self.reports)[:1]]
        if "FROM Cirrus.PolicyReports WHERE Name = @n" in swql:
            return [{"PolicyReportID": k, "Name": v["Name"], "Grouping": "DISA STIG"}
                    for k, v in self.reports.items() if v["Name"] == p["n"]]
        if "FROM Cirrus.PolicyReports WHERE PolicyReportID IN @ids" in swql:
            return [{"PolicyReportID": k, "Name": v["Name"], "ReportStatus": v["ReportStatus"]}
                    for k, v in self.reports.items() if _n(k) in ids]
        if "FROM Cirrus.PolicyRules WHERE PolicyRuleID IN @ids" in swql:
            return [{"PolicyRuleID": k} for k in self.rules if _n(k) in ids]
        if "FROM Cirrus.Policies WHERE PolicyID IN @ids" in swql:
            return [{"PolicyID": k} for k in self.policies if _n(k) in ids]
        if "FROM Cirrus.PolicyAssignment WHERE PolicyReportID IN @ids" in swql:
            return [{"PolicyID": pid} for k, v in self.reports.items() if _n(k) in ids
                    for pid in v["policies"]]
        if "FROM Cirrus.PolicyAssignment WHERE PolicyID IN @ids" in swql:
            return [{"PolicyReportID": k, "PolicyID": pid} for k, v in self.reports.items()
                    for pid in v["policies"] if _n(pid) in ids]
        if "FROM Cirrus.PolicyRuleAssignment WHERE PolicyID IN @ids" in swql:
            return [{"PolicyRuleID": r} for k, v in self.policies.items() if _n(k) in ids
                    for r in v["rules"]]
        if "FROM Cirrus.PolicyRuleAssignment WHERE PolicyRuleID IN @ids" in swql:
            return [{"PolicyID": k, "PolicyRuleID": r} for k, v in self.policies.items()
                    for r in v["rules"] if _n(r) in ids]
        if "FROM Orion.PolicyEngine.Policy WHERE" in swql:
            return [row for row in self.scm
                    if row["Name"] == p.get("n") or row["UniqueId"] == p.get("u")]
        if "FROM Orion.PolicyEngine.Rule WHERE PolicyID = @p" in swql:
            return [{"N": next((r["Rules"] for r in self.scm if r["PolicyID"] == p["p"]), 0)}]
        if "FROM Cirrus.PolicyRules WHERE Owner = @o" in swql:
            # Every rule the fake holds counts as tool-created.
            return ([{"PolicyRuleID": k, "Name": v, "Grouping": "DISA STIG"}
                     for k, v in self.rules.items()] if p.get("o") == tool.RULE_OWNER else [])
        if "FROM Cirrus.PolicyRules WHERE Name = @n" in swql:
            return [{"PolicyRuleID": k, "Name": v, "Owner": tool.RULE_OWNER}
                    for k, v in self.rules.items() if v == p["n"]]
        if "FROM Cirrus.PolicyRules WHERE Grouping LIKE @g" in swql:
            # Every rule the fake holds sits in the tool's grouping.
            return [{"PolicyRuleID": k, "Name": v, "Grouping": p["g"].rstrip("%"), "Owner": "admin"}
                    for k, v in self.rules.items()]
        raise AssertionError(f"FakeSwis has no answer for: {swql}")

    def invoke(self, entity, verb, *args):
        self.calls.append(("invoke", verb, args))
        self._maybe_fail(verb)
        result = getattr(self, "_" + verb)(*args)
        return self.results.get(verb, result)

    # -- Cirrus.PolicyReports verbs ------------------------------------------
    # The server's 2026.4 member names (seen live): a rule carries ID and Name, a
    # policy ID, Name and AssgnedPolicyRulesList (sic), a report Policies. The fake
    # accepts both the published names and the server's, like a lenient server would.
    @staticmethod
    def _member(obj, *names):
        for n in names:
            if n in obj:
                return obj[n]
        raise KeyError(names)

    def _AddPolicyRule(self, rule):
        if self._rejecting() or self.reject_items or not isinstance(rule, dict):
            raise tool.SwisError(DOCUMENTED_400S[0])
        rid = self._member(rule, "RuleId", "ID")
        self.rules[rid] = self._member(rule, "RuleName", "Name")
        return f'"{rid}"'

    def _AddPolicy(self, policy, import_flag):
        if self._rejecting():
            raise tool.SwisError(DOCUMENTED_400S[1])
        pid = str(uuid.uuid4())
        self.add_policy(pid, self._member(policy, "AssignedRulesList", "AssgnedPolicyRulesList"),
                        self._member(policy, "PolicyName", "Name"))
        return pid

    def _AddPolicyReport(self, report, import_flag):
        if isinstance(report, str) and self.nested and not self._rejecting():
            return self._nested_import(report)
        if self._rejecting() or not isinstance(report, dict):
            raise tool.SwisError("HTTP 400 from AddPolicyReport\ncannot unpackage parameter 0")
        if report["Name"] in self.fail_add_report:
            raise tool.SwisError("HTTP 500 from AddPolicyReport\nsimulated server error")
        return self.add_report(report["Name"], report["AssignedPoliciesList"])

    def _nested_import(self, xml_text):
        root = tool.ET.fromstring(xml_text)
        policies = []
        if self.nested == "full":
            for pol in root.iter("Policy"):
                pid = str(uuid.uuid4())
                rule_ids = []
                for rule in pol.iter("PolicyRule"):
                    self.rules[rule.findtext("RuleId")] = rule.findtext("RuleName")
                    rule_ids.append(rule.findtext("RuleId"))
                self.add_policy(pid, rule_ids, pol.findtext("PolicyName"))
                policies.append(pid)
        return self.add_report(root.findtext("Name"), policies)

    # The member sets a 2026.4.0 server showed for one rule and one policy
    # (learn_ncm_shapes, GetPolicyRule / GetPolicy read live on 2026-10-15): ID and Name
    # instead of RuleId / RuleName and PolicyId / PolicyName, no
    # IsConfigBlockPatternRegEx, misspelled AssgnedPolicyRulesList / AssgnedPolicyRules,
    # SelectionCriterias instead of NodeSelectionCriterias.
    SERVER_RULE_SHAPE = ("Name", "MultiLineRulePatterns", "ID", "Comments", "Grouping",
                         "RemediateScript", "ConfigBlockStart", "ConfigBlockEnd",
                         "ConfigBlockPatternType", "ConfigBlockMustExist", "PatternType",
                         "PatternMustExist", "AdvancedMode", "ErrorLevel", "SimplePatternText",
                         "ExecuteScriptAutomatically", "Owner", "RemediateScriptType",
                         "ExecuteRemediationScriptPerBlock", "ExecuteScriptInConfigMode")
    SERVER_POLICY_SHAPE = ("Name", "SelectionCriterias", "NodeSelectionString", "ID",
                           "ConfigTypes", "AssgnedPolicyRulesList", "AssgnedPolicyRules",
                           "Grouping", "Comments")

    def _GetPolicyRule(self, rule_id):
        if rule_id not in self.rules:
            return None
        sample = {k: "" for k in self.SERVER_RULE_SHAPE}
        sample.update(MultiLineRulePatterns=[], ID=rule_id, Name=self.rules[rule_id],
                      ConfigBlockMustExist=False, PatternMustExist=True, AdvancedMode=False,
                      ErrorLevel=1, ExecuteScriptAutomatically=False,
                      ExecuteRemediationScriptPerBlock=False, ExecuteScriptInConfigMode=False)
        return sample

    def _GetPolicy(self, policy_id, export_flag):
        pol = self.policies.get(policy_id)
        if pol is None:
            return None
        sample = {k: "" for k in self.SERVER_POLICY_SHAPE}
        sample.update(Name=pol["PolicyName"], SelectionCriterias={"CriteriaType": 2},
                      ID=policy_id, ConfigTypes="Any", AssgnedPolicyRulesList=list(pol["rules"]),
                      AssgnedPolicyRules=[])
        return sample

    SERVER_REPORT_SHAPE = ("Name", "ID", "Comments", "Group", "ShowSummaryFlag",
                           "ShowRulesWithoutViolationFlag", "AssignedPoliciesList", "Policies",
                           "ReportStatus")

    def _GetPolicyReport(self, report_id, export_flag):
        rep = self.reports.get(report_id)
        if rep is None:
            return None
        if not export_flag:
            # The server's 2026.4 shape for a plain read (learn_ncm_shapes).
            sample = {k: "" for k in self.SERVER_REPORT_SHAPE}
            sample.update(Name=rep["Name"], ID=report_id, ShowSummaryFlag=False,
                          ShowRulesWithoutViolationFlag=True,
                          AssignedPoliciesList=list(rep["policies"]), Policies=[],
                          ReportStatus=0)
            return sample
        pols = []
        for pid in rep["policies"]:
            pol = self.policies.get(pid, {"PolicyName": "?", "rules": []})
            rules = pol["rules"][:-1] if self.drop_rule_on_readback else pol["rules"]
            entry = {"PolicyName": pol["PolicyName"],
                     "AssignedPolicyRules": [{"RuleId": r, "RuleName": self.rules.get(r)}
                                             for r in rules]}
            if self.tree_has_policy_ids:
                entry["PolicyId"] = pid
            pols.append(entry)
        return {"Name": rep["Name"], "AssignedPolicies": pols}

    def _DeletePolicyReports(self, ids, delete_children):
        for i in ids:
            self.reports.pop(i, None)
        return len(ids)

    def _DeletePolicies(self, ids, delete_children):
        for i in ids:
            self.policies.pop(i, None)
        return len(ids)

    def _DeletePolicyRules(self, ids):
        for i in ids:
            self.rules.pop(i, None)
        return len(ids)

    def _StartCaching(self, ids):
        return True     # the contract declares a boolean result

    def _UpdateReportStatus(self, status, ids):
        for i in ids:
            if i in self.reports:
                self.reports[i]["ReportStatus"] = status != "Disabled"
        return None

    # -- Orion.PolicyEngine.Policy ------------------------------------------
    def _ImportPolicy(self, yaml_text):
        info = tool.scan_scm_policy(yaml_text)
        self.scm_rule_ids.update(re.findall(r"^  uniqueId: (\S+)$", yaml_text, re.MULTILINE))
        self.next_scm_id += 1
        self.scm.append({"PolicyID": self.next_scm_id, "Name": info["name"],
                         "UniqueId": info["uniqueId"], "Rules": len(info["rules"])})
        return self.next_scm_id

    def _AssignToEntity(self, policy_id, entity_uri, data):
        self.scm_assigned.setdefault(policy_id, []).append(entity_uri.rsplit("=", 1)[1])
        return None

    def _PollNowAndEvaluate(self, policy_id, entity_uri):
        return None


def import_args(path, **overrides):
    values = dict(path=path, name=None, grouping="DISA STIG", target="auto", node_where="auto",
                  config_type="Any", mode="manual", disabled=False, no_cache=False,
                  no_rollback=False, suffix="_v1", vendor=None, machine_type=None,
                  allow_empty_scope=False, scm_probe_template=None)
    values.update(overrides)
    return argparse.Namespace(**values)


class TempDirTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="disa-stig-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def write(self, name, data):
        path = os.path.join(self.tmp, name)
        mode = "wb" if isinstance(data, bytes) else "w"
        kwargs = {} if isinstance(data, bytes) else {"encoding": "utf-8", "newline": ""}
        with open(path, mode, **kwargs) as fh:
            fh.write(data)
        return path

    def router_zip(self, name="U_Test_Cisco_IOS_Router_STIG.zip"):
        path = os.path.join(self.tmp, name)
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("a_ndm/a_ndm-xccdf.xml",
                        xccdf_xml("Test_Router_NDM_STIG", "Test Cisco IOS Router NDM STIG", NDM_GROUPS))
            zf.writestr("b_rtr/b_rtr-xccdf.xml",
                        xccdf_xml("Test_Router_RTR_STIG", "Test Cisco IOS Router RTR STIG", RTR_GROUPS))
            zf.writestr("a_ndm/STIG_unclass.xsl", "<xsl:stylesheet/>")
        return path


# ---------------------------------------------------------------------------
# 0. Console robustness and ASCII help
# ---------------------------------------------------------------------------

class HelpAndConsoleTests(unittest.TestCase):
    def test_every_help_screen_is_ascii(self):
        parser = tool.build_parser()
        screens = [parser.format_help()]
        sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        screens += [p.format_help() for p in sub.choices.values()]
        for text in screens:
            bad = sorted({ch for ch in text if ord(ch) > 127})
            self.assertEqual(bad, [], f"non-ASCII characters in help: {bad}")

    def test_configure_console_streams_prevents_encode_errors(self):
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="cp1252", errors="strict")
        with self.assertRaises(UnicodeEncodeError):
            stream.write("→—")
            stream.flush()
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="cp1252", errors="strict")
        tool.configure_console_streams([stream, None])
        stream.write("arrow → dash —\n")
        stream.flush()
        self.assertIn("→".encode("utf-8"), raw.getvalue())

    def test_help_runs_on_a_cp1252_console(self):
        env = dict(os.environ, PYTHONIOENCODING="cp1252:strict")
        script = os.path.join(HERE, "disa_stig_tool.py")
        for cmd in ([], ["download"], ["parse"], ["build"], ["convert"], ["import"],
                    ["test"], ["remove"], ["evaluate"]):
            result = subprocess.run([sys.executable, script, *cmd, "--help"], env=env,
                                    capture_output=True, timeout=120)
            self.assertEqual(result.returncode, 0, (cmd, result.stderr[-400:]))

    def test_errorlevel_names_constant_removed(self):
        self.assertFalse(hasattr(tool, "ERRORLEVEL_NAMES"))
        self.assertEqual(tool.SEVERITY_TO_ERRORLEVEL, {"high": 2, "medium": 1, "low": 0})


# ---------------------------------------------------------------------------
# 1. remove: report, then unshared policies, then unshared rules
# ---------------------------------------------------------------------------

class RemoveTests(unittest.TestCase):
    def shared_server(self, tree_has_policy_ids=True):
        # Report A: p1 (r1, r2) and p2 (r3). Report B shares p2 and has p3 (r2, r4).
        fake = FakeSwis(tree_has_policy_ids)
        fake.add_policy("p1", ["r1", "r2"])
        fake.add_policy("p2", ["r3"])
        fake.add_policy("p3", ["r2", "r4"])
        fake.add_report("Report A", ["p1", "p2"], "rA")
        fake.add_report("Report B", ["p2", "p3"], "rB")
        return fake

    def run_remove(self, fake, **flags):
        args = argparse.Namespace(name="Report A", dry_run=False, yes=False,
                                  delete_children=False)
        for k, v in flags.items():
            setattr(args, k, v)
        out = io.StringIO()
        with mock.patch.object(tool, "connect", return_value=fake), \
                contextlib.redirect_stdout(out):
            tool.cmd_remove(args)
        return out.getvalue()

    def test_plan_keeps_shared_objects(self):
        for tree_ids in (True, False):
            with self.subTest(tree_has_policy_ids=tree_ids):
                plan = tool.plan_ncm_removal(self.shared_server(tree_ids), ["rA"], log=lambda m: None)
                self.assertEqual(plan["delete_policies"], ["p1"])
                self.assertEqual(sorted(plan["keep_policies"]), ["p2"])
                self.assertEqual(plan["delete_rules"], ["r1"])
                self.assertEqual(sorted(plan["keep_rules"]), ["r2", "r3"])

    def test_remove_order_and_flags(self):
        fake = self.shared_server()
        out = self.run_remove(fake, yes=True)
        deletes = [(c[1], c[2]) for c in fake.verbs() if c[1].startswith("Delete")]
        self.assertEqual(deletes, [
            ("DeletePolicyReports", (["rA"], False)),
            ("DeletePolicies", (["p1"], False)),
            ("DeletePolicyRules", (["r1"],)),
        ])
        self.assertNotIn(True, [arg for _v, args in deletes for arg in args],
                         "deleteChildren=true must never be sent")
        self.assertEqual(set(fake.reports), {"rB"})
        self.assertEqual(set(fake.policies), {"p2", "p3"})
        self.assertEqual(set(fake.rules), {"r2", "r3", "r4"})
        self.assertIn("kept policy p2", out)
        self.assertIn("kept rule r2", out)
        self.assertIn("deleted 1 report(s), 1 policy/policies and 1 rule(s)", out)

    def test_dry_run_deletes_nothing(self):
        fake = self.shared_server()
        out = self.run_remove(fake, dry_run=True)
        self.assertEqual([c for c in fake.verbs() if c[1].startswith("Delete")], [])
        self.assertIn("would delete", out)
        self.assertIn("dry run: nothing was deleted", out)

    def test_refuses_without_yes(self):
        fake = self.shared_server()
        with self.assertRaises(SystemExit):
            self.run_remove(fake)
        self.assertEqual([c for c in fake.verbs() if c[1].startswith("Delete")], [])

    def test_delete_children_flag_is_ignored(self):
        fake = self.shared_server()
        out = self.run_remove(fake, yes=True, delete_children=True)
        self.assertIn("deprecated and ignored", out)
        self.assertIn("p2", fake.policies)


# ---------------------------------------------------------------------------
# 2. Seeds (Python is the reference; the PowerShell parity test is below)
# ---------------------------------------------------------------------------

class SeedTests(unittest.TestCase):
    def test_seeds_use_benchmark_id_else_title_then_the_suffix(self):
        def u(seed):
            return str(uuid.uuid5(uuid.NAMESPACE_URL, seed))
        with_id = make_benchmark("Test_NDM", [make_rule(1)], title="Some Title")
        no_id = make_benchmark("", [make_rule(1)], title="Some Title")
        report = tool.build_reports([with_id])[0]
        self.assertEqual(report["AssignedPolicies"][0]["PolicyId"], u("stig2ncm-policy:Test_NDM_v1"))
        self.assertEqual(report["AssignedPolicies"][0]["AssignedPolicyRules"][0]["RuleId"],
                         u("stig2ncm:SV-1r1_rule_v1"))
        pid = tool.build_reports([no_id], suffix="_v2")[0]["AssignedPolicies"][0]["PolicyId"]
        self.assertEqual(pid, u("stig2ncm-policy:Some Title_v2"))
        yaml_text = tool.xccdf_to_scm_yaml(with_id)
        self.assertIn(f"uniqueId: {u('stig2ncm-scm:Test_NDM_v1')}\n", yaml_text)
        self.assertIn(f"  uniqueId: {u('stig2ncm-scm-rule:SV-1r1_rule_v1')}\n", yaml_text)
        self.assertIn(f"uniqueId: {u('stig2ncm-scm:Some Title_v3')}\n",
                      tool.xccdf_to_scm_yaml(no_id, "_v3"))
        # The SCAP Benchmark edition of the same benchmark id and rule ids takes its own
        # SCM seeds, so it does not clash with the manual STIG under the same suffix.
        scap = dict(with_id, edition="scap")
        scap_yaml = tool.xccdf_to_scm_yaml(scap)
        self.assertIn(f"uniqueId: {u('stig2ncm-scm-scap:Test_NDM_v1')}\n", scap_yaml)
        self.assertIn(f"  uniqueId: {u('stig2ncm-scm-scap-rule:SV-1r1_rule_v1')}\n", scap_yaml)
        self.assertNotIn(u("stig2ncm-scm:Test_NDM_v1"), scap_yaml)
        self.assertNotIn(u("stig2ncm-scm-rule:SV-1r1_rule_v1"), scap_yaml)
        oval_only = make_benchmark("Test_NDM", [dict(make_rule(1), oval_ref="oval:x:def:1",
                                                     check_content="")])
        self.assertEqual(tool.scm_policy_uid(oval_only), u("stig2ncm-scm-scap:Test_NDM_v1"))
        # The pre-2.0.0 unsuffixed seeds are not used any more.
        self.assertNotEqual(report["AssignedPolicies"][0]["PolicyId"], u("stig2ncm-policy:Test_NDM"))


# ---------------------------------------------------------------------------
# 3/4. SCM routing: extension, legacy .scm-profile, JSON collection profiles, CRLF
# ---------------------------------------------------------------------------

POLICY_LF = ("!policy\nname: 'IIS Test Policy'\nuniqueId: 81d7a7f2-d976-486d-a6b9-39f2298c2348\n"
             "pluginName: SCM\nrules:\n- displayId: V-1\n  severity: High\n")
PROFILE_JSON = json.dumps({
    "name": "Scheduled Task Profile", "uniqueId": "ce741ac1-d041-49cb-bb86-613ef130b6bf",
    "version": None, "profileElements": [{"type": "powershell", "settings": json.dumps(
        {"path": 'Get-ScheduledTask | Where-Object { $_.TaskPath -notlike "\\Microsoft\\*" }'})}],
})


class ScmRoutingTests(TempDirTest):
    def test_scan_handles_lf_and_crlf(self):
        for text in (POLICY_LF, POLICY_LF.replace("\n", "\r\n")):
            info = tool.scan_scm_policy(text)
            self.assertEqual(info["uniqueId"], "81d7a7f2-d976-486d-a6b9-39f2298c2348")
            self.assertEqual(info["name"], "IIS Test Policy")

    def test_crlf_uniqueid_collision_is_caught(self):
        fake = FakeSwis()
        fake.scm.append({"PolicyID": 7, "Name": "Other Name",
                         "UniqueId": "81d7a7f2-d976-486d-a6b9-39f2298c2348", "Rules": 1})
        with self.assertRaisesRegex(tool.SwisError, "same uniqueId"):
            tool.import_scm_policy(fake, POLICY_LF.replace("\n", "\r\n"))
        self.assertEqual(fake.verbs("ImportPolicy"), [])

    def test_new_extension_and_legacy_profile_extension(self):
        new = self.write("x" + tool.SCM_POLICY_SUFFIX, POLICY_LF)
        self.assertTrue(tool.is_scm_path(new))
        self.assertEqual(tool.load_scm_policy(new), POLICY_LF)
        self.assertEqual(tool.file_module(new), "SCM")

        legacy = self.write("old.scm-profile", POLICY_LF.replace("\n", "\r\n"))
        lines, log = capture()
        self.assertIn("!policy", tool.load_scm_policy(legacy, log=log))
        self.assertTrue(any("older build" in line for line in lines))

    def test_utf16_policy_yaml_is_read(self):
        path = self.write("exported.yaml", b"\xff\xfe" + POLICY_LF.encode("utf-16-le"))
        self.assertEqual(tool.load_scm_policy(path), POLICY_LF)

    def test_json_collection_profile_is_refused(self):
        for raw in (b"\xff\xfe" + PROFILE_JSON.encode("utf-16-le"), PROFILE_JSON.encode()):
            path = self.write("Scheduled_Task_Profile.scm-profile", raw)
            with self.assertRaisesRegex(ValueError, "collection profile"):
                tool.load_scm_policy(path)
            with self.assertRaisesRegex(ValueError, "ImportProfile"):
                tool.file_module(path)

    def test_import_refuses_profile_before_any_swis_call(self):
        path = self.write("p.scm-profile", b"\xff\xfe" + PROFILE_JSON.encode("utf-16-le"))
        fake = FakeSwis()
        with mock.patch.object(tool, "connect", return_value=fake), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(ValueError, "collection profile"):
                tool.cmd_import(import_args(path))
        self.assertEqual(fake.calls, [])

    def test_convert_writes_scm_policy_yaml(self):
        xml = self.write("U_MS_Windows_Server_Test-xccdf.xml",
                         xccdf_xml("Windows_Server_Test_STIG", "Microsoft Windows Server Test STIG",
                                   RTR_GROUPS))
        cwd = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, cwd)
        with contextlib.redirect_stdout(io.StringIO()):
            tool.cmd_build(import_args(xml, output=None))
        written = [f for f in os.listdir(self.tmp) if f.endswith(tool.SCM_POLICY_SUFFIX)]
        self.assertEqual(written, ["U_MS_Windows_Server_Test-xccdf.Windows_Server_Test_STIG_v1.scm-policy.yaml"])
        self.assertFalse([f for f in os.listdir(self.tmp) if f.endswith(".scm-profile")])
        with open(os.path.join(self.tmp, written[0]), encoding="utf-8") as fh:
            self.assertTrue(fh.read().startswith("!policy\n"))

    # -- 2.1.0: a zip of SCM policy YAML (a SolarWinds policy pack) is an SCM input --

    POLICY_2 = POLICY_LF.replace("IIS Test Policy", "SQL Test Policy").replace(
        "81d7a7f2-d976-486d-a6b9-39f2298c2348", "2c5417c0-eec4-441f-b1cc-3144cdbafddc")
    # UTF-8 with a BOM and CRLF, exactly as SolarWinds ships policy packs.
    POLICY_1_RAW = b"\xef\xbb\xbf" + POLICY_LF.replace("\n", "\r\n").encode()

    def policy_zip(self, name="Policies.zip", extra=()):
        members = [("IIS_8.5_Server_STIG_(version_1,_rel._10).yaml", self.POLICY_1_RAW),
                   ("sub/SQL.yml", self.POLICY_2.encode()),
                   ("Readme.pdf", b"%PDF-1.4")] + list(extra)
        return self.write(name, zip_bytes(members))

    def test_policy_zip_routes_to_scm_and_parses_every_member(self):
        path = self.policy_zip()
        self.assertEqual(tool.file_module(path), "SCM")
        items = tool.scm_inputs(path)
        self.assertEqual([it["member"] for it in items],
                         ["IIS_8.5_Server_STIG_(version_1,_rel._10).yaml", "sub/SQL.yml"])
        # The BOM is stripped and CRLF kept: ImportPolicy gets the member text verbatim.
        self.assertEqual(items[0]["text"], POLICY_LF.replace("\n", "\r\n"))
        self.assertEqual(items[0]["raw"], self.POLICY_1_RAW)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            tool.cmd_parse(argparse.Namespace(path=path, rules=False))
        self.assertIn("zip of 2 SCM compliance policies", out.getvalue())
        self.assertIn("IIS Test Policy  (SCM compliance policy, from IIS_8.5", out.getvalue())
        self.assertIn("SQL Test Policy", out.getvalue())

    def test_policy_zip_imports_each_member_after_one_collision_check(self):
        path = self.policy_zip()
        fake = FakeSwis()
        with mock.patch.object(tool, "connect", return_value=fake), \
                contextlib.redirect_stdout(io.StringIO()):
            tool.cmd_import(import_args(path))
        sent = [call[2][0] for call in fake.verbs("ImportPolicy")]
        self.assertEqual(sent, [POLICY_LF.replace("\n", "\r\n"), self.POLICY_2])
        self.assertEqual([row["Name"] for row in fake.scm], ["IIS Test Policy", "SQL Test Policy"])
        # A collision on the second member refuses the whole zip before any import.
        fake = FakeSwis()
        fake.scm.append({"PolicyID": 7, "Name": "SQL Test Policy", "UniqueId": "other",
                         "Rules": 1})
        with mock.patch.object(tool, "connect", return_value=fake), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(tool.SwisError, r"SQL\.yml: a policy with the same name "
                                                        r"already exists.*Nothing was imported"):
                tool.cmd_import(import_args(path))
        self.assertEqual(fake.verbs("ImportPolicy"), [])

    def test_policy_zip_convert_unpacks_members_unchanged(self):
        path = self.policy_zip()
        cwd = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, cwd)
        with contextlib.redirect_stdout(io.StringIO()):
            tool.cmd_build(import_args(path, output=None))
        written = sorted(f for f in os.listdir(self.tmp) if f.endswith((".yaml", ".yml")))
        self.assertEqual(written, ["IIS_8.5_Server_STIG__version_1__rel._10_.yaml", "SQL.yml"])
        with open(os.path.join(self.tmp, written[0]), "rb") as fh:
            self.assertEqual(fh.read(), self.POLICY_1_RAW)

    def test_mixed_and_policy_free_zips(self):
        mixed = self.policy_zip("mixed.zip", extra=[("U_X-xccdf.xml", b"<x/>")])
        with self.assertRaisesRegex(ValueError, "mixes SCM policy YAML with XCCDF"):
            tool.scm_inputs(mixed)
        with self.assertRaisesRegex(ValueError, "mixes SCM policy YAML with XCCDF"):
            tool.file_module(mixed)
        nothing = self.write("none.zip", zip_bytes([("notes.yaml", "a: 1\n"),
                                                    ("p.yml", PROFILE_JSON)]))
        with self.assertRaisesRegex(ValueError, r"none of its 2 \.yaml/\.yml member"):
            tool.scm_inputs(nothing)
        # A STIG package has no YAML members and is left to the XCCDF reader.
        self.assertIsNone(tool.scm_inputs(self.router_zip()))
        self.assertEqual(tool.file_module(self.router_zip()), "NCM")


class AuditTests(TempDirTest):
    def test_audit_lists_each_table_and_finds_orphans(self):
        zip_path = self.router_zip()
        fake = FakeSwis()
        report = tool.build_reports(tool.load_benchmarks(zip_path), source_path=zip_path)[0]
        pol = report["AssignedPolicies"][0]
        for r in pol["AssignedPolicyRules"]:
            fake.rules[r["RuleId"]] = r["RuleName"]
        fake.add_policy(pol["PolicyId"], [r["RuleId"] for r in pol["AssignedPolicyRules"]],
                        pol["PolicyName"])
        fake.add_report(report["Name"], [pol["PolicyId"]])
        # A failed API attempt left one tool-owned rule under a server-assigned id.
        orphan = "11111111-1111-1111-1111-111111111111"
        fake.rules[orphan] = pol["AssignedPolicyRules"][0]["RuleName"]
        out = io.StringIO()
        with mock.patch.object(tool, "connect", return_value=fake), \
                contextlib.redirect_stdout(out):
            found = tool.cmd_audit(argparse.Namespace(path=zip_path, name=None, suffix="_v1"))
        self.assertEqual([r["Name"] for r in found["reports"]], [report["Name"]])
        self.assertEqual(len(found["assignments"]), 1)
        self.assertEqual([p["PolicyID"] for p in found["policies"]], [pol["PolicyId"]])
        self.assertEqual(len(found["rule_assignments"]), len(pol["AssignedPolicyRules"]))
        self.assertEqual(len(found["rules_by_id"]), len(pol["AssignedPolicyRules"]))
        # The name lookup sees the orphan the id lookup cannot.
        self.assertIn(orphan, [r["PolicyRuleID"] for r in found["rules_by_name"]])
        self.assertEqual([r["PolicyRuleID"] for r in found["orphans"]], [orphan])
        self.assertIn("orphan rules: created by this tool, referenced by no policy: 1 row(s)",
                      out.getvalue())
        self.assertIn("audit is read-only", out.getvalue())
        self.assertEqual([c for c in fake.calls if c[0] == "invoke"], [])

    def test_import_summaries_name_the_route_and_the_totals(self):
        zip_path = self.router_zip()
        reports = tool.build_reports(tool.load_benchmarks(zip_path), source_path=zip_path)
        rep = reports[0]
        n_pol, n_rules = tool._report_counts(rep)
        tool.NCM_IMPORT_ROUTES[rep["Name"]] = "API, per item (JSON contract objects)"
        lines = tool.ncm_import_summary([rep], [(rep, "abc", n_rules)], [])
        self.assertEqual(lines[0], f"imported via API, per item (JSON contract objects): "
                                   f"\"{rep['Name']}\" (abc) — {n_pol} policy(ies), {n_rules} rules")
        self.assertEqual(lines[-1], f"NCM totals: 1 of 1 report(s), {n_pol} of {n_pol} "
                                    f"policy(ies), {n_rules} of {n_rules} rule(s) imported and "
                                    "verified on the server")
        lines = tool.ncm_import_summary([rep], [], [rep], console_files=True)
        self.assertTrue(lines[0].startswith("console-importable file written; import it "
                                            f"through the web console: \"{rep['Name']}\""))
        self.assertTrue(lines[-1].startswith("NCM totals: 0 of 1 report(s), 0 of"))
        self.assertIn("1 console file(s) written for 1 report(s)",
                      tool.ncm_offline_summary([rep], ["a.xml"]))
        scm = tool.scm_import_summary([("IIS Test Policy", 7, 18), ("SQL", None, 79)])
        self.assertEqual(scm, ["SCM policy \"IIS Test Policy\" (PolicyID 7) — 18 rules defined",
                               "SCM policy \"SQL\" — 79 rules defined",
                               "SCM totals: 2 policy(ies), 97 rule(s) imported"])
        # The CLI import prints the summary and the run log carries it.
        fake = FakeSwis()
        out = io.StringIO()
        with mock.patch.object(tool, "connect", return_value=fake), \
                contextlib.redirect_stdout(out):
            tool.cmd_import(import_args(zip_path))
        self.assertIn("imported via API, per item (JSON contract objects):", out.getvalue())
        self.assertIn(f"NCM totals: {len(reports)} of {len(reports)} report(s)", out.getvalue())

    def test_json_objects_take_the_servers_member_shape(self):
        tool.NCM_SHAPES.clear()
        self.addCleanup(tool.NCM_SHAPES.clear)
        zip_path = self.router_zip()
        fake = FakeSwis()
        # One rule, policy and report already on the server, so each Get verb has a
        # row to read the server's shape from.
        fake.rules["2b79fcd4-5d27-4773-b556-3ba85b486fc0"] = "existing"
        fake.add_policy("73f0cfe7-b59f-4b55-925e-00dc86e00d1f",
                        ["2b79fcd4-5d27-4773-b556-3ba85b486fc0"], "Existing policy")
        fake.add_report("Existing report", ["73f0cfe7-b59f-4b55-925e-00dc86e00d1f"])
        with mock.patch.object(tool, "connect", return_value=fake), \
                contextlib.redirect_stdout(io.StringIO()):
            tool.cmd_import(import_args(zip_path))
        self.assertEqual(fake.verbs("GetPolicyRule")[0][2],
                         ("2b79fcd4-5d27-4773-b556-3ba85b486fc0",))
        self.assertEqual(fake.verbs("GetPolicy")[0][2],
                         ("73f0cfe7-b59f-4b55-925e-00dc86e00d1f", False))
        # The report went out with the server's names: Policies, not AssignedPolicies.
        report_sent = fake.verbs("AddPolicyReport")[0][2][0]
        self.assertEqual(list(report_sent), list(FakeSwis.SERVER_REPORT_SHAPE))
        self.assertEqual(report_sent["Policies"], [])
        self.assertEqual(len(report_sent["AssignedPoliciesList"]), 1)
        sent = fake.verbs("AddPolicyRule")[0][2][0]
        built = tool.build_reports(tool.load_benchmarks(zip_path), source_path=zip_path)
        first = built[0]["AssignedPolicies"][0]["AssignedPolicyRules"][0]
        # Server order and the server's names: RuleId -> ID and RuleName -> Name carry the
        # tool's values, the member the server does not show is dropped, nothing invented.
        self.assertEqual(list(sent), list(FakeSwis.SERVER_RULE_SHAPE))
        self.assertEqual(sent["ID"], first["RuleId"])
        self.assertEqual(sent["Name"], first["RuleName"])
        self.assertNotIn("RuleId", sent)
        self.assertNotIn("IsConfigBlockPatternRegEx", sent)
        self.assertTrue(sent["SimplePatternText"].startswith("STIG-MANUAL-REVIEW-V-"))
        self.assertEqual(sent["Owner"], tool.RULE_OWNER)
        # The policy went out with the server's misspelled list member and the typed
        # picker criteria (SelectionCriterias), not null.
        policy = fake.verbs("AddPolicy")[0][2][0]
        self.assertEqual(list(policy), list(FakeSwis.SERVER_POLICY_SHAPE))
        criterias = policy["SelectionCriterias"]
        self.assertEqual(criterias["CriteriaType"], 2)
        self.assertEqual(criterias["WebSelectionCriterias"][0]["SelectedColumn"], "Vendor")
        self.assertEqual(criterias["WebSelectionCriterias"][0]["SelectedValue"], "Cisco")
        # The same Id as the XML in the string form.
        self.assertIn(f"<Id>{criterias['WebSelectionCriterias'][0]['Id']}</Id>",
                      policy["NodeSelectionString"])
        self.assertIsNone(tool.make_node_selection_criterias("(MachineType LIKE '%IOS%')"))
        self.assertEqual(len(policy["AssgnedPolicyRulesList"]),
                         len(built[0]["AssignedPolicies"][0]["AssignedPolicyRules"]))
        self.assertTrue(policy["Name"].endswith("_v1"))
        # Stems: the published names map onto the server's.
        for mine, server in (("RuleId", "ID"), ("RuleName", "Name"), ("PolicyId", "ID"),
                             ("PolicyName", "Name"), ("AssignedRulesList", "AssgnedPolicyRulesList"),
                             ("AssignedPolicyRules", "AssgnedPolicyRules"),
                             ("NodeSelectionCriterias", "SelectionCriterias"),
                             ("AssignedPolicies", "Policies"), ("Comments", "Comments")):
            self.assertEqual(tool.member_stem(mine), tool.member_stem(server), (mine, server))
        self.assertNotEqual(tool.member_stem("AssignedPoliciesList"), tool.member_stem("Policies"))
        # Without a learned shape the object is sent as the tool builds it.
        tool.NCM_SHAPES.clear()
        rule = {"RuleId": "x", "Comments": "c", "Odd": 1}
        self.assertIs(tool.conform_to_shape(rule, "rule"), rule)
        tool.NCM_SHAPES["rule"] = {"ID": "guid", "Comments": None, "Flag": True, "N": 2,
                                   "L": [], "O": {}}
        self.assertEqual(tool.conform_to_shape(rule, "rule"),
                         {"ID": "x", "Comments": "c", "Flag": False, "N": 0, "L": [], "O": None})

    def test_read_back_accepts_the_servers_member_names(self):
        # The 2026.4.0 export reply: Policies / Name / AssgnedPolicyRules / Name, and
        # a NodeSelectionString the server rebuilt from the typed criteria.
        stored = {"Name": "Rep_v1", "ID": "r", "AssignedPoliciesList": ["p"],
                  "Policies": [{"Name": "Pol_v1", "ID": "p",
                                "NodeSelectionString": "WebCriteria:<x/>SQL:Where (Vendor = 'Cisco') ",
                                "AssgnedPolicyRulesList": ["a", "b"],
                                "AssgnedPolicyRules": [{"Name": "V-1 [medium] A", "ID": "a"},
                                                       {"Name": "V-2 [low] B", "ID": "b"}]}]}
        self.assertEqual(tool.read_back_tree(stored),
                         [("Pol_v1", ["V-1 [medium] A", "V-2 [low] B"])])
        self.assertEqual(tool.stored_scope_sql(stored), "Where (Vendor = 'Cisco')")
        # The published names still read.
        published = {"AssignedPolicies": [{"PolicyName": "P", "AssignedPolicyRules":
                                           [{"RuleName": "R"}]}]}
        self.assertEqual(tool.read_back_tree(published), [("P", ["R"])])
        # A tree that was not returned is still told apart from an empty report.
        self.assertIsNone(tool.read_back_tree({"AssignedPoliciesList": ["p"], "Policies": None}))
        # The verifier accepts the server-shaped tree and warns about the rebuilt scope.
        report = {"AssignedPolicies": [{"PolicyName": "Pol_v1", "NodeSelectionString":
                                        "WebCriteria:<x/>SQL:Where (Vendor = 'Cisco' AND MachineType LIKE '%IOS%') ",
                                        "AssignedPolicyRules": [{"RuleName": "V-1 [medium] A"},
                                                                {"RuleName": "V-2 [low] B"}]}]}
        swis = mock.Mock()
        swis.invoke.return_value = stored
        lines, log = capture()
        self.assertEqual(tool._verify_report(swis, "r", report, log), ("r", 1, 2))
        self.assertTrue(any("stored the node scope as \"Where (Vendor = 'Cisco')\"" in line
                            for line in lines), lines)

    IPV6_CHECK = (
        "This requirement is not applicable for the DODIN Backbone.\n\n"
        "Review the router configuration to determine if it is compliant with this requirement.\n\n"
        "Step 1: Verify that an inbound IPv6 ACL has been configured on the external interface.\n\n"
        "interface gigabitethernet1/0\n ipv6 address 2001::1:0:22/64\n ipv6 traffic-filter FILTER_IPV6 in\n\n"
        "Step 2: Verify that the ACL drops IPv6 packets containing a Destination Option header as "
        "shown in the example below.\n\n"
        "ipv6 access-list FILTER_IPV6\n deny 60 any any dest-option log\n deny hbh any any dest-option log\n"
        " permit ipv6 …\n …\n …\n …\n deny ipv6 any any log\n\n"
        "If the router is not configured to drop IPv6 packets containing a Destination Option "
        "header, this is a finding.")

    def test_blocks_mode_builds_an_advanced_config_search_from_the_check_examples(self):
        # The three example blocks of the screenshot, prose and ellipses left out.
        blocks = tool.extract_config_blocks(self.IPV6_CHECK)
        self.assertEqual(blocks, [
            ["interface gigabitethernet1/0", " ipv6 address 2001::1:0:22/64",
             " ipv6 traffic-filter FILTER_IPV6 in"],
            ["ipv6 access-list FILTER_IPV6", " deny 60 any any dest-option log",
             " deny hbh any any dest-option log", " permit ipv6"],
            [" deny ipv6 any any log"]])
        rule = tool.rule_object(make_rule(1, check=self.IPV6_CHECK, fix="Fix it."), "G", "blocks")
        self.assertTrue(rule["AdvancedMode"])
        self.assertEqual(rule["SimplePatternText"], "")
        self.assertTrue(rule["PatternMustExist"])
        pats = rule["MultiLineRulePatterns"]
        self.assertEqual([p["Condition"] for p in pats], ["", "AND", "AND"])
        self.assertEqual([p["Criteria"] for p in pats], [True, True, True])
        self.assertEqual([p["PatternType"] for p in pats], ["Like"] * 3)
        self.assertEqual(pats[0]["Pattern"], "\n".join(blocks[0]))
        self.assertIn("DRAFT BLOCKS: 3 configuration example block(s)", rule["Comments"])
        self.assertEqual(rule["RemediateScript"], "Fix Text:\nFix it.\n\nCCI: CCI-000001")
        # No config lines: the sentinel stays, with a note.
        prose = tool.rule_object(make_rule(2, check="Interview the administrator."), "G", "blocks")
        self.assertFalse(prose["AdvancedMode"])
        self.assertTrue(prose["SimplePatternText"].startswith("STIG-MANUAL-REVIEW-"))
        self.assertIn("Blocks mode kept the sentinel", prose["Comments"])
        # The console file carries the blocks as the console's own member layout.
        reports = tool.build_reports([make_benchmark("B", [make_rule(1, check=self.IPV6_CHECK)])],
                                     mode="blocks")
        with open(tool.write_console_file(reports[0], self.tmp), encoding="utf-8", newline="") as fh:
            text = fh.read()
        self.assertEqual(text.count("<MultiLineRulePattern>"), 3)
        self.assertIn("<Condition>AND</Condition>", text)
        self.assertIn("<Pattern>interface gigabitethernet1/0\r\n ipv6 address 2001::1:0:22/64", text)
        self.assertIn("<AdvancedMode>true</AdvancedMode>", text)

    def test_pattern_drafts_round_trip(self):
        bench = make_benchmark("B", [make_rule(1, check=self.IPV6_CHECK),
                                     make_rule(2, check="Interview the administrator.")])
        reports = tool.build_reports([bench], mode="blocks")
        out = os.path.join(self.tmp, "drafts.json")
        tool.write_pattern_drafts(out, [bench], reports, log=None)
        with open(out, encoding="utf-8") as fh:
            doc = json.load(fh)
        self.assertEqual(doc["schema"], tool.PATTERN_DRAFTS_SCHEMA)
        self.assertEqual(doc["rules"]["V-1"]["origin"], "blocks")
        self.assertEqual(len(doc["rules"]["V-1"]["patterns"]), 3)
        self.assertEqual(doc["rules"]["V-1"]["check_content"], self.IPV6_CHECK)
        self.assertEqual(doc["rules"]["V-2"]["origin"], "sentinel")
        self.assertTrue(doc["rules"]["V-2"]["pattern"].startswith("STIG-MANUAL-REVIEW-"))
        # A reviewer (or an automated task) edits the file and passes it back: the
        # edited rule follows the file, the skipped one follows the run's mode.
        doc["rules"]["V-1"] = {"advanced": True, "must_exist": True, "note": "reviewed",
                               "patterns": [{"pattern": "ipv6 traffic-filter FILTER_IPV6 in",
                                             "type": "Like", "must_contain": True}]}
        doc["rules"]["V-2"] = {"pattern": "ip http server", "type": "Like", "must_exist": False}
        with open(out, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)
        drafts = tool.load_pattern_drafts(out)
        rebuilt = tool.build_reports([bench], mode="manual", drafts=drafts)
        r1, r2 = rebuilt[0]["AssignedPolicies"][0]["AssignedPolicyRules"]
        self.assertTrue(r1["AdvancedMode"])
        self.assertEqual([p["Pattern"] for p in r1["MultiLineRulePatterns"]],
                         ["ipv6 traffic-filter FILTER_IPV6 in"])
        self.assertIn("PATTERN FROM DRAFTS FILE: reviewed", r1["Comments"])
        self.assertFalse(r2["AdvancedMode"])
        self.assertEqual((r2["SimplePatternText"], r2["PatternMustExist"]), ("ip http server", False))
        self.assertEqual(tool.rule_draft_origin(r1, drafts), "drafts")
        # Bad files are refused with the rule named.
        with open(out, "w", encoding="utf-8") as fh:
            json.dump({"schema": tool.PATTERN_DRAFTS_SCHEMA,
                       "rules": {"V-9": {"patterns": [{"type": "Like"}]}}}, fh)
        with self.assertRaisesRegex(ValueError, r"rule V-9: pattern 1 needs a \"pattern\""):
            tool.load_pattern_drafts(out)
        # Schema 2: confidence, review_reason and config_block. A schema-1 file still loads.
        self.assertEqual(tool.PATTERN_DRAFTS_SCHEMA, "disa-stig-tool/pattern-drafts/2")
        schema2 = {"schema": tool.PATTERN_DRAFTS_SCHEMA, "rules": {
            "V-1": {"advanced": True, "must_exist": True, "note": "reviewed by the task",
                    "confidence": "medium", "review_reason": "scope inferred from 'all interfaces'",
                    "config_block": {"start": "^interface \\S+", "end": "!", "type": "Regex",
                                     "must_exist": True},
                    "patterns": [{"pattern": "ipv6 traffic-filter \\S+ in", "type": "Regex",
                                  "must_contain": True}]},
            "V-2": {"skip": True, "confidence": "low", "review_reason": "an interview"}}}
        with open(out, "w", encoding="utf-8") as fh:
            json.dump(schema2, fh)
        drafts = tool.load_pattern_drafts(out)
        self.assertEqual(sorted(drafts), ["V-1"])
        self.assertEqual((drafts["V-1"]["confidence"], drafts["V-1"]["review_reason"]),
                         ("medium", "scope inferred from 'all interfaces'"))
        rebuilt = tool.build_reports([bench], mode="manual", drafts=drafts)
        r1, r2 = rebuilt[0]["AssignedPolicies"][0]["AssignedPolicyRules"]
        self.assertEqual((r1["ConfigBlockStart"], r1["ConfigBlockEnd"], r1["ConfigBlockPatternType"],
                          r1["ConfigBlockMustExist"], r1["IsConfigBlockPatternRegEx"]),
                         ("^interface \\S+", "!", "Regex", True, True))
        self.assertIn("PATTERN FROM DRAFTS FILE: reviewed by the task Review confidence: medium. "
                      "Review reason: scope inferred from 'all interfaces'", r1["Comments"])
        self.assertEqual((r2["ConfigBlockStart"], r2["ConfigBlockMustExist"]), ("", False))
        # The writer emits schema 2 and carries the members back out for the next pass.
        tool.write_pattern_drafts(out, [bench], rebuilt, drafts, log=None)
        with open(out, encoding="utf-8") as fh:
            doc = json.load(fh)
        self.assertEqual(doc["schema"], "disa-stig-tool/pattern-drafts/2")
        self.assertEqual(doc["rules"]["V-1"]["config_block"],
                         {"start": "^interface \\S+", "end": "!", "type": "Regex", "must_exist": True})
        self.assertEqual((doc["rules"]["V-1"]["confidence"], doc["rules"]["V-1"]["review_reason"]),
                         ("medium", "scope inferred from 'all interfaces'"))
        self.assertNotIn("config_block", doc["rules"]["V-2"])
        self.assertNotIn("confidence", doc["rules"]["V-2"])
        self.assertEqual(sorted(tool.load_pattern_drafts(out)), ["V-1", "V-2"])
        schema2["schema"] = "disa-stig-tool/pattern-drafts/1"
        with open(out, "w", encoding="utf-8") as fh:
            json.dump(schema2, fh)
        self.assertEqual(sorted(tool.load_pattern_drafts(out)), ["V-1"])
        for bad, message in (({"confidence": "sure", "pattern": "x"},
                              r"rule V-9: confidence must be low, medium or high"),
                             ({"pattern": "x", "config_block": {"end": "!"}},
                              r"rule V-9: \"config_block\" must be an object with a non-empty \"start\""),
                             ({"pattern": "x", "config_block": {"start": "interface", "type": "Glob"}},
                              r"rule V-9: config_block type must be Like or Regex")):
            with open(out, "w", encoding="utf-8") as fh:
                json.dump({"schema": tool.PATTERN_DRAFTS_SCHEMA, "rules": {"V-9": bad}}, fh)
            with self.assertRaisesRegex(ValueError, message):
                tool.load_pattern_drafts(out)
        with open(out, "w", encoding="utf-8") as fh:
            json.dump({"schema": "disa-stig-tool/pattern-drafts/3", "rules": {}}, fh)
        with self.assertRaisesRegex(ValueError, r"schema 'disa-stig-tool/pattern-drafts/3' is not"):
            tool.load_pattern_drafts(out)
        # The bookkeeping keys never reach the console file or the server shape.
        tool.NCM_SHAPES.clear()
        self.addCleanup(tool.NCM_SHAPES.clear)
        tool.NCM_SHAPES["rule"] = {"ID": "", "Name": "", "MultiLineRulePatterns": []}
        sent = tool.conform_to_shape(r1, "rule")
        self.assertNotIn("_vuln_id", sent)
        self.assertEqual(len(sent["MultiLineRulePatterns"]), 1)

    def test_audit_needs_a_path_or_a_name(self):
        with self.assertRaises(SystemExit):
            tool.cmd_audit(argparse.Namespace(path=None, name=None, suffix="_v1"))

    def test_log_body_limit_zero_keeps_whole_bodies(self):
        tool.setup_logging(os.path.join(self.tmp, "a.log"), "debug", body_limit=0)
        self.addCleanup(tool.close_logging)
        self.assertEqual(tool.truncate_body("x" * 10000), "x" * 10000)
        tool.setup_logging(os.path.join(self.tmp, "b.log"), "debug", body_limit=10)
        self.assertTrue(tool.truncate_body("x" * 11).startswith("xxxxxxxxxx... [truncated"))
        tool.setup_logging(os.path.join(self.tmp, "c.log"), "debug")
        self.assertEqual(len(tool.truncate_body("x" * 4096)), 4096)


# ---------------------------------------------------------------------------
# 6/7. Multi-report runs and rollback scope
# ---------------------------------------------------------------------------

class ImportFlowTests(TempDirTest):
    def two_reports(self):
        b1 = make_benchmark("NDM", [make_rule(1), make_rule(2)])
        b2 = make_benchmark("RTR", [make_rule(3), make_rule(4)])
        return tool.build_reports([b1, b2], name="Pkg")

    def run_import(self, fake, path, **overrides):
        out = io.StringIO()
        with mock.patch.object(tool, "connect", return_value=fake), \
                contextlib.redirect_stdout(out):
            try:
                tool.cmd_import(import_args(path, **overrides))
            finally:
                self.output = out.getvalue()

    def test_wire_failure_on_second_report_keeps_first(self):
        path = self.router_zip()
        fake = FakeSwis()
        fake.reject_all_after = 1      # the first report lands, then every format is refused
        cwd = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, cwd)
        with self.assertRaises(SystemExit):
            self.run_import(fake, path)
        self.assertEqual(len(fake.reports), 1)
        first_id = next(iter(fake.reports))
        self.assertEqual(fake.verbs("StartCaching"), [("invoke", "StartCaching", ([first_id],))])
        written = sorted(f for f in os.listdir(self.tmp) if f.endswith(".ncm-report.xml"))
        self.assertEqual(written, ["U_Test_Cisco_IOS_Router_STIG_-_Test_Router_RTR_STIG_v1.ncm-report.xml"])
        self.assertIn("1 of 2 report(s) were imported before the failure", self.output)

    def test_server_error_on_second_report_still_disables_first(self):
        path = self.router_zip()
        fake = FakeSwis()
        fake.fail_add_report.add("U_Test_Cisco_IOS_Router_STIG - Test_Router_RTR_STIG_v1")
        with self.assertRaisesRegex(tool.SwisError, "simulated server error"):
            self.run_import(fake, path, disabled=True)
        self.assertEqual(len(fake.reports), 1)
        first_id = next(iter(fake.reports))
        self.assertEqual(fake.verbs("UpdateReportStatus"),
                         [("invoke", "UpdateReportStatus", ("Disabled", [first_id]))])
        self.assertFalse(fake.reports[first_id]["ReportStatus"])
        self.assertIn("imported Disabled and not cached", self.output)
        self.assertEqual(fake.verbs("StartCaching"), [])
        # the failed report's rules were rolled back; the first report's survive
        self.assertEqual(sorted(fake.rules.values()),
                         sorted(r["RuleName"] for r in tool.build_reports(
                             tool.load_benchmarks(path))[0]["AssignedPolicies"][0]["AssignedPolicyRules"]))

    def test_no_cache_and_status_readback(self):
        fake = FakeSwis()
        lines, log = capture()
        self.assertTrue(tool.finish_ncm_imports(fake, ["x"], no_cache=True, log=log))
        self.assertEqual(fake.verbs(), [])
        fake.add_report("still on", [], "y")
        fake._UpdateReportStatus = lambda status, ids: None   # server ignores the change
        self.assertFalse(tool.finish_ncm_imports(fake, ["y"], disabled=True, log=log))
        self.assertTrue(any("still enabled" in line for line in lines))

    def test_rollback_skips_preexisting_rules(self):
        report = self.two_reports()[0]
        rules = report["AssignedPolicies"][0]["AssignedPolicyRules"]
        fake = FakeSwis()
        earlier = rules[0]["RuleId"]
        fake.add_policy("earlier-policy", [earlier])   # an earlier import of the same release
        fake.add_report("Earlier import", ["earlier-policy"], "earlier-report")
        fake.fail_add_report.add(report["Name"])
        lines, log = capture()
        with self.assertRaises(tool.SwisError):
            tool.import_ncm_report(fake, report, log=log)
        deleted = [c[2][0] for c in fake.verbs("DeletePolicyRules")]
        self.assertEqual(deleted, [[rules[1]["RuleId"]]])
        self.assertIn(earlier, fake.rules, "the earlier import's rule must survive the rollback")
        self.assertTrue(any(f"skipped rule {earlier}" in line for line in lines))
        self.assertTrue(any("already exist on the server" in line for line in lines))

    def test_rollback_deletes_everything_it_created(self):
        report = self.two_reports()[0]
        fake = FakeSwis()
        fake.fail_add_report.add(report["Name"])
        with self.assertRaises(tool.SwisError):
            tool.import_ncm_report(fake, report, log=lambda m: None)
        self.assertEqual(fake.rules, {})
        self.assertEqual(fake.policies, {})


# ---------------------------------------------------------------------------
# 7b. Import reliability: transport errors, 400 classification, nested fallback,
#     permissions, the IN @ids sanity probe and read-back comparison
# ---------------------------------------------------------------------------

class ImportReliabilityTests(TempDirTest):
    def report(self, n_rules=2, bid="NDM", name="Pkg"):
        bench = make_benchmark(bid, [make_rule(i) for i in range(1, n_rules + 1)])
        return tool.build_reports([bench], name=name)[0]

    def run_import(self, fake, path=None, **overrides):
        path = path or self.router_zip()
        cwd = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, cwd)
        out = io.StringIO()
        with mock.patch.object(tool, "connect", return_value=fake), \
                contextlib.redirect_stdout(out):
            try:
                tool.cmd_import(import_args(path, **overrides))
            finally:
                self.output = out.getvalue()

    def console_files(self):
        return sorted(f for f in os.listdir(self.tmp) if f.endswith(".ncm-report.xml"))

    def open_log(self, level="info"):
        path = os.path.join(self.tmp, "reliability.log")
        self.addCleanup(tool.close_logging)
        tool.setup_logging(path, level)
        return path

    # -- item 9: every exception, transport errors wrapped ---------------------
    def test_transport_errors_become_swis_errors_with_the_original_message(self):
        for exc in (TimeoutError("The read operation timed out"),
                    FakeRequestsTimeout("Read timed out. (read timeout=300)"),
                    http.client.RemoteDisconnected("Remote end closed connection"),
                    json.JSONDecodeError("Expecting value", "<html>", 0)):
            with self.subTest(type(exc).__name__):
                fake = FakeSwis()
                fake.fail["AddPolicyRule"] = exc
                with self.assertRaises(tool.SwisError) as ctx:
                    tool.logged(fake).invoke("Cirrus.PolicyReports", "AddPolicyRule",
                                             {"RuleName": "r", "RuleId": "x"})
                self.assertIn(f"{type(exc).__name__}: {exc}", str(ctx.exception))
                self.assertIs(ctx.exception.__cause__, exc)

    def test_swis_client_wraps_timeouts_and_bodies_that_are_not_json(self):
        client = tool.SwisClient("orion.example.com", "u", "Pw-Reliability-8812")

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return b"<html>proxy error</html>"

        with mock.patch.object(tool.urllib.request, "urlopen",
                               side_effect=TimeoutError("The read operation timed out")):
            with self.assertRaisesRegex(tool.SwisError,
                                        "transport error .*TimeoutError: The read operation"):
                client.query("SELECT TOP 1 EngineVersion FROM Orion.Engines")
        with mock.patch.object(tool.urllib.request, "urlopen", return_value=Response()):
            with self.assertRaisesRegex(tool.SwisError, "JSONDecodeError"):
                client.invoke("Cirrus.PolicyReports", "GetPolicyReport", tool.NIL_GUID, False)

    def test_timeout_mid_import_rolls_back_and_is_recorded(self):
        report = self.report(3)
        fake = FakeSwis()
        fake.fail["AddPolicy"] = TimeoutError("timed out")
        lines, log = capture()
        imported, failure, remaining = tool.import_ncm_reports(tool.logged(fake), [report], log=log)
        self.assertEqual(imported, [])
        self.assertIsInstance(failure, tool.SwisError)
        self.assertIn("TimeoutError: timed out", str(failure))
        self.assertEqual(remaining, [report])
        self.assertEqual(fake.rules, {}, "the three rules were rolled back")
        self.assertTrue(any("outcome of the failed call is unknown" in line for line in lines))
        # An unwrapped client raising a raw exception is rolled back and recorded too.
        fake = FakeSwis()
        fake.fail["AddPolicy"] = TimeoutError("timed out")
        _imported, failure, _remaining = tool.import_ncm_reports(fake, [report], log=lambda m: None)
        self.assertIsInstance(failure, TimeoutError)
        self.assertEqual(fake.rules, {})

    def test_rollback_carries_on_after_a_failing_delete(self):
        report = self.report(2)
        fake = FakeSwis()
        fake.fail_add_report.add(report["Name"])
        fake.fail["DeletePolicies"] = FakeRequestsTimeout("Read timed out.")
        lines, log = capture()
        with self.assertRaises(tool.SwisError):
            tool.import_ncm_report(fake, report, log=log)
        self.assertEqual(fake.rules, {}, "rules are still deleted after the policy delete failed")
        self.assertEqual(len(fake.policies), 1)
        self.assertTrue(any("DeletePolicies failed, clean up by hand - ReadTimeout" in line
                            for line in lines))

    def test_a_string_read_back_is_a_verification_failure(self):
        report = self.report(2)
        fake = FakeSwis()
        fake.results["GetPolicyReport"] = "<PolicyReport />"
        with self.assertRaisesRegex(tool.NcmVerificationError,
                                    "instead of a readable report object"):
            tool.import_ncm_report(fake, report, log=lambda m: None)
        self.assertEqual((fake.reports, fake.policies, fake.rules), ({}, {}, {}))

    # -- verification gap: counts and names compared ---------------------------
    def test_partial_tree_fails_verification_and_rolls_back(self):
        report = self.report(3)
        fake = FakeSwis()
        fake.drop_rule_on_readback = True
        with self.assertRaises(tool.NcmVerificationError) as ctx:
            tool.import_ncm_report(fake, report, log=lambda m: None)
        msg = str(ctx.exception)
        self.assertIn("rules: expected 3, stored 2", msg)
        self.assertIn('(missing "V-3 [medium] Rule 3 must hold.")', msg)
        self.assertIn("WebDownloader", msg)
        self.assertNotIn("WebUploader or higher", msg)
        self.assertEqual((fake.reports, fake.policies, fake.rules), ({}, {}, {}))

    def test_compare_report_trees(self):
        expected = [("P", ["a", "b", "c"]), ("Q", ["d"])]
        self.assertEqual(tool.compare_report_trees(expected, expected), [])
        self.assertEqual(tool.compare_report_trees(expected, [("P", ["a", "b"])]), [
            "policies: expected 2, stored 1", "rules: expected 4, stored 2",
            'policy "P": expected 3 rules, stored 2 (missing "c")', 'policy "Q" missing'])
        self.assertEqual(tool.compare_report_trees([("P", ["a", "b"])], [("P", ["b", "x"])]),
                         ['policy "P": expected 2 rules, stored 2 (missing "a")'])
        self.assertIsNone(tool.read_back_tree({"AssignedPoliciesList": ["x"]}))
        self.assertEqual(tool.read_back_tree({}), [])
        self.assertIsNone(tool.read_back_tree("<PolicyReport />"))
        self.assertIsNone(tool.read_back_tree({"AssignedPolicies": ["x"]}))

    # -- item 13: only the documented 400s mean "try the next wire format" -----
    def test_only_documented_400s_are_wire_rejections(self):
        for text in DOCUMENTED_400S:
            self.assertTrue(tool.is_wire_rejection(tool.SwisError(text)), text)
        for text in (UNDOCUMENTED_400, FORBIDDEN_403,
                     "HTTP 500 from AddPolicy\ncannot unpackage parameter 0",
                     "HTTP 409 from AddPolicyRule\nValue cannot be null. Parameter name: input",
                     "HTTP 400 from AddPolicyRule\nValue cannot be null. (Parameter 'input')",
                     "transport error calling x: TimeoutError: timed out"):
            self.assertFalse(tool.is_wire_rejection(text), text)

    def test_other_errors_stop_the_report_without_console_files(self):
        for message in (UNDOCUMENTED_400, "HTTP 401 from AddPolicyRule\nUnauthorized",
                        "HTTP 403 from AddPolicyRule\nAccess is denied.",
                        "HTTP 409 from AddPolicyRule\nConflict",
                        "HTTP 500 from AddPolicyRule\nObject reference not set"):
            with self.subTest(message.split("\n")[0]):
                fake = FakeSwis()
                fake.fail["AddPolicyRule"] = tool.SwisError(message)
                with self.assertRaises(tool.SwisError) as ctx:
                    self.run_import(fake)
                self.assertIn(message.split("\n")[1], str(ctx.exception))
                self.assertEqual(len(fake.verbs("AddPolicyRule")), 1, "no other format tried")
                self.assertEqual(fake.verbs("AddPolicyReport"), [], "no nested fallback")
                self.assertEqual(self.console_files(), [])
                self.assertIn("not imported:", self.output)

    def test_undocumented_400_mid_import_rolls_back_without_console_files(self):
        fake = FakeSwis()
        fake.fail["AddPolicy"] = tool.SwisError("HTTP 400 from AddPolicy\nPolicy name too long")
        with self.assertRaisesRegex(tool.SwisError, "Policy name too long"):
            self.run_import(fake)
        self.assertEqual((fake.reports, fake.rules), ({}, {}))
        self.assertEqual(self.console_files(), [])

    # -- item 12: the nested fallback cleans up after a failed verification ----
    def test_nested_report_row_only_is_deleted_then_console_files_written(self):
        fake = FakeSwis()
        fake.reject_items = True
        fake.nested = "report-only"
        with self.assertRaises(SystemExit):
            self.run_import(fake)
        self.assertEqual(fake.reports, {}, "the bare report rows were deleted")
        # The run stops at the first failed report, so one nested row was created and
        # deleted, and both reports are written out for the console.
        self.assertEqual(len(fake.verbs("DeletePolicyReports")), 1)
        self.assertEqual(len(self.console_files()), 2)
        self.assertIn("accepted, but verification failed", self.output)
        self.assertEqual(fake.verbs("StartCaching"), [])

    def test_nested_timeout_stops_without_console_files(self):
        fake = FakeSwis()
        fake.reject_items = True
        fake.fail["AddPolicyReport"] = TimeoutError("timed out")
        with self.assertRaisesRegex(tool.SwisError, "TimeoutError: timed out"):
            self.run_import(fake)
        self.assertIn("outcome of the failed AddPolicyReport is unknown", self.output)
        self.assertEqual(self.console_files(), [])

    def test_nested_full_tree_verifies_and_is_cached(self):
        fake = FakeSwis()
        fake.reject_items = True
        fake.nested = "full"
        self.run_import(fake)
        self.assertEqual(len(fake.reports), 2)
        self.assertEqual(len(fake.verbs("StartCaching")), 1)
        self.assertEqual(self.console_files(), [])

    def test_nested_rollback_keeps_ids_that_existed_before(self):
        report = self.report(2)
        rule_ids = [r["RuleId"] for r in report["AssignedPolicies"][0]["AssignedPolicyRules"]]
        fake = FakeSwis()
        fake.add_policy("earlier-policy", [rule_ids[0]])
        fake.add_report("Earlier import", ["earlier-policy"], "earlier-report")
        fake.reject_items = True
        fake.nested = "full"
        fake.drop_rule_on_readback = True
        lines, log = capture()
        with self.assertRaises(tool.NcmWireError):
            tool.import_ncm_report(fake, report, log=log)
        self.assertIn(rule_ids[0], fake.rules, "the earlier import's rule survives")
        self.assertNotIn(rule_ids[1], fake.rules)
        self.assertEqual(set(fake.reports), {"earlier-report"})

    def test_nested_rollback_stops_when_in_ids_is_broken(self):
        fake = FakeSwis()
        fake.reject_items = True
        fake.nested = "report-only"
        fake.in_ids_broken = True
        with self.assertRaises(tool.InIdsProbeError):
            self.run_import(fake)
        self.assertEqual(len(fake.reports), 1, "nothing was deleted on an unverified basis")
        self.assertEqual([c for c in fake.verbs() if c[1].startswith("Delete")], [])
        self.assertEqual(self.console_files(), [])

    # -- item 14: permissions ----------------------------------------------------
    def test_preflight_refuses_a_denied_account_before_writing(self):
        log = self.open_log()
        fake = FakeSwis()
        fake.fail["GetPolicyReport"] = tool.SwisError(
            "HTTP 403 from Invoke/Cirrus.PolicyReports/GetPolicyReport\nAccess is denied.")
        with self.assertRaisesRegex(tool.SwisError, "WebDownloader NCM role"):
            self.run_import(fake)
        self.assertEqual([c for c in fake.verbs() if c[1].startswith("Add")], [])
        tool.close_logging()
        text = "\n".join(read_log_lines(log))
        self.assertIn("NCM role needed (2026.2 verb descriptions): WebUploader or higher for "
                      "StartCaching, UpdateReportStatus", text)
        self.assertIn("WebDownloader or higher for AddPolicyRule", text)

    def test_preflight_inconclusive_answer_continues(self):
        log = self.open_log()
        fake = FakeSwis()
        fake.fail["GetPolicyReport"] = [tool.SwisError("HTTP 500 from GetPolicyReport\nnot found")]
        self.run_import(fake)
        self.assertEqual(len(fake.reports), 2)
        tool.close_logging()
        self.assertTrue(any(" WARN  import permission preflight inconclusive" in line
                            for line in read_log_lines(log)))

    def test_start_caching_denied_still_writes_the_console_files_due(self):
        fake = FakeSwis()
        fake.reject_all_after = 1
        fake.fail["StartCaching"] = tool.SwisError(FORBIDDEN_403)
        with self.assertRaises(SystemExit):
            self.run_import(fake)
        self.assertEqual(len(fake.reports), 1)
        self.assertEqual(len(self.console_files()), 1)
        self.assertIn("StartCaching failed", self.output)
        self.assertIn("WebUploader", self.output)

    def test_start_caching_denied_after_a_full_import_exits_nonzero(self):
        fake = FakeSwis()
        fake.fail["StartCaching"] = tool.SwisError(FORBIDDEN_403)
        with self.assertRaisesRegex(SystemExit, "caching could not be confirmed"):
            self.run_import(fake)
        self.assertEqual(len(fake.reports), 2)

    def test_update_report_status_denied_is_reported(self):
        fake = FakeSwis()
        fake.fail["UpdateReportStatus"] = tool.SwisError(
            "HTTP 403 from UpdateReportStatus\nAccess is denied.")
        with self.assertRaisesRegex(SystemExit, "disabled state could not be confirmed"):
            self.run_import(fake, disabled=True)
        self.assertIn("UpdateReportStatus('Disabled') failed", self.output)

    def test_start_caching_result_is_logged(self):
        log = self.open_log()
        fake = FakeSwis()
        fake.add_report("r", [], "r1")
        self.assertTrue(tool.finish_ncm_imports(fake, ["r1"], log=lambda m: None))
        fake.results["StartCaching"] = False
        self.assertFalse(tool.finish_ncm_imports(fake, ["r1"], log=lambda m: None))
        tool.close_logging()
        lines = read_log_lines(log)
        self.assertTrue(any("StartCaching returned true" in line for line in lines))
        self.assertTrue(any("StartCaching returned false" in line for line in lines))
        self.assertTrue(any(" WARN  import warning: StartCaching returned false" in line
                            for line in lines))

    # -- item 16: IN @ids sanity probe ---------------------------------------------
    def test_import_stops_when_in_ids_misses_a_rule_known_to_exist(self):
        fake = FakeSwis()
        fake.add_policy("old-p", ["old-r"])
        fake.add_report("Old", ["old-p"], "old")
        fake.in_ids_broken = True
        with self.assertRaisesRegex(tool.InIdsProbeError, "known to exist"):
            self.run_import(fake)
        self.assertEqual([c for c in fake.verbs() if c[1].startswith("Add")], [])
        self.assertEqual(set(fake.rules), {"old-r"})

    def test_remove_stops_when_in_ids_misses_the_report(self):
        fake = FakeSwis()
        fake.add_policy("p1", ["r1"])
        fake.add_report("Report A", ["p1"], "rA")
        fake.in_ids_broken = True
        args = argparse.Namespace(name="Report A", dry_run=False, yes=True, delete_children=False)
        with mock.patch.object(tool, "connect", return_value=fake), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(tool.InIdsProbeError):
                tool.cmd_remove(args)
        self.assertEqual([c for c in fake.verbs() if c[1].startswith("Delete")], [])
        self.assertIn("rA", fake.reports)

    def test_probe_success_is_logged(self):
        log = self.open_log()
        fake = FakeSwis()
        fake.add_report("Report A", [], "rA")
        tool.confirm_in_ids(tool.logged(fake), "report", "rA", "a test")
        tool.close_logging()
        self.assertTrue(any("IN @ids sanity probe ok before a test" in line
                            for line in read_log_lines(log)))


# ---------------------------------------------------------------------------
# 8. Run log: format, redaction, default path, one line per SWIS call
# ---------------------------------------------------------------------------

class LoggingTests(TempDirTest):
    def open_log(self, level="info"):
        path = os.path.join(self.tmp, "run.log")
        self.addCleanup(tool.close_logging)
        self.assertEqual(tool.setup_logging(path, level), os.path.abspath(path))
        return path

    def test_line_format(self):
        line = tool.format_log_line(1791547387.1234, "warn", "rollbk", "two\r\nlines\nhere")
        self.assertEqual(line, "2026-10-09T12:03:07.123Z WARN  rollbk two\\nlines\\nhere")
        for level in ("debug", "info", "warn", "error"):
            for comp in tool.LOG_COMPONENTS:
                self.assertRegex(tool.format_log_line(0.5, level, comp, "m"), LOG_LINE_RE)

    def test_every_line_matches_and_levels_filter(self):
        path = self.open_log("info")
        tool.log_event("parse", "kept")
        tool.log_event("swis", "dropped at info", "debug")
        tool.log_event("not-a-component", "falls back to main", "warn")
        tool.close_logging()
        lines = read_log_lines(path)
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertRegex(line, LOG_LINE_RE)
        self.assertIn(" WARN  main   falls back to main", lines[1])

    def test_secrets_never_reach_the_file(self):
        secret = "Pw-Log-Test-7731"
        tool.register_secret(secret)
        token = base64.b64encode(f"admin:{secret}".encode()).decode()
        path = self.open_log("debug")
        tool.log_event("swis", f"server echoed the password {secret}", "error")
        swis = tool.logged(FakeSwis())
        swis.query("SELECT PolicyReportID FROM Cirrus.PolicyReports WHERE Name = @n", {"n": secret})
        client = tool.SwisClient("orion.example.com", "admin", secret)
        self.assertIsNotNone(client)
        tool.close_logging()
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertNotIn(secret, text)
        self.assertNotIn(token, text)
        self.assertIn("as user 'admin'", text)
        self.assertIn("orion.example.com", text)

    def test_default_path_and_override(self):
        win = tool.default_log_path(now=0, env={"LOCALAPPDATA": r"C:\Users\x\AppData\Local"},
                                    platform_name="win32", home=r"C:\Users\x")
        self.assertEqual(win, os.path.join(r"C:\Users\x\AppData\Local", "DisaStigTool", "logs",
                                           "disa-stig-tool_19700101-000000.log"))
        win_no_env = tool.default_log_path(now=0, env={}, platform_name="win32", home="H")
        self.assertEqual(win_no_env, os.path.join("H", "AppData", "Local", "DisaStigTool", "logs",
                                                  "disa-stig-tool_19700101-000000.log"))
        other = tool.default_log_path(now=0, env={}, platform_name="linux", home="/home/u")
        self.assertEqual(other, os.path.join("/home/u", ".local", "state", "disa-stig-tool", "logs",
                                             "disa-stig-tool_19700101-000000.log"))
        xdg = tool.default_log_path(now=0, env={"XDG_STATE_HOME": "/st"}, platform_name="linux")
        self.assertEqual(xdg, os.path.join("/st", "disa-stig-tool", "logs",
                                           "disa-stig-tool_19700101-000000.log"))
        # Without --log-file the default location is used ...
        default = os.path.join(self.tmp, "default", "logs", "d.log")
        self.addCleanup(tool.close_logging)
        with mock.patch.object(tool, "default_log_path", return_value=default):
            self.assertEqual(tool.setup_logging(None), default)
        # ... and --log-file overrides it.
        override = os.path.join(self.tmp, "elsewhere", "mine.log")
        self.assertEqual(tool.setup_logging(override), override)
        self.assertTrue(os.path.isfile(override))

    def test_one_line_per_swis_call(self):
        path = self.open_log()
        fake = FakeSwis()
        out = io.StringIO()
        with mock.patch.object(tool, "connect", return_value=fake), contextlib.redirect_stdout(out):
            tool.cmd_import(import_args(self.router_zip()))
        tool.close_logging()
        calls = [line for line in read_log_lines(path)
                 if " swis   " in line and (" -> ok " in line or " -> error " in line)]
        self.assertEqual(len(calls), len(fake.calls))
        self.assertGreater(len(calls), 5)
        self.assertTrue(any("Cirrus.PolicyReports.AddPolicyRule(<object V-1001 [high]" in c
                            for c in calls))
        self.assertTrue(any(re.search(r"query SELECT .* -> ok \d+ ms, \d+ row\(s\)", c) for c in calls))

    def test_failed_call_and_debug_bodies(self):
        path = self.open_log("debug")
        fake = FakeSwis()
        fake.reject_all_after = 0
        with self.assertRaises(tool.SwisError):
            tool.logged(fake).invoke("Cirrus.PolicyReports", "AddPolicyRule", {"RuleName": "r"})
        tool.logged(fake).invoke("Orion.PolicyEngine.Policy", "ImportPolicy", "x" * 10000)
        tool.close_logging()
        lines = read_log_lines(path)
        self.assertTrue(any(" WARN  swis   Cirrus.PolicyReports.AddPolicyRule(<object r>) -> error "
                            in line and "HTTP 400" in line for line in lines))
        bodies = [line for line in lines if " DEBUG swis   request " in line]
        self.assertEqual(len(bodies), 2)
        self.assertTrue(any("[truncated, " in line for line in bodies))
        self.assertTrue(all(len(line) < tool.LOG_BODY_LIMIT + 400 for line in lines))

    def test_cli_run_logs_start_and_end_without_the_password(self):
        secret = "Cli-Secret-5521"
        env = dict(os.environ, SWIS_PASSWORD=secret)
        log = os.path.join(self.tmp, "cli.log")
        result = subprocess.run([sys.executable, PY_TOOL, "convert", self.router_zip(), "--name",
                                 secret, "--log-file", log], cwd=self.tmp, env=env,
                                capture_output=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        self.assertEqual(result.stderr.decode(errors="replace").count(f"log file: {log}"), 2)
        lines = read_log_lines(log)
        for line in lines:
            self.assertRegex(line, LOG_LINE_RE)
        text = "\n".join(lines)
        self.assertNotIn(secret, text)
        self.assertIn(f"DISA STIG Conversion Tool {tool.TOOL_VERSION} (Python edition)", lines[0])
        self.assertIn("command line: disa_stig_tool.py convert", text)
        self.assertIn("run end: exit code 0; 0 SWIS call(s)", lines[-1])
        self.assertIn("2 file(s) written", lines[-1])

    def test_log_path_is_printed_once_at_start_and_once_at_end(self):
        """With stdout and stderr in one stream (2>&1), buffered stdout used to land
        after both announcements, so the path looked printed twice at the start."""
        xml = self.write("U_Cisco_ASA_X-xccdf.xml", xccdf_xml("X_STIG", "Cisco ASA X STIG", RTR_GROUPS))
        log = os.path.join(self.tmp, "once.log")
        result = subprocess.run([sys.executable, PY_TOOL, "convert", xml, "--log-file", log],
                                cwd=self.tmp, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                timeout=120)
        self.assertEqual(result.returncode, 0)
        lines = [line for line in result.stdout.decode(errors="replace").splitlines() if line]
        self.assertEqual(sum(line.startswith("log file: ") for line in lines), 2, lines)
        self.assertTrue(lines[0].startswith("log file: "), lines)
        self.assertTrue(lines[-1].startswith("log file: "), lines)
        self.assertTrue(any(line.startswith("wrote ") for line in lines[1:-1]), lines)

    def test_cli_failure_is_logged_with_exit_code(self):
        log = os.path.join(self.tmp, "fail.log")
        result = subprocess.run([sys.executable, PY_TOOL, "parse",
                                 os.path.join(self.tmp, "missing.txt"), "--log-file", log],
                                capture_output=True, timeout=120)
        self.assertEqual(result.returncode, 1)
        lines = read_log_lines(log)
        self.assertTrue(any(" ERROR main   error: " in line for line in lines))
        self.assertIn("run end: exit code 1;", lines[-1])

    def test_version_constant(self):
        self.assertEqual(tool.TOOL_VERSION, "2.4.0")
        with open(PS_TOOL, encoding="ascii") as fh:
            self.assertIn(f"$script:ToolVersion = '{tool.TOOL_VERSION}'", fh.read())


# ---------------------------------------------------------------------------
# 9. Security: DTD/XXE refusal, SCM probe quoting, file-name sanitizing
# ---------------------------------------------------------------------------

class SecurityTests(TempDirTest):
    def test_dtd_and_external_entities_are_refused_with_a_logged_reason(self):
        path = os.path.join(self.tmp, "sec.log")
        self.addCleanup(tool.close_logging)
        tool.setup_logging(path)
        for raw in (XXE_XML, DTD_ONLY_XML):
            with self.assertRaisesRegex(ValueError, "declares a DTD"):
                tool.parse_benchmarks(raw, "evil-xccdf.xml")
            self.assertEqual(tool._try_parse_xml(raw, "evil-xccdf.xml"), [])
        # A zip carrying one hostile member still yields its good benchmark.
        zpath = os.path.join(self.tmp, "U_Mixed_Cisco_STIG.zip")
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("evil-xccdf.xml", XXE_XML)
            zf.writestr("good-xccdf.xml", xccdf_xml("Good_STIG", "Good Cisco STIG", RTR_GROUPS))
        self.assertEqual([b["benchmark_id"] for b in tool.load_benchmarks(zpath)], ["Good_STIG"])
        bare = self.write("evil-xccdf.xml", XXE_XML)
        with self.assertRaisesRegex(ValueError, "declares a DTD"):
            tool.load_benchmarks(bare)
        tool.close_logging()
        refusals = [line for line in read_log_lines(path)
                    if " WARN  parse  " in line and "declares a DTD" in line]
        self.assertGreaterEqual(len(refusals), 3)

    def test_declared_encoding_is_honoured(self):
        xml = xccdf_xml("Enc_STIG", "Caf\u00e9 STIG", RTR_GROUPS).replace(
            'encoding="UTF-8"', 'encoding="windows-1252"').encode("cp1252")
        self.assertEqual(tool.parse_benchmarks(xml, "enc.xml")[0]["title"], "Caf\u00e9 STIG")
        utf16 = xccdf_xml("U16_STIG", "Caf\u00e9 STIG", RTR_GROUPS).replace(
            'encoding="UTF-8"', 'encoding="UTF-16"').encode("utf-16")
        self.assertEqual(tool.parse_benchmarks(utf16, "u16.xml")[0]["title"], "Caf\u00e9 STIG")

    def test_ps_single_quote(self):
        self.assertEqual(tool.ps_single_quote("it's"), "'it''s'")
        self.assertEqual(tool.ps_single_quote('a`b $(c) "d"'), "'a`b $(c) \"d\"'")
        self.assertEqual(tool.ps_single_quote("x\u2019y"), "'x\u2019\u2019y'")

    def test_probe_never_carries_stig_text_into_script_source(self):
        path = os.path.join(self.tmp, "probe.log")
        self.addCleanup(tool.close_logging)
        tool.setup_logging(path)
        bench = make_benchmark("Probe_STIG", [make_rule(1), dict(make_rule(2), vuln_id=NASTY_VULN,
                                                                 rule_id="SV-2$(x)")])
        text = tool.xccdf_to_scm_yaml(bench)
        tool.close_logging()
        scripts = [line for line in text.splitlines() if line.startswith("      script: ")]
        self.assertEqual(scripts[0], "      script: \"Write-Host 'V-1 reviewed: False'\"")
        self.assertEqual(scripts[1], "      script: \"Write-Host 'V-77_Remove-Item_C_x_ reviewed: False'\"")
        for line in scripts:
            self.assertNotIn("$(", line)
            self.assertNotIn("`", line)
        self.assertIn("    expression: \"V-77_Remove-Item_C_x_ reviewed: True\"", text)
        warnings = [line for line in read_log_lines(path) if " WARN  scm    " in line]
        self.assertEqual(len(warnings), 2)   # the vuln id and the rule id

    def test_probe_id_accepts_scap_prefixes(self):
        self.assertEqual(tool.scm_probe_id("xccdf_mil.disa.stig_group_V-123",
                                           "xccdf_mil.disa.stig_rule_SV-123r2_rule"), "V-123")
        self.assertEqual(tool.scm_probe_id("V-1\n"), "V-1_")

    def test_safe_file_name(self):
        name = tool.safe_file_name("../../x", ".ncm-report.xml")
        self.assertEqual(name, "_.._x.ncm-report.xml")
        self.assertNotIn("/", name)
        self.assertNotIn("\\", name)
        long_name = tool.safe_file_name("T" * 300, ".scm-policy.yaml")
        self.assertEqual(len(long_name), tool.MAX_FILE_NAME)
        self.assertTrue(long_name.endswith(".scm-policy.yaml"))
        self.assertEqual(tool.safe_file_name("CON", ".ncm-report.xml"), "_CON.ncm-report.xml")
        self.assertEqual(tool.safe_file_name("...", ".x"), "unnamed.x")
        self.assertEqual(tool.safe_file_name("Caf\u00e9 / R\u00e9seau: V1", ""), "Caf_R_seau_V1")

    def test_console_file_stays_in_its_folder_and_fits(self):
        out_dir = os.path.join(self.tmp, "out")
        os.makedirs(out_dir)
        for report_name in ("../../evil", "N" * 250):
            report = tool.build_reports([make_benchmark("B", [make_rule(1)])],
                                        name=report_name)[0]
            written = tool.write_console_file(report, out_dir)
            self.assertEqual(os.path.dirname(os.path.abspath(written)), os.path.abspath(out_dir))
            self.assertTrue(os.path.isfile(written))
            self.assertLessEqual(len(os.path.basename(written)), tool.MAX_FILE_NAME)
        long_bench = make_benchmark("", [make_rule(1)], title="Very long title " * 20)
        self.assertLessEqual(len(tool.scm_policy_filename(long_bench)), tool.MAX_FILE_NAME)
        self.assertLessEqual(len(tool.scm_policy_filename(long_bench, "S" * 300)),
                             tool.MAX_FILE_NAME)


# ---------------------------------------------------------------------------
# Loopback SWIS stand-in: what actually goes over the wire, and certificate pins
# ---------------------------------------------------------------------------

class _Recorder(http.server.BaseHTTPRequestHandler):
    """Records each POST (path, Content-Type, raw body, Authorization) and answers
    every Invoke with the JSON string "new-rule-id"."""

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.server.seen.append({"path": self.path, "type": self.headers.get("Content-Type"),
                                 "body": self.rfile.read(length),
                                 "auth": self.headers.get("Authorization")})
        out = json.dumps("new-rule-id").encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args):
        pass


@contextlib.contextmanager
def loopback_server(cert=None, key=None):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Recorder)
    server.seen = []
    server.handle_error = lambda request, address: None   # refused handshakes are expected
    if cert:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def make_self_signed(folder, cn="SolarWinds-Orion"):
    """(cert.pem, key.pem, SHA-256 hex) of a fresh self-signed certificate, made with
    the openssl that Git for Windows ships (or any on PATH); None when there is none."""
    candidates = [shutil.which("openssl")]
    git = shutil.which("git")
    if git:
        for base in (os.path.dirname(os.path.dirname(git)),
                     os.path.dirname(os.path.dirname(os.path.dirname(git)))):
            candidates += [os.path.join(base, "usr", "bin", "openssl.exe"),
                           os.path.join(base, "mingw64", "bin", "openssl.exe")]
    exe = next((c for c in candidates if c and os.path.isfile(c)), None)
    if not exe:
        return None
    os.makedirs(folder, exist_ok=True)
    cert, key = os.path.join(folder, "cert.pem"), os.path.join(folder, "key.pem")
    result = subprocess.run([exe, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key,
                             "-out", cert, "-days", "2", "-subj", "/CN=" + cn],
                            capture_output=True, timeout=120,
                            env=dict(os.environ, MSYS_NO_PATHCONV="1"))
    if result.returncode != 0 or not os.path.isfile(cert):
        return None
    with open(cert, encoding="ascii") as fh:
        der = ssl.PEM_cert_to_DER_cert(fh.read())
    return cert, key, hashlib.sha256(der).hexdigest().upper()


class PythonPinTests(TempDirTest):
    def test_python_pin_is_enforced(self):
        made = make_self_signed(os.path.join(self.tmp, "server"))
        other = make_self_signed(os.path.join(self.tmp, "other"))
        if not made or not other:
            self.skipTest("openssl not found; cannot make a test certificate")
        cert, key, fingerprint = made
        with loopback_server(cert, key) as server:
            port = server.server_address[1]
            pem, shown, stock = tool.fetch_server_cert("127.0.0.1", port)
            self.assertEqual(shown.replace(":", ""), fingerprint)
            self.assertTrue(stock)
            good = tool.SwisClient("127.0.0.1", "admin", "Pin-Py-7781", port=port, pinned_pem=pem)
            self.assertEqual(good.invoke("Cirrus.PolicyReports", "GetPolicyReport", tool.NIL_GUID,
                                         False), "new-rule-id")
            with open(other[0], encoding="ascii") as fh:
                wrong = tool.SwisClient("127.0.0.1", "admin", "Pin-Py-7781", port=port,
                                        pinned_pem=fh.read())
            with self.assertRaisesRegex(tool.SwisError, "could not reach"):
                wrong.invoke("Cirrus.PolicyReports", "GetPolicyReport", tool.NIL_GUID, False)
            self.assertEqual(len(server.seen), 1, "the refused connection delivered nothing")


class ApiTokenTests(TempDirTest):
    """SWIS API tokens (platform 2026.4+): sent as Authorization: Bearer on the same
    endpoint, verbs and payloads; exclusive with a username/password; never logged."""

    def test_token_auth_builds_a_bearer_header_and_leaves_the_call_unchanged(self):
        token = "Tok-Py-4410.eyJhbGciOiJSUzM4NCJ9.sig"
        client = tool.SwisClient("orion.example.com", None, None, api_token=token)
        self.assertEqual(client.auth_header(), f"Bearer {token}")
        self.assertEqual(client.auth_method, "API token (bearer)")
        basic = tool.SwisClient("orion.example.com", "admin", "Pw-Basic-1190")
        self.assertEqual(basic.auth_method, "basic auth")
        self.assertEqual(basic.auth_header(),
                         "Basic " + base64.b64encode(b"admin:Pw-Basic-1190").decode())
        captured = {}

        class _Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(req, context=None, timeout=None):
            captured["req"] = req
            return _Resp(json.dumps("new-rule-id").encode())

        with mock.patch.object(tool.urllib.request, "urlopen", fake_urlopen):
            result = client.invoke("Cirrus.PolicyReports", "GetPolicyReport", tool.NIL_GUID, False)
        self.assertEqual(result, "new-rule-id")
        req = captured["req"]
        self.assertEqual(req.get_header("Authorization"), f"Bearer {token}")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.full_url, f"https://orion.example.com:{tool.DEFAULT_PORT}"
                                       f"{tool.BASE_PATH}/Invoke/Cirrus.PolicyReports/GetPolicyReport")
        self.assertEqual(json.loads(req.data.decode()), [tool.NIL_GUID, False])
        self.assertEqual(req.get_header("Content-type"), "application/json")

    def test_token_and_password_auth_are_mutually_exclusive(self):
        with self.assertRaisesRegex(tool.SwisError, "mutually exclusive"):
            tool.SwisClient("orion.example.com", "admin", None, api_token="Tok-Py-1")
        with self.assertRaisesRegex(tool.SwisError, "mutually exclusive"):
            tool.SwisClient("orion.example.com", None, "pw", api_token="Tok-Py-1")
        self.assertEqual(tool.auth_mode(True, None), "token")
        self.assertEqual(tool.auth_mode(False, "admin"), "basic")
        self.assertEqual(tool.auth_mode(False, None, windows_auth=True), "windows")
        with self.assertRaisesRegex(tool.SwisError, "--api-token and --user are mutually exclusive"):
            tool.auth_mode(True, "admin")
        with self.assertRaisesRegex(tool.SwisError, "mutually exclusive"):
            tool.auth_mode(False, "admin", windows_auth=True)
        with self.assertRaisesRegex(tool.SwisError, r"pass --user .* or --api-token"):
            tool.auth_mode(False, None)
        # The parser accepts --api-token without --user, and --user without it.
        parser = tool.build_parser()
        args = parser.parse_args(["import", "x.zip", "--host", "h", "--api-token"])
        self.assertTrue(args.api_token)
        self.assertIsNone(args.user)
        args = parser.parse_args(["import", "x.zip", "--host", "h", "--user", "admin"])
        self.assertFalse(args.api_token)
        # connect() refuses the pair before any prompt or network access.
        args = parser.parse_args(["import", "x.zip", "--host", "h", "--user", "admin", "--api-token"])
        with mock.patch.object(tool.getpass, "getpass", side_effect=AssertionError("prompted")):
            with self.assertRaisesRegex(tool.SwisError, "mutually exclusive"):
                tool.connect(args)

    def test_the_token_never_reaches_the_log(self):
        token = "Tok-Log-Secret-8824"
        path = os.path.join(self.tmp, "token.log")
        self.addCleanup(tool.close_logging)
        tool.setup_logging(path, "debug")
        client = tool.SwisClient("orion.example.com", None, None, api_token=token)
        tool.log_event("swis", f"server echoed the token {token}", "error")
        swis = tool.logged(FakeSwis())
        swis.query("SELECT PolicyReportID FROM Cirrus.PolicyReports WHERE Name = @n", {"n": token})
        parser = tool.build_parser()
        args = parser.parse_args(["import", "x.zip", "--host", "orion.example.com", "--api-token"])
        with mock.patch.dict(os.environ, {"SWIS_API_TOKEN": token}), \
                mock.patch.object(tool, "fetch_server_cert", side_effect=AssertionError("no network")):
            connected = tool.connect(args)
        self.assertEqual(connected.inner.auth_header(), client.auth_header())
        tool.close_logging()
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertNotIn(token, text)
        self.assertIn("with an API token (bearer)", text)
        self.assertIn("token from SWIS_API_TOKEN", text)
        self.assertNotIn("as user", text)

    def test_cli_run_logs_without_the_token_from_the_environment(self):
        token = "Tok-Cli-Secret-3391"
        env = dict(os.environ, SWIS_API_TOKEN=token)
        log = os.path.join(self.tmp, "cli-token.log")
        result = subprocess.run([sys.executable, PY_TOOL, "convert", self.router_zip(),
                                 "--grouping", token, "--log-file", log], cwd=self.tmp, env=env,
                                capture_output=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        text = "\n".join(read_log_lines(log))
        self.assertIn("command line: disa_stig_tool.py convert", text)
        self.assertNotIn(token, text)


PS_LOOPBACK_RUNNER = r"""
param([string]$Tool, [string]$Base, [string]$Pin, [string]$Mode, [string]$Auth = 'basic')
. $Tool -NoGui
$sentinel = [System.Net.Security.RemoteCertificateValidationCallback] { param($a, $b, $c, $d) $false }
[System.Net.ServicePointManager]::ServerCertificateValidationCallback = $sentinel
$script:ForceHttpClient = ($Mode -eq 'httpclient')
if ($Pin -eq 'none') { $Pin = '' }
if ($Auth -eq 'token') { $conn = New-SwisConnection '127.0.0.1' 1 '' '' $false $false $Pin 'Loopback-Tok-7733' }
else { $conn = New-SwisConnection '127.0.0.1' 1 'admin' 'Loopback-Pw-5512' $false $false $Pin }
$conn.Base = $Base
$out = [ordered]@{}
try {
    $text = 'Caf' + [char]0xE9 + ' ' + [char]0x2014 + ' ' + [char]0x2713
    $r = Invoke-SwisVerbCall $conn 'Cirrus.PolicyReports' 'AddPolicyRule' @([ordered]@{ RuleName = $text })
    $out.ok = $true; $out.result = [string]$r
} catch { $out.ok = $false; $out.error = $_.Exception.Message }
$out.restored = [object]::ReferenceEquals([System.Net.ServicePointManager]::ServerCertificateValidationCallback, $sentinel)
$out.pinCalls = 0; if ($conn.PinCheck) { $out.pinCalls = $conn.PinCheck.Calls }
[Console]::Out.Write((ConvertTo-Json $out -Compress))
"""


# ---------------------------------------------------------------------------
# 10. Item 11: the version suffix, collision refusal and the next free suffix
# ---------------------------------------------------------------------------

class SuffixTests(TempDirTest):
    def run_cmd(self, fn, fake, args):
        out = io.StringIO()
        with mock.patch.object(tool, "connect", return_value=fake), contextlib.redirect_stdout(out):
            try:
                fn(args)
            finally:
                self.output = out.getvalue()

    def test_validation(self):
        for good in ("_v1", "_v2", "_v10", "_v007"):
            self.assertEqual(tool.validate_suffix(good), good)
        self.assertEqual(tool.validate_suffix(None), "_v1")
        self.assertEqual(tool.validate_suffix(""), "_v1")
        for bad in ("v1", "_V1", "_v", "_v1a", "_v-1", "_v1\n", " _v1", "_v١"):
            with self.assertRaisesRegex(ValueError, "not valid"):
                tool.validate_suffix(bad)
        with self.assertRaisesRegex(ValueError, "not valid"):
            tool.build_reports([make_benchmark("B", [make_rule(1)])], suffix="v2")

    def test_names_files_and_ids_carry_the_suffix(self):
        bench = make_benchmark("NDM", [make_rule(1), make_rule(2)], title="Long " * 80)
        v1 = tool.build_reports([bench], name="Pkg")[0]
        v2 = tool.build_reports([bench], name="Pkg", suffix="_v2")[0]
        self.assertEqual(v1["Name"], "Pkg - NDM_v1")
        self.assertEqual(v2["Name"], "Pkg - NDM_v2")
        for report, suffix in ((v1, "_v1"), (v2, "_v2")):
            policy = report["AssignedPolicies"][0]
            # A name over POLICY_NAME_LIMIT is shortened to "<title> V<version> R<n>" and
            # cut to the limit (2.1.0); the suffix survives the cut.
            self.assertEqual(len(policy["PolicyName"]), tool.POLICY_NAME_LIMIT)
            self.assertTrue(policy["PolicyName"].endswith(suffix), "the suffix survives the cut")
        # No generated name carries a comma: NCM's AddPolicyRule refuses it.
        self.assertEqual(tool.ncm_safe_name("limits for SSH, HTTPS, and root"),
                         "limits for SSH - HTTPS - and root")
        comma = make_benchmark("NDM,1", [make_rule(1, title="Set a, b, and c.")], title="T, Inc")
        rep = tool.build_reports([comma], name="Pkg, v1")[0]
        self.assertEqual(rep["Name"], "Pkg - v1 - NDM -1_v1")
        self.assertEqual(rep["AssignedPolicies"][0]["PolicyName"],
                         "T - Inc V3 (Release: 8 Benchmark Date: 01 Jul 2026)_v1")
        self.assertEqual(rep["AssignedPolicies"][0]["AssignedPolicyRules"][0]["RuleName"],
                         "V-1 [medium] Set a - b - and c.")
        # A name that fits keeps the full "(Release: ...)" form; a long one carries R<n>.
        short = tool.build_reports([make_benchmark("NDM", [make_rule(1)], title="Short")])[0]
        self.assertEqual(short["AssignedPolicies"][0]["PolicyName"],
                         "Short V3 (Release: 8 Benchmark Date: 01 Jul 2026)_v1")
        long_title = "Cisco IOS Router NDM Security Technical Implementation Guide"
        long_rep = tool.build_reports([make_benchmark("NDM", [make_rule(1)], title=long_title)])[0]
        self.assertEqual(long_rep["AssignedPolicies"][0]["PolicyName"], long_title + " V3 R8_v1")
        ids = lambda rep: {rep["AssignedPolicies"][0]["PolicyId"]} | {
            r["RuleId"] for r in rep["AssignedPolicies"][0]["AssignedPolicyRules"]}
        self.assertEqual(ids(v1) & ids(v2), set(), "_v2 shares no id with _v1")
        self.assertEqual([r["RuleName"] for r in v1["AssignedPolicies"][0]["AssignedPolicyRules"]],
                         [r["RuleName"] for r in v2["AssignedPolicies"][0]["AssignedPolicyRules"]])
        self.assertTrue(tool.write_console_file(v2, self.tmp).endswith("Pkg_-_NDM_v2.ncm-report.xml"))
        self.assertEqual(tool.scm_policy_filename(bench, "stem", "_v3"), "stem.NDM_v3.scm-policy.yaml")
        y1, y2 = tool.xccdf_to_scm_yaml(bench), tool.xccdf_to_scm_yaml(bench, "_v2")
        uids = lambda y: set(re.findall(r"uniqueId: (\S+)", y))
        self.assertEqual(len(uids(y1)), 3)
        self.assertEqual(uids(y1) & uids(y2), set())
        self.assertIn('_v2"\nuniqueId: ', y2)

    def test_next_free_suffix(self):
        self.assertEqual(tool.strip_suffix("Pkg - NDM_v12"), ("Pkg - NDM", 12))
        self.assertEqual(tool.strip_suffix("Pkg - NDM"), ("Pkg - NDM", None))
        self.assertEqual(tool.next_free_suffix(["A_v1", "A_v3", "B_v9", "A"], "A", "_v1"), "_v4")
        self.assertEqual(tool.next_free_suffix([], "A", "_v5"), "_v6")
        self.assertEqual(tool.like_prefix("Cisco [IOS] x"), "Cisco %")

    def test_second_import_is_refused_before_any_write_with_the_next_suffix(self):
        path = self.router_zip()
        fake = FakeSwis()
        self.run_cmd(tool.cmd_import, fake, import_args(path))
        self.assertEqual(sorted(v["Name"] for v in fake.reports.values()),
                         ["U_Test_Cisco_IOS_Router_STIG - Test_Router_NDM_STIG_v1",
                          "U_Test_Cisco_IOS_Router_STIG - Test_Router_RTR_STIG_v1"])
        writes = len([c for c in fake.verbs() if c[1].startswith(("Add", "Delete"))])
        with self.assertRaises(tool.CollisionError) as ctx:
            self.run_cmd(tool.cmd_import, fake, import_args(path))
        msg = str(ctx.exception)
        self.assertIn("next free suffix is _v2", msg)
        self.assertIn('report "U_Test_Cisco_IOS_Router_STIG - Test_Router_NDM_STIG_v1"', msg)
        self.assertIn("RuleId(s)", msg)
        self.assertEqual(len([c for c in fake.verbs() if c[1].startswith(("Add", "Delete"))]), writes,
                         "nothing was written or deleted by the refused run")
        self.run_cmd(tool.cmd_import, fake, import_args(path, suffix="_v2"))
        self.assertEqual(len(fake.reports), 4)
        with self.assertRaisesRegex(tool.CollisionError, "next free suffix is _v3"):
            self.run_cmd(tool.cmd_import, fake, import_args(path, suffix="_v1"))

    def test_an_id_collision_alone_is_refused(self):
        path = self.router_zip()
        fake = FakeSwis()
        self.run_cmd(tool.cmd_import, fake, import_args(path))
        for rep in fake.reports.values():
            rep["Name"] += " (renamed in the console)"
        for pol in fake.policies.values():
            pol["PolicyName"] += " (renamed)"
        with self.assertRaisesRegex(tool.CollisionError, r"RuleId\(s\)"):
            self.run_cmd(tool.cmd_import, fake, import_args(path))

    def test_snapshot_stays_as_defense_in_depth(self):
        # Called directly (no collision check in front), an earlier rule is still kept.
        report = tool.build_reports([make_benchmark("NDM", [make_rule(1), make_rule(2)])], name="P")[0]
        rules = report["AssignedPolicies"][0]["AssignedPolicyRules"]
        fake = FakeSwis()
        fake.add_policy("earlier", [rules[0]["RuleId"]])
        fake.add_report("Earlier", ["earlier"], "earlier-report")
        fake.fail_add_report.add(report["Name"])
        with self.assertRaises(tool.SwisError):
            tool.import_ncm_report(fake, report, log=lambda m: None)
        self.assertIn(rules[0]["RuleId"], fake.rules)

    def test_remove_takes_suffixed_names_and_suggests_them(self):
        path = self.router_zip()
        fake = FakeSwis()
        self.run_cmd(tool.cmd_import, fake, import_args(path))
        name = "U_Test_Cisco_IOS_Router_STIG - Test_Router_NDM_STIG"
        args = argparse.Namespace(name=name, dry_run=True, yes=False, delete_children=False)
        with self.assertRaises(SystemExit) as ctx:
            self.run_cmd(tool.cmd_remove, fake, args)
        self.assertIn(f'"{name}_v1"', str(ctx.exception))
        self.assertIn("version suffix", str(ctx.exception))
        args.name, args.dry_run, args.yes = name + "_v1", False, True
        self.run_cmd(tool.cmd_remove, fake, args)
        self.assertEqual([v["Name"] for v in fake.reports.values()],
                         ["U_Test_Cisco_IOS_Router_STIG - Test_Router_RTR_STIG_v1"])

    def test_test_command_uses_the_suffix(self):
        config = self.write("cfg.txt", "hostname R1\n")
        fake = FakeSwis()
        fake._TestRule = lambda rule, text: "ok"
        args = import_args(self.router_zip(), suffix="_v4", config_file=config, config_id=None,
                           limit=1)
        self.run_cmd(tool.cmd_test, fake, args)
        sent = fake.verbs("TestRule")[0][2][0]
        self.assertEqual(sent["RuleId"], str(uuid.uuid5(uuid.NAMESPACE_URL, "stig2ncm:SV-1001r1_rule_v4")))
        with self.assertRaisesRegex(ValueError, "not valid"):
            self.run_cmd(tool.cmd_test, FakeSwis(), import_args(self.router_zip(), suffix="4",
                                                                 config_file=config, config_id=None,
                                                                 limit=1))

    def test_test_command_refuses_an_scm_route_before_connecting(self):
        # No config and no credentials: the SCM route is refused first, and nothing connects.
        args = import_args(self.router_zip(), target="server", config_file=None, config_id=None,
                           limit=1)
        out = io.StringIO()
        with mock.patch.object(tool, "connect", side_effect=AssertionError("connected")) as conn, \
                contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            tool.cmd_test(args)
        self.assertEqual(ctx.exception.code,
                         "error: this benchmark routes to SCM, which has no TestRule verb. "
                         "Force NCM with --target network if you meant to test it there.")
        conn.assert_not_called()

    def test_scm_collision_and_suffix(self):
        xml = self.write("U_MS_Windows_Server_Test-xccdf.xml",
                         xccdf_xml("Windows_Server_Test_STIG", "Microsoft Windows Server Test STIG",
                                   RTR_GROUPS))
        fake = FakeSwis()
        self.run_cmd(tool.cmd_import, fake, import_args(xml))
        self.assertEqual([r["Name"] for r in fake.scm],
                         ["Microsoft Windows Server Test STIG V3 (Release: 8 Benchmark Date: 01 Jul 2026)_v1"])
        with self.assertRaisesRegex(tool.CollisionError, "next free suffix is _v2"):
            self.run_cmd(tool.cmd_import, fake, import_args(xml))
        self.assertEqual(len(fake.verbs("ImportPolicy")), 1)
        # A rule uniqueId alone (another policy holds it) is refused too.
        fake.scm[0]["Name"], fake.scm[0]["UniqueId"] = "renamed", "other"
        with self.assertRaisesRegex(tool.CollisionError, r"rule uniqueId\(s\)"):
            self.run_cmd(tool.cmd_import, fake, import_args(xml))
        self.run_cmd(tool.cmd_import, fake, import_args(xml, suffix="_v2"))
        self.assertEqual(len(fake.verbs("ImportPolicy")), 2)


# ---------------------------------------------------------------------------
# 11. Item 6: Cisco scope by MachineType (Tentative), refusals, preflight
# ---------------------------------------------------------------------------

class ScopeTests(TempDirTest):
    def bench_xml(self, name, bid, title):
        return self.write(name, xccdf_xml(bid, title, RTR_GROUPS))

    def test_platform_table_order_and_spellings(self):
        expected = {"U_Cisco_IOS-XE_Router_NDM_STIG": "IOS-XE", "Cisco IOS XE Switch L2S": "IOS-XE",
                    "Cisco_IOS_XE_Switch_RTR_STIG": "IOS-XE", "IOSXE Router": "IOS-XE",
                    "Cisco IOS XR Router": "IOS-XR", "Cisco_IOS-XR_Router_RTR_STIG": "IOS-XR",
                    "Cisco NX OS Switch": "NX-OS", "U_Cisco_NX-OS_Switch_Y26M07_STIG": "NX-OS",
                    "Cisco ASA Firewall": "ASA", "Cisco IOS Router NDM": "IOS",
                    "U_Cisco_IOS_Switch_Y26M07_STIG": "IOS", "Cisco ISE NAC": None,
                    "Cisco Biosphere": None}
        for title, platform in expected.items():
            self.assertEqual(tool.detect_cisco_platform(title)[0], platform, title)
        self.assertEqual([p[2] for p in tool.CISCO_PLATFORMS],
                         ["%IOS-XE%", "%IOS-XR%", "%NX-OS%", "%ASA%", None])

    def test_scm_registry_checks_are_drafted_only_in_heuristic_mode(self):
        for text, expected in REG_EXPECTED:
            self.assertEqual(tool.scm_registry_check(text), expected, text)
        bench = make_benchmark("Reg_STIG", [make_rule(40 + n, check=t)
                                            for n, t in enumerate(REG_CASES)])
        manual = tool.xccdf_to_scm_yaml(bench)
        self.assertNotIn("!scm.registry", manual)
        self.assertEqual(manual.count("reviewed: False"), len(REG_CASES))
        self.assertEqual(manual, tool.xccdf_to_scm_yaml(bench, mode="blocks"))
        self.assertNotIn("!scm.registry", tool.xccdf_to_scm_yaml(bench, "_v1", "linux", None, "heuristic"))
        text = tool.xccdf_to_scm_yaml(bench, mode="heuristic")
        drafted = sum(1 for _t, e in REG_EXPECTED if e)
        self.assertEqual(text.count("reviewed: False"), len(REG_CASES) - drafted)
        self.assertIn(f"{drafted} of {len(REG_CASES)} rules read one registry value", text)
        self.assertIn("  condition: !equals\n    expected: 1\n    source: !scm.registry\n"
                      '      key: "HKEY_LOCAL_MACHINE\\\\SOFTWARE\\\\Policies\\\\Test\\\\"\n'
                      '      name: "TestValue"\n', text)
        self.assertIn("  condition: !any\n    of:\n    - !equals\n      expected: 3\n"
                      "      source: !scm.registry\n"
                      '        key: "HKEY_LOCAL_MACHINE\\\\SOFTWARE\\\\Policies\\\\Test\\\\"\n'
                      '        name: "TestValue"\n    - !notExists\n      source: !scm.registry\n', text)
        # The rule list is unchanged: same ids, names and count in both modes.
        self.assertEqual([l for l in manual.splitlines() if l.startswith(("- displayId", "  uniqueId"))],
                         [l for l in text.splitlines() if l.startswith(("- displayId", "  uniqueId"))])

    def test_classic_ios_is_vendor_only_with_a_warning(self):
        # 2.2.1: a live 2026.4.1 server reports the hardware model as MachineType
        # ("Cisco 1941K9"), so classic IOS carries no pattern and warns instead.
        b = make_benchmark("Cisco_IOS_Router_NDM_STIG", [], title="Cisco IOS Router NDM")
        before = tool._LOG_STATE["stats"]["warnings"]
        kind, scope, note = tool.resolve_route("auto", [b], "U_Cisco_IOS_Router_Y26M10_STIG.zip")
        self.assertEqual(scope["where"], "(Vendor = 'Cisco')")
        self.assertEqual(scope["platform"], "IOS")
        self.assertIsNone(scope["machine_type"])
        self.assertIn("hardware model", note)
        self.assertNotIn("Tentative", note)
        self.assertEqual(tool._LOG_STATE["stats"]["warnings"], before + 1)
        self.assertEqual(tool.scope_swql(scope)[1], {"vendor": "Cisco"})
        narrowed = tool.resolve_route("auto", [b], "U_Cisco_IOS_Router_Y26M10_STIG.zip",
                                      machine_type="Cisco 19%")[1]
        self.assertEqual(narrowed["where"], "(Vendor = 'Cisco' AND MachineType LIKE 'Cisco 19%')")

    def test_scope_decisions(self):
        b = make_benchmark("Cisco_IOS_XE_Router_NDM_STIG", [], title="Cisco IOS XE Router NDM")
        kind, scope, note = tool.resolve_route("auto", [b], "U_Cisco_IOS-XE_Router_Y26M07_STIG.zip")
        self.assertEqual(scope["where"], "(Vendor = 'Cisco' AND MachineType LIKE '%IOS-XE%')")
        self.assertIn("Tentative", note)
        sel = tool.make_node_selection_string(scope["where"])
        picker, sql = sel.split("SQL:Where ")
        self.assertIn("<SelectedValue>Cisco</SelectedValue>", picker)
        self.assertNotIn("MachineType", picker)
        self.assertIn("MachineType LIKE '%IOS-XE%'", sql)
        j = make_benchmark("Juniper_SRX", [], title="Juniper SRX SG NDM")
        self.assertEqual(tool.resolve_route("auto", [j], "U_Juniper_SRX.zip")[1]["where"],
                         "(Vendor = 'Juniper')")
        srg = make_benchmark("Router_SRG", [], title="Router Security Requirements Guide")
        with self.assertRaisesRegex(tool.ScopeError, "no longer assumes Cisco"):
            tool.resolve_route("auto", [srg], "U_Router_V5R2_SRG.zip")
        self.assertIn("node scope not decided",
                      tool.resolve_route("auto", [srg], "U_Router_V5R2_SRG.zip", strict=False)[2])
        scope = tool.resolve_route("auto", [srg], "U_Router_V5R2_SRG.zip", vendor="O'Brien",
                                   machine_type="%x'y%")[1]
        self.assertEqual(scope["where"], "(Vendor = 'O''Brien' AND MachineType LIKE '%x''y%')")
        ise = make_benchmark("Cisco_ISE", [], title="Cisco ISE NAC")
        with self.assertRaisesRegex(tool.ScopeError, "--machine-type PATTERN"):
            tool.resolve_route("auto", [ise], "U_Cisco_ISE.zip")
        self.assertEqual(tool.resolve_route("auto", [ise], "U_Cisco_ISE.zip", machine_type="%")[1]["where"],
                         "(Vendor = 'Cisco' AND MachineType LIKE '%')")
        with self.assertRaisesRegex(tool.ScopeError, "different Cisco platforms"):
            tool.resolve_route("auto", [b, make_benchmark("ASA", [], title="Cisco ASA NDM")],
                               "U_Cisco_Mix.zip")
        with self.assertRaisesRegex(tool.ScopeError, "not both"):
            tool.resolve_route("auto", [b], "x.zip", node_where="(Vendor = 'Cisco')", vendor="Cisco")
        with self.assertRaisesRegex(tool.ScopeError, "printable"):
            tool.resolve_route("auto", [srg], "x.zip", vendor="Cis\nco")

    def test_convert_refuses_an_unknown_network_stig_offline(self):
        xml = self.bench_xml("U_Router_V5R2_SRG-xccdf.xml", "Router_SRG", "Router SRG")
        cwd = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, cwd)
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(tool.ScopeError, "--vendor"):
                tool.cmd_build(import_args(xml, output=None))
            self.assertEqual([f for f in os.listdir(self.tmp) if f.endswith(".ncm-report.xml")], [])
            tool.cmd_build(import_args(xml, output=None, vendor="Juniper"))
        self.assertEqual([f for f in os.listdir(self.tmp) if f.endswith(".ncm-report.xml")],
                         ["Router_SRG_v1.ncm-report.xml"])
        result = subprocess.run([sys.executable, PY_TOOL, "convert", xml, "--log-file",
                                 os.path.join(self.tmp, "c.log")], cwd=self.tmp, capture_output=True,
                                timeout=120)
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"no longer assumes Cisco", result.stderr)

    def test_empty_scope_refuses_the_import_before_any_write(self):
        path = os.path.join(self.tmp, "U_Cisco_NX-OS_Switch_STIG.zip")
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("nx-xccdf.xml", xccdf_xml("Cisco_NX-OS_Switch_L2S_STIG",
                                                  "Cisco NX OS Switch L2S", RTR_GROUPS))
        log = os.path.join(self.tmp, "scope.log")
        self.addCleanup(tool.close_logging)
        tool.setup_logging(log)
        fake = FakeSwis()     # no NX-OS node
        with mock.patch.object(tool, "connect", return_value=fake), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(tool.ScopeError, "matches no node"):
                tool.cmd_import(import_args(path))
            self.assertEqual([c for c in fake.verbs() if c[1].startswith("Add")], [])
            tool.cmd_import(import_args(path, allow_empty_scope=True))
        self.assertEqual(len(fake.reports), 1)
        tool.close_logging()
        text = "\n".join(read_log_lines(log))
        self.assertIn("SWQL SELECT COUNT(NodeID) AS N FROM Orion.Nodes WHERE Vendor = @vendor AND "
                      "MachineType LIKE @machineType params {vendor='Cisco', machineType='%NX-OS%'}", text)
        self.assertIn("NCM SQL Where (Vendor = 'Cisco' AND MachineType LIKE '%NX-OS%')", text)
        self.assertIn("MachineType values reported by Vendor 'Cisco' nodes (up to 25): Cisco IOS "
                      "Software C2960 (1); Cisco IOS-XE C9300 (1) - Tentative", text)
        self.assertIn(" WARN  scope  warning: the node scope (Vendor = 'Cisco' AND MachineType LIKE "
                      "'%NX-OS%') matches no node", text)

    def test_explicit_scope_that_swql_cannot_count_is_inconclusive(self):
        fake = FakeSwis()
        fake.explicit_scope_count = tool.SwisError("HTTP 400 from Query\nmismatched input")
        lines, log = capture()
        scope = tool.resolve_ncm_scope([], "x.zip", "(Nodes.SysName LIKE 'core%')")
        self.assertIsNone(tool.scope_preflight(fake, scope, log=log))
        self.assertEqual(fake.calls[0][1], "SELECT COUNT(NodeID) AS N FROM Orion.Nodes WHERE "
                                           "(SysName LIKE 'core%')")
        self.assertTrue(any("could not be counted" in line for line in lines))


# ---------------------------------------------------------------------------
# 12. Item 5: Linux STIGs in SCM, the probe table and --scm-probe-template
# ---------------------------------------------------------------------------

class LinuxProbeTests(TempDirTest):
    def linux_xml(self):
        return self.write("U_RHEL_9_STIG-xccdf.xml",
                          xccdf_xml("RHEL_9_STIG", "Red Hat Enterprise Linux 9 STIG", RTR_GROUPS))

    def convert(self, *extra):
        log = os.path.join(self.tmp, "linux.log")
        result = subprocess.run([sys.executable, PY_TOOL, "convert", self.linux_xml(), "--log-file",
                                 log, *extra], cwd=self.tmp, capture_output=True, timeout=120)
        return result, read_log_lines(log)

    def test_linux_routes_to_scm_with_a_warning(self):
        result, lines = self.convert()
        self.assertEqual(result.returncode, 0, result.stderr)
        text = "\n".join(lines)
        self.assertIn("OS family linux", text)
        self.assertIn("SCM probe: OS family linux; probe !scm.powershell Write-Host attestation "
                      "(Unverified on Linux nodes)", text)
        warn = [line for line in lines if " WARN  scm    " in line and "Linux STIG routed to SCM" in line]
        self.assertEqual(len(warn), 1)
        self.assertIn("Testing Linux STIGs in SCM", warn[0])
        written = os.path.join(self.tmp, "U_RHEL_9_STIG-xccdf.RHEL_9_STIG_v1.scm-policy.yaml")
        with open(written, encoding="utf-8") as fh:
            self.assertIn("      script: \"Write-Host 'V-2001 reviewed: False'\"", fh.read())

    def test_probe_template_replaces_the_source_block(self):
        template = self.write("probe.yaml", PROBE_TEMPLATE)
        result, lines = self.convert("--scm-probe-template", template, "--suffix", "_v2")
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(os.path.join(self.tmp, "U_RHEL_9_STIG-xccdf.RHEL_9_STIG_v2.scm-policy.yaml"),
                  encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("    expression: \"V-2001 reviewed: True\"\n    source: !scm.powershell\n"
                      "      description: \"attest V-2001\"\n"
                      "      script: 'Write-Host ''V-2001 reviewed: False'''\n", text)
        self.assertTrue(any("probe template" in line and "{id} used" in line for line in lines))

    def test_bad_templates_are_refused_before_anything_is_written(self):
        for text in TEMPLATE_CASES[5:]:
            with self.subTest(text=text[:40]):
                with self.assertRaises(ValueError):
                    tool.parse_probe_template(text)
        bad = self.write("bad.yaml", "!scm.powershell\nscript: Write-Host {id}\n")
        result, _lines = self.convert("--scm-probe-template", bad)
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"only allowed inside a quoted string", result.stderr)
        self.assertFalse([f for f in os.listdir(self.tmp) if f.endswith(".scm-policy.yaml")])

    def test_template_never_receives_raw_stig_text(self):
        template = tool.parse_probe_template(PROBE_TEMPLATE)
        bench = make_benchmark("Probe_STIG", [dict(make_rule(1), vuln_id=NASTY_VULN)])
        text = tool.xccdf_to_scm_yaml(bench, "_v1", "linux", template)
        probe = text.split("condition:")[1]
        self.assertIn("attest V-77_Remove-Item_C_x_", probe)
        for raw in ("$(", "`", "Remove-Item C"):
            self.assertNotIn(raw, probe)


# ---------------------------------------------------------------------------
# Slice 4: content fidelity (items 4, 7, 8, 17, 18, 19)
# ---------------------------------------------------------------------------

# Characters a YAML double-quoted scalar must not carry raw (item 18), built with chr()
# so this file stays readable: DEL, NEL (C1), LINE SEPARATOR and a byte order mark.
YAML_HOSTILE = ("DEL[" + chr(0x7F) + "] NEL[" + chr(0x85) + "] LS[" + chr(0x2028) + "] BOM["
                + chr(0xFEFF) + "]")
ASTRAL = chr(0x1F600)

# Paraphrases of the research examples (the published check texts are not in this
# repository): directed broadcast (V-216645, "must not"), SSH-only VTY lines,
# "If ip source-route is configured", and checks that are prose or placeholders.
HX_DIRECTED_BROADCAST = (
    "Review the router configuration and verify that ip directed-broadcast is not enabled "
    "on any interface.\n\ninterface GigabitEthernet0/1\n ip address 10.1.12.1 255.255.255.0\n"
    " ip directed-broadcast\n\nThe ip directed-broadcast command must not be configured on "
    "any interface.\n\nIf IP directed broadcast is enabled on any interface, this is a finding.")
HX_SSH_ONLY = ("Review the VTY line configuration:\nline vty 0 4\n transport input ssh\n"
               "If telnet is enabled (\"transport input telnet\" or \"transport input all\"), "
               "this is a finding.")
HX_SOURCE_ROUTE = "Review the router configuration.\nIf ip source-route is configured, this is a finding."
HX_PROSE = ("Review the router configuration to determine whether it is compliant.\n"
            "If the router is not configured as required, this is a finding.")
HX_PLACEHOLDER = ("Verify the SNMP host:\nsnmp-server host <ip-address> version 3 priv <user>\n"
                  "If it is missing, this is a finding.")
HX_ESCAPED_STAR = "Verify logging:\nlogging host 10.1.1.\\*\nIf it is missing, this is a finding."
HX_NO_FORM = "Verify the HTTP server is off:\nno ip http server\nIf it is not configured, this is a finding."
HX_NOT_DISABLED = ("Verify:\nip directed-broadcast\nIf IP directed broadcast is not disabled on all "
                   "interfaces, this is a finding.")
HX_CASES = [HX_DIRECTED_BROADCAST, HX_SSH_ONLY, HX_SOURCE_ROUTE, HX_PROSE, HX_PLACEHOLDER,
            HX_ESCAPED_STAR, HX_NO_FORM, HX_NOT_DISABLED]


def xml_text(value):
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def fidelity_xml(bid="Fidelity_STIG", release=2, version=1, oval_only=False, ns="1.1"):
    """An XCCDF benchmark exercising items 4, 18 and 19: a two-rule Group, a rule with no
    id, missing/unknown/info severities, a repeated rule id, legacy idents, every
    description pseudo-section, YAML-hostile characters and the research check texts."""
    def rule(rid, sev, title, check, fix="Configure it.", extra_desc="", idents=""):
        sev_attr = f' severity="{sev}"' if sev is not None else ""
        id_attr = f' id="{rid}"' if rid is not None else ""
        if oval_only:
            check_xml = (f'<check system="http://oval.mitre.org/XMLSchema/oval-definitions-5">'
                         f'<check-content-ref name="oval:fid:def:{rid}" href="oval.xml"/></check>')
        else:
            check_xml = f'<check system="C-1"><check-content>{xml_text(check)}</check-content></check>'
        desc = xml_text(f"<VulnDiscussion>Why {title}</VulnDiscussion>{extra_desc}")
        return (f'<Rule{id_attr}{sev_attr}><version>FID-{rid}</version><title>{xml_text(title)}</title>'
                f'<description>{desc}</description>{idents}'
                f'<ident system="http://cyber.mil/cci">CCI-002385</ident>'
                f'<fixtext fixref="F-1">{xml_text(fix)}</fixtext>{check_xml}</Rule>')
    sections = ("<FalsePositives>None known.</FalsePositives><FalseNegatives></FalseNegatives>"
                "<Mitigations>Filter at the edge.</Mitigations><PotentialImpacts>Some.</PotentialImpacts>"
                "<ThirdPartyTools>None.</ThirdPartyTools><MitigationControl>MC-1</MitigationControl>"
                "<Responsibility>Network Administrator</Responsibility><IAControls>ECSC-1</IAControls>"
                "<Documentable>false</Documentable>")
    legacy = ('<ident system="http://cyber.mil/legacy">V-78221</ident>'
              '<ident system="http://cyber.mil/legacy">SV-92927</ident>')
    groups = [
        ("V-3001", "SRG-NET-000362-RTR-000112",
         rule("SV-3001r1_rule", "high", "The router must not forward directed broadcasts.",
              HX_DIRECTED_BROADCAST, fix="Remove it:\nno ip directed-broadcast " + YAML_HOSTILE,
              extra_desc=sections, idents=legacy)
         + rule("SV-3001r2_rule", "info", "The router must use SSH only on VTY lines.", HX_SSH_ONLY)),
        ("V-3002", "SRG-NET-000001", rule(None, None, "A rule without an id.", HX_SOURCE_ROUTE)),
        ("V-3003", "SRG-NET-000002", rule("SV-3001r1_rule", "unknown", "A repeated rule id.", HX_PROSE)),
        ("V-3004", "SRG-NET-000003", rule("SV-3004r1_rule", "low", "Placeholder check.", HX_PLACEHOLDER)),
        ("V-3005", "SRG-NET-000004", rule("SV-3005r1_rule", "medium", "The no form.", HX_NO_FORM)),
    ]
    xmlns = ("http://checklists.nist.gov/xccdf/1.2" if ns == "1.2"
             else "http://checklists.nist.gov/xccdf/1.1")
    body = "".join(f'<Group id="{g}"><title>{t}</title>{r}</Group>' for g, t, r in groups)
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<Benchmark xmlns="{xmlns}" id="{bid}" xml:lang="en">'
            '<status date="2026-07-01">accepted</status>'
            f'<title>Fidelity Cisco IOS Router STIG</title>'
            f'<plain-text id="release-info">Release: {release} Benchmark Date: 01 Jul 2026</plain-text>'
            f'<version>{version}</version>{body}</Benchmark>\n')


def zip_bytes(members):
    """A zip in memory: members is [(name, bytes or str)]."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members:
            zf.writestr(name, data)
    return buf.getvalue()


def dedupe_zip(path):
    """Two releases of one benchmark, a SCAP-only benchmark, an XCCDF 1.1 OVAL-only
    copy, and zips nested one, two and three levels deep (the last one is skipped)."""
    deepest = zip_bytes([("deep-xccdf.xml", fidelity_xml("Too_Deep_STIG"))])
    level2 = zip_bytes([("u_level2-xccdf.xml", fidelity_xml("Level2_STIG")),
                        ("level3.zip", deepest)])
    level1 = zip_bytes([("u_level1-xccdf.xml", fidelity_xml("Level1_STIG")),
                        ("level2.zip", level2), ("Overview.pdf", b"%PDF-1.4")])
    members = [
        ("old/U_Fidelity_V1R2_Manual-xccdf.xml", fidelity_xml(release=2)),
        ("new/U_Fidelity_V1R3_Manual-xccdf.xml", fidelity_xml(release=3)),
        ("oval/U_Fidelity_V1R3_Oval-xccdf.xml", fidelity_xml(release=3, oval_only=True)),
        ("scap/U_OnlyScap_V2R1_Benchmark-xccdf.xml", fidelity_xml("Only_Scap_STIG", ns="1.2")),
        ("norel/U_NoRelease_V4R6_Manual-xccdf.xml",
         fidelity_xml("No_Release_STIG").replace("Release: 2 Benchmark", "Benchmark")),
        ("norel/U_NoRelease_V4R5_Manual-xccdf.xml",
         fidelity_xml("No_Release_STIG").replace("Release: 2 Benchmark", "Benchmark")),
        ("lib/level1.zip", level1),
        ("broken-xccdf.xml", "<Benchmark><unclosed>"),
        ("not-xccdf.xml", "<?xml version=\"1.0\"?><catalog/>"),
        ("STIG_unclass.xsl", "<xsl:stylesheet/>"),
    ]
    with open(path, "wb") as fh:
        fh.write(zip_bytes(members))
    return path


class ContentFidelityTests(TempDirTest):
    def setUp(self):
        super().setUp()
        self.log = os.path.join(self.tmp, "fidelity.log")
        tool.setup_logging(self.log, "debug")
        self.addCleanup(tool.close_logging)

    def lines(self):
        return read_log_lines(self.log)

    def fidelity(self, **kwargs):
        return tool.load_benchmarks(self.write("U_Fidelity_V1R2_Manual-xccdf.xml",
                                               fidelity_xml(**kwargs)))[0]

    # item 4 ---------------------------------------------------------------
    def test_heuristic_polarity_from_the_research_examples(self):
        expected = [
            ("ip directed-broadcast", False), ("transport input telnet", False),
            ("ip source-route", False), None, None, None, ("ip http server", False), None,
        ]
        for text, want in zip(HX_CASES, expected):
            with self.subTest(text=text[:50]):
                draft = tool.heuristic_draft(text)
                got = (draft["pattern"], draft["must_exist"]) if draft["pattern"] else None
                self.assertEqual(got, want, draft)
                if not want:
                    self.assertTrue(draft["reason"])
        positive = tool.heuristic_draft("Verify logging:\nlogging host 10.1.1.*\nIf missing, this is a finding.")
        self.assertEqual((positive["pattern"], positive["must_exist"]), ("logging host 10.1.1.*", True))
        self.assertIsNone(tool.heuristic_draft("Check:\ninterface Loopback0\nOtherwise a finding.")["pattern"])

    def test_heuristic_rules_carry_the_polarity_and_manual_mode_is_unchanged(self):
        rule = make_rule(1, check=HX_SOURCE_ROUTE)
        draft = tool.rule_object(rule, "G", "heuristic")
        self.assertEqual((draft["SimplePatternText"], draft["PatternMustExist"], draft["PatternType"]),
                         ("ip source-route", False, "Like"))
        self.assertIn("must not be present", draft["Comments"])
        self.assertIn("Unverified: whether NCM matches a pattern inside a longer line", draft["Comments"])
        wildcard = tool.rule_object(make_rule(2, check="Verify:\nlogging host 10.*\nIf missing, this is a finding."),
                                    "G", "heuristic")
        self.assertEqual((wildcard["SimplePatternText"], wildcard["PatternType"], wildcard["PatternMustExist"]),
                         ("logging host 10\\.\\*", "Regex", True))
        kept = tool.rule_object(make_rule(3, check=HX_PLACEHOLDER), "G", "heuristic")
        self.assertEqual(kept["SimplePatternText"], "STIG-MANUAL-REVIEW-V-3")
        self.assertIn("Heuristic mode kept the sentinel: no config line", kept["Comments"])
        for n, text in enumerate(HX_CASES):
            manual = tool.rule_object(make_rule(n, check=text), "G", "manual")
            self.assertEqual((manual["SimplePatternText"], manual["PatternMustExist"], manual["PatternType"]),
                             (f"STIG-MANUAL-REVIEW-V-{n}", True, "Like"))
            self.assertNotIn("Heuristic", manual["Comments"])

    def test_heuristic_decisions_are_logged(self):
        bench = make_benchmark("Hx_STIG", [make_rule(n, check=t) for n, t in enumerate(HX_CASES)])
        tool.build_reports([bench], mode="heuristic")
        text = "\n".join(self.lines())
        self.assertIn("V-2 heuristic: pattern 'ip source-route' must not exist (named in the sentence)", text)
        self.assertIn("V-3 heuristic: sentinel kept (", text)
        counts = [line for line in self.lines() if "heuristic drafted" in line]
        self.assertEqual(len(counts), 1)
        self.assertIn(" INFO  build  ", counts[0])
        self.assertIn("heuristic drafted 4 of 8 rule(s) (0 must exist, 4 must not exist); 4 kept the sentinel",
                      counts[0])

    # item 7 ---------------------------------------------------------------
    def test_check_and_fix_text_go_into_the_remediation_field_as_prose(self):
        # 2.1.0: the Remediation field carries the Fix Text under the heading a working
        # console-made STIG report uses, the CCIs last; it is prose and
        # ExecuteScriptAutomatically stays false. The Comments keep the identifiers,
        # the sentinel note, the description sections and the check text; the check
        # text's config examples are the rule's pattern in blocks mode.
        rule = tool.rule_object(make_rule(5, check="Review the config.",
                                          fix="Configure:\nno ip http server"), "G", "manual")
        self.assertEqual(rule["RemediateScript"],
                         "Fix Text:\nConfigure:\nno ip http server\n\nCCI: CCI-000005")
        self.assertEqual(rule["RemediateScriptType"], "CLI")
        self.assertFalse(rule["ExecuteScriptAutomatically"])
        self.assertNotIn("Fix:", rule["Comments"])
        self.assertIn("Check:\nReview the config.", rule["Comments"])
        neither = tool.rule_object(make_rule(6, fix=""), "G", "manual")
        self.assertEqual(neither["RemediateScript"], "")
        only_fix = tool.rule_object(make_rule(7, fix="Do it."), "G", "manual")
        self.assertEqual(only_fix["RemediateScript"], "Fix Text:\nDo it.\n\nCCI: CCI-000007")
        reports = tool.build_reports([make_benchmark("Fix_STIG", [make_rule(5), make_rule(6, fix="")])])
        out = tool.write_console_file(reports[0], self.tmp)
        with open(out, encoding="utf-8", newline="") as fh:
            text = fh.read()
        self.assertIn("<RemediateScript>Fix Text:\r\nConfigure it.\r\n\r\nCCI: CCI-000005</RemediateScript>",
                      text)
        self.assertIn("<RemediateScript />", text)   # the rule with neither
        self.assertIn("<RemediateScriptType>CLI</RemediateScriptType>", text)
        self.assertIn("Fix Text of 1 rule(s) placed in the rule's Remediation field",
                      "\n".join(self.lines()))

    # item 8 ---------------------------------------------------------------
    def test_scm_rules_stay_failed_without_a_translate_node(self):
        text = tool.xccdf_to_scm_yaml(self.fidelity())
        self.assertNotIn("!translate", text)
        self.assertIn("reports failed, with the STIG check and fix text attached", text)

    # item 17 --------------------------------------------------------------
    def test_release_key_and_dedupe_edition(self):
        self.assertEqual(tool.release_key(make_benchmark("A", [])), (3, 8))
        self.assertEqual(tool.release_key(dict(make_benchmark("A", []), version="", release="",
                                               source="U_X_V2R11_Manual-xccdf.xml")), (2, 11))
        self.assertEqual(tool.release_key(dict(make_benchmark("A", []), version="x", release="",
                                               source="none.xml")), (-1, -1))
        self.assertEqual(tool.release_text((-1, 4)), "V?R4")
        oval = make_benchmark("A", [make_rule(1, oval="oval:x:def:1")])
        self.assertEqual(tool.dedupe_edition(oval), "scap")
        self.assertEqual(tool.dedupe_edition(make_benchmark("A", [make_rule(1, check="x")])), "manual")
        self.assertEqual(tool.dedupe_edition(make_benchmark("A", [])), "manual")

    def test_dedupe_keeps_the_highest_release_and_reads_two_nesting_levels(self):
        benches = tool.load_benchmarks(dedupe_zip(os.path.join(self.tmp, "U_Dedupe.zip")))
        by_id = {b["benchmark_id"]: b for b in benches}
        self.assertEqual(sorted(by_id), ["Fidelity_STIG", "Level1_STIG", "Level2_STIG",
                                         "No_Release_STIG", "Only_Scap_STIG"])
        self.assertEqual(by_id["Fidelity_STIG"]["source"], "U_Fidelity_V1R3_Manual-xccdf.xml")
        self.assertEqual(by_id["No_Release_STIG"]["source"], "U_NoRelease_V4R6_Manual-xccdf.xml")
        warns = [line for line in self.lines() if " WARN  parse  " in line]
        text = "\n".join(warns)
        self.assertIn("dedupe Fidelity_STIG: kept V1R3 manual edition from U_Fidelity_V1R3_Manual-xccdf.xml, "
                      "dropped V1R2 manual edition from U_Fidelity_V1R2_Manual-xccdf.xml", text)
        self.assertIn("dropped V1R3 scap edition from U_Fidelity_V1R3_Oval-xccdf.xml", text)
        self.assertIn("dropped V1R5 manual edition", text)
        self.assertIn("only the SCAP edition of Only_Scap_STIG is present", text)
        self.assertIn("lib/level1.zip/level2.zip/level3.zip: a zip nested more than 2 levels deep", text)
        self.assertIn("skipped lib/level1.zip/Overview.pdf: not an .xml or .zip member", text)
        self.assertIn("skipped broken-xccdf.xml: not well-formed XML", text)
        self.assertIn("skipped not-xccdf.xml: no XCCDF Benchmark element found", text)
        self.assertNotIn("STIG_unclass.xsl", text)
        self.assertTrue(any("skipped STIG_unclass.xsl: the XCCDF stylesheet" in line and " INFO " in line
                            for line in self.lines()))
        self.assertTrue(any("nested zip lib/level1.zip/level2.zip (level 2)" in line for line in self.lines()))

    def test_newer_scap_release_beats_an_older_manual_one(self):
        path = os.path.join(self.tmp, "U_Mixed.zip")
        with open(path, "wb") as fh:
            fh.write(zip_bytes([("a-xccdf.xml", fidelity_xml(release=2)),
                                ("b-xccdf.xml", fidelity_xml(release=4, oval_only=True))]))
        kept = tool.load_benchmarks(path)
        self.assertEqual([b["source"] for b in kept], ["b-xccdf.xml"])
        self.assertNotIn("only the SCAP edition", "\n".join(self.lines()))

    def test_zip_size_limits_skip_or_refuse_with_a_logged_reason(self):
        path = os.path.join(self.tmp, "U_Big.zip")
        small = fidelity_xml("Small_STIG")
        with open(path, "wb") as fh:
            fh.write(zip_bytes([("a-xccdf.xml", small), ("b-xccdf.xml", small + " " * 4000)]))
        with mock.patch.object(tool, "ZIP_MEMBER_MAX", len(small.encode()) + 10):
            kept = tool.load_benchmarks(path)
        self.assertEqual([b["source"] for b in kept], ["a-xccdf.xml"])
        self.assertTrue(any("skipped b-xccdf.xml: refused:" in line and "member limit" in line
                            and " WARN " in line for line in self.lines()))
        with mock.patch.object(tool, "ZIP_TOTAL_MAX", len(small.encode()) + 10):
            with self.assertRaisesRegex(ValueError, "total limit"):
                tool.load_benchmarks(path)
        self.assertTrue(any("refused: reading b-xccdf.xml would take the input past" in line
                            for line in self.lines()))

    # item 18 --------------------------------------------------------------
    def test_yaml_scalars_escape_hostile_characters(self):
        quoted = tool._yq("a" + YAML_HOSTILE + chr(0xFFFE) + "\n\x01")
        self.assertEqual(quoted, '"aDEL[\\u007f] NEL[\\u0085] LS[\\u2028] BOM[\\ufeff]\\ufffe\\n\\u0001"')
        self.assertEqual(json.loads(quoted), "a" + YAML_HOSTILE + chr(0xFFFE) + "\n\x01")
        text = tool.xccdf_to_scm_yaml(self.fidelity())
        for ch in YAML_HOSTILE[4], YAML_HOSTILE[11], chr(0x2028), chr(0xFEFF):
            self.assertNotIn(ch, text)
        self.assertIn("\\u2028", text)

    def test_severity_defaults_and_rules_without_an_id(self):
        bench = self.fidelity()
        by_title = {r["title"]: r for r in bench["rules"]}
        self.assertEqual(by_title["The router must use SSH only on VTY lines."]["severity"], "medium")
        no_id = by_title["A rule without an id."]
        self.assertEqual(no_id["severity"], "medium")
        self.assertEqual(no_id["rule_id"], tool.no_id_rule_id("A rule without an id.", 3))
        self.assertRegex(no_id["rule_id"], r"^noid-[0-9a-f-]{36}$")
        self.assertEqual(self.fidelity()["rules"][2]["rule_id"], no_id["rule_id"], "deterministic")
        self.assertEqual(by_title["A repeated rule id."]["severity"], "medium")
        text = "\n".join(self.lines())
        self.assertIn("rule 3 in group V-3002 has no id; using the deterministic id", text)
        self.assertIn("3 rule(s) had a missing or unrecognized severity and were imported as medium: "
                      "SV-3001r2_rule ('info'), " + no_id["rule_id"] + " (missing), SV-3001r1_rule ('unknown')",
                      text)
        yaml_text = tool.xccdf_to_scm_yaml(bench)
        self.assertEqual(set(re.findall(r"^  severity: (\S+)$", yaml_text, re.MULTILINE)),
                         {"High", "Medium", "Low"})

    def test_console_file_gives_simple_mode_rules_the_placeholder_pattern(self):
        # 2.1.0: real console exports never carry an empty <MultiLineRulePatterns />;
        # a simple-mode rule gets one empty Regex pattern, in the console's member order.
        report = tool.build_reports([make_benchmark("Ph_STIG", [make_rule(1), make_rule(2)])])[0]
        with open(tool.write_console_file(report, self.tmp), encoding="utf-8", newline="") as fh:
            text = fh.read()
        self.assertNotIn("<MultiLineRulePatterns />", text)
        placeholder = ("<MultiLineRulePatterns>\r\n            <MultiLineRulePattern>\r\n"
                       "              <EndBracket />\r\n              <PatternType>Regex</PatternType>\r\n"
                       "              <Condition />\r\n              <Pattern />\r\n"
                       "              <Criteria>true</Criteria>\r\n              <BeginBracket />\r\n"
                       "            </MultiLineRulePattern>\r\n          </MultiLineRulePatterns>")
        self.assertEqual(text.count(placeholder), 2)
        # A rule with patterns of its own, or in advanced mode, is left alone.
        own = {"PatternType": "Like", "Pattern": "ip http server", "Criteria": True,
               "Condition": "", "BeginBracket": "", "EndBracket": ""}
        self.assertEqual(tool.console_rule_patterns({"MultiLineRulePatterns": [own]}), [own])
        self.assertEqual(tool.console_rule_patterns({"AdvancedMode": True}), [])
        self.assertEqual(tool.console_rule_patterns({"AdvancedMode": False}),
                         [tool.SIMPLE_MODE_PLACEHOLDER_PATTERN])
        # The API payloads keep the empty list the contract table documents.
        rule = report["AssignedPolicies"][0]["AssignedPolicyRules"][0]
        self.assertEqual(rule["MultiLineRulePatterns"], [])
        self.assertIn("<MultiLineRulePatterns />", tool.dc_rule_xml(rule, ns=""))

    def test_console_file_keeps_the_xsd_and_xsi_declarations(self):
        report = tool.build_reports([make_benchmark("Ns_STIG", [make_rule(1)])])[0]
        with open(tool.write_console_file(report, self.tmp), encoding="utf-8", newline="") as fh:
            text = fh.read()
        self.assertIn('<PolicyReport xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
                      'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">\r\n', text)
        self.assertNotIn("\r\r", text)
        self.assertEqual(text.count("\n"), text.count("\r\n"))

    def convert(self, source, *extra):
        result = subprocess.run([sys.executable, PY_TOOL, "convert", source, "--vendor", "Cisco",
                                 "--log-file", os.path.join(self.tmp, "cli.log"), *extra],
                                cwd=self.tmp, capture_output=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def test_convert_output_is_honoured_for_ncm(self):
        single = self.write("U_Fidelity_V1R2_Manual-xccdf.xml", fidelity_xml())
        target = os.path.join(self.tmp, "chosen.xml")
        self.convert(single, "-o", target)
        with open(target, encoding="utf-8") as fh:
            self.assertIn("<PolicyName>Fidelity Cisco IOS Router STIG V1 (Release: 2", fh.read())
        result = self.convert(self.router_zip(), "-o", os.path.join(self.tmp, "ignored.xml"))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "ignored.xml")))
        self.assertIn(b"is ignored: this source converts to 2 NCM reports", result.stdout)
        self.assertEqual(len([f for f in os.listdir(self.tmp) if f.endswith(".ncm-report.xml")]), 2)

    def test_offline_scm_policy_is_written_with_lf(self):
        xml = self.write("U_MS_Windows_Server_Fidelity-xccdf.xml", fidelity_xml("Windows_Server_Fid_STIG"))
        self.convert(xml)
        name = "U_MS_Windows_Server_Fidelity-xccdf.Windows_Server_Fid_STIG_v1.scm-policy.yaml"
        with open(os.path.join(self.tmp, name), "rb") as fh:
            raw = fh.read()
        self.assertNotIn(b"\r", raw)
        self.assertTrue(raw.startswith(b"!policy\n"))

    # item 19 --------------------------------------------------------------
    def test_every_rule_in_a_group_is_read_and_names_stay_unique(self):
        bench = self.fidelity()
        rules = bench["rules"]
        self.assertEqual(len(rules), 6)
        self.assertEqual([r["display_id"] for r in rules[:2]],
                         ["V-3001/SV-3001r1_rule", "V-3001/SV-3001r2_rule"])
        self.assertEqual(rules[3]["rule_id"], "SV-3001r1_rule-dup2")
        self.assertEqual(rules[3]["display_id"], "V-3003")
        report = tool.build_reports([bench], mode="heuristic")[0]
        built = report["AssignedPolicies"][0]["AssignedPolicyRules"]
        self.assertEqual(len({r["RuleId"] for r in built}), 6)
        self.assertEqual(len({r["RuleName"] for r in built}), 6)
        self.assertTrue(built[0]["RuleName"].startswith("V-3001/SV-3001r1_rule [high] "))
        yaml_text = tool.xccdf_to_scm_yaml(bench)
        ids = re.findall(r"^- displayId: (.+)$", yaml_text, re.MULTILINE)
        self.assertEqual(len(set(ids)), 6)
        self.assertEqual(len(set(re.findall(r"^  uniqueId: (\S+)$", yaml_text, re.MULTILINE))), 6)
        text = "\n".join(self.lines())
        self.assertIn("Fidelity_STIG: group V-3001 holds 2 rules; each becomes its own rule", text)
        self.assertIn("rule id SV-3001r1_rule appears more than once; this occurrence is imported as "
                      "SV-3001r1_rule-dup2", text)

    def test_legacy_ids_srg_id_and_every_section_are_kept(self):
        rule = self.fidelity()["rules"][0]
        self.assertEqual(rule["legacy_ids"], ["V-78221", "SV-92927"])
        self.assertEqual(rule["srg_id"], "SRG-NET-000362-RTR-000112")
        self.assertEqual([label for label, _ in rule["sections"]],
                         ["Discussion", "False positives", "Mitigations", "Potential impacts",
                          "Third-party tools", "Mitigation control", "Responsibility", "IA controls"])
        comments = tool.rule_object(rule, "G", "manual")["Comments"]
        self.assertTrue(comments.startswith("V-3001 / SV-3001r1_rule / STIG ID FID-SV-3001r1_rule / CCI-002385 "
                                            "/ SRG SRG-NET-000362-RTR-000112 / legacy V-78221, SV-92927\n\n"))
        for needle in ("Discussion:\nWhy The router", "False positives:\nNone known.",
                       "Mitigations:\nFilter at the edge.", "IA controls:\nECSC-1",
                       "Responsibility:\nNetwork Administrator"):
            self.assertIn(needle, comments)
        # The Fix Text lives in the Remediation field since 2.1.0, under its heading.
        self.assertIn("Fix Text:\nRemove it:", tool.rule_object(rule, "G", "manual")["RemediateScript"])
        self.assertNotIn("Fix:\nRemove it:", comments)
        description = tool.scm_rule_description(rule)
        self.assertTrue(description.startswith("Why The router must not forward directed broadcasts.\n\n"
                                               "False positives:\nNone known."))
        self.assertTrue(description.endswith("/ legacy V-78221, SV-92927"))


# ---------------------------------------------------------------------------
# 13. 2.4.0 quick fixes: the import hint, -o folder, the vendor-only scope advice,
#     the SCM node query, registry check counts and the GUI's Rule mode
# ---------------------------------------------------------------------------

LSP_CHECK = "Verify the setting in the Local Security Policy. If it is not set, this is a finding."
# One rule a registry check can be drafted from and one it cannot, as XCCDF groups and as
# parsed rules.
WIN_GROUPS = [("V-3001", "SV-3001r1_rule", "medium", reg_check(), "", "Set it."),
              ("V-3002", "SV-3002r1_rule", "medium", LSP_CHECK, "", "Set it.")]
WIN_TITLE = "Microsoft Windows Server 2022 Security Technical Implementation Guide"
WIN_OS = tool.SERVER_OSES["windows"]


def win_bench(bid="MS_Windows_Server_2022_STIG", title=WIN_TITLE):
    return make_benchmark(bid, [make_rule(3001, check=reg_check()), make_rule(3002, check=LSP_CHECK)],
                          title=title)


class _Var:
    """The get() surface of a tkinter variable, so App methods run without a window."""

    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value


def gui_stub(**values):
    """An App with no window: the summary pane and the detailed log become lists."""
    app = tool.App.__new__(tool.App)
    app.summary_lines, app.detail_lines = [], []
    app._summary_line = lambda msg, tag=None: app.summary_lines.append((msg, tag))
    app._log = app.detail_lines.append
    app._show_issue = lambda: None
    for name, value in values.items():
        setattr(app, name, _Var(value))
    return app


class QuickFixTests(TempDirTest):
    def chdir_tmp(self):
        cwd = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, cwd)

    def win_xml(self, name="U_MS_Windows_Server_2022_STIG-xccdf.xml"):
        return self.write(name, xccdf_xml("MS_Windows_Server_2022_STIG", WIN_TITLE, WIN_GROUPS))

    def win_zip(self):
        return self.write("U_MS_Windows_Server_2022_STIG.zip", zip_bytes([
            ("ms/ms-xccdf.xml", xccdf_xml("MS_Windows_Server_2022_MS_STIG", WIN_TITLE, WIN_GROUPS)),
            ("dc/dc-xccdf.xml", xccdf_xml("MS_Windows_Server_2022_DC_STIG", WIN_TITLE, WIN_GROUPS))]))

    # -- A1: the import hint repeats the options that change the import ------------

    def test_import_hint_lists_only_the_options_that_differ_from_their_defaults(self):
        self.assertEqual(tool.import_hint(import_args("U_X_STIG.zip")),
                         "disa_stig_tool.py import U_X_STIG.zip --host <server> --api-token")
        args = import_args("C:\\STIGs\\My STIG.zip", target="server", name="Lab Win",
                           suffix="_v2", scm_probe_template="probe.yaml", config_type="Running",
                           mode="heuristic", pattern_drafts="drafts.json", disabled=True,
                           output="out.yaml", write_pattern_drafts="new-drafts.json")
        self.assertEqual(tool.import_hint(args),
                         'disa_stig_tool.py import "C:\\STIGs\\My STIG.zip" --target server '
                         '--name "Lab Win" --suffix _v2 --scm-probe-template probe.yaml '
                         "--config-type Running --mode heuristic --pattern-drafts drafts.json "
                         "--disabled --host <server> --api-token")
        # The scope options, in their order, quoted when they hold a space or a character
        # a shell treats specially; nothing inside the quotes is escaped.
        args = import_args("r.zip", grouping="Lab STIGs", vendor="O'Brien",
                           machine_type="Cisco 19%", name='a"b')
        self.assertEqual(tool.import_hint(args),
                         'disa_stig_tool.py import r.zip --name "a"b" --grouping "Lab STIGs" '
                         "--vendor \"O'Brien\" --machine-type \"Cisco 19%\" "
                         "--host <server> --api-token")
        args = import_args("r.zip", node_where="(Vendor = 'Cisco')")
        self.assertIn("--node-where \"(Vendor = 'Cisco')\" --host", tool.import_hint(args))
        for value in ("a&b", "a|b", "a<b", "a>b", "a^b", "a;b", "a(b", "a)b", "a\tb"):
            self.assertEqual(tool._hint_value(value), f'"{value}"')
        self.assertEqual(tool._hint_value("plain_v1.yaml"), "plain_v1.yaml")

    def test_convert_prints_the_hint_and_the_registry_check_split(self):
        self.chdir_tmp()
        xml = self.win_xml()
        args = import_args(xml, output=None, mode="heuristic", suffix="_v2")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            tool.cmd_build(args)
        lines = out.getvalue().splitlines()
        written = [f for f in os.listdir(self.tmp) if f.endswith(tool.SCM_POLICY_SUFFIX)]
        self.assertEqual(len(written), 1)
        with open(written[0], encoding="utf-8") as fh:
            text = fh.read()
        # The printed count is the file's: one rule reads the registry, one attests.
        self.assertEqual(text.count("source: !scm.registry"), 1)
        self.assertEqual(text.count("reviewed: False"), 1)
        name = tool.scm_policy_name(tool.load_benchmarks(xml)[0], "_v2")
        self.assertIn(f"wrote {written[0]}: SCM policy \"{name}\" — 2 rules (1 registry checks, "
                      "1 manual-review attestations)", lines)
        at = lines.index(f"import with:  disa_stig_tool.py import {tool._hint_value(xml)} "
                         "--suffix _v2 --mode heuristic --host <server> --api-token")
        self.assertEqual(lines[at + 1],
                         "  or through the web console: Settings > SCM Settings > Policies > Import")
        # Without heuristic the line keeps the manual-review wording.
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            tool.cmd_build(import_args(xml, output=None))
        self.assertIn(f"SCM policy \"{tool.scm_policy_name(tool.load_benchmarks(xml)[0], '_v1')}\" — "
                      "2 manual-review rules", out.getvalue())

    def test_ncm_convert_prints_the_hint_with_the_scope(self):
        self.chdir_tmp()
        path = self.router_zip()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            tool.cmd_build(import_args(path, output=None, grouping="Lab STIGs", suffix="_v3",
                                       node_where="(Vendor = 'Cisco')"))
        lines = out.getvalue().splitlines()
        at = lines.index(f"import via the API with:  disa_stig_tool.py import {tool._hint_value(path)} "
                         "--grouping \"Lab STIGs\" --node-where \"(Vendor = 'Cisco')\" --suffix _v3 "
                         "--host <server> --api-token")
        self.assertEqual(lines[at + 1],
                         "  or through the web console: Compliance > Manage Policy Reports > Import")

    # -- A3: convert -o accepts an existing folder ------------------------------------

    def test_output_folder_takes_every_converted_file(self):
        self.chdir_tmp()
        scm_out, ncm_out, zip_out = (os.path.join(self.tmp, d) for d in ("scm", "ncm", "zip"))
        for folder in (scm_out, ncm_out, zip_out):
            os.mkdir(folder)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            tool.cmd_build(import_args(self.win_zip(), output=scm_out))
            tool.cmd_build(import_args(self.router_zip(), output=ncm_out))
            tool.cmd_build(import_args(self.write("Policies.zip", zip_bytes([
                ("a.yaml", POLICY_LF), ("b.yml", ScmRoutingTests.POLICY_2)])), output=zip_out))
        self.assertNotIn("is ignored", out.getvalue())
        self.assertEqual(len([f for f in os.listdir(scm_out) if f.endswith(tool.SCM_POLICY_SUFFIX)]), 2)
        self.assertEqual(len([f for f in os.listdir(ncm_out) if f.endswith(".ncm-report.xml")]), 2)
        self.assertEqual(sorted(os.listdir(zip_out)), ["a.yaml", "b.yml"])
        # Nothing landed in the working folder.
        self.assertFalse([f for f in os.listdir(self.tmp)
                          if f.endswith((tool.SCM_POLICY_SUFFIX, ".ncm-report.xml"))])
        # Several outputs and -o naming a file still warn that -o is ignored.
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            tool.cmd_build(import_args(self.router_zip(), output=os.path.join(self.tmp, "one.xml")))
        self.assertIn("is ignored", out.getvalue())

    def test_output_file_in_a_missing_folder_is_refused_before_anything_is_written(self):
        self.chdir_tmp()
        xml = self.win_xml()
        missing = os.path.join(self.tmp, "missing", "x.scm-policy.yaml")
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(ValueError, "^the folder of -o " + re.escape(missing)
                                        + " does not exist$"):
                tool.cmd_build(import_args(xml, output=missing))
        self.assertFalse([f for f in os.listdir(self.tmp) if f.endswith(tool.SCM_POLICY_SUFFIX)])
        self.assertEqual(tool.output_target(None), (None, None))
        self.assertEqual(tool.output_target(self.tmp), ("dir", self.tmp))
        one = os.path.join(self.tmp, "one.yaml")
        self.assertEqual(tool.output_target(one), ("file", one))
        result = subprocess.run([sys.executable, PY_TOOL, "convert", xml, "-o", missing,
                                 "--log-file", os.path.join(self.tmp, "o.log")],
                                cwd=self.tmp, capture_output=True, timeout=120)
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"error: the folder of -o ", result.stderr)
        self.assertNotIn(b"Permission denied", result.stderr)

    def test_output_ending_in_a_separator_must_be_an_existing_folder(self):
        self.chdir_tmp()
        xml = self.win_xml()
        policy_zip = self.write("One.zip", zip_bytes([("a.yaml", POLICY_LF)]))
        values = ["newdir/"] + (["newdir\\"] if os.name == "nt" else [])
        for value in values:
            for source in (xml, policy_zip):
                with self.subTest(value=value, source=os.path.basename(source)):
                    with contextlib.redirect_stdout(io.StringIO()):
                        with self.assertRaises(ValueError) as cm:
                            tool.cmd_build(import_args(source, output=value))
                    self.assertEqual(str(cm.exception), f"the folder -o {value} does not exist")
                    # Nothing was written, and no folder was made.
                    self.assertEqual(sorted(os.listdir(self.tmp)),
                                     ["One.zip", "U_MS_Windows_Server_2022_STIG-xccdf.xml"])
            with self.assertRaises(ValueError):
                tool.output_target(value)
        # An existing folder named with a trailing separator is still a folder.
        os.mkdir(os.path.join(self.tmp, "out"))
        self.assertEqual(tool.output_target("out" + os.sep), ("dir", "out" + os.sep))
        result = subprocess.run([sys.executable, PY_TOOL, "convert", xml, "-o", "newdir/",
                                 "--log-file", os.path.join(self.tmp, "o.log")],
                                cwd=self.tmp, capture_output=True, timeout=120)
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"error: the folder -o newdir/ does not exist", result.stderr)

    def test_output_file_takes_the_member_of_a_one_policy_zip(self):
        self.chdir_tmp()
        raw = POLICY_LF.encode("utf-8")
        policy_zip = self.write("One.zip", zip_bytes([("a.yaml", POLICY_LF)]))
        target = os.path.join(self.tmp, "mine.yaml")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            tool.cmd_build(import_args(policy_zip, output=target))
        with open(target, "rb") as fh:
            self.assertEqual(fh.read(), raw)          # bytes unchanged
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "a.yaml")))
        self.assertNotIn("is ignored", out.getvalue())
        self.assertIn(f"wrote {target}: SCM policy ", out.getvalue())
        # Several members: -o is ignored with the warning, and each keeps its own name.
        several = self.write("Two.zip", zip_bytes([("a.yaml", POLICY_LF),
                                                   ("b.yml", ScmRoutingTests.POLICY_2)]))
        other = os.path.join(self.tmp, "other.yaml")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            tool.cmd_build(import_args(several, output=other))
        self.assertIn(f"warning: -o {other} is ignored: this source converts to 2 SCM policies, "
                      "which are written under their own names", out.getvalue())
        self.assertFalse(os.path.exists(other))
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "a.yaml")))
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "b.yml")))

    # -- A4: the vendor-only scope advice reaches the console and the GUI ----------------

    CLASSIC_IOS = make_benchmark("Cisco_IOS_Router_NDM_STIG", [], title="Cisco IOS Router NDM")
    CLASSIC_SOURCE = "U_Cisco_IOS_Router_Y26M10_STIG.zip"

    def test_vendor_only_note_carries_the_advice(self):
        kind, scope, note = tool.resolve_route("auto", [self.CLASSIC_IOS], self.CLASSIC_SOURCE)
        self.assertEqual(note, "target: NCM — vendor Cisco, platform IOS detected, node scope "
                               "(Vendor = 'Cisco'): every Cisco node, routers and switches alike "
                               "(MachineType holds the hardware model, not the operating system, "
                               "on the server this was checked against). Pass --machine-type with "
                               "a hardware model your nodes report (for example 'Cisco 19%') or "
                               "--node-where to narrow it.")
        self.assertTrue(tool.scope_is_vendor_only(scope))
        xe = make_benchmark("Cisco_IOS_XE_Router_NDM_STIG", [], title="Cisco IOS XE Router NDM")
        _kind, xe_scope, xe_note = tool.resolve_route("auto", [xe], "U_Cisco_IOS-XE_Router.zip")
        self.assertNotIn("Pass --machine-type", xe_note)
        self.assertFalse(tool.scope_is_vendor_only(xe_scope))
        # The console sees it: convert prints the route note.
        self.chdir_tmp()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            tool.cmd_build(import_args(self.router_zip(), output=None))
        self.assertIn("routers and switches alike", out.getvalue())
        self.assertIn("Pass --machine-type with a hardware model", out.getvalue())

    def test_gui_shows_the_vendor_only_advice_in_the_summary(self):
        _kind, scope, note = tool.resolve_route("auto", [self.CLASSIC_IOS], self.CLASSIC_SOURCE)
        hint = ("In this window, type a narrower scope into the NCM node scope box, for example "
                "(Vendor = 'Cisco' AND MachineType LIKE 'Cisco 19%').")
        self.assertEqual(tool.gui_scope_notice(scope, note), [note, hint])
        app = gui_stub(target="Automatic", node_where="(auto — from the detected vendor)")
        self.assertEqual(app._resolve_ncm_scope([self.CLASSIC_IOS], self.CLASSIC_SOURCE), scope)
        self.assertEqual(app.summary_lines, [(f"[NCM] {self.CLASSIC_SOURCE}: {note}", "warn"),
                                             (f"[NCM] {self.CLASSIC_SOURCE}: {hint}", "warn")])
        self.assertEqual(app.detail_lines, [note])
        # A scope with a MachineType pattern, a vendor without a platform and an explicit
        # scope show nothing extra.
        xe = make_benchmark("Cisco_IOS_XE_Router_NDM_STIG", [], title="Cisco IOS XE Router NDM")
        app = gui_stub(target="Automatic", node_where="(auto — from the detected vendor)")
        app._resolve_ncm_scope([xe], "U_Cisco_IOS-XE_Router.zip")
        self.assertEqual(app.summary_lines, [])
        juniper = tool.resolve_route("auto", [make_benchmark("J", [], title="Juniper SRX SG NDM")],
                                     "U_Juniper_SRX.zip")
        self.assertEqual(tool.gui_scope_notice(juniper[1], juniper[2]), [])
        explicit = tool.resolve_ncm_scope([self.CLASSIC_IOS], self.CLASSIC_SOURCE, "(Vendor = 'Cisco')")
        self.assertEqual(tool.gui_scope_notice(explicit, "x"), [])

    def test_vendor_only_preflight_prints_the_machine_types(self):
        fake = FakeSwis()
        fake.nodes = [("Cisco", "Catalyst 37xx Stack"), ("Cisco", "Cisco 1941K9"),
                      ("Juniper", "Juniper SRX 340")]
        scope = tool.resolve_route("auto", [self.CLASSIC_IOS], self.CLASSIC_SOURCE)[1]
        lines, log = capture()
        self.assertEqual(tool.scope_preflight(fake, scope, log=log), 2)
        self.assertIn("Vendor 'Cisco' nodes by MachineType: Catalyst 37xx Stack (1); "
                      "Cisco 1941K9 (1)", lines)
        juniper = tool.resolve_route("auto", [make_benchmark("J", [], title="Juniper SRX SG NDM")],
                                     "U_Juniper_SRX.zip")[1]
        lines, log = capture()
        tool.scope_preflight(fake, juniper, log=log)
        self.assertIn("Vendor 'Juniper' nodes by MachineType: Juniper SRX 340 (1)", lines)
        # A MachineType pattern or an explicit scope keeps the sample in the log only.
        for scope in (tool.resolve_route("auto", [self.CLASSIC_IOS], self.CLASSIC_SOURCE,
                                         machine_type="Cisco 19%")[1],
                      tool.resolve_ncm_scope([], "x.zip", "(Vendor = 'Cisco')")):
            lines, log = capture()
            tool.scope_preflight(fake, scope, allow_empty=True, log=log)
            self.assertFalse([line for line in lines if "nodes by MachineType" in line], lines)

    # -- A5: the node query after an SCM import ------------------------------------------

    def test_scm_node_where(self):
        cases = {
            WIN_TITLE: "MachineType LIKE '%Windows%2022%' AND ObjectSubType = 'Agent'",
            "Microsoft Windows Server 2019 STIG": "MachineType LIKE '%Windows%2019%' AND ObjectSubType = 'Agent'",
            "Microsoft WINDOWS 2025 Server": "MachineType LIKE '%Windows%2025%' AND ObjectSubType = 'Agent'",
            "Microsoft Windows 11 Security Technical Implementation Guide":
                "MachineType LIKE '%Windows 11%' AND ObjectSubType = 'Agent'",
            "Microsoft Windows 10 STIG": "MachineType LIKE '%Windows 10%' AND ObjectSubType = 'Agent'",
            "Microsoft Windows Defender Antivirus STIG":
                "MachineType LIKE '%Windows%' AND ObjectSubType = 'Agent'",
            # "10" inside a longer number is not a version.
            "Windows 100 Lab": "MachineType LIKE '%Windows%' AND ObjectSubType = 'Agent'",
        }
        for title, expected in cases.items():
            self.assertEqual(tool.scm_node_where(make_benchmark("W", [], title=title), WIN_OS),
                             expected, title)
        # Other families keep the routing condition; the agent requirement was not checked.
        rhel = tool.SERVER_OSES["rhel"]
        self.assertEqual(tool.scm_node_where(make_benchmark("R", [], title="Red Hat 9"), rhel),
                         "MachineType LIKE '%Red Hat%'")
        self.assertEqual(tool.scm_node_where(make_benchmark("U", [], title="Windows 11"),
                                             tool.UNKNOWN_SERVER_OS), "MachineType LIKE '%'")
        # SERVER_OSES, which routes, is unchanged.
        self.assertEqual(WIN_OS, ("Windows", "MachineType LIKE '%Windows%'", "windows"))

    def test_scm_import_prints_the_split_the_node_query_and_the_evaluate_command(self):
        fake = FakeSwis()
        b = win_bench()
        name = tool.scm_policy_name(b, "_v1")
        lines, log = capture()
        tool.import_scm_benchmarks(fake, [b], WIN_OS, log=log, mode="heuristic")
        sent = fake.verbs("ImportPolicy")[0][2][0]
        n_checks = len(tool.scm_registry_checks(b, "windows", "heuristic"))
        self.assertEqual(n_checks, 1)
        self.assertEqual(sent.count("source: !scm.registry"), n_checks)
        split = "2 rules (1 registry checks, 1 manual-review attestations)"
        at = lines.index(f"imported SCM policy \"{name}\" (PolicyID 101) — {split}")
        self.assertEqual(lines[at + 1:at + 8], [
            f"SCM policy \"{name}\" (PolicyID 101) — {split} defined",
            "SCM totals: 1 policy(ies), 2 rule(s) (1 registry checks, 1 manual-review "
            "attestations) imported",
            "Assign to your Windows nodes under Settings → SCM Settings → Policies (or "
            "Orion.PolicyEngine.Policy.AssignToEntity). Find them with:",
            "  SELECT NodeID, Caption, MachineType, ObjectSubType FROM Orion.Nodes WHERE "
            "MachineType LIKE '%Windows%2022%' AND ObjectSubType = 'Agent'",
            "(agent nodes only: on the server this tool was checked against, SCM left nodes "
            "polled over WMI Unknown with the polling error \"Agent missing\")",
            "assign and evaluate with:  disa_stig_tool.py evaluate --policy-id 101 --node-id "
            "<NodeID> --host <server> --api-token",
            lines[at + 7]])
        self.assertTrue(lines[at + 7].startswith("SCM evaluates an assigned policy once a day"))
        self.assertIn("Orion.PolicyEngine.Rule.DisableReason", lines[at + 7])

    def test_scm_import_lists_each_distinct_query_once_and_every_policy(self):
        fake = FakeSwis()
        benches = [win_bench("MS_Windows_Server_2022_MS_STIG", "Microsoft Windows Server 2022 MS STIG"),
                   win_bench("MS_Windows_Server_2022_DC_STIG", "Microsoft Windows Server 2022 DC STIG"),
                   win_bench("MS_Windows_Server_2019_STIG", "Microsoft Windows Server 2019 STIG")]
        lines, log = capture()
        tool.import_scm_benchmarks(fake, benches, WIN_OS, log=log)
        queries = [line for line in lines if line.startswith("  SELECT NodeID")]
        self.assertEqual(queries, [
            "  SELECT NodeID, Caption, MachineType, ObjectSubType FROM Orion.Nodes WHERE "
            "MachineType LIKE '%Windows%2022%' AND ObjectSubType = 'Agent'",
            "  SELECT NodeID, Caption, MachineType, ObjectSubType FROM Orion.Nodes WHERE "
            "MachineType LIKE '%Windows%2019%' AND ObjectSubType = 'Agent'"])
        self.assertEqual([line.split("--policy-id ")[1].split()[0] for line in lines
                          if line.startswith("assign and evaluate with:")], ["101", "102", "103"])
        # Manual mode states the plain manual-review count, in every line and the totals.
        self.assertIn("SCM totals: 3 policy(ies), 6 manual-review rule(s) imported", lines)
        self.assertEqual(len([line for line in lines if line.endswith("— 2 manual-review rules")]), 3)
        # Linux keeps its routing condition and gets no agent note.
        fake = FakeSwis()
        lines, log = capture()
        tool.import_scm_benchmarks(fake, [make_benchmark("RHEL_9_STIG", [make_rule(1)],
                                                         title="Red Hat Enterprise Linux 9 STIG")],
                                   tool.SERVER_OSES["rhel"], log=log)
        self.assertIn("  SELECT NodeID, Caption, MachineType, ObjectSubType FROM Orion.Nodes WHERE "
                      "MachineType LIKE '%Red Hat%'", lines)
        self.assertNotIn(tool.SCM_AGENT_NOTE, lines)

    # -- A6: one decision for the registry checks, and the count split -------------------

    def test_registry_check_count_matches_the_generated_policy(self):
        bench = make_benchmark("Reg_STIG", [make_rule(40 + n, check=t) for n, t in enumerate(REG_CASES)])
        checks = tool.scm_registry_checks(bench, "windows", "heuristic")
        self.assertEqual(len(checks), sum(1 for _t, e in REG_EXPECTED if e))
        text = tool.xccdf_to_scm_yaml(bench, mode="heuristic")
        self.assertEqual(text.count("reviewed: False"), len(REG_CASES) - len(checks))
        for family, mode in (("windows", "manual"), ("windows", "blocks"), ("linux", "heuristic"),
                             ("unknown", "heuristic")):
            self.assertEqual(tool.scm_registry_checks(bench, family, mode), {}, (family, mode))
        self.assertEqual(tool.scm_rule_split(278, 69),
                         "278 rules (69 registry checks, 209 manual-review attestations)")
        self.assertEqual(tool.scm_rule_split(278, 0), "278 manual-review rules")

    def test_import_summary_states_the_split_only_for_converted_policies(self):
        self.assertEqual(tool.scm_import_summary([("A", 1, 10, 4), ("B", 2, 5, 0)]), [
            "SCM policy \"A\" (PolicyID 1) — 10 rules (4 registry checks, 6 manual-review "
            "attestations) defined",
            "SCM policy \"B\" (PolicyID 2) — 5 manual-review rules defined",
            "SCM totals: 2 policy(ies), 15 rule(s) (4 registry checks, 11 manual-review "
            "attestations) imported"])
        self.assertEqual(tool.scm_import_summary([("A", None, 3, 0)], "written")[-1],
                         "SCM totals: 1 policy(ies), 3 manual-review rule(s) written")
        # A ready-made policy keeps the plain count, and so does a total that includes it.
        self.assertEqual(tool.scm_import_summary([("P", 7, 12), ("A", 1, 10, 4)]), [
            "SCM policy \"P\" (PolicyID 7) — 12 rules defined",
            "SCM policy \"A\" (PolicyID 1) — 10 rules (4 registry checks, 6 manual-review "
            "attestations) defined",
            "SCM totals: 2 policy(ies), 22 rule(s) imported"])

    # -- A2: the GUI's Rule mode reaches SCM ------------------------------------------------

    def test_gui_rule_mode_entries(self):
        self.assertEqual(tool.RULE_MODE_CHOICES, (
            "manual - every rule flags for review (recommended)",
            "heuristic - NCM: draft patterns; Windows SCM: registry checks",
            "blocks - NCM: Advanced Config Search; SCM: as manual"))
        self.assertEqual([tool.gui_rule_mode(c) for c in tool.RULE_MODE_CHOICES],
                         ["manual", "heuristic", "blocks"])
        for label in ("", None, "bogus - x", "heuristic— no space"):
            self.assertEqual(tool.gui_rule_mode(label), "manual", label)
        # A label from an older build (em dash) still names its mode by the first word.
        self.assertEqual(tool.gui_rule_mode("heuristic — draft patterns"), "heuristic")

    def test_gui_scm_conversion_and_import_use_the_rule_mode(self):
        xml = self.win_xml()
        for choice, has_checks, count in (
                (0, False, "2 manual-review rules"),
                (1, True, "2 rules (1 registry checks, 1 manual-review attestations)")):
            app = gui_stub(mode=tool.RULE_MODE_CHOICES[choice], suffix="_v1")
            self.assertTrue(app._do_scm(None, xml, True, "[SCM]"))
            written = [f for f in os.listdir(self.tmp) if f.endswith(tool.SCM_POLICY_SUFFIX)]
            self.assertEqual(len(written), 1)
            with open(os.path.join(self.tmp, written[0]), encoding="utf-8") as fh:
                self.assertEqual("!scm.registry" in fh.read(), has_checks)
            self.assertTrue(any(msg.startswith(f"SUCCESS [SCM] wrote {written[0]} — ")
                                and msg.endswith(f", {count} defined") for msg, _t in app.summary_lines),
                            app.summary_lines)
        fake = FakeSwis()
        app = gui_stub(mode=tool.RULE_MODE_CHOICES[1], suffix="_v1")
        self.assertTrue(app._do_scm(fake, xml, False, "[SCM]"))
        self.assertIn("!scm.registry", fake.verbs("ImportPolicy")[0][2][0])
        name = tool.scm_policy_name(tool.load_benchmarks(xml)[0], "_v1")
        self.assertIn((f"SUCCESS [SCM] \"{name}\" (PolicyID 101) — 2 rules (1 registry checks, "
                       "1 manual-review attestations) defined", "success"), app.summary_lines)
        self.assertIn(("[SCM] SCM totals: 1 policy(ies), 2 rule(s) (1 registry checks, "
                       "1 manual-review attestations) imported", "success"), app.summary_lines)
        self.assertIn("assign and evaluate with:  disa_stig_tool.py evaluate --policy-id 101 "
                      "--node-id <NodeID> --host <server> --api-token", app.detail_lines)
        self.assertIn(tool.SCM_AGENT_NOTE, app.detail_lines)

    # -- A7 and B: help text -------------------------------------------------------------

    def test_help_texts(self):
        parser = tool.build_parser()
        sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        helps = {a.dest: a.help for a in sub._choices_actions}
        self.assertEqual(helps["import"], "import into NCM (policy report, policies and rules; "
                                          "starts caching) or SCM (a compliance policy) via SWIS")
        self.assertEqual(helps["evaluate"], "SCM: assign an imported policy to nodes, evaluate it "
                                            "now and report passed, failed and unknown rules per node")
        convert = {a.dest: a.help for a in sub.choices["convert"]._actions}
        self.assertEqual(convert["output"], "output file, for a source that converts to one NCM "
                                            "report or SCM policy, or an existing folder to write "
                                            "every converted file into")
        self.assertEqual(convert["mode"], (
            "manual (default): NCM rules carry a sentinel pattern and flag for review; SCM rules "
            "are manual-review attestations. heuristic: seed one draft pattern from the STIG check "
            "text; for a Windows SCM policy, a registry check where the check text states one "
            "exact HKLM REG_DWORD value and no \"not applicable\" condition. blocks: the check "
            "text's configuration example blocks become an Advanced Config Search (every block "
            "must be found, AND); an SCM policy is generated as in manual."))
        evaluate = {a.dest: a.help for a in sub.choices["evaluate"]._actions}
        self.assertEqual(evaluate["node_id"], "NodeID to assign and evaluate; repeat it for several "
                                              "(at most 100). Default: the nodes the policy is "
                                              "already assigned to, up to 100")
        args = parser.parse_args(["evaluate", "--host", "orion.example.com", "--api-token",
                                  "--policy-id", "12", "--node-id", "41", "--node-id", "42"])
        self.assertEqual((args.cmd, args.policy_id, args.node_id, args.wait, args.no_poll,
                          args.dry_run, args.csv), ("evaluate", 12, [41, 42], 600, False, False, None))

    def test_scm_test_refusal_points_at_evaluate(self):
        path = self.write("p.yaml", POLICY_LF)
        with self.assertRaises(SystemExit) as cm:
            tool.cmd_test(argparse.Namespace(path=path))
        self.assertEqual(cm.exception.code,
                         "error: rule testing is an NCM feature; for an SCM policy, import it and "
                         "run evaluate (assigns it to nodes, evaluates now and reports the results)")


# ---------------------------------------------------------------------------
# 14. 2.4.0 evaluate: assign an SCM policy, evaluate it now, report the results
# ---------------------------------------------------------------------------

REG_CONDITION = ("!equals\nexpected: 1\nsource: !scm.registry\n"
                 "  key: HKEY_LOCAL_MACHINE\\SOFTWARE\\Policies\\Test\\\n  name: TestValue\n")
# The attestation as the server stores it: re-serialized with single quotes.
SERVER_ATTESTATION = ("!matches\nexpression: 'V-3002 reviewed: True'\nsource: !scm.powershell\n"
                      "  script: Write-Host 'V-3002 reviewed: False'\n")
# A !matches condition that is not this tool's attestation.
OTHER_CONDITION = "!matches\nexpression: 'Enabled'\nsource: !scm.powershell\n  script: Get-Thing\n"
# The rule-kind table the PowerShell suite asserts with the same inputs: the attestation
# test comes first, so an attestation whose probe reads the registry (a
# --scm-probe-template with an !scm.registry source) is still an attestation.
_REGISTRY_ATTESTATION = ('!matches\nexpression: "V-1 reviewed: True"\nsource: !scm.registry\n'
                         'key: HKEY_LOCAL_MACHINE\\SOFTWARE\\X\nname: "V-1"\n')
RULE_KIND_CASES = [
    ('!matches\nexpression: "V-1 reviewed: True"\nsource: !scm.powershell.script\n...',
     "attestation"),
    ("  condition: !matches\n    expression: 'V-1 reviewed: True'\n    source: !scm.powershell\n"
     "      script: Write-Host 'V-1 reviewed: False'\n", "attestation"),
    (_REGISTRY_ATTESTATION, "attestation"),
    (_REGISTRY_ATTESTATION.replace('"', "'"), "attestation"),
    ("!equals\nexpected: 1\nsource: !scm.registry\nkey: ...\nname: ...\n", "registry"),
    ("!equals\nexpression: 'V-1 reviewed: True'\n", "other"),
    ("!contains\nvalue: 'x reviewed: True'\n", "other"),
    ("!matches {expression: 'V-1 reviewed: True', source: x}", "other"),
    ("!matches\nexpression: 'V-1 reviewed: True' # note\n", "other"),
    ("", "other"),
    (None, "other"),
]
EVALUATED = "2026-12-07T04:13:59.1000000"
NOTE_FAILED = ("note: manual-review attestations fail until an engineer reviews each rule and "
               "disables or replaces it; see README \"Why un-reviewed SCM rules show Failed\"")


def eval_row(rule_id, status, condition, enabled=True, last=EVALUATED):
    return {"StatusName": status, "DetailsUrl": f"https://orion.example.com/details/{rule_id}",
            "LastUpdate": last, "RuleID": rule_id, "DisplayId": f"V-{rule_id}",
            "Name": f"Rule {rule_id}", "Enabled": enabled, "ConditionYAML": condition}


def eval_server():
    """Two policies; policy 12 assigned to node 41, which has one rule of each kind, one
    of them disabled. Node 41's evaluation finishes on the second check: the first
    returns the baseline instant in the other format the server uses."""
    fake = FakeSwis()
    fake.scm += [{"PolicyID": 12, "Name": "Windows Server 2022 STIG_v1", "UniqueId": "u12", "Rules": 3},
                 {"PolicyID": 13, "Name": "Windows Server 2022 STIG_v2", "UniqueId": "u13", "Rules": 3}]
    fake.scm_nodes = {41: ("WEB01", "Windows 2022 Server", "Agent"),
                      42: ("WEB02", "Windows 2022 Server", "WMI"),
                      43: ("APP03", "Windows 2025 Server", "Agent")}
    fake.scm_assigned = {12: ["41"]}
    fake.scm_rows[(12, "41")] = [eval_row(3, "Failed", SERVER_ATTESTATION),
                                 eval_row(1, "Passed", REG_CONDITION),
                                 eval_row(2, "Unknown", OTHER_CONDITION, enabled=False)]
    fake.scm_last[(12, "41")] = ["2026-12-07T04:10:59.2959679Z", "2026-12-07T04:10:59.2950000", EVALUATED]
    return fake


NODE_41_RESULT = [
    "node 41 WEB01: 1 passed, 1 failed, 1 unknown of 3 rule(s), evaluated 2026-12-07 04:13:59.100 "
    "(server time)",
    "  registry checks: 1 passed, 0 failed, 0 unknown",
    "  manual-review attestations: 0 passed, 1 failed, 0 unknown",
    "  other rules: 0 passed, 0 failed, 1 unknown"]


class FakeClock:
    """time.monotonic and time.sleep for the wait loop: sleeping moves the clock."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def evaluate_args(**overrides):
    values = dict(host="orion.example.com", port=17774, user=None, api_token=True, policy_id=None,
                  policy_name=None, node_id=None, no_poll=False, wait=600, dry_run=False, csv=None)
    values.update(overrides)
    return argparse.Namespace(**values)


class EvaluateTests(TempDirTest):
    def queries(self, fake, swql):
        return [c for c in fake.calls if c[0] == "query" and c[1] == swql]

    def test_default_targets_wait_for_a_later_timestamp(self):
        fake = eval_server()
        clock = FakeClock()
        lines, log = capture()
        result = tool.evaluate_scm_policy(fake, policy_id=12, log=log, sleep=clock.sleep,
                                          clock=clock, interval=30)
        self.assertEqual(lines, [
            "evaluating SCM policy \"Windows Server 2022 STIG_v1\" (PolicyID 12) on 1 node(s)",
            "  node 41 WEB01 (Windows 2022 Server, Agent): already assigned",
            "started the evaluation on node 41 WEB01",
            "waiting up to 600 s for the evaluation (checked every 30 s)",
            "  0/1 node(s) evaluated (30 s)",
            "  1/1 node(s) evaluated (60 s)",
            *NODE_41_RESULT,
            "SCM policy \"Windows Server 2022 STIG_v1\": 1 node(s); 1 passed, 1 failed, 1 unknown; "
            "1 rule(s) disabled in the policy",
            NOTE_FAILED])
        self.assertEqual(clock.sleeps, [30, 30])
        # Already assigned: no AssignToEntity, one PollNowAndEvaluate with the node's Uri.
        self.assertEqual([c[1:] for c in fake.verbs()],
                         [("PollNowAndEvaluate", (12, fake.node_uri(41)))])
        node = result["nodes"][0]
        self.assertEqual((node["baseline"], node["finished"]),
                         ("2026-12-07T04:10:59.295", "2026-12-07T04:13:59.100"))
        self.assertEqual(result["unfinished"], [])
        self.assertEqual(self.queries(fake, tool.EVAL_LAST_UPDATE)[0][2], {"p": 12, "n": "41"})

    def test_unassigned_node_is_assigned_then_polled_with_a_warning(self):
        fake = eval_server()
        fake.scm_rows[(12, "42")] = [eval_row(1, None, REG_CONDITION, last=None),
                                     eval_row(2, "Unknown", SERVER_ATTESTATION, last=None)]
        fake.scm_errors[(12, "42")] = [{"ErrorTypeTitle": "Evaluation failed", "N": 2}]
        fake.scm_polling[42] = [{"Type": 2, "Message": None}, {"Type": 7, "Message": "Probe timed out"}]
        # A new assignment has no rule rows yet (no row, then a null MAX), then a time.
        fake.scm_last[(12, "42")] = [FakeSwis.NO_ROW, None, "2026-12-07T04:12:00Z"]
        clock = FakeClock()
        lines, log = capture()
        result = tool.evaluate_scm_policy(fake, policy_id=12, node_ids=[42, 41], log=log,
                                          sleep=clock.sleep, clock=clock, interval=30)
        self.assertEqual(lines, [
            "warning: node 42 WEB02 is polled over WMI, not by an agent; on the server this tool "
            "was checked against, SCM left such nodes Unknown with the polling error \"Agent missing\"",
            "evaluating SCM policy \"Windows Server 2022 STIG_v1\" (PolicyID 12) on 2 node(s)",
            "  node 42 WEB02 (Windows 2022 Server, WMI): will be assigned",
            "  node 41 WEB01 (Windows 2022 Server, Agent): already assigned",
            "assigned PolicyID 12 to node 42 WEB02",
            "started the evaluation on node 42 WEB02",
            "started the evaluation on node 41 WEB01",
            "waiting up to 600 s for the evaluation (checked every 30 s)",
            "  0/2 node(s) evaluated (30 s)",
            "  2/2 node(s) evaluated (60 s)",
            "node 42 WEB02: 0 passed, 0 failed, 2 unknown of 2 rule(s), evaluated never (server time)",
            "  registry checks: 0 passed, 0 failed, 1 unknown",
            "  manual-review attestations: 0 passed, 0 failed, 1 unknown",
            "  rule evaluation errors: 2 (Evaluation failed x2)",
            "  SCM polling error on this node: type 2 (agent missing)",
            "  SCM polling error on this node: type 7: Probe timed out",
            *NODE_41_RESULT,
            "SCM policy \"Windows Server 2022 STIG_v1\": 2 node(s); 1 passed, 1 failed, 3 unknown; "
            "1 rule(s) disabled in the policy",
            NOTE_FAILED])
        self.assertEqual([c[1:] for c in fake.verbs()], [
            ("AssignToEntity", (12, fake.node_uri(42), None)),
            ("PollNowAndEvaluate", (12, fake.node_uri(42))),
            ("PollNowAndEvaluate", (12, fake.node_uri(41)))])
        self.assertEqual(fake.scm_assigned[12], ["41", "42"])
        self.assertEqual([n["finished"] for n in result["nodes"]],
                         ["2026-12-07T04:12:00.000", "2026-12-07T04:13:59.100"])

    def test_wait_zero_starts_the_evaluation_and_reads_at_once(self):
        fake = eval_server()
        lines, log = capture()
        result = tool.evaluate_scm_policy(fake, policy_id=12, wait=0, log=log,
                                          sleep=lambda s: self.fail("slept"))
        self.assertIn("not waiting (--wait 0): the results below are from the previous "
                      "evaluation, if any", lines)
        self.assertEqual(len(self.queries(fake, tool.EVAL_LAST_UPDATE)), 1)   # the baseline only
        self.assertEqual(result["unfinished"], [])

    def test_dry_run_and_no_poll_change_nothing(self):
        fake = eval_server()
        lines, log = capture()
        result = tool.evaluate_scm_policy(fake, policy_id=12, node_ids=[43], dry_run=True, log=log)
        self.assertEqual(lines, [
            "evaluating SCM policy \"Windows Server 2022 STIG_v1\" (PolicyID 12) on 1 node(s)",
            "  node 43 APP03 (Windows 2025 Server, Agent): will be assigned",
            "dry run: nothing was assigned or evaluated"])
        self.assertEqual(result["results"], [])
        self.assertEqual(fake.verbs(), [])
        self.assertEqual(self.queries(fake, tool.EVAL_RULES), [])

        fake = eval_server()
        lines, log = capture()
        result = tool.evaluate_scm_policy(fake, policy_id=12, node_ids=[41, 43], no_poll=True, log=log)
        self.assertEqual(lines, [
            "node 43 APP03: not assigned to this policy; nothing to read",
            "reading the current results of SCM policy \"Windows Server 2022 STIG_v1\" (PolicyID 12) "
            "on 1 node(s)",
            "  node 41 WEB01 (Windows 2022 Server, Agent)",
            *NODE_41_RESULT,
            "SCM policy \"Windows Server 2022 STIG_v1\": 1 node(s); 1 passed, 1 failed, 1 unknown; "
            "1 rule(s) disabled in the policy",
            NOTE_FAILED])
        self.assertEqual(fake.verbs(), [])
        self.assertEqual(self.queries(fake, tool.EVAL_LAST_UPDATE), [])
        csv_path = os.path.join(self.tmp, "none.csv")
        with self.assertRaises(tool.SwisError) as cm:
            tool.evaluate_scm_policy(fake, policy_id=12, node_ids=[43], no_poll=True, log=log,
                                     csv_path=csv_path)
        self.assertEqual(str(cm.exception), "none of the target nodes is assigned to PolicyID 12; "
                                            "nothing to read (without --no-poll, evaluate assigns them)")
        self.assertFalse(os.path.exists(csv_path))

    def test_policy_by_id_and_by_name(self):
        fake = eval_server()
        self.assertEqual(tool.resolve_scm_policy(fake, policy_id=12)["name"], "Windows Server 2022 STIG_v1")
        self.assertEqual(tool.resolve_scm_policy(fake, policy_name="Windows Server 2022 STIG_v2")["id"], 13)
        cases = [
            (dict(policy_id=99), "no SCM policy with PolicyID 99"),
            (dict(policy_name="Windows Server 2022 STIG"),
             "no SCM policy named \"Windows Server 2022 STIG\"; policies whose names start with it: "
             "\"Windows Server 2022 STIG_v1\" (PolicyID 12), \"Windows Server 2022 STIG_v2\" (PolicyID 13)"),
            (dict(policy_name="Red Hat"), "no SCM policy named \"Red Hat\""),
        ]
        for kwargs, message in cases:
            with self.assertRaises(tool.SwisError) as cm:
                tool.resolve_scm_policy(fake, **kwargs)
            self.assertEqual(str(cm.exception), message)
        self.assertEqual(self.queries(fake, tool.EVAL_POLICY_LIKE)[0][2], {"p": "Windows Server 2022 STIG%"})
        fake.scm += [{"PolicyID": 20, "Name": "Dup", "UniqueId": "d1", "Rules": 1},
                     {"PolicyID": 21, "Name": "Dup", "UniqueId": "d2", "Rules": 1}]
        with self.assertRaises(tool.SwisError) as cm:
            tool.resolve_scm_policy(fake, policy_name="Dup")
        self.assertEqual(str(cm.exception), "2 SCM policies are named \"Dup\" (PolicyID 20, 21); "
                                            "pass --policy-id")

    def test_refusals_before_anything_is_written(self):
        fake = eval_server()
        with self.assertRaises(tool.SwisError) as cm:
            tool.evaluate_scm_policy(fake, policy_id=13, log=None)
        self.assertEqual(str(cm.exception),
                         "PolicyID 13 is assigned to no node; pass --node-id <NodeID> (find agent "
                         "nodes with: SELECT NodeID, Caption, MachineType, ObjectSubType FROM "
                         "Orion.Nodes WHERE ObjectSubType = 'Agent')")
        # An unknown NodeID after one that would be assigned: nothing is assigned.
        with self.assertRaises(tool.SwisError) as cm:
            tool.evaluate_scm_policy(fake, policy_id=12, node_ids=[42, 99], log=None)
        self.assertEqual(str(cm.exception), "no node with NodeID 99")
        self.assertEqual(fake.verbs(), [])

    def test_timeout_prints_the_results_then_exits_with_an_error(self):
        fake = eval_server()
        fake.scm_last[(12, "41")] = ["2026-12-07T04:10:59.2959679Z"]     # never advances
        clock = FakeClock()
        out = io.StringIO()
        with mock.patch.object(tool, "connect", return_value=fake), contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit) as cm:
                tool.cmd_evaluate(evaluate_args(policy_id=12, wait=45), sleep=clock.sleep,
                                  clock=clock, interval=30)
        self.assertEqual(cm.exception.code,
                         "error: the evaluation did not finish on 1 node(s) within 45 s (41); their "
                         "results above are from the previous evaluation, if any. Run evaluate "
                         "again later with --no-poll to read them.")
        self.assertEqual(clock.sleeps, [30, 15])     # never past the deadline
        printed = out.getvalue().splitlines()
        self.assertIn("  0/1 node(s) evaluated (30 s)", printed)
        self.assertIn("  0/1 node(s) evaluated (45 s)", printed)
        self.assertIn(NODE_41_RESULT[0], printed)

    def test_csv_from_the_command(self):
        fake = eval_server()
        fake.scm_nodes[41] = ("WEB01 Café", "Windows 2022 Server", "Agent")
        path = os.path.join(self.tmp, "results.csv")
        clock = FakeClock()
        out = io.StringIO()
        with mock.patch.object(tool, "connect", return_value=fake), contextlib.redirect_stdout(out):
            result = tool.cmd_evaluate(evaluate_args(policy_id=12, csv=path), sleep=clock.sleep,
                                       clock=clock, interval=30)
        self.assertIn(f"wrote {path}: 3 rule result(s)", out.getvalue().splitlines())
        with open(path, "rb") as fh:
            data = fh.read()
        self.assertEqual(data, tool.evaluation_csv(result["results"]).encode("utf-8"))
        self.assertFalse(data.startswith(b"\xef\xbb\xbf"))
        self.assertEqual(data.split(b"\r\n")[1:4], [
            b'"41","WEB01 Caf\xc3\xa9","1","V-1","Rule 1","registry","Passed","True",'
            b'"https://orion.example.com/details/1"',
            b'"41","WEB01 Caf\xc3\xa9","2","V-2","Rule 2","other","Unknown","False",'
            b'"https://orion.example.com/details/2"',
            b'"41","WEB01 Caf\xc3\xa9","3","V-3","Rule 3","attestation","Failed","True",'
            b'"https://orion.example.com/details/3"'])

    def test_csv_bytes_quoting_and_formula_guard(self):
        node_a, node_b = {"id": 41, "caption": 'WEB "01"'}, {"id": 43, "caption": "APP03"}
        rows_a = [dict(eval_row(10, "Failed", SERVER_ATTESTATION), Name='=HYPERLINK("x")'),
                  dict(eval_row(9, None, REG_CONDITION, enabled=False), DisplayId="-V-9", Name="+1",
                       DetailsUrl="@x")]
        rows_b = [dict(eval_row(1, "\tPassed", OTHER_CONDITION), Name="\rLead", DetailsUrl=None)]
        self.assertEqual(tool.evaluation_csv([(node_a, rows_a), (node_b, rows_b)]), (
            '"NodeID","Node","RuleID","DisplayId","Rule","Kind","Status","Enabled","DetailsUrl"\r\n'
            '"41","WEB ""01""","9","\'-V-9","\'+1","registry","","False","\'@x"\r\n'
            '"41","WEB ""01""","10","V-10","\'=HYPERLINK(""x"")","attestation","Failed","True",'
            '"https://orion.example.com/details/10"\r\n'
            '"43","APP03","1","V-1","\'\rLead","other","\'\tPassed","True",""\r\n'))
        self.assertEqual(tool.evaluation_csv([]),
                         '"NodeID","Node","RuleID","DisplayId","Rule","Kind","Status","Enabled",'
                         '"DetailsUrl"\r\n')

    def test_timestamp_normalization(self):
        cases = {
            "2026-12-07T04:10:59.2959679Z": "2026-12-07T04:10:59.295",
            "2026-12-07T04:10:59.2959679": "2026-12-07T04:10:59.295",
            "2026-12-07T04:10:59.2950000": "2026-12-07T04:10:59.295",
            "2026-12-07T04:10:59.2Z": "2026-12-07T04:10:59.200",
            "2026-12-07T04:10:59.Z": "2026-12-07T04:10:59.000",
            "2026-12-07T04:10:59Z": "2026-12-07T04:10:59.000",
            "2026-12-07T04:10:59": "2026-12-07T04:10:59.000",
            " 2026-12-07T04:10:59.1 ": "2026-12-07T04:10:59.100",
            "not a time": "not a time",
        }
        # The table the PowerShell suite asserts for ConvertTo-ScmTimestamp, input for
        # input: the canonical forms, then text of any other shape trimmed and unchanged
        # (a lowercase z is not the UTC marker the server writes).
        cases.update({
            "2026-12-07T04:10:59.": "2026-12-07T04:10:59.000",
            "  2026-12-07T04:10:59.1Z  ": "2026-12-07T04:10:59.100",
            "12345": "12345",
            "2026-12-07T04:10:59.2959679+00:00": "2026-12-07T04:10:59.2959679+00:00",
            "2026-12-07T04:10:59.2959679z": "2026-12-07T04:10:59.2959679z",
            "2026-12-07T04:10": "2026-12-07T04:10",
            "/Date(1796616659295)/": "/Date(1796616659295)/",
            "  not a time  ": "not a time",
        })
        for value, expected in cases.items():
            self.assertEqual(tool.normalize_swis_time(value), expected, value)
        for value in (None, "", "  ", "\t"):
            self.assertIsNone(tool.normalize_swis_time(value))
        self.assertLess(tool.normalize_swis_time("2026-12-07T04:10:59Z"),
                        tool.normalize_swis_time("2026-12-07T04:10:59.001"))

    def test_rule_kind_classification(self):
        rule = [make_rule(1)]
        generated = tool.xccdf_to_scm_yaml(make_benchmark("K_STIG", rule)).split("  condition: ", 1)[1]
        self.assertIn('expression: "V-1 reviewed: True"', generated)
        heuristic = tool.xccdf_to_scm_yaml(make_benchmark("K_STIG", [make_rule(1, check=reg_check())]),
                                           mode="heuristic").split("  condition: ", 1)[1]
        template = tool.xccdf_to_scm_yaml(make_benchmark("K_STIG", rule), "_v1", "linux",
                                          tool.parse_probe_template(PROBE_TEMPLATE))
        # A --scm-probe-template whose source is !scm.registry still makes attestations.
        registry_template = tool.xccdf_to_scm_yaml(
            make_benchmark("K_STIG", rule), "_v1", "windows",
            tool.parse_probe_template(TEMPLATE_CASES[1])).split("  condition: ", 1)[1]
        self.assertIn("source: !scm.registry", registry_template)
        cases = [(REG_CONDITION, "registry"), (heuristic, "registry"),
                 (SERVER_ATTESTATION, "attestation"), (SERVER_ATTESTATION.replace("\n", "\r\n"), "attestation"),
                 (generated, "attestation"), (template.split("  condition: ", 1)[1], "attestation"),
                 (registry_template, "attestation"),
                 (OTHER_CONDITION, "other"),
                 ("!matches\nexpression: 'V-1 reviewed: True or later'\n", "other"),
                 (None, "other")]
        for condition, kind in cases + RULE_KIND_CASES:
            self.assertEqual(tool.scm_rule_kind(condition), kind, condition)
        self.assertEqual(tool.scm_status_key(None), "unknown")
        self.assertEqual(tool.scm_status_key(" Passed "), "passed")

    def test_argument_validation(self):
        def options(**values):
            return argparse.Namespace(**dict(dict(policy_id=None, policy_name=None, node_id=None,
                                                  wait=600), **values))
        one_of = "give exactly one of --policy-id or --policy-name"
        cases = [
            (options(), one_of),
            (options(policy_id=1, policy_name="x"), one_of),
            (options(policy_id=0), "--policy-id must be above 0 (got 0)"),
            (options(policy_id=-3), "--policy-id must be above 0 (got -3)"),
            (options(policy_id=1, node_id=[41, 0]), "--node-id must be above 0 (got 0)"),
            (options(policy_id=1, node_id=list(range(1, 102))),
             "at most 100 --node-id values per run (got 101)"),
            (options(policy_id=1, wait=-1), "--wait must be from 0 to 7200 seconds (got -1)"),
            (options(policy_id=1, wait=7201), "--wait must be from 0 to 7200 seconds (got 7201)"),
        ]
        for args, message in cases:
            with self.subTest(message=message):
                with self.assertRaises(ValueError) as cm:
                    tool.evaluate_options(args)
                self.assertEqual(str(cm.exception), message)
        self.assertEqual(tool.evaluate_options(options(policy_id=12, node_id=[41, 42, 41], wait=0)),
                         (12, None, [41, 42], 0))
        # Duplicates are dropped before the cap is counted.
        self.assertEqual(tool.evaluate_options(options(policy_name="X", wait=7200,
                                                       node_id=list(range(1, 101)) + [1])),
                         (None, "X", list(range(1, 101)), 7200))
        # Checked before connecting: no token prompt, no server.
        result = subprocess.run([sys.executable, PY_TOOL, "evaluate", "--host", "orion.example.com",
                                 "--api-token", "--policy-id", "0", "--log-file",
                                 os.path.join(self.tmp, "e.log")], capture_output=True, timeout=120,
                                stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"error: --policy-id must be above 0 (got 0)", result.stderr)

    def test_reads_stay_inside_the_security_boundary(self):
        forbidden = ("ElementContents", "ElementMetadata", "PolledElements", "StatusDescription",
                     "ErrorMessage", "ErrorDescription", "*")
        queries = [value for name, value in vars(tool).items()
                   if name.startswith("EVAL_") and isinstance(value, str)]
        self.assertEqual(len(queries), 12)
        fake = eval_server()
        fake.scm_last[(12, "42")] = [FakeSwis.NO_ROW, "2026-12-07T04:12:00Z"]
        fake.scm_errors[(12, "42")] = [{"ErrorTypeTitle": "Evaluation failed", "N": 1}]
        fake.scm_polling[42] = [{"Type": 2, "Message": None}]
        clock = FakeClock()
        result = tool.evaluate_scm_policy(fake, policy_id=12, node_ids=[41, 42], log=None,
                                          sleep=clock.sleep, clock=clock, interval=30)
        self.assertEqual(result["unfinished"], [])
        with self.assertRaises(tool.SwisError):
            tool.resolve_scm_policy(fake, policy_name="Windows Server 2022 STI")
        # A full assignment list adds the one-node and count reads.
        fake.scm_assigned[12] = [str(n) for n in range(101, 251)] + ["41", "42"]
        fake.scm_nodes.update({n: (f"N{n}", "Windows 2022 Server", "Agent") for n in range(101, 201)})
        tool.evaluate_scm_policy(fake, policy_id=12, node_ids=[42], dry_run=True, log=None)
        tool.evaluate_scm_policy(fake, policy_id=12, dry_run=True, log=None)
        sent = [c[1] for c in fake.calls if c[0] == "query"]
        self.assertIn(tool.EVAL_ASSIGNED_ONE, sent)
        self.assertIn(tool.EVAL_ASSIGNED_COUNT, sent)
        for swql in queries + sent:
            for word in forbidden:
                self.assertNotIn(word, swql)
        self.assertTrue(set(sent) <= set(queries), set(sent) - set(queries))

    # -- review fixes (C1, C6, C7, C8) ---------------------------------------------------

    @staticmethod
    def many_assigned(count):
        """Policy 12 assigned to agent nodes 1..count, listed in NodeID order; the fake's
        TOP 100 list query returns only the first 100 of them, as the server does."""
        fake = eval_server()
        fake.scm_nodes.update({n: (f"N{n}", "Windows 2022 Server", "Agent")
                               for n in range(1, count + 2)})
        fake.scm_assigned = {12: [str(n) for n in range(1, count + 1)]}
        return fake

    TOO_MANY = ("warning: PolicyID 12 is assigned to {} nodes; evaluate works on at most 100 per "
                "run, so it takes the first 100 the server lists. Pass --node-id to choose them.")

    def test_node_outside_a_full_assignment_list_is_checked_on_its_own(self):
        fake = self.many_assigned(150)
        lines, log = capture()
        tool.evaluate_scm_policy(fake, policy_id=12, node_ids=[41, 150, 151], wait=0, log=log)
        # 150 is assigned beyond the first 100 rows; 151 exists and is not assigned.
        self.assertIn("  node 150 N150 (Windows 2022 Server, Agent): already assigned", lines)
        self.assertIn("  node 151 N151 (Windows 2022 Server, Agent): will be assigned", lines)
        self.assertEqual([c[1:] for c in fake.verbs()], [
            ("AssignToEntity", (12, fake.node_uri(151), None)),
            ("PollNowAndEvaluate", (12, fake.node_uri(41))),
            ("PollNowAndEvaluate", (12, fake.node_uri(150))),
            ("PollNowAndEvaluate", (12, fake.node_uri(151)))])
        # Only the nodes outside the list are read on their own; no count for --node-id.
        self.assertEqual([c[2] for c in self.queries(fake, tool.EVAL_ASSIGNED_ONE)],
                         [{"p": 12, "n": "150"}, {"p": 12, "n": "151"}])
        self.assertEqual(self.queries(fake, tool.EVAL_ASSIGNED_COUNT), [])
        self.assertFalse([line for line in lines if line.startswith("warning:")])
        # --no-poll reads node 150 instead of skipping it as unassigned.
        fake = self.many_assigned(150)
        lines, log = capture()
        result = tool.evaluate_scm_policy(fake, policy_id=12, node_ids=[150], no_poll=True, log=log)
        self.assertEqual([n["id"] for n in result["nodes"]], [150])
        self.assertEqual(lines[:2], [
            "reading the current results of SCM policy \"Windows Server 2022 STIG_v1\" (PolicyID 12) "
            "on 1 node(s)",
            "  node 150 N150 (Windows 2022 Server, Agent)"])
        self.assertNotIn("not assigned to this policy", "\n".join(lines))
        self.assertEqual(fake.verbs(), [])
        # A list that is not full is complete: an unassigned node costs no extra read.
        fake = eval_server()
        tool.evaluate_scm_policy(fake, policy_id=12, node_ids=[43], dry_run=True, log=None)
        self.assertEqual(self.queries(fake, tool.EVAL_ASSIGNED_ONE), [])

    def test_default_targets_beyond_the_first_100_warn_with_the_count(self):
        fake = self.many_assigned(150)
        lines, log = capture()
        with mock.patch.object(tool, "log_event", wraps=tool.log_event) as log_event:
            result = tool.evaluate_scm_policy(fake, policy_id=12, dry_run=True, log=log)
        self.assertEqual(lines[:2], [
            self.TOO_MANY.format(150),
            "evaluating SCM policy \"Windows Server 2022 STIG_v1\" (PolicyID 12) on 100 node(s)"])
        self.assertIn(mock.call("scm", self.TOO_MANY.format(150), "warn"), log_event.call_args_list)
        self.assertEqual([n["id"] for n in result["nodes"]], list(range(1, 101)))
        # The count is read once, after the assignments and before the first node lookup.
        sent = [c[1] for c in fake.calls if c[0] == "query"]
        self.assertEqual(sent.count(tool.EVAL_ASSIGNED_COUNT), 1)
        self.assertEqual(sent.index(tool.EVAL_ASSIGNED_COUNT), sent.index(tool.EVAL_ASSIGNED) + 1)
        self.assertLess(sent.index(tool.EVAL_ASSIGNED_COUNT), sent.index(tool.EVAL_NODE))
        self.assertEqual(self.queries(fake, tool.EVAL_ASSIGNED_ONE), [])
        # No count back (no row, or a null count) still warns.
        for missing in (FakeSwis.NO_ROW, None):
            fake = self.many_assigned(150)
            fake.scm_count[12] = missing
            lines, log = capture()
            tool.evaluate_scm_policy(fake, policy_id=12, dry_run=True, log=log)
            self.assertEqual(lines[0], self.TOO_MANY.format("more than 100"))
        # Exactly 100: the list is full, so the count is read, and it says nothing is left
        # out. Fewer than 100: the list is complete and nothing is counted.
        for count, counted in ((100, 1), (99, 0)):
            fake = self.many_assigned(count)
            lines, log = capture()
            result = tool.evaluate_scm_policy(fake, policy_id=12, dry_run=True, log=log)
            self.assertFalse([line for line in lines if line.startswith("warning:")], count)
            self.assertEqual(len(self.queries(fake, tool.EVAL_ASSIGNED_COUNT)), counted, count)
            self.assertEqual(len(result["nodes"]), count)

    def test_missing_node_fields_render_the_same_way(self):
        fake = eval_server()
        fake.scm_nodes[44] = (None, None, None)
        fake.scm_rows[(12, "44")] = [eval_row(1, "Passed", REG_CONDITION)]
        fake.scm_polling[44] = [{"Type": None, "Message": None}]
        path = os.path.join(self.tmp, "none.csv")
        lines, log = capture()
        result = tool.evaluate_scm_policy(fake, policy_id=12, node_ids=[44], wait=0, csv_path=path,
                                          log=log)
        self.assertEqual(lines, [
            "warning: node 44 (no caption) is polled over (none), not by an agent; on the server "
            "this tool was checked against, SCM left such nodes Unknown with the polling error "
            "\"Agent missing\"",
            "evaluating SCM policy \"Windows Server 2022 STIG_v1\" (PolicyID 12) on 1 node(s)",
            "  node 44 (no caption) ((none), (none)): will be assigned",
            "assigned PolicyID 12 to node 44 (no caption)",
            "started the evaluation on node 44 (no caption)",
            "not waiting (--wait 0): the results below are from the previous evaluation, if any",
            "node 44 (no caption): 1 passed, 0 failed, 0 unknown of 1 rule(s), evaluated "
            "2026-12-07 04:13:59.100 (server time)",
            "  registry checks: 1 passed, 0 failed, 0 unknown",
            "  SCM polling error on this node: type (none)",
            "SCM policy \"Windows Server 2022 STIG_v1\": 1 node(s); 1 passed, 0 failed, 0 unknown",
            f"wrote {path}: 1 rule result(s)"])
        with open(path, "rb") as fh:
            self.assertEqual(fh.read().split(b"\r\n")[1],
                             b'"44","(no caption)","1","V-1","Rule 1","registry","Passed","True",'
                             b'"https://orion.example.com/details/1"')
        # The raw values are kept for the logic.
        node = result["nodes"][0]
        self.assertEqual((node["machine_type"], node["subtype"]), (None, None))
        # Empty text reads the same as null.
        fake.scm_nodes[45] = ("", "", "")
        node = tool.scm_eval_node(fake, 45, {})
        self.assertEqual((node["caption"], node["machine_type"], node["subtype"]),
                         ("(no caption)", "", ""))
        lines, _statuses, _kinds = tool.scm_result_lines(node, [],
                                                         polling=[{"Type": "", "Message": ""}])
        self.assertEqual(lines[-1], "  SCM polling error on this node: type (none)")
        lines, log = capture()
        tool.evaluate_scm_policy(fake, policy_id=12, node_ids=[45], dry_run=True, log=log)
        self.assertTrue(lines[0].startswith("warning: node 45 (no caption) is polled over (none), "
                                            "not by an agent"), lines[0])
        self.assertEqual(lines[2], "  node 45 (no caption) ((none), (none)): will be assigned")

    def test_other_statuses_keep_the_server_name(self):
        node = {"id": 41, "caption": "WEB01"}
        statuses = {1: "Failed", 2: "NotApplicable", 3: "ERROR", 4: "error", 5: "Passed"}
        # Out of RuleID order on purpose: the name shown is the first in RuleID order.
        rows = [eval_row(i, statuses[i], REG_CONDITION) for i in (4, 1, 5, 3, 2)]
        lines, counts, _kinds = tool.scm_result_lines(node, rows)
        self.assertEqual(lines[0], "node 41 WEB01: 1 passed, 1 failed, 0 unknown, 2 ERROR, "
                                   "1 NotApplicable of 5 rule(s), evaluated 2026-12-07 04:13:59.100 "
                                   "(server time)")
        self.assertEqual((counts["passed"], counts["failed"], counts["unknown"]), (1, 1, 0))
        # Passed, failed and unknown match in any case after trimming; no status is unknown.
        rows = [eval_row(1, "PASSED", REG_CONDITION), eval_row(2, " failed ", REG_CONDITION),
                eval_row(3, "UNKNOWN", REG_CONDITION), eval_row(4, "", REG_CONDITION),
                eval_row(5, " NotApplicable ", REG_CONDITION), eval_row(6, None, REG_CONDITION)]
        lines, _counts, kinds = tool.scm_result_lines(node, rows)
        self.assertTrue(lines[0].startswith("node 41 WEB01: 1 passed, 1 failed, 3 unknown, "
                                            "1 NotApplicable of 6 rule(s), "), lines[0])
        self.assertEqual(kinds["registry"], {"rules": 6, "passed": 1, "failed": 1, "unknown": 3})
        # The CSV keeps the raw StatusName.
        csv_rows = tool.evaluation_csv([(node, [eval_row(4, "error", REG_CONDITION),
                                                eval_row(3, "ERROR", REG_CONDITION)])]).split("\r\n")
        self.assertEqual([row.split(",")[6] for row in csv_rows[1:3]], ['"ERROR"', '"error"'])

    def test_elapsed_seconds_are_truncated(self):
        clock = FakeClock()

        def slow_sleep(seconds):
            clock.sleep(seconds)
            clock.now += 0.6        # the reads after each sleep take time too

        fake = eval_server()
        lines, log = capture()
        tool.evaluate_scm_policy(fake, policy_id=12, log=log, sleep=slow_sleep, clock=clock,
                                 interval=30)
        self.assertEqual([line for line in lines if "node(s) evaluated" in line],
                         ["  0/1 node(s) evaluated (30 s)", "  1/1 node(s) evaluated (61 s)"])
        # The last check of a run that times out never shows more than --wait.
        fake = eval_server()
        fake.scm_last[(12, "41")] = ["2026-12-07T04:10:59.2959679Z"]
        clock = FakeClock()
        lines, log = capture()
        result = tool.evaluate_scm_policy(fake, policy_id=12, wait=45, log=log, sleep=slow_sleep,
                                          clock=clock, interval=30)
        self.assertEqual([line for line in lines if "node(s) evaluated" in line],
                         ["  0/1 node(s) evaluated (30 s)", "  0/1 node(s) evaluated (45 s)"])
        self.assertEqual([n["id"] for n in result["unfinished"]], [41])


# ---------------------------------------------------------------------------
# Shared cases for items 5, 6 and 11 (Python tests and the parity comparison)
# ---------------------------------------------------------------------------

PROBE_TEMPLATE = ("# A test source block\n!scm.powershell\ndescription: \"attest {id}\"\n"
                  "script: 'Write-Host ''{id} reviewed: False'''\n")
PLATFORM_TITLES = [
    "U_Cisco_IOS-XE_Router_NDM_STIG", "Cisco IOS XE Switch L2S", "Cisco_IOS_XE_Switch_RTR_STIG",
    "U_Cisco_IOS_XE_Router", "IOSXE Router", "Cisco IOS XR Router", "Cisco_IOS-XR_Router_RTR_STIG",
    "Cisco NX OS Switch", "U_Cisco_NX-OS_Switch_Y26M07_STIG", "Cisco NXOS", "Cisco ASA Firewall",
    "U_Cisco_ASA_Y26M07_STIG", "Cisco IOS Router NDM", "U_Cisco_IOS_Switch_Y26M07_STIG",
    "Cisco ISE NAC", "Router SRG", "Cisco Biosphere", "",
]


def scope_bench(bid, title):
    return make_benchmark(bid, [], title=title, source=f"{bid or 'x'}-xccdf.xml")


SCOPE_CASES = [
    dict(source="U_Cisco_IOS-XE_Router_Y26M07_STIG.zip", where="auto", vendor="", machineType="",
         benchmarks=[scope_bench("Cisco_IOS_XE_Router_NDM_STIG",
                                 "Cisco IOS XE Router NDM Security Technical Implementation Guide"),
                     scope_bench("Cisco_IOS_XE_Router_RTR_STIG",
                                 "Cisco IOS XE Router RTR Security Technical Implementation Guide")]),
    dict(source="U_Cisco_IOS-XR_Router_Y26M04_STIG.zip", where="auto", vendor="", machineType="",
         benchmarks=[scope_bench("Cisco_IOS-XR_Router_RTR_STIG", "Cisco IOS XR Router RTR")]),
    dict(source="U_Cisco_NX-OS_Switch_Y26M07_STIG.zip", where="auto", vendor="", machineType="",
         benchmarks=[scope_bench("Cisco_NX-OS_Switch_L2S_STIG", "Cisco NX OS Switch L2S")]),
    dict(source="U_Cisco_ASA_Y26M07_STIG.zip", where="auto", vendor="", machineType="",
         benchmarks=[scope_bench("Cisco_ASA_FW_STIG", "Cisco ASA Firewall")]),
    dict(source="U_Cisco_IOS_Router_Y26M07_STIG.zip", where="auto", vendor="", machineType="",
         benchmarks=[scope_bench("Cisco_IOS_Router_NDM_STIG", "Cisco IOS Router NDM")]),
    dict(source="U_Juniper_SRX_SG_Y25M01_STIG.zip", where="auto", vendor="", machineType="",
         benchmarks=[scope_bench("Juniper_SRX_SG_VPN_STIG", "Juniper SRX SG VPN")]),
    # refused: an SRG, ESXi, a Cisco STIG without a platform, mixed platforms, Cisco
    # given as the vendor of an SRG without a platform, -NodeWhere together with -Vendor
    dict(source="U_Router_V5R2_SRG.zip", where="auto", vendor="", machineType="",
         benchmarks=[scope_bench("Router_SRG", "Router Security Requirements Guide")]),
    dict(source="U_VMW_vSphere_ESXi.zip", where="auto", vendor="", machineType="",
         benchmarks=[scope_bench("ESXi_8_STIG", "VMware vSphere 8.0 ESXi")]),
    dict(source="U_Cisco_ISE_Y26M01_STIG.zip", where="auto", vendor="", machineType="",
         benchmarks=[scope_bench("Cisco_ISE_NAC_STIG", "Cisco ISE NAC")]),
    dict(source="U_Cisco_Mixed.zip", where="auto", vendor="", machineType="",
         benchmarks=[scope_bench("A_STIG", "Cisco IOS XE Router NDM"),
                     scope_bench("B_STIG", "Cisco ASA NDM")]),
    dict(source="U_Router_V5R2_SRG.zip", where="auto", vendor="Cisco", machineType="",
         benchmarks=[scope_bench("Router_SRG", "Router Security Requirements Guide")]),
    dict(source="U_Router_V5R2_SRG.zip", where="(Vendor = 'Cisco')", vendor="Cisco",
         machineType="", benchmarks=[scope_bench("Router_SRG", "Router SRG")]),
    # overrides and an explicit scope
    dict(source="U_Router_V5R2_SRG.zip", where="auto", vendor="O'Brien", machineType="%x'y%",
         benchmarks=[scope_bench("Router_SRG", "Router Security Requirements Guide")]),
    dict(source="U_Cisco_ISE_Y26M01_STIG.zip", where="auto", vendor="", machineType="%ISE%",
         benchmarks=[scope_bench("Cisco_ISE_NAC_STIG", "Cisco ISE NAC")]),
    dict(source="U_Router_V5R2_SRG.zip", where="(Nodes.Vendor = 'Cisco' AND SysName LIKE 'core%')",
         vendor="", machineType="", benchmarks=[scope_bench("Router_SRG", "Router SRG")]),
    dict(source="U_Router_V5R2_SRG.zip", where="auto", vendor="A&B <Networks>", machineType="",
         benchmarks=[scope_bench("Router_SRG", "Router SRG")]),
]
SELECTION_WHERES = [
    "(Vendor = 'Cisco')", "(Vendor = 'Cisco' AND MachineType LIKE '%IOS-XE%')",
    "(Vendor LIKE '%Juniper%')", "(Vendor = 'O''Brien & <Co>')", "Nodes.Vendor = 'F5'",
    "(Vendor LIKE '%a%b%')", "(MachineType LIKE '%NX-OS%')", "(Vendor = '')",
]
TEMPLATE_CASES = [
    PROBE_TEMPLATE,
    "!scm.registry\nkey: HKEY_LOCAL_MACHINE\\SOFTWARE\\X\nname: \"{id}\"\n",
    "\ufeff!scm.powershell\r\nscript: \"Write-Host '{id}'\"\r\n",
    "!scm.powershell\nouter:\n  inner: '{id}'\n  other: x\nlast: \"y\"\n",
    "!scm.powershell\nscript: \"no placeholder\"\n",
    "description: x\n",                          # no source tag
    "!scm.powershell\nscript: Write-Host {id}\n",  # placeholder outside quotes
    "!scm.powershell\n{id}: x\n",                 # placeholder in a key
    "!scm.powershell\n- item\n",                  # a sequence
    "!scm.powershell\nscript: |\n  x\n",          # a block scalar
    "!scm.powershell\nscript: &a x\n",            # an anchor
    "!scm.powershell\n\tscript: x\n",             # a tab
    "!scm.powershell\nscript: \"\\{id}\"\n",      # a backslash before {id}
    "!scm.powershell\n  script: x\n",             # indented first key
    "!scm.powershell\nouter:\n",                  # a key with nothing under it
    "!scm.powershell\nscript: \"" + "x" * 5000 + "\"\n",   # too large
    "!scm.powershell\nscript: \"unterminated\n",
    "!scm.power shell\nscript: x\n",
    "",
]
SUFFIX_CASES = ["_v1", "_v2", "_v10", "", "v1", "_V1", "_v", "_v1a", "_v-1", "_v1\n", "_v1 ",
                "_v\u0661"]
SUFFIXED_CASES = [("Name", "_v1"), ("N" * 300, "_v1"), ("N" * 248, "_v12"), ("", "_v3")]
NEXT_FREE_CASES = [(["Base_v1", "Base_v2", "Other_v9", "Base"], "Base", "_v1"),
                   (["Base_v1"], "Base", "_v4"), ([], "Base", "_v1"),
                   (["Base - X_v3", "Base_v20"], "Base - X", "_v1")]


def py_scope(c):
    """What the parity test expects from Resolve-NcmScope for one SCOPE_CASES entry."""
    detected, info = tool.detect_target(c["benchmarks"], c["source"])
    try:
        sc = tool.resolve_ncm_scope(c["benchmarks"], c["source"], c["where"], c["vendor"],
                                    c["machineType"], info if detected == "network" else None)
    except tool.ScopeError:
        return {"error": True}
    swql, params = tool.scope_swql(sc)
    return {"where": sc["where"], "vendor": sc["vendor"], "machineType": sc["machine_type"],
            "platform": sc["platform"], "explicit": sc["explicit"], "swql": swql,
            "params": params or None, "selection": tool.make_node_selection_string(sc["where"])}


def py_template(text):
    try:
        return tool.parse_probe_template(text)
    except ValueError:
        return []


def py_suffix_ok(value):
    try:
        tool.validate_suffix(value)
        return True
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# PowerShell edition: parse, self-tests, and cross-edition parity
# ---------------------------------------------------------------------------

def run_powershell(*args, timeout=300):
    return subprocess.run([POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
                           "Bypass", *args], capture_output=True, timeout=timeout)


def ps_benchmark(b):
    """A Python benchmark dict in the PowerShell edition's key names."""
    return {
        "BenchmarkId": b["benchmark_id"], "Title": b["title"], "Version": b["version"],
        "Release": b["release"], "StatusDate": b["status_date"], "Source": b["source"],
        "Edition": b["edition"],
        "Rules": [{"VulnId": r["vuln_id"], "RuleId": r["rule_id"], "StigId": r["stig_id"],
                   "Severity": r["severity"], "Title": r["title"], "Discussion": r["discussion"],
                   "CheckContent": r["check_content"], "OvalRef": r["oval_ref"],
                   "FixText": r["fix_text"], "Ccis": r["ccis"],
                   # Parser-only fields (2.0.0); None (JSON null) when a fixture leaves
                   # them out, which both editions treat as absent.
                   "DisplayId": r.get("display_id"), "SrgId": r.get("srg_id"),
                   "LegacyIds": r.get("legacy_ids"), "Sections": r.get("sections")}
                  for r in b["rules"]],
    }


def strip_advisory(reports):
    """The report ID is a random advisory GUID in both editions; everything else must match."""
    return [{k: v for k, v in rep.items() if k != "ID"} for rep in reports]


@unittest.skipUnless(POWERSHELL, "Windows PowerShell / pwsh not found")
class PowerShellEditionTests(TempDirTest):
    def test_parses_without_errors(self):
        script = ("$t=$null; $e=$null; [void][System.Management.Automation.Language.Parser]::"
                  f"ParseFile('{PS_TOOL}', [ref]$t, [ref]$e); $e.Count")
        result = run_powershell("-Command", script)
        self.assertEqual(result.stdout.decode(errors="replace").strip(), "0", result.stderr)

    def test_powershell_self_tests_pass(self):
        result = run_powershell("-File", PS_TEST)
        self.assertEqual(result.returncode, 0,
                         result.stdout.decode(errors="replace") + result.stderr.decode(errors="replace"))

    def test_both_editions_build_identical_payloads(self):
        router_zip = self.router_zip()
        bare_xml = self.write("U_Test_Router_NDM_Manual-xccdf.xml",
                              xccdf_xml("Test_Router_NDM_STIG", "Test Cisco Router NDM STIG", NDM_GROUPS))
        no_id_xml = self.write("no-id-xccdf.xml",
                               xccdf_xml("", "Benchmark Without An Id", RTR_GROUPS))
        # Declared windows-1252: both editions must decode by the declaration.
        cp1252_xml = self.write("U_Café_Router-xccdf.xml", xccdf_xml(
            "Cafe_STIG", "Café Router STIG", RTR_GROUPS).replace(
            'encoding="UTF-8"', 'encoding="windows-1252"').encode("cp1252"))
        refuse = [self.write("xxe-xccdf.xml", XXE_XML), self.write("dtd-xccdf.xml", DTD_ONLY_XML)]
        fidelity = self.write("U_Fidelity_V1R2_Manual-xccdf.xml", fidelity_xml())
        dedupe = dedupe_zip(os.path.join(self.tmp, "U_Dedupe_Y26M07_STIG.zip"))
        ps_log = os.path.join(self.tmp, "ps-parity.log")
        where = "(Vendor = 'Cisco')"
        files = [
            dict(path=router_zip, name="", where=where, mode="manual", folder="DISA STIG",
                 enabled=True, configType="Any"),
            dict(path=router_zip, name="Custom Name", where=where, mode="heuristic",
                 folder="DISA STIG", enabled=False, configType="Running"),
            dict(path=bare_xml, name="", where="(Vendor LIKE '%Juniper%')", mode="heuristic",
                 folder="Team/STIG", enabled=True, configType="Any"),
            dict(path=no_id_xml, name="Named", where=where, mode="manual", folder="DISA STIG",
                 enabled=True, configType="Startup"),
            dict(path=cp1252_xml, name="", where=where, mode="manual", folder="DISA STIG",
                 enabled=True, configType="Any"),
            # Item 11: another suffix gives other names and ids; item 6: a MachineType
            # scope and a quoted vendor; item 5: the Linux family and a probe template.
            dict(path=router_zip, name="", where="(Vendor = 'Cisco' AND MachineType LIKE '%IOS-XE%')",
                 mode="manual", folder="DISA STIG", enabled=True, configType="Any", suffix="_v2"),
            dict(path=bare_xml, name="Upgrade", where="(Vendor = 'O''Brien')", mode="manual",
                 folder="DISA STIG", enabled=True, configType="Any", suffix="_v10", family="linux",
                 template=PROBE_TEMPLATE),
            # Slice 4: a multi-rule Group, a rule without an id, defaulted severities, a
            # repeated rule id, legacy ids, every description section, YAML-hostile
            # characters and the heuristic research examples (both modes); then release
            # dedupe, OVAL-only and SCAP-only editions and two levels of nested zips.
            dict(path=fidelity, name="", where=where, mode="manual", folder="DISA STIG",
                 enabled=True, configType="Any"),
            dict(path=fidelity, name="", where=where, mode="heuristic", folder="DISA STIG",
                 enabled=True, configType="Any"),
            dict(path=dedupe, name="", where=where, mode="heuristic", folder="DISA STIG",
                 enabled=True, configType="Any"),
        ]
        long_title = "Very Long Benchmark Title " * 15
        tricky = make_rule(9, "high",
                           check="Check:\r\nlogging buffered *\r\nOtherwise a finding.",
                           title="Quote \" backslash \\ tab \t unicode é dash —",
                           fix="Line one\nline two\bwith\fcontrol\x01chars")
        memory = [
            dict(benchmarks=[make_benchmark("Mem_One", [tricky, make_rule(10, "low", oval="oval:x:def:10")],
                                            title=long_title)],
                 baseName="", where=where, mode="heuristic", folder="DISA STIG", enabled=True,
                 configType="Any"),
            dict(benchmarks=[make_benchmark("", [make_rule(11)], title="No Id In Memory")],
                 baseName="Base", where=where, mode="manual", folder="DISA STIG", enabled=True,
                 configType="Any"),
            # Hostile ids: the SCM probe must come out identical (and inert) in both.
            dict(benchmarks=[make_benchmark("Probe_STIG", [
                dict(make_rule(12), vuln_id=NASTY_VULN, rule_id="SV-12$(x)"),
                dict(make_rule(13), vuln_id="xccdf_mil.disa.stig_group_V-13",
                     rule_id="xccdf_mil.disa.stig_rule_SV-13r1_rule")])],
                 baseName="", where=where, mode="manual", folder="DISA STIG", enabled=True,
                 configType="Any"),
            # A template receives the same sanitized id as the default probe.
            dict(benchmarks=[make_benchmark("Probe_STIG", [
                dict(make_rule(14), vuln_id=NASTY_VULN, rule_id="SV-14$(x)")], title=long_title)],
                 baseName="", where=where, mode="manual", folder="DISA STIG", enabled=True,
                 configType="Any", suffix="_v7", family="linux", template=PROBE_TEMPLATE),
            # Slice 4: the heuristic research examples, and names cut where a surrogate
            # pair sits on the 250-character boundary (PowerShell counts code points).
            dict(benchmarks=[make_benchmark("Hx_STIG", [
                make_rule(20 + n, check=t, fix="Fix " + YAML_HOSTILE) for n, t in enumerate(HX_CASES)]
                + [make_rule(30, title="A" * 230 + ASTRAL * 20)], title="B" * 240 + ASTRAL * 20)],
                 baseName="", where=where, mode="heuristic", folder="DISA STIG", enabled=True,
                 configType="Any"),
            # 2.3.0: SCM registry checks drafted from the check text, and every text that
            # must stay an attestation, identical in both editions.
            dict(benchmarks=[make_benchmark("Reg_STIG", [
                make_rule(40 + n, check=t) for n, t in enumerate(REG_CASES)])],
                 baseName="", where=where, mode="heuristic", folder="DISA STIG", enabled=True,
                 configType="Any"),
        ]
        name_cases = [{"stem": stem, "suffix": suffix} for stem, suffix in (
            ("../../x", ".ncm-report.xml"), ("T" * 300, ".scm-policy.yaml"), ("CON", ".x"),
            ("...", ""), ("Café / Réseau: V1 — x", ".ncm-report.xml"),
            ("a" * 250 + " - Bench_ID", ".ncm-report.xml"), ("plain_name-1.2", ".yaml"))]
        quotes = ["it's", 'a`b $(c) "d"', "x’y‘z‚‛", ""]
        probe_ids = ["V-1", NASTY_VULN, "xccdf_mil.disa.stig_group_V-5", "V-1\n", "", "v-1"]
        wire = [*DOCUMENTED_400S, UNDOCUMENTED_400, FORBIDDEN_403,
                "SWIS HTTP 400 from Invoke/Cirrus.PolicyReports/AddPolicyRule\nValue cannot be null. "
                "Parameter name: input",
                "HTTP 400 from X\nValue cannot be null. (Parameter 'input')",
                "HTTP 500 from X\ncannot unpackage parameter 0",
                "transport error calling x: TimeoutError: timed out"]
        trees = [
            {"expected": [["P", ["a", "b", "c"]], ["Q", ["d"]]], "actual": [["P", ["a", "b"]]]},
            {"expected": [["P", ["a", "b"]]], "actual": [["P", ["b", "x"]]]},
            {"expected": [["P", ["a", "a", "b"]]], "actual": [["P", ["b"]]]},
            {"expected": [["P", ["1", "2", "3", "4", "5"]]], "actual": [["P", []]]},
            {"expected": [["Café", ["r"]], ["café", ["s"]]],
             "actual": [["café", ["s"]], ["Café", ["r"]]]},
            {"expected": [["P", ["a"]], ["P", ["b"]]], "actual": [["P", ["b"]], ["P", ["a"]]]},
            {"expected": [["P", ["a"]]], "actual": [["P", ["a"]]]},
        ]
        spec = {"files": files,
                "memory": [dict(c, benchmarks=[ps_benchmark(b) for b in c["benchmarks"]]) for c in memory],
                "names": name_cases, "quotes": quotes, "probeIds": probe_ids,
                "refuse": refuse, "logFile": ps_log, "wire": wire, "trees": trees,
                "scopes": [dict(c, benchmarks=[ps_benchmark(b) for b in c["benchmarks"]])
                           for c in SCOPE_CASES],
                "platforms": PLATFORM_TITLES, "selections": SELECTION_WHERES,
                "templates": TEMPLATE_CASES, "suffixes": SUFFIX_CASES, "drafts": HX_CASES,
                "suffixed": [{"name": n, "suffix": x} for n, x in SUFFIXED_CASES],
                "nextFree": [{"names": n, "base": b, "current": c} for n, b, c in NEXT_FREE_CASES]}
        spec_path = self.write("parity-in.json", json.dumps(spec))
        out_path = os.path.join(self.tmp, "parity-out.json")
        result = run_powershell("-File", PS_TEST, "-ParityJson", spec_path, "-ParityOut", out_path)
        self.assertEqual(result.returncode, 0, result.stdout.decode(errors="replace")
                         + result.stderr.decode(errors="replace"))
        with open(out_path, encoding="utf-8-sig") as fh:
            ps = json.load(fh)

        def scm(c, benches):
            template = tool.parse_probe_template(c["template"]) if c.get("template") else None
            return [tool.xccdf_to_scm_yaml(b, c.get("suffix", "_v1"), c.get("family", "windows"),
                                           template, c.get("mode", "manual")) for b in benches]

        for i, c in enumerate(files):
            with self.subTest(file_case=i):
                benches = tool.load_benchmarks(c["path"])
                py_reports = tool.build_reports(
                    benches, name=c["name"] or None, grouping=c["folder"], node_where=c["where"],
                    config_type=c["configType"], mode=c["mode"], source_path=c["path"],
                    enabled=c["enabled"], suffix=c.get("suffix", "_v1"))
                self.assertEqual(strip_advisory(ps["files"][i]["reports"]), strip_advisory(py_reports))
                self.assertEqual(ps["files"][i]["scm"], scm(c, benches))
                self.assertEqual(ps["files"][i]["scmIds"],
                                 [tool.scm_policy_uid(b, c.get("suffix", "_v1")) for b in benches])
        for i, c in enumerate(memory):
            with self.subTest(memory_case=i):
                py_reports = tool.build_reports(
                    c["benchmarks"], name=c["baseName"] or None, grouping=c["folder"],
                    node_where=c["where"], config_type=c["configType"], mode=c["mode"],
                    enabled=c["enabled"], suffix=c.get("suffix", "_v1"))
                self.assertEqual(strip_advisory(ps["memory"][i]["reports"]), strip_advisory(py_reports))
                self.assertEqual(ps["memory"][i]["scm"], scm(c, c["benchmarks"]))
        for i, c in enumerate(SCOPE_CASES):
            with self.subTest(scope_case=i, source=c["source"]):
                self.assertEqual(ps["scopes"][i], py_scope(c))
        self.assertEqual(ps["platforms"], [list(tool.detect_cisco_platform(t)) for t in PLATFORM_TITLES])
        self.assertEqual(ps["selections"], [tool.make_node_selection_string(w) for w in SELECTION_WHERES])
        self.assertEqual(ps["templates"], [py_template(t) for t in TEMPLATE_CASES])
        self.assertEqual(ps["suffixes"], [py_suffix_ok(x) for x in SUFFIX_CASES])
        self.assertEqual(ps["suffixed"], [tool.with_suffix(n, x) for n, x in SUFFIXED_CASES])
        self.assertEqual(ps["nextFree"], [tool.next_free_suffix(n, b, c) for n, b, c in NEXT_FREE_CASES])

        def py_draft(text):
            d = tool.heuristic_draft(text)
            return [d["pattern"], d["must_exist"], d["source"], d["how"]] if d["pattern"]                 else [None, d["reason"]]
        self.assertEqual(ps["drafts"], [py_draft(t) for t in HX_CASES])
        # Slice 4 spot checks: the multi-rule Group and the dedupe decisions came out
        # the same in both editions, and the cut names kept whole surrogate pairs.
        fid_rules = ps["files"][7]["reports"][0]["AssignedPolicies"][0]["AssignedPolicyRules"]
        self.assertEqual(len(fid_rules), 6)
        self.assertTrue(fid_rules[0]["RuleName"].startswith("V-3001/SV-3001r1_rule [high] "))
        self.assertEqual([r["PatternMustExist"] for r in ps["files"][8]["reports"][0]["AssignedPolicies"][0]
                          ["AssignedPolicyRules"]], [False, False, False, True, True, False])
        self.assertEqual(len(ps["files"][9]["reports"]), 5)
        self.assertIn("\\u2028", ps["files"][7]["scm"][0])
        cut = ps["memory"][4]["reports"][0]["AssignedPolicies"][0]["AssignedPolicyRules"][-1]["RuleName"]
        # RULE_NAME_LIMIT (200) code points, in both editions, so the astral characters
        # beyond it are cut whole.
        self.assertEqual(cut, ("V-30 [medium] " + "A" * 230 + ASTRAL * 6)[:tool.RULE_NAME_LIMIT])
        self.assertEqual(len(cut), 200)
        self.assertTrue(ps["memory"][4]["reports"][0]["Name"].endswith(ASTRAL * 7 + "_v1"))
        # The comparison covered real decisions, not only refusals.
        self.assertEqual(sum(1 for r in ps["scopes"] if r.get("error")), 6)
        self.assertIn("(Vendor = 'Cisco' AND MachineType LIKE '%IOS-XE%')",
                      [r.get("where") for r in ps["scopes"]])
        # The template got the same sanitized id the default probe gets, never the raw one.
        self.assertIn("      script: 'Write-Host ''V-77_Remove-Item_C_x_ reviewed: False'''\n",
                      ps["memory"][3]["scm"][0])
        self.assertIn('      description: "attest V-77_Remove-Item_C_x_"\n', ps["memory"][3]["scm"][0])
        self.assertNotIn("Remove-Item C", ps["memory"][3]["scm"][0].split("condition:")[1])

        # Spot-check that the comparison covered what matters.
        names = [r["Name"] for case in ps["files"] for r in case["reports"]]
        self.assertIn("U_Test_Cisco_IOS_Router_STIG - Test_Router_NDM_STIG_v1", names)
        self.assertIn("U_Test_Cisco_IOS_Router_STIG - Test_Router_NDM_STIG_v2", names)
        self.assertIn("Custom Name - Test_Router_RTR_STIG_v1", names)
        self.assertIn("Test Cisco Router NDM STIG_v1", names)    # .xml input: title, not file name
        self.assertIn("Named_v1", names)                         # no benchmark id: name alone
        self.assertIn("Café Router STIG_v1", names)         # declared encoding honoured
        self.assertIn("Upgrade - Test_Router_NDM_STIG_v10", names)
        self.assertEqual(len(ps["memory"][0]["reports"][0]["Name"]), 250)
        self.assertIn("script: \"Write-Host 'V-77_Remove-Item_C_x_ reviewed: False'\"",
                      ps["memory"][2]["scm"][0])

        # Shared helpers agree byte for byte.
        self.assertEqual(ps["names"], [tool.safe_file_name(n["stem"], n["suffix"]) for n in name_cases])
        self.assertEqual(ps["quoted"], [tool.ps_single_quote(q) for q in quotes])
        self.assertEqual(ps["probeIds"], [tool.scm_probe_id(i) for i in probe_ids])
        # Import decisions agree: which 400s are wire rejections, and the read-back diff text.
        self.assertEqual(ps["wire"], [tool.is_wire_rejection(w) for w in wire])
        self.assertEqual(ps["wire"][:3], [True, True, False])
        self.assertEqual(ps["trees"], ["\n".join(tool.compare_report_trees(
            [tuple(p) for p in c["expected"]], [tuple(p) for p in c["actual"]])) for c in trees])
        self.assertIn("(missing \"1\", \"2\", \"3\", ...)", ps["trees"][3])

        # Both editions refuse DTDs, and the PowerShell log says why in the same format.
        self.assertEqual(ps["refused"], [0, 0])
        for path in refuse:
            with open(path, "rb") as fh:
                self.assertEqual(tool._try_parse_xml(fh.read(), "x.xml"), [])
        ps_lines = read_log_lines(ps_log)
        for line in ps_lines:
            self.assertRegex(line, LOG_LINE_RE)
        self.assertEqual(len([line for line in ps_lines if "declares a DTD" in line]), 2)

    def run_ps_loopback(self, base, pin, mode, auth="basic"):
        runner = self.write("loopback.ps1", PS_LOOPBACK_RUNNER)
        result = run_powershell("-File", runner, "-Tool", PS_TOOL, "-Base", base,
                                "-Pin", pin or "none", "-Mode", mode, "-Auth", auth, timeout=180)
        text = result.stdout.decode(errors="replace")
        self.assertIn("{", text, text + result.stderr.decode(errors="replace"))
        return json.loads(text[text.index("{"):])

    def test_powershell_sends_utf8_bytes_with_a_charset(self):
        """Both transport paths put the UTF-8 bytes of the JSON on the wire, with
        charset=utf-8 said explicitly (Windows PowerShell 5.1 otherwise encodes a
        string body as ISO-8859-1)."""
        for mode in ("restmethod", "httpclient"):
            with self.subTest(mode=mode), loopback_server() as server:
                base = f"http://127.0.0.1:{server.server_address[1]}{tool.BASE_PATH}"
                res = self.run_ps_loopback(base, None, mode)
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["result"], "new-rule-id")
                seen = server.seen[0]
                self.assertEqual(seen["path"], tool.BASE_PATH + "/Invoke/Cirrus.PolicyReports/AddPolicyRule")
                self.assertEqual(seen["type"].replace(" ", "").lower(), "application/json;charset=utf-8")
                self.assertEqual(json.loads(seen["body"].decode("utf-8")),
                                 [{"RuleName": "Café — ✓"}])
                self.assertTrue(seen["auth"].startswith("Basic "))

    def test_powershell_token_auth_sends_the_same_bearer_header_on_both_paths(self):
        """Parity with SwisClient.auth_header: an API token travels as
        "Authorization: Bearer <token>" on both transport paths, and the verb path
        and positional payload are the ones basic auth sends."""
        for mode in ("restmethod", "httpclient"):
            with self.subTest(mode=mode), loopback_server() as server:
                base = f"http://127.0.0.1:{server.server_address[1]}{tool.BASE_PATH}"
                res = self.run_ps_loopback(base, None, mode, auth="token")
                self.assertTrue(res["ok"], res)
                seen = server.seen[0]
                self.assertEqual(seen["auth"], "Bearer Loopback-Tok-7733")
                self.assertEqual(seen["path"], tool.BASE_PATH + "/Invoke/Cirrus.PolicyReports/AddPolicyRule")
                self.assertEqual(json.loads(seen["body"].decode("utf-8")),
                                 [{"RuleName": "Café — ✓"}])
                py = tool.SwisClient("127.0.0.1", None, None, api_token="Loopback-Tok-7733")
                self.assertEqual(py.auth_header(), seen["auth"])

    def test_powershell_pin_fails_closed_on_both_paths(self):
        made = make_self_signed(os.path.join(self.tmp, "server"))
        if not made:
            self.skipTest("openssl not found; cannot make a test certificate")
        cert, key, fingerprint = made
        with loopback_server(cert, key) as server:
            port = server.server_address[1]
            base = f"https://127.0.0.1:{port}{tool.BASE_PATH}"
            fetched = run_powershell("-Command", f". '{PS_TOOL}' -NoGui; [Console]::Out.Write("
                                                 f"(Get-ServerCertThumbprint '127.0.0.1' {port}).Thumbprint)")
            self.assertEqual(fetched.stdout.decode(errors="replace").strip(), fingerprint,
                             fetched.stderr.decode(errors="replace"))
            for mode in ("restmethod", "httpclient"):
                with self.subTest(mode=mode):
                    good = self.run_ps_loopback(base, fingerprint, mode)
                    self.assertTrue(good["ok"], good)
                    self.assertGreaterEqual(good["pinCalls"], 1, "the pin was checked")
                    self.assertTrue(good["restored"], "the previous callback is back after the call")
                    bad = self.run_ps_loopback(base, "AB" * 32, mode)
                    self.assertFalse(bad["ok"], bad)
                    self.assertIn("pin mismatch", bad["error"])
                    self.assertIn(fingerprint, bad["error"])
                    self.assertTrue(bad["restored"])
            self.assertEqual(len(server.seen), 2, "only the two pinned-correctly calls arrived")

    def test_both_editions_write_the_same_log_format(self):
        """Run a real conversion through each edition's CLI with a log file and a
        password in the environment and on the command line: every line of both
        logs matches the same contract, and neither carries the password."""
        secret = "Parity-Secret-6630"
        token = "Parity-Token-6631"
        env = dict(os.environ, SWIS_PASSWORD=secret, SWIS_API_TOKEN=token)
        results = {}
        for edition in ("py", "ps"):
            folder = os.path.join(self.tmp, edition)
            os.makedirs(folder)
            source = shutil.copy(self.router_zip(), folder)
            log = os.path.join(self.tmp, f"{edition}.log")
            if edition == "py":
                cmd = [sys.executable, PY_TOOL, "convert", source, "--name", secret,
                       "--grouping", token, "--log-file", log]
            else:
                cmd = [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                       "-File", PS_TOOL, "-Convert", "-Path", source, "-Name", secret,
                       "-Grouping", token, "-LogFile", log]
            proc = subprocess.run(cmd, cwd=folder, env=env, capture_output=True, timeout=300)
            self.assertEqual(proc.returncode, 0, (edition, proc.stdout.decode(errors="replace"),
                                                  proc.stderr.decode(errors="replace")))
            console = (proc.stdout + proc.stderr).decode(errors="replace")
            self.assertEqual(console.count("log file: "), 2, (edition, console))
            results[edition] = read_log_lines(log)
        for edition, lines in results.items():
            with self.subTest(edition=edition):
                for line in lines:
                    self.assertRegex(line, LOG_LINE_RE)
                text = "\n".join(lines)
                self.assertNotIn(secret, text)
                self.assertNotIn(token, text)
                self.assertIn(f"DISA STIG Conversion Tool {tool.TOOL_VERSION} (", lines[0])
                self.assertTrue(lines[-1].endswith(" s") and "run end: exit code 0;" in lines[-1])
                self.assertIn("2 file(s) written", lines[-1])
                for needle in (" parse  benchmark Test_Router_NDM_STIG ", " route  ", " scope  ",
                               " build  report ", " file   wrote "):
                    self.assertIn(needle, text)
        # The per-benchmark lines carry the same facts in both editions.
        def benchmark_lines(lines):
            # <24-char time stamp> <level 5> <component 6> <message>
            return sorted({line[38:] for line in lines
                           if line[31:37] == "parse " and line[38:].startswith("benchmark ")})
        self.assertEqual(len(benchmark_lines(results["py"])), 2)
        self.assertEqual(benchmark_lines(results["py"]), benchmark_lines(results["ps"]))


if __name__ == "__main__":
    unittest.main()
