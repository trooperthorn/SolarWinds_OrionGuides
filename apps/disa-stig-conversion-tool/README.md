# DISA STIG Conversion Tool

Takes DISA STIG content exactly as it is published on
[public.cyber.mil/stigs/downloads](https://public.cyber.mil/stigs/downloads/) and imports
it into SolarWinds over the SWIS API, so every STIG requirement becomes a trackable,
remediable item. Two target modules, detected automatically from the file:

| You give it | It imports into |
| --- | --- |
| STIG zip / xccdf `.xml` / `.xsl` for a **network device** (Cisco, Juniper, Arista, Palo Alto, F5, Fortinet, …) | **NCM** compliance policy report (`Cirrus.PolicyReports`), node scope set from the vendor and, for Cisco, the platform's `MachineType` ([node scope](#node-scope-vendor-and-cisco-platform)) |
| STIG zip / xccdf `.xml` for a **server OS** (Windows, Linux, RHEL, Debian, Ubuntu, CentOS) | **Server Configuration Monitor** — converted to an SCM policy and imported via `Orion.PolicyEngine.Policy.ImportPolicy` (Linux: see [Testing Linux STIGs in SCM](#testing-linux-stigs-in-scm)) |
| SCM compliance policy `.yaml` / `.scm-policy.yaml` (`!policy`, `pluginName: SCM`), or a **zip of them** (a SolarWinds policy pack such as `Policies.zip`) | **Server Configuration Monitor**, imported verbatim, one `ImportPolicy` call per policy ([details](#scm-policies-server-configuration-monitor)) |

The **Compliance target** dropdown (or `--target`) controls the routing:
**Auto Compliance Assignment** (default) decides from the file and benchmark
names as above; **Network Compliance** forces NCM; **Server Compliance** forces
SCM. Auto falls back to NCM when nothing is recognized, but since 2.0.0 (2026-10-09) such
a STIG (the Router or NDM SRG, ESXi, an unlisted product) gets no node scope by default:
it is refused, offline `convert` included, until `--vendor` or `--node-where` says which
nodes it applies to. Earlier builds scoped it to every Cisco node.

The tool ships in **two self-contained single-file editions**, both at version
**2.4.0** (`TOOL_VERSION` in the Python file, `$script:ToolVersion` in the PowerShell
file; every run log records it). The Python edition is the reference. For the same input
and [version suffix](#version-suffix-and-the-upgrade-workflow) both derive the same NCM
`RuleId`s and `PolicyId`s, the same SCM policy and rule `uniqueId`s, the same report and
policy names, the same node scope and the same SCM probe, and the generated basic-rule
payloads are byte-identical; `test_disa_stig_tool.py` compares the two editions on fixed
inputs (suffixes, Cisco platforms, scope refusals, probe templates, multi-rule Groups,
release dedupe, nested zips, heuristic drafts) whenever PowerShell
is available. Do not assume full
serialization parity for advanced rules: the
[NCM portability audit](../../docs/modules/ncm-compliance-portability-audit.md)
records differences and offline-reproduced limitations. The generated default rules are basic:

- **`disa_stig_tool.py`** — Python 3, standard library only (no `orionsdk`).
- **`pattern_review.py`** (2.2.0) — the pattern review task beside the Python edition: one
  Claude request per rule over a pattern-drafts file, as a Message Batch, writing a
  reviewed drafts file the tool reads back. Needs the `anthropic` package; the tool itself
  does not. Design and status in [pattern-review-task.md](pattern-review-task.md).
- **`disa_stig_tool.ps1`** — Windows PowerShell 5.1+ / PowerShell 7+, built-in .NET
  classes only (no `SwisPowerShell`, no gallery modules). Run it plain for the
  WinForms GUI, or with the parameters in [the table below](#cli-parameters-in-both-editions).
  The file is pure ASCII on purpose: Windows PowerShell 5.1 reads a script without a
  byte-order mark in the ANSI code page.

**Policies imported by older PowerShell builds carry different ids.** Before this
change the PowerShell edition seeded the NCM `PolicyId` and the SCM policy `uniqueId`
from the benchmark id and title concatenated, where the Python edition uses the
benchmark id alone (the title only when there is no id). An SCM policy imported by an
older PowerShell build therefore has a `uniqueId` no current build derives, so a
re-import of the same benchmark is not caught by the `UniqueId` collision check; the
`Name` check still catches it unless the name changed. Look those policies up by name.
NCM policies imported by those builds were submitted with a different `PolicyId`
(**Unverified:** whether `AddPolicy` keeps a submitted `PolicyId` or assigns its own is
not documented; compare `Cirrus.Policies.PolicyID` after an import to find out). Rule
ids (`RuleId`, rule `uniqueId`) were already identical in both editions. Since 2.0.0 every
id also carries the version suffix, so no current build derives any pre-2.0.0 id; see
[the upgrade workflow](#version-suffix-and-the-upgrade-workflow).

Both GUIs open with a disclaimer — *"This is not built by SolarWinds Inc. or DISA.
All Code is visible for Code Audit and documentation is available for SWIS calls."* —
and require acknowledging that imported reports must be checked and that resolution
falls on Agency application of the DISA STIG standards before the tool opens.

## What changed in 2.4.0

2.4.0 (2026-12-06) closes the gap between importing an SCM policy and knowing what it
found, and fixes the places where the tool knew something the operator did not see. Every
live check of 2.3.0 needed hand-written scripts to assign a policy, evaluate it and count
the results; `evaluate` does that now. Both editions.

- **`evaluate` (PowerShell `-Evaluate`) assigns an imported SCM policy, evaluates it now
  and reports per node.** Give the policy by `--policy-id` or exact `--policy-name`, and
  the nodes by `--node-id` (repeatable; by default the nodes the policy is already
  assigned to, up to 100). The command assigns the policy where it is not yet assigned, starts
  `PollNowAndEvaluate` on each node, waits for the evaluation (up to `--wait` seconds,
  600 by default) and prints passed, failed and unknown counts per node, split into
  registry checks, manual-review attestations and other rules, with rule evaluation
  errors and SCM polling errors. `--no-poll` only reads the current results, `--dry-run`
  only prints the plan, and `--csv FILE` writes one row per node and rule. Details under
  [Evaluating an SCM policy](#evaluating-an-scm-policy).
- **The "import with" hint after `convert` repeats the options the conversion used**
  (`--mode`, `--suffix`, the scope options and the rest), so following it imports the
  file you just reviewed. Before, it dropped them, and a `--mode heuristic` conversion
  was followed by an attestation-only import. The PowerShell edition prints the same hint
  after `-Convert`, with its own parameters; before, it printed one only for a policy zip.
- **Both GUIs pass the rule mode to SCM.** In the Python GUI the control is now **Rule
  mode** (it was labelled "NCM rule patterns"), and *heuristic* drafts registry checks for
  a Windows SCM policy as the command line has since 2.3.0; before, the GUI ignored it for
  SCM without saying so. The PowerShell GUI had no mode control and always generated
  manual rules. It now has the same **Rule mode** control, which applies to its NCM
  reports too (*heuristic* draft patterns, *blocks* Advanced Config Search).
- **Registry check counts are shown**: `278 rules (69 registry checks, 209 manual-review
  attestations)` on the console and in the GUI, from the same decision the generator
  makes, so the count cannot disagree with the file.
- **`convert -o <existing folder>` writes into that folder.** Before, it failed on
  Windows with `[Errno 13] Permission denied`, which read like a permissions problem
  (Python edition; the PowerShell edition has no output option). A folder that does not
  exist yet (`-o out/`) is refused with `the folder -o out/ does not exist` instead of an
  operating-system error, and `-o <file>` with a policy zip holding one policy now writes
  that file; before, the option was ignored without a word.
- **The classic Cisco IOS scope warning reaches the console and the GUI**, not only the
  run log: the route note now says the scope covers every Cisco node, routers and
  switches alike, and how to narrow it (in both GUIs: type a narrower scope into the NCM
  node scope box, since they have no `MachineType` field). An import with any
  vendor-only scope (classic IOS, or a vendor such as Juniper that has no platform table)
  also prints the `MachineType` values the vendor's nodes report.
- **The suggested SCM node query is narrower.** For a Windows STIG it matches the version
  in the benchmark title (`MachineType LIKE '%Windows%2022%'`, `'%Windows 11%'`) and
  agent nodes only (`ObjectSubType = 'Agent'`). On the 2026.4.1 server this was checked
  against, Windows nodes report `MachineType` values such as `Windows 2022 Server` and
  `Windows 11 Workstation`, `ObjectSubType` is `Agent` or `WMI`, and SCM policies
  assigned to WMI-polled nodes stayed Unknown with the polling error "Agent missing".
  Other operating systems keep the earlier query.
- **Help text**: `import` names both modules, `--mode` says what each mode means for SCM,
  and `test` points an SCM user at `evaluate`. `test` (`-Test`) now refuses an SCM policy,
  or a benchmark that routes to SCM, before it asks for a config or connects. Before, the
  Python edition connected before refusing a benchmark that routes to SCM, and the
  PowerShell edition gave one message for both cases.
- **PowerShell edition: connecting to a server works under Windows PowerShell 5.1.** The
  connection check read the one-row answer to its version query as a list, which
  `Set-StrictMode -Version 2` refuses for a single row read from SWIS JSON ("The property
  'Count' cannot be found on this object"). Every command that connects (import, `-Test`,
  `-Remove`, `-Audit`, `-Evaluate`) stopped there, and the same function backs the GUI's
  connection check. The SCM import's read-back of the stored rule count had the same fault,
  after `ImportPolicy` had already created the policy. Both date from the edition's first
  release; the offline tests stubbed SWIS with hashtables, whose `Count` is their key count,
  so they passed. A test now answers at the REST layer with the objects the server sends.
  `-Audit -Name` without `-Path` also failed before connecting, and now reads by name.
- **Verified live on 2026.4.1 (2026-12-06), both editions.** On the Windows Server 2025
  policy from 2.3.0 (assigned to two agent nodes), `evaluate --no-poll` printed 21 passed
  and 270 failed per node, split into 21 passed and 44 failed registry checks and 226
  failed attestations, the counts `Orion.PolicyEngine.AssignedPolicy` holds. Re-evaluating
  one already-assigned node took about two minutes in each edition: the node's newest rule
  time moved forward, the fourth check saw it, the counts did not change, and the two
  editions' `--csv` files were byte for byte the same (291 rows). Read-only runs on three
  more policies printed the same lines in both editions, including a policy assigned to a
  single node and a node with an SCM polling error (type 4) and 278 rule evaluation errors.
  **Unverified:** `evaluate` assigning a policy to a node it was not assigned to (the
  `AssignToEntity` call itself was verified by hand in 2.3.0) and a wait that runs out.

## What changed in 2.3.0

2.3.0 (2026-11-29) makes a generated Windows SCM policy test settings where the STIG
states them exactly, in both editions. It follows a live comparison on a 2026.4.1 server:
a Windows 11 workstation under the generated Windows 11 policy reported all 257 rules
Failed, while reading its registry showed that some of those settings were compliant. An
attestation rule fails whatever the machine holds, so it is a checklist, not a scan.

- **`--mode heuristic` / `-Mode heuristic` now applies to SCM.** A rule whose check text
  names exactly one `HKEY_LOCAL_MACHINE` `REG_DWORD` value with one exact number becomes a
  registry check, in the shape SolarWinds' own built-in policies store (read back from
  that server with a query, 93 registry rules in the two built-in Windows Server policies):

  ```yaml
  condition: !equals
    expected: 1
    source: !scm.registry
      key: "HKEY_LOCAL_MACHINE\\SOFTWARE\\Policies\\Microsoft\\FVE\\"
      name: "UseAdvancedStartup"
  ```

  Where the STIG adds "(or if the Value Name does not exist)", the condition is an `!any`
  of that `!equals` and a `!notExists` over the same source. The source block is written
  twice, not shared through a YAML anchor as the built-in policies do.
- **Everything else stays a manual-review attestation**: several values or paths, a range
  ("or greater", "or less"), text, a type other than `REG_DWORD`, a hexadecimal and decimal
  form that disagree, `HKEY_CURRENT_USER` (the agent does not read the reviewed user's
  hive), a path or value name outside a character allow-list, a check text that says
  where the requirement is not applicable (the word `NA` or "not applicable", as in "It is
  NA for other systems"), and every check with no registry block. One registry read cannot
  tell a domain controller from a member server or Server Core from Desktop Experience, so
  such a rule would report Failed on a node the STIG excludes. The default mode (`manual`) and `blocks` generate exactly what 2.2.1 did,
  and so does a Linux policy in any mode.
- **The rules are drafts.** The policy description says how many rules read the registry,
  the run log counts them, and `debug` lists each key, value name and expected number.
  A rule whose text states a "not applicable" condition is left as an attestation, but an
  exception worded another way (a documented approval, a prerequisite feature) is not
  recognized, so review a rule before relying on its result. Rule ids, names
  and counts are the same in every mode, so a `heuristic` import needs its own `--suffix`
  beside an existing `manual` one.
- **A SCAP Benchmark edition no longer shares SCM ids with the manual STIG.** DISA
  publishes both editions of a product under one benchmark id and the same rule ids, and
  the SCM `uniqueId` seeds used only those. The Windows Server 2022 manual STIG converted
  with `_v1` therefore carried the policy `uniqueId` of the Windows Server 2022 SCAP
  Benchmark policy already imported with `_v1` on the test server, and 213 of that
  policy's 216 rule `uniqueId`s. A SCAP edition now seeds on `stig2ncm-scm-scap:` and
  `stig2ncm-scm-scap-rule:`; a manual STIG keeps `stig2ncm-scm:` and
  `stig2ncm-scm-rule:`, so its ids are what earlier builds generated. Consequence: a SCAP
  Benchmark policy imported by an earlier build is not recognized by id any more, only by
  its name, and a manual STIG import under the same suffix still finds that older
  policy's ids on the server and is refused until one of the two uses another suffix or
  the older policy is removed. The NCM ids are unchanged. **Unverified:** what
  `ImportPolicy` does with a `uniqueId` that already exists; the clash was found by
  comparing ids, not by importing.
- **Command line only.** Both GUIs still generate attestation-only SCM policies.
- **Verified live on 2026.4.1 (2026-11-30).** Run over the 257 check texts of the
  Windows 11 STIG V2 R9 policy stored on that server, the generator drafts 92 registry
  checks (7 of them accept a missing value) and leaves 165 attestations. `ImportPolicy`
  accepted the generated YAML and the server stored 257 rules and 257 data sources, 92 of
  them `!scm.registry` (the source written twice for a "may be missing" rule is stored
  once). Before the import, reading the 92 values on a Windows 11 workstation predicted 26
  passes and 66 failures; after `AssignToEntity` and `PollNowAndEvaluate`, SCM reported
  exactly those 26 Passed and 66 Failed, rule for rule, the 165 attestations Failed, and
  no row in `Orion.PolicyEngine.AssignedRuleError`. That trial ran before the "not
  applicable" exclusion was added; with it, the same 257 check texts draft 81 registry
  checks (6 accept a missing value), a subset of the 92 that were evaluated.
- **Converted from the DISA packages (2026-11-30).** The Windows Server 2022
  STIG V2 R10 XCCDF file drafts 69 registry checks out of 278 rules, and the Windows
  Server 2025 STIG V1 R3 file drafts 65 out of 291; 5 in each accept a missing value. A
  second, looser reading of the hive, path, value name and number in each check text
  agreed with every draft. Before the exclusion the counts were 86 and 79: the 17 and 14
  rules now left as attestations apply only to domain controllers, only to member
  servers, only to Desktop Experience installations, or carry another stated exception.
- **The Windows Server 2022 conversion, verified live on 2026.4.1 (2026-11-30).**
  Converted with `--suffix _v2`, the policy was accepted by `ImportPolicy` and stored as
  278 rules, 69 of them `!scm.registry`. Assigned to three Windows Server 2022 agent nodes
  and evaluated, it reported 22, 20 and 22 registry rules Passed and 47, 49 and 47 Failed,
  all 209 attestations Failed on each node, and no row in
  `Orion.PolicyEngine.AssignedRuleError`. Each of the 207 registry verdicts was compared
  with the value the agent collected for that rule
  (`Orion.SCM.Results.ElementMetadata` joined to `Orion.SCM.Results.ElementContents`) and
  all 207 agree: a collected number equal to the expected one passed, any other number
  failed, and a missing key or value failed unless the STIG accepts a missing value, in
  which case it passed (5 rules on each node). Most failures, 42 or 43 per node, were a
  key or value that does not exist.
- **The Windows Server 2025 conversion, verified live the same way (2026-11-30).**
  Converted with `--suffix _v2`, it was stored as 291 rules, 65 of them `!scm.registry`.
  On two Windows Server 2025 agent nodes it reported 18 registry rules Passed and 47
  Failed on each, all 226 attestations Failed, and no row in
  `Orion.PolicyEngine.AssignedRuleError`. All 130 registry verdicts agree with the
  collected values, including the 5 rules per node that passed on a missing value; 42 of
  the failures per node were a key or value that does not exist.
- **Unverified for both server policies:** the collected values against a direct registry
  read on those servers (the Windows 11 trial above had one; here the account running the
  check had no remote registry access), and any other Windows STIG.

Also settled live since 2.2.1: a policy from the current build (the Windows Server 2022
SCAP benchmark, single-quoted probe) evaluated to Failed for all 216 rules on a Windows
Server 2022 agent node, and the Windows Server 2025 policy did the same for its 291 rules
on two Windows Server 2025 agent nodes. A node polled over WMI without an agent is marked
"Agent missing" by SCM and its rules stay Unknown, so assign to the agent-polled node.

## What changed in 2.2.1

2.2.1 (2026-11-29) changes one default in both editions, after a read-only check of what
earlier imports left on a live 2026.4.1 server.

- **A classic Cisco IOS STIG is scoped by Vendor alone, with a warning.** The Tentative
  `MachineType LIKE '%IOS%'` pattern is gone. On that server the two classic IOS nodes
  report the hardware model as `MachineType` (`Cisco 1941K9` for a 1941 router,
  `Catalyst 37xx Stack` for a 3750-X stack), not the operating system, so `%IOS%` selected
  no node. The scope is now `(Vendor = 'Cisco')`, and every run logs a warning that this
  reaches routers and switches alike and names `--machine-type` / `-MachineType` (for
  example `'Cisco 19%'`) or `--node-where` as the way to narrow it. This is also what an
  API import stored before: the server rebuilds the SQL from the typed criteria and
  dropped the `MachineType` condition. The IOS-XE, IOS-XR, NX-OS and ASA patterns are
  unchanged and still Tentative, because that server has no such device.
- **Consequence to plan for.** A Router STIG imported with the default scope is evaluated
  against Cisco switches too. On the checked server both IOS Router reports ran against
  the 3750-X stack as well as the router.

Also observed in that check, none of it changing the tool:

- All six IOS Router reports of 2.1.0's three-mode import (`_v1`, `_v2`, `_v3`) were still
  enabled and cached, 35 NDM and 92 RTR rules each, 381 tool-owned rules with none
  orphaned. `Cirrus.PolicyRules.Pattern` is empty for a blocks-mode rule, whose patterns
  are multi-line, so an empty `Pattern` column is not a missing pattern.
- Heuristic and blocks rules pass or fail on the STIG's example values (`logging x.x.x.x`,
  `router bgp xx`, `ip vrf CUST1`), as the drafts notes say. Their results are not
  compliance results until the patterns are reviewed.
- Four generated SCM policies (Windows Server 2022 and 2025, Windows 11, and a Windows
  Server 2022 SCAP benchmark) hold one `Orion.PolicyEngine.DataSource` per rule and every
  rule has its condition, check text and fix text.
- **The Windows probe reports Failed, verified live (2026.4.1, 2026-11-30).** The
  generated Windows Server 2022 policy (278 rules, imported by a pre-2.0.0 build, so
  with the double-quoted `Write-Host` probe) was assigned to a Windows Server 2022 node
  with a connected agent and evaluated on demand. About 90 seconds later
  `Orion.PolicyEngine.AssignedPolicy` showed 278 evaluated, 278 failed, none passed or
  unknown, every `Orion.PolicyEngine.AssignedRuleDataSource` row had `Status` 1 (polled),
  and `Orion.PolicyEngine.AssignedRuleError` held no row for the node. A current-build
  policy was checked afterwards (see 2.3.0). **Unverified:** any Linux node.
- **Unknown on the other assignment was a polling failure.** The assignment found before
  that test, on a node whose agent was disconnected, reported every rule Unknown with
  `scm.PollingError`, "Polling job timeout". That is the case
  [Why un-reviewed SCM rules show Failed](#why-un-reviewed-scm-rules-show-failed) warns
  about: Unknown there was not a review state.
- **`AssignToEntity` accepted `null` for `data`.** The call was
  `AssignToEntity(5, <node Uri>, null)` followed by `PollNowAndEvaluate(5, <node Uri>)`,
  both answering HTTP 200 with `null`, and `Metadata.VerbArgument` on that server lists
  the same arguments in the same order as the 2026.2 contract. **Unverified:** what the
  console itself sends as `data`, and whether any other value changes the assignment.
- Two SolarWinds built-in policies on that server share one rule `UniqueId`, so the
  server does hold the same rule id under two policies. **Unverified:** whether
  `ImportPolicy` accepts such a file, since those policies were not imported by this tool.
- The SWIS endpoint on 17774 answered an unauthenticated request with
  `WWW-Authenticate: Basic realm="SWIS", Bearer realm="SWIS"`, and a Bearer token was
  accepted for queries and for the Invoke calls of this check, which is the header
  `--api-token` / `-ApiToken` sends. The check itself used direct SWIS calls, not the
  tool's own sign-in, so the tool's token path was not exercised by it.

## What changed in 2.2.0

2.2.0 (2026-10-15) builds steps 1 and 3 of [pattern-review-task.md](pattern-review-task.md):
the pattern-drafts file gains the members a reviewer needs, and a script runs the review
with Claude. Nothing changes for a run without a drafts file; the import payloads and the
console file are unchanged for every rule a drafts entry does not scope to a config block.

- **Pattern-drafts schema 2** (`disa-stig-tool/pattern-drafts/2`, both editions). Three new
  members per rule, all optional: `confidence` (`low`, `medium` or `high`),
  `review_reason` (why the reviewer decided as it did) and `config_block`
  (`{"start", "end", "type": "Like"|"Regex", "must_exist"}`), which maps onto the rule's
  `ConfigBlockStart`, `ConfigBlockEnd`, `ConfigBlockPatternType` and `ConfigBlockMustExist`
  so a pattern can be scoped to a stanza (every interface, every VTY line). The members
  already existed on the rule object and in both file writers; nothing set them before.
  `--pattern-drafts` validates them with the rule named (a confidence outside the three
  values, a `config_block` without a `start`, a type other than Like or Regex), and the
  rule's Comments note carries the confidence and reason into NCM after the drafts note:
  `PATTERN FROM DRAFTS FILE: <note> Review confidence: medium. Review reason: <reason>`.
  `--write-pattern-drafts` emits schema 2, writing the three members only when they are
  set, and a schema-1 file still loads; any other schema string is refused.
- **`pattern_review.py`: the review task as a batch script** (Python edition only; it
  needs the `anthropic` package, which brings `pydantic`). It reads a drafts file, builds
  one request per rule (the contract from the design document as the system prompt, the
  V-230158 worked example as a user/assistant pair, then the rule's id, title, STIG id,
  check text, Fix Text and current draft), submits them as one Message Batch keyed by rule
  id with structured output (a Pydantic model of the rule entry: `outcome`, `skip`,
  `advanced`, `must_exist`, `patterns`, `config_block`, `note`, `confidence`,
  `review_reason`), and writes `reviewed.json` in schema 2 with the batch's raw results
  beside it as `reviewed.batch-results.jsonl`. Every note starts with
  `reviewed <date> by <model> (prompt <hash>, pattern_review <version>)`, the file's
  `review` object repeats the model, prompt hash, date, batch id, the rules a fallback
  model answered and the rules that failed, and an existing output file is never
  overwritten. Default model `claude-opus-5-5` at effort `high`, adaptive thinking (the
  model's default; the script sends no `thinking` parameter). A rule the batch answers
  with a refusal is re-sent on its own with `fallbacks: "default"` under the
  `server-side-fallback-2026-07-01` beta, because the Batches API rejects that parameter;
  the note then names the model that answered. `--dry-run` prints the system prompt, the
  worked example and every per-rule prompt without a client; `--no-wait` submits and
  prints the batch id, `--batch-id ID` collects a batch submitted earlier; `--rules` and
  `--limit` narrow a run. `REVIEWED.json --score LABELLED.json` compares two
  pattern-drafts files pattern by pattern and counts exact matches, equivalent patterns
  (a Like literal and the Regex that escapes it, whitespace and case aside) and
  disagreements by the reviewed file's `outcome` class, which is the measurement step 4
  of the design needs. `test_pattern_review.py` covers the prompt builder, the scorer and
  the schema round trip into the tool through a fake client; no test calls the API, and
  the round-trip tests skip where `pydantic` is not installed.

## What changed in 2.1.0

2.1.0 (2026-10-15) accepts a **zip of SCM compliance policies** as an input, in both
editions, which is how SolarWinds delivers policy packs (one `!policy` YAML per policy,
UTF-8 with a BOM and CRLF, no XCCDF inside). Earlier builds refused such a zip with "no
XCCDF benchmark found inside".

- **Routing.** A zip whose `.yaml`/`.yml` members are tagged-YAML policies is an SCM input
  like a single policy file: `parse` lists every policy, `import` sends each member's text
  verbatim to `ImportPolicy`, `convert` (and the GUI's Local File Conversion Only) unpacks
  the members next to the zip **byte for byte** under sanitized copies of their names, for
  the console's Settings → SCM Settings → Policies → Import or a later `import`. Members
  that are not policies (PDFs, a JSON collection profile, other YAML) are skipped with a
  warning; a zip with no policy member is refused, and so is one that mixes policy YAML with
  XCCDF `.xml` or nested zips (one input is one module). A STIG package has no YAML members
  and is read as before.
- **Collisions.** Every member's name and `uniqueId` are checked before the first
  `ImportPolicy` call, so a pack that collides with a policy already on the server
  (including the built-in ones, which the message now says) is refused whole, nothing
  half-imported. `ImportPolicy` has no transaction and this tool never deletes an SCM
  policy, so a failure after that point stops the run and names the policies already
  created.
- **Console file: placeholder pattern.** A simple-mode rule in the `.ncm-report.xml` now
  carries one `MultiLineRulePattern` (`PatternType` Regex, empty `Pattern`, `Criteria`
  true) instead of an empty `<MultiLineRulePatterns />`. Every console export examined,
  including a 2026.4 file confirmed importable, has that shape, and the empty list was
  the one structural difference between the tool's file and those exports. The API
  payloads are unchanged. Unverified: whether this alone makes the console accept the
  file.
- **`audit` command / `-Audit`** (read-only). Given a STIG package, a report name
  (`--name` / `-Name`), or both, it looks up on the server what each NCM compliance
  table holds for the names and ids the tool would generate: `Cirrus.PolicyReports`,
  `Cirrus.PolicyAssignment`, `Cirrus.Policies`, `Cirrus.PolicyRuleAssignment` and
  `Cirrus.PolicyRules`, the last by generated id, by generated name and by
  `Owner = "DISA STIG Conversion Tool"` across every run. Rules the tool created that no
  policy references are listed as orphans: a server can keep a rule although its
  `AddPolicyRule` answer was an error, and such a rule carries a server-assigned id the
  id-based collision check cannot see. Nothing is created, changed or deleted.
- **JSON objects take the server's own shape and names.** Read live on 2026.4.0 with
  `GetPolicyRule`, `GetPolicy` and `GetPolicyReport`: the server's JSON members are not
  the published 2026.2 contract's. A rule carries `ID` and `Name` (not `RuleId` and
  `RuleName`) and no `IsConfigBlockPatternRegEx`; a policy carries `ID`, `Name`,
  `SelectionCriterias`, `AssgnedPolicyRulesList` and `AssgnedPolicyRules` (sic); a
  report carries `Policies` (not `AssignedPolicies`). That is why the JSON route failed:
  the server never saw a rule name and its own `AddPolicyRule` threw
  `ArgumentNullException` from `Regex.IsMatch`. Before the first probe both editions
  now read one existing rule, policy and report back and send every JSON object in the
  server's member order under the server's names (members are matched by name, then by
  stem: `RuleId` → `ID`, `AssignedPolicies` → `Policies`), filling members the tool has
  no value for with an empty value and dropping members the server does not show; the
  run log lists what was renamed, filled and dropped. The XML-string routes stay as
  documented fallbacks, although the fault bodies show the endpoint never converts a
  JSON string to a contract type. Unverified until the next live run.
- **`--mode blocks`: the check text's configuration examples become the rule.** With the
  read-back fixed both Cisco IOS Router reports imported and verified (127 of 127 rules),
  and the operator rebuilt one rule by hand the way they wanted all of them: the
  configuration example blocks the STIG check shows as an **Advanced Config Search**,
  one "must contain" block each, AND-joined, alerting when a block is not found, and the
  Fix Text in the Remediation field. That is what `--mode blocks` (the GUI's third mode)
  now generates: `extract_config_blocks` keeps runs of configuration lines (a lower-case
  first word or a known CLI keyword, no sentence punctuation, no prose markers such as
  "verify", "if the", "this is a finding"), drops ellipsis lines, and breaks a block at
  a blank line or prose; each block is one `MultiLineRulePattern` (`Like`, `Criteria`
  true, `Condition` AND after the first), `AdvancedMode` true, `PatternMustExist` true.
  The values in the blocks are the STIG's examples (`x.x.x.x`, `2001::1:0:22/64`,
  `FILTER_IPV6`), so every such rule is a draft and its note says so; a check with no
  configuration lines keeps the sentinel. The Remediation field carries the Fix Text
  under a `Fix Text:` heading with the CCIs last; the Comments keep the identifiers, the
  note, the description sections and the check text. `ExecuteScriptAutomatically` stays
  false. SCM policies are unchanged. **Verified live on 2026.4.0 (2026-10-15):** the
  Cisco IOS Router package imported through the API in all three modes side by side
  (`_v1` manual, `_v2` heuristic, `_v3` blocks), 127 of 127 rules each, and the
  console's export of the blocks report carries the 216 pattern blocks of its RTR
  policy unchanged, multi-line patterns, AND conditions and all. On that package
  heuristic mode drafted 15 of 92 RTR rules; blocks mode gave 91 of 92 an Advanced
  Config Search.
- **Pattern drafts: a file for a reviewer or an automated task.** `--write-pattern-drafts
  FILE` writes, for every rule a run built, its id, title, STIG id, check text, Fix
  Text, where its pattern came from (`sentinel`, `heuristic`, `blocks` or `drafts`) and
  the pattern itself, as JSON (`schema` `disa-stig-tool/pattern-drafts/1`; 2.2.0 writes
  schema 2, which adds `confidence`, `review_reason` and `config_block`, and still reads
  1). Edit a rule's `pattern` (with `type` Like or Regex) or its `patterns` list
  (`pattern`, `type`, `must_contain`, `condition` AND or OR), set `must_exist`, add a
  `note`, set `"skip": true` to leave a rule to the run's mode, and pass the file back with
  `--pattern-drafts FILE` (PowerShell: `-WritePatternDrafts`, `-PatternDrafts`): the
  rules it names follow the file whatever the mode, and their note says so. The file is
  the hand-off point for an automated task that reads each rule's check text and
  proposes real patterns; the tool validates what comes back and names the rule and
  pattern at fault. The design of that task, the per-rule decisions it must make, the
  schema-2 members it needs and how to score it before trusting it are in
  [pattern-review-task.md](pattern-review-task.md).
- **The read-back accepts the server's names; the server rebuilds the scope SQL.** With
  the typed criteria in place the whole NDM report imported (35 rules, the policy, the
  report), and the tool's own verification then rolled it back: it read the tree under
  the published names and the server answered with its own (`Policies`, `Name`,
  `AssgnedPolicyRules`). The read-back now accepts both. The same reply showed the
  stored policy's SQL as `Where (Vendor = 'Cisco')`: the server regenerates the SQL part
  of `NodeSelectionString` from the typed `SelectionCriterias`, so the Cisco
  `MachineType` condition, which lived only in the submitted SQL, is dropped on an API
  import. The verification now warns when the stored scope differs from the submitted
  one; add the MachineType condition in the console under the report's node selection.
  Unverified: whether a second `WebSelectionCriteria` for `MachineType` can carry a LIKE
  pattern (a console-made export shows `MatchType` `=` producing `MachineType = '%IOS%'`,
  which matches nothing).
- **The policy carries the typed node criteria.** With the names and the comma rule in
  place all 35 rules of the NDM report were created; `AddPolicy` then failed behind an
  opaque `NcmFaultContract` with `SelectionCriterias` sent null, the one member the
  tool had no value for. The policy now carries `NodeSelectionCriterias` (the server's
  `SelectionCriterias`): the same Vendor criterion and Id as the picker XML in
  `NodeSelectionString`, `CriteriaType` 2. Unverified until the next live run.
- **No comma in a generated name.** With the server's member names in place the first
  rule imported; the second was refused by NCM's own validator with "Policy name
  contains comma character" (the rule name, despite the wording), and the rollback
  removed the first. None of the 3,126 names that server holds has a comma, so every
  comma in a rule, policy or report name becomes " -", the punctuation NCM's own names
  use most. The exact title stays in the rule Comments.
- **Rule names are cut to 200 characters, policy names shortened past 100.** The NCM
  business-layer log of the same server shows the console import of the generated file
  dying on its third rule with SQL error 2628, "String or binary data would be
  truncated in table NCM_PolicyRules, column Name": the generated `V-<id> [severity]
  <title>` names ran to 212 characters, and a 184-character one is stored, so
  `RULE_NAME_LIMIT` is 200. The two rules before it stayed in the rules library with no
  policy, with `Owner` rewritten to the importing account; `audit` therefore also finds
  tool-created rules by their `DISA STIG` grouping. The policy name's column width is
  not published and SolarWinds' longest shipped name is 64, so a generated policy name
  over 100 characters becomes `<title> V<version> R<n>` plus the suffix; names that fit
  are unchanged, and the full release text stays in the policy Comments.
- **Import summary in the log view.** After every NCM run the summary pane (and the run
  log) says how each report reached the server (`imported via API, per item (JSON
  contract objects)`, `imported via API, one nested AddPolicyReport`, or
  `console-importable file written`) with its server id and its policy and rule counts,
  then an `NCM totals:` line of reports, policies and rules imported and verified against
  what the package holds. Offline conversion gives the same totals for the files
  written. Every SCM run lists each policy's name, PolicyID and number of rules defined,
  then an `SCM totals:` line.
- **`--log-body-limit CHARS` / `-LogBodyLimit`.** Debug-level request, response and
  HTTP error bodies were always cut to 4 KB; `0` now writes them whole, and the whole
  SWIS fault document (not only its `Message`) is logged at debug level.
- **Unverified on a live server:** the import path for the files of such a pack. The
  payload is unchanged (the member text, as a single file always was), only the way it
  reaches the tool is new. The files carry `builtIn: true`; that column is read-only on
  the server and the doc records as unverified whether an import honours it.

## What changed in 2.0.0

2.0.0 (2026-10-09) was built in four slices; both editions changed together. All of it is
covered by the offline tests, and none of it has been exercised against a live server yet,
which is what [How to test](#how-to-test-on-a-live-server) is for.

1. **Run log and security.** Every run writes a [run log](#run-log) (one line per decision
   and per SWIS call, secrets redacted). XML with a DTD is refused, so external entities
   are never resolved, and the PowerShell edition honours the declared encoding. The SCM
   probe is a single-quoted literal over a validated id, so STIG text never becomes script
   source. Every generated file name goes through one sanitizer.
2. **Import reliability.** Any failure during an import (timeouts, bodies that are not JSON,
   not only HTTP errors) is logged and rolled back in both editions. Only the two documented
   HTTP 400 rejections move on to another wire format. The account's NCM role is checked
   before the first write, a refused `StartCaching` or `UpdateReportStatus` is reported
   without stopping the run, a pinned certificate is enforced on every PowerShell call
   (5.1 and 7), `IN @ids` is probed before any decision rests on it, and the read-back
   compares policy and rule counts and rule names with what was submitted.
3. **Scope, Linux and versions.** Linux STIGs route to SCM with an Unverified probe and a
   `--scm-probe-template` override. Cisco STIGs are scoped by a Tentative `MachineType`
   pattern per platform, an unrecognized network STIG is refused instead of defaulting to
   Cisco, and an import counts the scoped nodes first. Every name and id seed carries a
   version suffix (`_v1`), so a new release imports beside the old one with `--suffix _v2`.
4. **Content fidelity.** `--mode heuristic` reads a check's polarity ("If ip source-route
   is configured, this is a finding" drafts a must-not-exist rule) and keeps the sentinel
   when the text is not plain. The Fix Text moved from the remediation script into the
   rule comments under `Fix:`; the script is left empty. Every Rule of a Group is read,
   with its legacy ids, its Group's SRG id and every description section. Duplicate
   benchmarks keep the highest release, two levels of nested zips are read, zip members
   are size-capped, and every skipped member is a warning. YAML escapes the characters
   JSON leaves raw, missing or unrecognized severities become medium with a warning, rules
   without an id get a deterministic one, the PowerShell edition cuts names without
   splitting a surrogate pair, the Python console file keeps its `xmlns:xsd`/`xmlns:xsi`
   declarations, `convert -o` names the NCM file too, and both editions write SCM files
   with LF. Generated SCM rules still report Failed rather than Unknown
   ([why](#why-un-reviewed-scm-rules-show-failed)).

Upgrading from 1.x: every 2.0.0 name and id carries the suffix, so nothing imported by an
earlier build is touched or matched; see [the upgrade workflow](#version-suffix-and-the-upgrade-workflow).

## How to test on a live server

Run these against a lab server first. Keep each run's log (`--log-file`), since most of
the checks read it.

1. **Convert offline.** `python disa_stig_tool.py convert U_Cisco_IOS-XE_Router_Y26M07_STIG.zip --log-file convert.log`
   (PowerShell: `.\disa_stig_tool.ps1 -Convert -Path <zip> -LogFile convert.log`). Expect
   one `.ncm-report.xml` per benchmark, each name ending in `_v1`, and exit code 0. Repeat
   with `--mode heuristic` into another folder.
2. **Inspect the files.** In each `.ncm-report.xml`: the root carries `xmlns:xsd` and
   `xmlns:xsi`; every `PolicyRule` has `<RemediateScript />`,
   `<RemediateScriptType>CLI</RemediateScriptType>` and
   `<ExecuteScriptAutomatically>false</ExecuteScriptAutomatically>`, and its `Comments`
   end with `Fix:` and the STIG's Fix Text; the `NodeSelectionString` ends in
   `SQL:Where (Vendor = 'Cisco' AND MachineType LIKE '%IOS-XE%')`. In the heuristic files,
   find rules with `<PatternMustExist>false</PatternMustExist>` and read their comments'
   `Polarity:` line against the check text. In `convert.log`, look for `WARN` lines: each
   names a skipped member, a dropped duplicate benchmark or a defaulted severity.
3. **Import with `--disabled` into the lab.** `python disa_stig_tool.py import <zip> --host <lab> --user <user> --disabled --log-file import.log`.
   The report is created `Disabled` and nothing is cached.
4. **Check the log.** The `scope` lines give the node count for each report's scope and
   the `Vendor, MachineType` sample (up to 25 rows with counts). Confirm the Tentative
   pattern matches your devices' `MachineType` values; if it does not, remove the import
   (step 6) and rerun with `--machine-type`. Then check the `verify` lines (stored policy
   and rule counts equal to what was sent), that there is no `ERROR` line, and the last
   line's summary (exit code 0, files, SWIS calls, warnings).
5. **Test the rules.** `python disa_stig_tool.py test <zip> --config-id <ConfigID> --limit 0 --mode heuristic --host <lab> --user <user>`
   with a backed-up config of a compliant device (`SELECT ConfigID, NodeID, ConfigType,
   DownloadTime FROM NCM.ConfigArchive ORDER BY DownloadTime DESC`). A drafted
   must-not-exist rule that flags a compliant config is the Unverified substring case
   described under [heuristic mode](#how-stig-fields-map-to-ncm).
6. **Remove it.** `remove --name "<zip name> - <benchmark id>_v1" --dry-run`, read the plan,
   then repeat with `--yes`. The log's `remove` lines list what was deleted and kept, and
   `SELECT PolicyReportID, Name FROM Cirrus.PolicyReports WHERE Name LIKE 'U_Cisco%'`
   no longer returns the report.
7. **Windows SCM.** Import a Windows Server STIG with `--mode heuristic`, then
   `evaluate --policy-id <printed PolicyID> --node-id <one agent node> --dry-run`, read the
   plan, and run it without `--dry-run`. Expect the node evaluated within the wait, the
   registry checks split into passed and failed, every attestation failed, and no rule
   evaluation errors; `evaluate --no-poll` afterwards reads the same counts.
8. **Linux SCM.** Convert or import one RHEL or Ubuntu STIG and follow
   [Testing Linux STIGs in SCM](#testing-linux-stigs-in-scm) on one test node: the intended
   state is `Orion.PolicyEngine.AssignedRule.Status` `2` (failed); `0` or rows in
   `Orion.PolicyEngine.AssignedRuleError` mean the probe did not collect on Linux.
9. **The `_v2` upgrade path.** Import the same package again without `--suffix`: it must
   be refused before anything is written, naming what collided and suggesting `_v2`. Import
   it with `--suffix _v2 --disabled`, check that both reports exist with different
   `PolicyId`s and rule ids, remove the `_v1` report as in step 6, and check that the
   `_v2` report still holds all its rules.

## The GUI

```
python disa_stig_tool.py          ← no arguments (or a double-click on Windows) opens the GUI
```

One window: server IP/FQDN + SWIS port, username/password, an **API token** field
(platform 2026.4+, used instead of a username and password — see
[Connection](#connection)) or a **Login with current Windows user** checkbox, with a
**live connection status line** beneath them, a file list
taking **up to 10 STIG files per batch** (zip, xccdf `.xml`, `.xsl`, SCM policy
`.yaml`/`.scm-policy.yaml`, a legacy policy `.scm-profile`, or a URL), the
**Compliance target** dropdown, the **NCM node scope** box (`auto`, or a WHERE clause like
`--node-where`), the **Rule mode** dropdown (`--mode`: *manual*, *heuristic*, which drafts
NCM patterns and, for a Windows SCM policy, registry checks, or *blocks*), a
**Import the NCM report disabled (no caching) so it can be reviewed first** checkbox
(the CLI's `--disabled` / PowerShell's `-ImportDisabled`), a **Name suffix** box (`_v1`
by default, the CLI's `--suffix`) and an **Import even when the NCM node scope matches no
node** checkbox (`--allow-empty-scope`). The GUIs use the default SCM probe for the
detected OS; a probe template is a CLI option. A batch
imports into **one module only — NCM or SCM, never both**: the first file selected
locks the module (a notice says so), and files of the other kind are skipped with a
message rather than misprocessed.

Buttons carry their outcome as color: **Test Connection** turns green on success, red
on failure, and **yellow** when connected but limited — a pre-2023.1 SWIS version
(the mismatch is written to the log) or the NCM/SCM entities not readable by the
account. **Import** and **Local File Conversion Only** turn green when everything
completed, yellow on a partial result, red on failure. Successful imports print a
green **SUCCESS** line with the report/policy name; errors are prefixed `[NCM]` or
`[SCM]`. The detailed log is hidden by default behind a **Show detailed log** button
and expands automatically when there is an issue. The path of the [run log](#run-log)
is shown at the bottom of the window and in the summary when the window opens and after
every batch; `python disa_stig_tool.py gui --log-file PATH --log-level debug` (or
`disa_stig_tool.ps1 -LogFile PATH -LogLevel debug`) chooses where it goes.

**Verify TLS certificate is on by default**; **Trust server certificate…** fetches the
certificate SWIS presents (the stock self-signed `SolarWinds-Orion` one), shows its
SHA-256 fingerprint, and pins the session to exactly that certificate — held in
memory only, like the credentials. A pinned certificate is checked even when the
verify box is cleared ([Security rules](#security-rules)).

## Offline conversion — no server connection

When the machine running the tool cannot reach the SolarWinds server, the same
conversions run without connecting at all — point at the file or URL and convert:

```bash
python3 disa_stig_tool.py convert U_Cisco_IOS_Router_Y26M07_STIG.zip
```

(or the **Local File Conversion Only** button in the GUI; `build` is an alias — the PowerShell edition uses `-Convert`).
The outputs are the exact payloads the API import would have sent:

- **NCM** → one `.ncm-report.xml` per benchmark, byte-matched to a real console
  export — import with Compliance → Manage Policy Reports → **Import** in the web
  console.
- **SCM** → one `.scm-policy.yaml` per benchmark (the `!policy` YAML document) — import
  through the console, or later with this tool's `import` against the file.
- **A zip of SCM policies** → its policy members, unpacked next to the zip byte for byte
  (they are already the import payload), under sanitized copies of their names.

The repository's SCM documentation names no file extension for compliance policies,
and the policies SolarWinds publishes are plain `.yaml`, so the tool writes
`.scm-policy.yaml`. Earlier builds wrote the same YAML as `.scm-profile`, but that
extension belongs to SCM **collection profiles**: UTF-16 JSON documents that define what
SCM collects and carry no compliance rules
([SCM profile audit](../../docs/modules/scm-profile-portability-audit.md)). On input the
tool classifies a `.scm-profile` by its content. Policy YAML from an older build is still
imported, with a note asking for the file to be renamed; a JSON collection profile is
refused with a pointer to SCM's profile import (`Orion.SCM.Profiles.ImportProfile`), since
it is not a compliance policy. A policy `.yaml` exported as UTF-16 is decoded either way.

Build the Windows executable on a Windows machine:

```bat
pip install pyinstaller
pyinstaller --onefile --windowed --name DISASTIGConversionTool disa_stig_tool.py
```

(the exe lands in `dist\`). Two optional
packages unlock extras and can be installed before building so PyInstaller bundles them:

- `requests` + `requests-negotiate-sspi` — required for the "current Windows user"
  login (SSPI produces the Negotiate token; Windows only). Without them the checkbox
  reports what to install; username/password login always works.
- `tkinterdnd2` — drag-and-drop onto the window. Without it, Browse does the same job.

Dropping or browsing to the `.xsl` works — it is only the display stylesheet, so the
tool silently reads the `*-xccdf.xml` benchmark next to it.

## The CLI

```bash
# 1. Fetch the package from DISA's public mirror (or download it in a browser)
python3 disa_stig_tool.py download U_Cisco_IOS_Router_Y26M07_STIG

# 2. See what is inside before touching a server
python3 disa_stig_tool.py parse U_Cisco_IOS_Router_Y26M07_STIG.zip --rules

# 3. Dry-run the generated rules against a real config. Creates nothing on the
#    server and needs only the WebDownloader role.
export SWIS_PASSWORD=…
python3 disa_stig_tool.py test U_Cisco_IOS_Router_Y26M07_STIG.zip \
    --host orion.example.com --user admin --config-id <ConfigID>
#    or, on platform 2026.4+, with an API token instead of a user and password:
export SWIS_API_TOKEN=…
python3 disa_stig_tool.py test U_Cisco_IOS_Router_Y26M07_STIG.zip \
    --host orion.example.com --api-token --config-id <ConfigID>

# 4. Import: creates the report, its policies and rules, and starts compliance caching
python3 disa_stig_tool.py import U_Cisco_IOS_Router_Y26M07_STIG.zip \
    --host orion.example.com --user admin

# and, if it needs undoing: preview, then delete (the name ends in the version suffix)
python3 disa_stig_tool.py remove --name "U_Cisco_IOS_Router_Y26M07_STIG - Cisco_IOS_Router_NDM_STIG_v1" \
    --host orion.example.com --user admin --dry-run
python3 disa_stig_tool.py remove --name "U_Cisco_IOS_Router_Y26M07_STIG - Cisco_IOS_Router_NDM_STIG_v1" \
    --host orion.example.com --user admin --yes
```

`remove` takes the exact report name, suffix included. When no report has that name, the
error lists the reports whose names start with it, so a name given without its `_v1` is
answered with the names it probably meant.

`remove` undoes an import completely without reaching anything another report uses. It
reads the report's tree (`GetPolicyReport` with `exportFlag` true, plus the
`Cirrus.PolicyAssignment` and `Cirrus.PolicyRuleAssignment` link tables), deletes the
report row with `DeletePolicyReports(ids, false)`, then the report's policies with
`DeletePolicies(ids, false)`, then their rules with `DeletePolicyRules(ids)`. A policy
that another report is still assigned to is kept, and so is a rule that a policy not
being deleted still uses; each kept object is printed with the report or policy that
still references it. `deleteChildren` is never sent as true, because that flag reaches
children other reports share. `--dry-run` prints the same plan and deletes nothing, and
the deletion needs `--yes`. Afterwards the tool reads the ids back and reports anything
still present. `--delete-children` is accepted for compatibility and ignored. Earlier
builds of `remove` deleted only the report row and left its policies and rules orphaned;
those orphans have no report left to find them by, and this tool does not search for
them.

### Evaluating an SCM policy

```bash
# Import a Windows STIG with registry checks, then assign it to two agent nodes,
# evaluate it now and read the results (the PolicyID is printed by the import)
python3 disa_stig_tool.py import U_MS_Windows_Server_2022_V2R10_STIG.zip --mode heuristic \
    --host orion.example.com --api-token
python3 disa_stig_tool.py evaluate --policy-id 12 --node-id 40 --node-id 43 \
    --host orion.example.com --api-token --csv results.csv

# Later: read the current results of every node the policy is assigned to
python3 disa_stig_tool.py evaluate --policy-id 12 --no-poll --host orion.example.com --api-token
```

(PowerShell: `.\disa_stig_tool.ps1 -Evaluate -PolicyId 12 -NodeId 40,43 -Server
orion.example.com -ApiToken -CsvFile results.csv`.)

`evaluate` works on one SCM policy, given by `--policy-id` or its exact `--policy-name`
(an unknown name is answered with the policies whose names start with it). The nodes are
the `--node-id` values, at most 100, or, without any, the nodes the policy is already
assigned to, up to 100: the assignments are read with `TOP 100`, and when the policy is
assigned to more nodes than that, a warning says how many and that only the first 100
the server lists are evaluated, so pass `--node-id` to choose. A `--node-id` node outside
those 100 rows is checked for an assignment on its own, so it is never assigned twice.
In PowerShell, several NodeIDs are one comma-separated value (`-NodeId 40,43`); a second
value after a space (`-NodeId 40 43`) is refused rather than dropped. Every node is looked
up before anything is written: an unknown NodeID stops the run, and a node that is not
polled by an agent (`Orion.Nodes.ObjectSubType` other than `Agent`) gets a warning,
because SCM left such nodes Unknown on the server this was checked against.

Then, unless `--no-poll`: `AssignToEntity(policyId, nodeUri, null)` for each node the
policy is not yet assigned to, and `PollNowAndEvaluate(policyId, nodeUri)` for every
node. The command waits up to `--wait` seconds (600 by default, at most 7200; `0` does not
wait), checking every 30 seconds. A node counts as evaluated when the newest
`Orion.PolicyEngine.AssignedRule.LastUpdate` of its rules is later than it was before the
evaluation started; on 2026.4.1 a re-evaluation of an already-evaluated node kept every
status and moved `LastUpdate` forward for all of the node's rules at once, two to three
minutes after `PollNowAndEvaluate` in the runs observed, while a new assignment shows every rule Unknown until
its first evaluation. `--dry-run` prints which nodes would be assigned and evaluated and
changes nothing; `--no-poll` assigns nothing and starts nothing, and only reads: a node
the policy is not assigned to is skipped with a note, and when none of the nodes is
assigned the run stops with an error.

The report, per node:

```
node 41 <caption>: 21 passed, 270 failed, 0 unknown of 291 rule(s), evaluated 2026-12-07 04:10:59.295 (server time)
  registry checks: 21 passed, 44 failed, 0 unknown
  manual-review attestations: 0 passed, 226 failed, 0 unknown
```

followed by rule evaluation errors (their titles and counts) and the node's SCM polling
errors when there are any, then the totals. A status other than passed, failed and
unknown (a disabled or waived rule, for example) is counted under the name the server
gives it. **Unverified:** the schema describes `StatusName` as localized, and the counts
match the English names `Passed`, `Failed` and `Unknown`; only an English console was
checked. A rule is a **manual-review attestation** when it is the probe this tool
generates (a `!matches` condition whose expression is `<V-id> reviewed: True`, whatever
its source, so a `--scm-probe-template` policy counts too), a **registry check** when its
condition otherwise reads `!scm.registry`, and **other** otherwise (a rule made by hand or
a built-in one). Attestations fail by design until an engineer reviews each rule
([Why un-reviewed SCM rules show Failed](#why-un-reviewed-scm-rules-show-failed)), so a
failed rule is a compliance result, not an error: the exit code is 0. It is non-zero when
the wait ran out before every node was evaluated; the results printed for those nodes are
then the previous evaluation's, and `evaluate --no-poll` reads them later.

`--csv FILE` writes UTF-8 without a byte-order mark, CRLF line ends, every field quoted,
with the columns `NodeID, Node, RuleID, DisplayId, Rule, Kind, Status, Enabled,
DetailsUrl` (`DetailsUrl` is the console path of that rule's result on that node). A field
that starts with `=`, `+`, `-`, `@`, a tab or a carriage return gets a leading `'`, so a
spreadsheet does not run a rule name as a formula. Both editions write the same bytes.

`evaluate` reads results, never the collected values themselves (see
[Security rules](#security-rules)): to see which value a failed registry check found, open
the rule's `DetailsUrl` in the web console.

### CLI parameters in both editions

| Python (`disa_stig_tool.py <command>`) | PowerShell (`disa_stig_tool.ps1`) | Meaning |
| --- | --- | --- |
| `convert` / `build <path>` | `-Convert -Path <paths>` | Offline conversion to console-importable files |
| `import <path>` | `-Server <host> -Path <paths>` | Import over SWIS |
| `test <path>` | `-Test -Server <host> -Path <paths>` | `TestRule` dry run; creates nothing |
| `remove --name <n>` | `-Remove -Name <n> -Server <host>` | Undo an import (see above) |
| `evaluate` | `-Evaluate -Server <host>` | Assign an SCM policy, evaluate it now and report per node ([details](#evaluating-an-scm-policy)) |
| `--policy-id N` / `--policy-name <n>` | `-PolicyId N` / `-PolicyName <n>` | The SCM policy `evaluate` works on |
| `--node-id N` (repeatable) | `-NodeId N,N` | Nodes for `evaluate`; default: the nodes the policy is assigned to, up to 100 |
| `--no-poll` / `--wait SECONDS` / `--csv FILE` | `-NoPoll` / `-Wait SECONDS` / `-CsvFile FILE` | `evaluate`: read only; how long to wait (600 by default, `0` does not wait); write one row per node and rule |
| `parse <path>` | none | Summarize a package |
| `download <package>` | none | Fetch a package from DISA's mirror |
| `--name` | `-Name` | Report name base (`<name> - <benchmark id>`) with convert, import and test; the exact report name with remove |
| `--grouping` | `-Grouping` | Folder for reports, policies and rules |
| `--target auto\|network\|server` | `-Target auto\|network\|server` | Module routing for XCCDF input |
| `--node-where` | `-NodeWhere` | NCM node scope (`auto` derives it from the vendor and Cisco platform) |
| `--vendor NAME` | `-Vendor NAME` | The `Vendor` value the nodes report; overrides detection, required for an unrecognized network STIG |
| `--machine-type PATTERN` | `-MachineType PATTERN` | `MachineType LIKE` pattern added to the scope; overrides the Tentative Cisco platform table |
| `--allow-empty-scope` (import) | `-AllowEmptyScope` | Import even when the node scope matches no node |
| `--suffix _vN` | `-Suffix _vN` | Version suffix on every name and id seed (`_v1` by default) |
| `--scm-probe-template FILE` | `-ScmProbeTemplate FILE` | Replace the SCM attestation probe's source block ([Linux testing](#testing-linux-stigs-in-scm)) |
| `--config-type` | `-ConfigType` | Config type the rules scan (`Any`, `Running`, `Startup`, ...) |
| `--mode manual\|heuristic\|blocks` | `-Mode manual\|heuristic\|blocks` | Sentinel, one drafted line, or the check text's configuration example blocks as an Advanced Config Search. For a Windows SCM policy, `heuristic` drafts registry checks (2.3.0); `manual` and `blocks` generate manual-review attestations |
| `--pattern-drafts FILE` | `-PatternDrafts FILE` | Patterns per rule id from a reviewed (or generated) pattern-drafts JSON file; they override the mode for the rules named |
| `--write-pattern-drafts FILE` | `-WritePatternDrafts FILE` | Write the patterns this run produced, with each rule's check text, as a pattern-drafts JSON file to edit and pass back |
| `--disabled` | `-ImportDisabled` | `ReportStatus` `Disabled`, no caching; honored by convert too |
| `--no-cache` | `-NoCache` | Import without `StartCaching` |
| `--no-rollback` | `-NoRollback` | Keep what a failed import created |
| `--config-file` / `--config-id` / `--limit` | `-ConfigFile` / `-ConfigId` / `-Limit` | Inputs for `test` |
| `--dry-run` / `--yes` | `-DryRun` / `-Yes` | Preview or confirm `remove`; `--dry-run` / `-DryRun` also previews `evaluate` |
| `--host` / `--port` / `--user` | `-Server` / `-Port` / `-Username` (or `-WindowsAuth`) | Connection; the password comes from `SWIS_PASSWORD` or a prompt in both |
| `--api-token` | `-ApiToken` | Authenticate with a SWIS API token (platform 2026.4+) instead of `--user` / `-Username`; the token comes from `SWIS_API_TOKEN` or a prompt in both, never the command line |
| `--pin-server-cert` / `--insecure` / `--ca-file` | `-PinServerCert` / `-Insecure` / none | TLS trust |
| `-o` / `--output` | none | Output file for a convert that yields one NCM report or SCM policy (ignored, with a warning, when there are several), or an existing folder to write every converted file into (2.4.0) |
| `--log-file PATH` | `-LogFile PATH` | Where the [run log](#run-log) goes (default below) |
| `--log-level debug\|info\|warn` | `-LogLevel debug\|info\|warn` | Run log detail; `info` by default |

When no `--name` / `-Name` is given, a zip's reports are named `<zip file name> -
<benchmark id>` and a bare `.xml` or a directory's reports take the benchmark title, in
both editions. Every report, NCM policy and SCM policy name then ends in the version
suffix (`<zip file name> - <benchmark id>_v1`), and the files written for them carry it
too. Names are cut to 250 characters, suffix included; the suffix itself is never cut.

`--disabled` imports the report with `ReportStatus` `Disabled` and skips caching, which
is what you want for a 92-rule benchmark that still needs tuning: the report exists and
holds its rules but evaluates nothing until it is switched on. Without it the report
starts evaluating immediately, and the policy cache refreshes on its own at 11:55 PM
daily anyway.

`test` takes either `--config-file <path>` (configuration as text) or `--config-id
<GUID>` (a config NCM already holds — `SELECT ConfigID, NodeID, ConfigType,
DownloadTime FROM NCM.ConfigArchive ORDER BY DownloadTime DESC`), and `--limit` caps how
many rules it evaluates (10 by default, `0` for all). Only the backed-up-config route
expands NCM macros. SolarWinds documents the result as a string without documenting its
shape, so the tool prints it exactly as the server sent it rather than interpreting it.

Add `--pin-server-cert` to trust the server's own `SolarWinds-Orion` certificate for
the session (its SHA-256 fingerprint is printed). `convert`/`build` is the offline
mode described above.

### Node scope (vendor and Cisco platform)

Every generated NCM policy carries a node scope, the `SQL:Where (...)` part of its
`NodeSelectionString`, which is what NCM filters nodes on. Since 2.0.0 (2026-10-09) it is
decided like this, in both editions:

1. `--node-where` / `-NodeWhere` is used exactly as written (combining it with `--vendor`
   or `--machine-type` is refused).
2. Otherwise the vendor is `--vendor`, else the one detected from the file and benchmark
   names. With no vendor at all the STIG is refused, offline `convert` included: a Router
   or NDM SRG, an ESXi STIG or any product the name table does not know no longer
   defaults to `(Vendor = 'Cisco')`.
3. Non-Cisco vendors keep a Vendor-only scope, `(Vendor = 'Juniper')`.
4. For Cisco the platform is read from the package file name plus each benchmark's title
   and source member name, with `-`, `_` and spaces treated alike, so "IOS-XE",
   "IOS_XE", "IOS XE" and "IOSXE" all match. The specific platforms are tried before
   classic IOS:

   | Platform | Matched in the names | Scope added |
   | --- | --- | --- |
   | IOS-XE | `ios xe`, `ios-xe`, `ios_xe`, `iosxe` | `MachineType LIKE '%IOS-XE%'` |
   | IOS-XR | `ios xr`, `ios-xr`, `iosxr` | `MachineType LIKE '%IOS-XR%'` |
   | NX-OS | `nx os`, `nx-os`, `nxos` | `MachineType LIKE '%NX-OS%'` |
   | ASA | `asa` as a word | `MachineType LIKE '%ASA%'` |
   | IOS (classic, only when none of the above match) | `ios` as a word | none: Vendor only, with a warning (2.2.1) |

   **Classic IOS (2.2.1, observed on a 2026.4.1 server).** Its classic IOS nodes report
   the hardware model as `MachineType` (`Cisco 1941K9`, `Catalyst 37xx Stack`), so the
   earlier `%IOS%` matched no node and was removed. A classic IOS STIG is scoped to
   `(Vendor = 'Cisco')`, which reaches every Cisco router and switch; the run warns and
   `--machine-type` with a hardware model (`'Cisco 19%'`) or `--node-where` narrows it.

   **Tentative: MachineType values to be verified against a live server.** Nothing in
   this repository records what `Orion.Nodes.MachineType` holds for the other four
   platforms, and the classic IOS observation suggests it may be a hardware model there
   too. The import logs
   the `MachineType` values the vendor's nodes report (up to 25, with counts), which is
   the check. A Cisco STIG whose platform is not recognized (Cisco ISE, for example), or
   a package whose benchmarks name different platforms, is refused rather than scoped to
   every Cisco node; `--machine-type PATTERN` (or `'%'` for every Cisco node that reports
   a `MachineType`) or `--node-where` decides it instead. `--machine-type` also adds the
   condition for any other vendor.

The resulting fragment uses bare column names, as console exports do:
`(Vendor = 'Cisco' AND MachineType LIKE '%IOS-XE%')`. A single quote in `--vendor` or
`--machine-type` is doubled, and the values must be one line of at most 200 printable
characters. **The console node picker stays Vendor-only**: the `WebCriteria:` XML holds
one `Vendor =` criterion (its value XML-escaped) and the `MachineType` condition lives in
the SQL part alone, so the console's picker view of an imported policy does not show the
platform condition, while the filtering does use it. Reopening and saving the policy in
the console may rebuild the SQL from the picker; **Unverified**, check on the target.

Before an import writes anything, the scope is counted on the server, with the same
condition as SWQL: `SELECT COUNT(NodeID) AS N FROM Orion.Nodes WHERE Vendor = @vendor AND
MachineType LIKE @machineType` for a generated scope (bound parameters, never spliced),
or the `--node-where` text itself, `Nodes.` prefix dropped, for an explicit one. Both
forms are logged. A scope that matches no node is refused, because a report scoped to
nothing evaluates nothing and reads like compliance; `--allow-empty-scope` /
`-AllowEmptyScope` imports it anyway. An explicit NCM WHERE clause is not always valid
SWQL; when the count cannot be run, the run log says so and the import goes on.

### Version suffix and the upgrade workflow

Every report name, NCM policy name and SCM policy name ends in a version suffix,
`--suffix` / `-Suffix`, `_v1` by default and always `_v` followed by digits. The same
suffix is part of the uuid5 seed of every generated id: the NCM `PolicyId` and `RuleId`s
(`stig2ncm-policy:<benchmark id><suffix>`, `stig2ncm:<rule id><suffix>`) and the SCM
policy and rule `uniqueId`s. A different suffix therefore produces entirely fresh names
and ids, which nothing on the server shares with the earlier import.

Before anything is written, the import checks every name and id it would create: report
names (`Cirrus.PolicyReports`), policy names and `PolicyId`s (`Cirrus.Policies`),
`RuleId`s (`Cirrus.PolicyRules`), and for SCM the policy name and `uniqueId` and every rule
`uniqueId` (`Orion.PolicyEngine.Policy`, `Orion.PolicyEngine.Rule`). Any hit refuses the
whole run, names what collided, and suggests the next free suffix: one above the highest
`_v<n>` that any existing name with the same base carries. The id lookups are `IN @ids`
queries over GUIDs and are preceded by the same sanity probe as the rest of the tool.
**Unverified:** whether SCM rejects a rule `uniqueId` that another policy uses is not
documented; the tool checks it so that a new suffix really means fresh ids. The
existing-id snapshot that keeps a rollback from deleting earlier objects stays in place
behind this check, as defense in depth; normally it now finds nothing.

To move to a new STIG release:

1. Import the new release next to the old one with the next suffix:
   `import U_Cisco_IOS-XE_Router_Y26M10_STIG.zip --suffix _v2 --disabled ...`
   (`--disabled` keeps it from evaluating until it has been reviewed).
2. Review the `_v2` report in the console, carry over any rule patterns tuned in `_v1`,
   and enable it (`UpdateReportStatus('Enabled', [ids])` or the console).
3. Remove the old import by its full name:
   `remove --name "<zip name> - <benchmark id>_v1" --dry-run`, then `--yes`.
   Because no id is shared, removing `_v1` cannot reach a `_v2` policy or rule.

Imports made before 2.0.0 have no suffix. Their names and ids differ from every suffixed
one, so a `_v1` import goes in beside them; remove them by their old names when ready.

## What is actually in a STIG zip

DISA's zips come in three shapes, all handled — benchmarks are discovered by content,
not filename, since the naming varies (`*-xccdf.xml`, `*Manualxccdf.xml`,
`*_Benchmark.xml`):

- **xsl + xml (Manual edition)** — a bare [XCCDF 1.1](https://csrc.nist.gov/projects/security-content-automation-protocol/specifications/xccdf)
  benchmark holding every requirement (`Group id="V-…"` → `Rule`) with prose check
  text on each. The `STIG_unclass.xsl` next to it is only a browser stylesheet — pure
  display templates, zero rule data (its check template even *skips* OVAL references).
- **xml only (SCAP Benchmark edition)** — a SCAP 1.3 `data-stream-collection` wrapping
  an XCCDF **1.2** benchmark plus OVAL definitions. Rules carry prefixed IDs
  (stripped on parse), the same fix text as the manual edition, **no** check prose —
  each check is an OVAL machine-check reference, which the tool records in the rule
  comments.
- **Compilation zips** nesting one zip per STIG, which can in turn nest one zip per
  edition. Two levels of nesting are read; a zip nested deeper is skipped with a warning.

A package can hold several benchmarks (the Cisco IOS Router package has NDM and RTR).
Since 2.0.0 (2026-10-09), when one benchmark id appears more than once the tool keeps one
copy: the highest release, compared by the benchmark's `<version>` and the N of its
`Release: N` text (each falling back to the `VnRm` in the file name), and at the same
release the manual edition, because, verified on real files, the fix text matches between
editions and only the manual one has the check prose. An XCCDF 1.1 benchmark whose every
rule is an OVAL reference without check prose counts as a SCAP edition here. Every dropped
copy is a warning naming both releases, and so is a benchmark present only in its SCAP
edition, whose rules carry no check prose and which can leave out rules that cannot be
automated. Earlier builds kept the first copy found unless a manual one followed a SCAP
one, without comparing releases.

Every skipped member is a warning with its reason (not XML, malformed XML, a refused DTD,
XML that is not an XCCDF benchmark, a document or other content, nested too deep, too
large, unreadable); only the `.xsl` stylesheet is noted at `info`, since every package
carries one. Members are read into memory, so a member whose uncompressed size is over
200 MB is skipped and an input whose members add up to more than 1 GB is refused, both
with the reason in the log. Packages download from
`https://dl.dod.cyber.mil/wp-content/uploads/stigs/zip/<PackageName>.zip`
(case-sensitive names).

## How STIG fields map to NCM

| XCCDF | NCM rule (verb contract field) |
| --- | --- |
| Group id + severity + Rule title | `RuleName` — `V-215662 [medium] The Cisco router must…`; when one Group holds several Rules, each is named `V-215662/SV-215662r1_rule [medium] …` so names stay unique |
| severity high / medium / low | `ErrorLevel` 2 / 1 / 0 (console names critical / warning / info by default; the names are editable per server). A missing, `unknown` or `info` severity is imported as medium, with a warning that lists the rules |
| IDs (V, SV, STIG ID, CCIs, the Group title's SRG id, the legacy V- and SV- ids) + every description section (VulnDiscussion, FalsePositives, FalseNegatives, Mitigations, PotentialImpacts, ThirdPartyTools, MitigationControl, Responsibility, IAControls; empty ones are left out) + check-content | `Comments`, in that order, the check text last under `Check:` |
| check-content + fixtext (the Check Content and the Fix Text) | `RemediateScript`, as prose under `Check Content:` and `Fix Text:` headings with the CCIs last (the layout of a working console-made STIG report; 2.1.0, at the operator's request), type `CLI`. It is guidance, not commands: `ExecuteScriptAutomatically` is false, so nothing runs unless an operator executes the remediation by hand, and sending this prose to a device would only produce rejected lines |
| every Rule of every Group (each check) | one NCM rule. A Rule without an id gets `noid-<uuid5 of its title and position>`, and a rule id that repeats gets `-dup2`, `-dup3`, each with a warning |
| one benchmark | one policy — the device scope ([node scope](#node-scope-vendor-and-cisco-platform): the vendor, plus the Cisco platform's `MachineType`, or `--node-where`) |
| one benchmark | one report **named `<zip name> - <benchmark>_v1`** (the router zip yields an NDM report with 35 rules and an RTR report with 92), `Enabled`, in the `DISA STIG` folder — a converter packaging choice, not a one-policy limit in the console format |

Manual STIGs describe their checks in prose, not machine-checkable patterns, so the
tool is honest about that:

- **`--mode manual` (default)** — every rule gets a sentinel pattern
  (`STIG-MANUAL-REVIEW-V-…`, must-exist) that no configuration contains, so every rule
  reports a violation on every node in scope. That is the point: each finding is an
  open action item carrying the full check and fix text, until an engineer replaces the
  sentinel with a real pattern for that rule in the console.
- **`--mode heuristic`** — since 2.0.0 drafts a pattern only where the check text says
  plainly whether a config line must be present or absent, and keeps the sentinel
  everywhere else. A sentence counts when it states a finding ("If X is configured, this
  is a finding" means X must be absent; "If X is not configured", "is missing" means it
  must be present) or says "must not" or "is not permitted". The config line it is about
  is the one quoted in it, the subject of its "If X is" clause, a config line of the
  check text it mentions (case and hyphens aside), or else the only config line in the
  check text. So "If ip source-route is configured, this is a finding" drafts
  `ip source-route` with `PatternMustExist` false (a violation when it is found); "The ip
  directed-broadcast command must not be configured on any interface" does the same for
  `ip directed-broadcast`; and `If telnet is enabled ("transport input telnet" or
  "transport input all"), this is a finding` drafts `transport input telnet`, must not
  exist. A `no <cmd>` line that must be present becomes `<cmd>` that must not be. Prose
  lines (ending in `:`, `.`, `?`, `,` or `;`), lines with a `<placeholder>` or an escaped
  `\*`, conditions that mix a negation with "disabled" ("is not disabled"), and
  sentences that name two config lines equally all keep the sentinel, and the rule's
  comments say why. Each rule's decision and source sentence are logged at `debug` and
  the counts per report at `info`. **Unverified:** whether NCM matches a pattern inside a
  longer line; if it does, a must-not-exist `ip source-route` also matches an explicit
  `no ip source-route` line, so run a drafted rule through `test` against a compliant
  config before trusting it. These are drafts to accelerate rule authoring, not audits —
  the STIG's examples include sample values (`hostname R1`) that must be reviewed per
  environment. A drafted line containing `*`
  or `?` is emitted as `PatternType` `Regex` over the escaped literal rather than as a
  `Like` pattern, because NCM treats those two characters as wildcards only when the
  server's `ComplianceRulesWildcardsEnabled` advanced setting is on (NCM 2023.1.1 and
  later, off by default) — a `Like` pattern carrying one would otherwise mean different
  things on different servers. The escaping is written out explicitly in both editions
  so they still produce the same bytes.

**Palo Alto and anything else that stores XML.** A policy report cannot be run against
a configuration downloaded in XML format, which is how Palo Alto devices back up unless
the config type is changed. The rules import and cache normally and then report nothing
at all, which reads exactly like compliance, so the tool prints a warning whenever the
node scope selects those devices. Confirm the nodes have a text config of the selected
type, or route the benchmark to SCM.

`RuleId` GUIDs are derived deterministically from the DISA rule ID and the version suffix
(uuid5), so re-importing the same STIG release with the same suffix submits the same rule
identities, and the collision check refuses it. **Unverified:**
whether `AddPolicyRule` keeps a submitted `RuleId` or assigns a fresh one is not
documented; the tool always uses the id the verb returns. Check by importing one
benchmark and comparing `SELECT PolicyRuleID FROM Cirrus.PolicyRules WHERE Name = @n`
with the generated id.

## Current NCM coverage and import limits

The input parser reads XCCDF benchmarks; it is not an importer for an existing
`PolicyReport` XML file. Porter is the repository's reader for that artifact. The current
XCCDF model omits profile selection; since 2.0.0 it reads every Rule in a Group
(earlier builds kept only the first).
OVAL references are recorded, not evaluated. A generated sentinel or heuristic is not
an implemented automated STIG assessment.

Before extending the tool to richer rules, fix the XML fallback serializers, preserve
advanced conditions in both editions, and compare exact imported relationships and
content. Since 2.0.0 (2026-10-09) the read-back compares the stored tree with what was
submitted, as Porter 0.3.0 does: the policy count, the rule count, and the rule names in
each policy (matched by policy name). A mismatch, or a `GetPolicyReport` result that is
not a report object, is a failed import and is rolled back. Rule content (patterns,
severity, remediation fields) is not compared yet, and no live import has exercised
this; the behavior is covered by offline tests against an in-memory stand-in.
See the [evidence and acceptance tests](../../docs/modules/ncm-compliance-portability-audit.md)
for scope/config dependencies, version tracking, and the proposed import journal.

## Server STIGs into SCM (the Server Compliance route)

A server-OS XCCDF (manual or SCAP) is converted into an SCM compliance policy —
one `!policy` YAML per benchmark — and imported through `ImportPolicy`. Manual STIGs
carry no machine checks, so by default every generated rule is a **manual-review
attestation** (with `--mode heuristic`, a Windows rule that states one exact registry
value becomes a real registry check instead; see
[What changed in 2.3.0](#what-changed-in-230)):
its condition is a harmless `Write-Host` probe (a single-quoted literal; see
[Security rules](#security-rules)) that always reports failed, keeping
the rule an open action item carrying the STIG's check and fix text until an engineer
verifies the setting and replaces or disables the rule. Nothing in a generated policy
changes server configuration. SCM policies carry no node scope in the file —
assignment is per node after import — so the tool prints the `Orion.Nodes` query
that lists the nodes to assign (by `MachineType` for the detected OS; for Windows, the
version in the benchmark title and agent nodes only, since 2.4.0) and the
[`evaluate`](#evaluating-an-scm-policy) command that assigns and evaluates the new policy.

The probe comes from a per-OS table. Windows STIGs (Windows, SQL Server, IIS, Exchange)
get the `!scm.powershell` attestation, the source type SolarWinds' own shipped STIG
policies use. Linux STIGs (Linux, RHEL, Debian, Ubuntu, CentOS) stay routed to SCM and,
for now, get the same probe, which is **Unverified** on Linux nodes (next section). A
benchmark forced to SCM with no recognized OS gets the Windows probe, with a warning. The
run log records the OS family detected and the probe used, and a Linux STIG adds a
warning that points here. `--scm-probe-template FILE` / `-ScmProbeTemplate FILE` replaces
the probe's source block for one run, so another source type can be tried without
changing code.

Each generated rule's `description` carries every description section of the STIG rule
(the discussion first, the others under their labels) and ends with the identifier line
(rule id, STIG ID, CCIs, SRG id, legacy ids); `remediationDescription` holds the Fix Text
and `checkText` the check. A rule from a multi-rule Group gets the `displayId`
`V-…/SV-…_rule`. Scalars are JSON-quoted, and since 2.0.0 DEL, the C1 controls, U+2028,
U+2029, U+FEFF, U+FFFE and U+FFFF are written as escapes too, since YAML does not allow
them raw. Both editions write the file with LF line endings (the Python edition wrote CRLF
on Windows before 2.0.0).

### Why un-reviewed SCM rules show Failed

SolarWinds' shipped STIG policies wrap some conditions in `!translate` to turn Failed
into Unknown for checks that need a manual review
([SCM export audit](../../docs/modules/scm-policy-portability-audit.md#status-translations-and-rule-dependencies)).
The tool does not emit it. This repository describes that node only in prose (a
mapping-valued `of` holding the condition, then an ordered `status` sequence of `when`,
`then` and an optional `statusDescription`), not as an exact serialized example, so a
generated one would be a guess that no import has tested; and Unknown is also what a
polling or evaluation error looks like. A generated rule therefore reports `2` (failed)
until an engineer verifies the setting and disables or replaces the rule.

### Testing Linux STIGs in SCM

**Unverified:** this repository documents no SCM policy source for Linux nodes, and
SolarWinds' SCM documentation is understood to treat script data sources on Linux as
unsupported, so a generated Linux policy may report its rules as an error or Unknown
rather than failed. Before relying on one:

1. Convert or import one Linux benchmark and assign the policy to **one** test node
   (Settings → SCM Settings → Policies).
2. Run `PollNowAndEvaluate(policyId, entityUri)` for that node, then read
   `Orion.PolicyEngine.AssignedRule.Status` for its rules: `2` failed is the intended
   manual-review state; `0` unknown, or rows in `Orion.PolicyEngine.AssignedRuleError`,
   mean the source did not collect on Linux.
3. Read `Orion.PolicyEngine.Rule.ConditionYAML` for one rule to confirm what was stored.
4. If the default probe does not collect, write a source block for a type your SCM
   supports on Linux and pass it with `--scm-probe-template`. The file is a YAML
   fragment: the source tag on its first line, then that source's `key: value` lines,
   nested by spaces:

   ```yaml
   !scm.powershell
   description: "STIG {id} manual-review attestation"
   script: "Write-Host '{id} reviewed: False'"
   ```

   `{id}` becomes the vulnerability id after the same validation the default probe uses
   (`V-<digits>`, otherwise reduced to `[A-Za-z0-9._-]` with a warning), never raw STIG
   text, and it is accepted only inside a quoted value (`"..."` or `'...'`), where those
   characters cannot end the string or change the quoting of a script inside it. The
   template is refused, before anything is written, when it does not start with an
   `!scm.<type>` tag, uses `{id}` in a key or an unquoted value, puts a backslash right
   before `{id}`, contains sequences, anchors, block scalars, flow collections or tabs,
   is indented inconsistently, or is larger than 4 KB. The rule's condition stays
   `!matches` with the expression `<id> reviewed: True`, so the collected value must
   never contain that text for the rule to stay an open item.
5. Repeat step 2 with the new policy (use the next `--suffix`, since the first policy's
   names and ids already exist).

## SCM policies (Server Configuration Monitor)

SCM compliance policies are YAML documents tagged `!policy` with `pluginName: SCM`,
whose rules carry the actual machine checks (`!scm.registry`, `!scm.powershell` sources
with `!equals`/`!matches` conditions). The import needs no translation at all: the SWIS
verb `Orion.PolicyEngine.Policy.ImportPolicy(yaml)` takes the file text verbatim and
returns the new PolicyID. The tool refuses to import when a policy with the same name
**or** the same `uniqueId` already exists, then leaves assignment to you: Settings → SCM
Settings → Policies, the `AssignToEntity` verb, or this tool's
[`evaluate`](#evaluating-an-scm-policy). Preview parses nothing server-side:
it just scans the YAML for the policy name, rule ids and severities. The
[SCM export audit](../../docs/modules/scm-policy-portability-audit.md) documents
additional database sources, numeric comparisons, status translations, dependencies,
and optional fields. Current preview is regex-based. Both editions check `Name` and
`UniqueId` before importing (the PowerShell edition normalizes CRLF line endings first,
so a Windows-edited file is checked too) and read the rule count back afterwards; that
read-back rejects a policy holding no rules, which also catches a returned id of 0, but
it does not compare the count or the content with the file.

Since 2.1.0 a **zip of policy YAML** is accepted too (SolarWinds ships policy packs this
way, for example `Policies.zip` with the IIS, SQL Server and Windows Server STIG
policies): every `.yaml`/`.yml` member that is a tagged-YAML policy is read, decoded by
its bytes (UTF-8 or UTF-16, with or without a BOM; the BOM is dropped and the line
endings kept), and imported verbatim with one `ImportPolicy` call per member after a
collision check over the whole pack. `parse` lists the members, `convert` unpacks them
unchanged for a console import, and `import <zip>` imports them. Non-policy members are
skipped with a warning, a zip without any policy member is refused, and a zip that mixes
policy YAML with XCCDF `.xml` or nested zips is refused as well, since one input is one
module.

## Run log

Every run, CLI or GUI, in either edition, writes a log file in addition to its console
output, and prints the file's path when it starts and when it ends (the Python CLI
prints it on stderr so stdout is unchanged). Both editions write the same line format,
one event per line:

```text
2026-10-09T14:03:07.123Z INFO  swis   Cirrus.PolicyReports.AddPolicyRule(<object V-215662 [medium] ...>) -> ok 41 ms, "6f1c..."
```

That is the UTC time with milliseconds, the level padded to five characters (`DEBUG`,
`INFO`, `WARN`, `ERROR`), the component padded to six, and the message; a line break
inside a message is written as a literal `\n`. The components are `main`, `parse`,
`route`, `scope`, `build`, `swis`, `import`, `verify`, `rollbk`, `remove`, `scm`,
`file` and `gui`.

| Default location | |
| --- | --- |
| Windows | `%LOCALAPPDATA%\DisaStigTool\logs\disa-stig-tool_<yyyyMMdd-HHmmss>.log` |
| Elsewhere | `~/.local/state/disa-stig-tool/logs/disa-stig-tool_<yyyyMMdd-HHmmss>.log` (or under `$XDG_STATE_HOME`) |

The time stamp in the file name is UTC. `--log-file` / `-LogFile` writes somewhere else
instead; when the default folder cannot be created the log falls back to the temp
directory. What a run records at `info`:

- the tool version, the interpreter and OS, and the full command line;
- each input file and zip member considered, and whether it was parsed or skipped and
  why (not XML, not XCCDF, a refused DTD, malformed XML, nested more than two levels,
  over the size limits); every skip is a warning except the `.xsl` stylesheet;
- each benchmark found (id, title, version, release, edition, rule count) and every
  dedupe decision (a dropped copy is a warning naming both releases), a warning for a
  benchmark present only in its SCAP edition, and warnings for rules whose severity was
  missing or unrecognized (with the count), rules without an id and repeated rule ids;
- the routing decision and the keyword that drove it, and the node scope and where it
  came from: the Cisco platform per benchmark (Tentative), the NCM SQL and SWQL forms of
  the scope preflight, the node count, and the `MachineType` values the vendor's nodes
  report;
- the version suffix of each report, the collision check (what collided, the names that
  share the base, the next free suffix), and for SCM the OS family, the probe or probe
  template used, and a warning for Linux;
- each report or SCM policy built (with where the Fix Text went and, in heuristic mode,
  how many rules got a draft of each polarity), every file written, and SCM probe ids
  that had to be sanitized (as warnings);
- every SWIS call: `entity.verb` or the query, a short argument summary, the duration,
  and `ok` or the error message, plus the endpoint, the authentication method (`basic
  auth` with the user name, `API token (bearer)`, or `Negotiate`) and the TLS mode of the
  connection (never the password or the token);
- import, verification, rollback and removal decisions, including the wire-format
  classification of every rejection, the permission preflight and the role each verb
  needs, each `IN @ids` sanity probe, `StartCaching`'s result, and the transport and
  certificate check a connection uses;
- an end-of-run summary: exit code, SWIS calls and failures, files written, verified
  imports, warnings and errors.

`debug` adds the request and response body of every SWIS call, redacted and cut to
4 KB, and each rule's heuristic decision with the sentence it came from. `warn` keeps only warnings and errors. Every line passes through the same secret
redaction as the console, and the `SWIS_PASSWORD` and `SWIS_API_TOKEN` values are
registered before the first line is written, so they are masked even in the logged
command line.

## Security rules

- **TLS verification is on by default** (GUI checkbox and CLI alike; `--insecure` is a
  deliberate lab-only override). Three ways to make the stock self-signed
  `SolarWinds-Orion` certificate verifiable: the GUI's **Trust server certificate…**
  button / CLI `--pin-server-cert` (fetch once, show the SHA-256 fingerprint, verify
  every call in the session against exactly that certificate — the hostname check is
  waived only for the pinned certificate, whose CN is `SolarWinds-Orion`, never in
  general), `--ca-file` with an exported copy, or binding a domain-trusted certificate
  to SWIS.
- **A pinned certificate is enforced on every connection and fails closed** (since
  2.0.0, 2026-10-09). The Python edition trusts only the pinned certificate. Windows
  PowerShell 5.1 sets the process-wide `ServicePointManager` callback only for the
  duration of each call and puts the previous one back afterwards. PowerShell 7's
  `Invoke-RestMethod` has no server-certificate callback (`-CertificateThumbprint`
  selects a *client* certificate), so a pinned connection there goes through a
  `System.Net.Http.HttpClient` whose handler compares the SHA-256 of the presented
  certificate with the pin; `-SkipCertificateCheck` is used only for `-Insecure`
  without a pin, and `-Insecure` is ignored when a certificate is pinned. The check is
  a small C# class compiled with `Add-Type` (a script block cannot run as a TLS
  callback where no runspace exists); if it cannot be compiled, the tool refuses to
  connect. A mismatch names both fingerprints. The PowerShell 7 path is exercised in
  the offline tests by forcing it on Windows PowerShell 5.1 against a local TLS
  listener; it has not been run under PowerShell 7 itself.
- **Request bodies are UTF-8.** The PowerShell edition sends the JSON as UTF-8 bytes
  with `Content-Type: application/json; charset=utf-8`; Windows PowerShell 5.1 would
  otherwise encode a string body as ISO-8859-1 and mangle STIG text outside Latin-1.
- **Credentials live in memory only.** Nothing is written to disk, credentials never
  appear in URLs, and the CLI takes the password from `SWIS_PASSWORD` (or the API token
  from `SWIS_API_TOKEN`) or an interactive prompt — never a command-line argument;
  `--api-token` / `-ApiToken` is a switch, not a value.
- **Passwords and API tokens are always redacted** from everything the tool prints or
  logs, including server error messages that might echo them. The run log names the
  authentication method a connection used (`basic auth`, `API token (bearer)` or
  `Negotiate`), never the credential.
- **One credential per connection.** An API token excludes a username/password and the
  Windows login in the CLI (`--api-token` with `--user`, or `-ApiToken` with `-Username`
  or `-WindowsAuth`, is refused before any prompt or network access) and in the GUI
  (a token with a username or password filled in is refused).
- **XML is read without DTDs.** A STIG file that declares a `<!DOCTYPE>` is refused,
  with the reason in the run log, so external entities (XXE) and entity expansion are
  never processed. The PowerShell edition loads XML through an `XmlReader` with
  `DtdProcessing=Prohibit` and no resolver, reading the bytes so the BOM and the
  declared encoding are honoured (a `windows-1252` file decodes as `windows-1252`); the
  Python edition refuses any DTD before parsing. XCCDF does not use DTDs.
- **STIG text never becomes script source.** The SCM probe is
  `Write-Host '<vuln id> reviewed: False'`, a single-quoted PowerShell literal in which
  `'` (and the typographic single quotes PowerShell also honours) is doubled, so
  `$(...)`, `$var`, backticks and double quotes stay inert. The vuln id must match
  `V-<digits>` (rule ids `SV-<digits>r<digits>_rule`) after any SCAP `xccdf_` prefix is
  stripped; anything else is reduced to `[A-Za-z0-9._-]` with a warning in the log. A
  `--scm-probe-template` receives the same validated id, and only inside a quoted value.
- **Scope values are quoted, and the scope is counted with bound parameters.** A single
  quote in `--vendor` or `--machine-type` is doubled in the NCM WHERE fragment, the
  picker's vendor value is XML-escaped, and the SWQL node count binds the values as
  `@vendor` / `@machineType` rather than splicing them in.
- **Generated file names are sanitized in one place.** Report, policy and download file
  names keep `[A-Za-z0-9._-]`, every other run of characters becomes `_`, leading dots
  are stripped, Windows device names (`CON`, `NUL`, ...) are prefixed, and the whole name
  is capped at 200 characters, so a title can neither leave the output folder
  (`../../x`) nor exceed the 255-character file name limit.
- **"No Data Returned" is said plainly.** Every import is verified by reading the
  result back; an empty read-back is reported as *No data returned from &lt;call&gt;*,
  never as success.
- **The account's rights are checked before anything is written.** An NCM import (and
  `remove`) first logs the role each verb needs and calls `GetPolicyReport` for the nil
  GUID. HTTP 401, 403 or a permission message stops the run with the role it needs;
  any other answer is logged as inconclusive and the run continues (**Unverified:** how
  a server answers `GetPolicyReport` for an id that does not exist is not documented).
- **SCM configuration text stays on the server.** The tool never reads
  `Orion.SCM.Results.ElementContents` (collected file/config content) or any other
  config-bearing API. The SCM data it touches is policy and rule metadata and, for
  `evaluate` (2.4.0), assignment rows, each rule's status (`StatusName`, `LastUpdate`,
  `DetailsUrl`), rule evaluation error titles and counts, node identity (`Caption`,
  `MachineType`, `ObjectSubType`, `Uri`) and the node's SCM polling error type and
  message. It does not read `Orion.SCM.Results.ElementMetadata` or `PolledElements`, a
  rule's `StatusDescription`, or an evaluation error's message or description, any of
  which may carry a collected value. Any future feature that would retrieve
  configuration content will be an explicit `includeConfigText`-style opt-in, defaulting
  to hashes and metadata.

## Safety posture

- `ExecuteScriptAutomatically` is always false. A downloaded checklist must never be
  allowed to push configuration to devices on its own. Since 2.1.0 the remediation field
  holds the STIG's Check Content and Fix Text as prose under headings, the way a working
  console-made STIG report does (2.0.0 left it empty and kept the Fix Text in the
  comments). That text is guidance, not commands: executing it by hand from the console
  would send headings and sentences a device rejects, so an engineer replaces it with
  reviewed commands before anything is meant to run. The same caution applies
  in reverse to SCM YAML: its `!scm.powershell` scripts run on every assigned node, so
  read them before importing a file from outside the organisation.
- The importer never updates or deletes an existing report: a collision on any name or
  id the run would create is an error, not a merge, and it is caught before the first
  write, with the next free suffix suggested
  ([details](#version-suffix-and-the-upgrade-workflow)). `remove --name … --yes` deletes
  one the tool imported together with its policies and rules, except any policy or rule
  another report or policy still uses ([details](#the-cli)).
- **A report scoped to no node is not imported** unless `--allow-empty-scope` says so,
  and a network STIG whose vendor (or Cisco platform) cannot be told from its names is
  not converted at all until `--vendor`, `--machine-type` or `--node-where` decides it
  ([node scope](#node-scope-vendor-and-cisco-platform)).
- **A failed import cleans up after itself, and only after itself.** The NCM tiers are
  created bottom-up, so a failure at the policy or report step would otherwise leave
  every rule already created sitting in the rules library with nothing pointing at it:
  invisible in the Compliance view, deleted by nothing, and duplicated by the next
  attempt. The ids are tracked as they come back and deleted in reverse on failure.
  Before creating anything, the tool records which of the `RuleId`s and `PolicyId`s it is
  about to submit already exist (`Cirrus.PolicyRules`, `Cirrus.Policies`), because the
  deterministic rule ids make an earlier import of the same STIG release share them, and
  a verb that returns no id falls back to the submitted one. The rollback skips those
  and prints each one it skipped. Since the 2.0.0 collision check refuses a run whose ids
  already exist, this snapshot is now defense in depth and normally empty. `--no-rollback`
  keeps everything for diagnosis.
- **A multi-report run keeps what it finished.** A package with several benchmarks
  imports one report at a time. When a later report fails, the reports already imported
  and verified stay on the server, are reported as imported, and still get caching
  started (or `UpdateReportStatus('Disabled')` and its read-back with `--disabled`,
  nothing with `--no-cache`). Only the failed report is rolled back. When no wire format
  is accepted, console-importable files are written for the reports that were not
  imported, not for the ones that were.
- **Since 2.0.0 (2026-10-09), every failure is handled the same way.** In both editions
  a timeout, a reset connection, a TLS failure or a body that is not JSON is reported
  as a SWIS error carrying the original type and message, and any exception during an
  import (not only an HTTP error) is logged, rolled back and recorded as that report's
  failure. A rollback step that fails is logged and the next level is still deleted.
  A call that failed without an HTTP status may still have run on the server, so the
  tool names the id it submitted for checking.
- **Only the documented rejections mean "try another wire format".** An HTTP 400 whose
  message is one of the two rejections
  [ncm-compliance-reports.md](../../docs/modules/ncm-compliance-reports.md#the-swis-round-trip-20262-verified)
  records ("Value cannot be null. Parameter name: input", "... cannot unpackage
  parameter 0") moves on to the next format. Any other 400, and every 401, 403, 409 or
  500, stops that report with the server's message, rolls back, and writes no console
  file, because the problem is not the wire format.
- **The nested fallback cleans up too.** If the one-call nested `AddPolicyReport` is
  accepted but the read-back does not match, the report it created is deleted (the
  report row, then the policies and rules nothing else uses, never an id that existed
  before the run) before the console file is written.
- **`IN @ids` is checked before anything is decided with it.** The existing-id snapshot,
  the removal plan and the nested rollback all read sets of GUIDs with `IN @ids`.
  **Unverified:** the documented array binding uses integers, and whether every server
  binds an array of GUID strings the same way is not documented; a server that matched
  nothing would make the snapshot say "nothing existed before". So the same query is
  first run for one id known to exist, and anything other than exactly one row stops
  the run with nothing deleted.
- **A refused `StartCaching` or `UpdateReportStatus` does not stop the run.** Both need
  WebUploader, one step above what the import needs. The refusal is logged with that
  role, the console files still due are written, and the command exits non-zero
  because the requested end state was not confirmed. `StartCaching`'s boolean result is
  logged; `false` is reported (**Unverified:** what `false` means is not documented).
- **The SCM collision check covers the uniqueId too**, not just the name. SolarWinds
  rejects an import matching either, and the tool derives the uniqueId deterministically
  from the benchmark, so a re-import under a new `--name` still collides. Checking
  locally turns an opaque server error into a legible one.
- `download` verifies the fetched file is a zip containing at least one XCCDF
  benchmark before reporting success.

## Where to see the results

NCM: My Dashboards → Network Configuration → Compliance. Each policy report lists its
policies and rules; violations link to the node and show the rule comments: the STIG
identifiers, discussion and check text, and the Fix Text under `Fix:`. The remediation
script stays empty until an engineer writes reviewed commands into it.

SCM: assign the imported policy to nodes under Settings → SCM Settings → Policies, then
My Dashboards → Home → Server Configuration shows per-node, per-rule pass/fail. Or run
[`evaluate`](#evaluating-an-scm-policy), which assigns, evaluates and prints the counts
per node, with `--csv` for every rule.

---

# API data reference

## The SWIS calls executed on import

| Route | Calls, in order |
| --- | --- |
| NCM (network STIGs) | Permission preflight `GetPolicyReport(<nil GUID>, false)` → scope preflight: node count on `Orion.Nodes` and a `Vendor, MachineType` sample → collision check, for every report before any write: report name on `Cirrus.PolicyReports`, policy name on `Cirrus.Policies`, and the `IN @ids` probe plus `PolicyId`/`RuleId` lookups (on a hit, `Name LIKE` listings for the next free suffix) → per report: `IN @ids` sanity probe on one existing rule and policy (`SELECT TOP 1 …`), existing-id snapshot on `Cirrus.PolicyRules` / `Cirrus.Policies`, wire-format probe with one `AddPolicyRule(rule)`, `AddPolicyRule` per check, `AddPolicy(policy, importFlag)` with the rule-ID list, `AddPolicyReport(report, importFlag)` with the policy-ID list, `GetPolicyReport(reportId, exportFlag)` read-back verification → after the last report, or at the first failure, one `StartCaching([ids])` for every report that was imported, or `UpdateReportStatus('Disabled', [ids])` plus a `ReportStatus` read-back with `--disabled`. A failure within one report triggers `DeletePolicyReports` / `DeletePolicies` / `DeletePolicyRules` for what that report's attempt created, skipping ids that existed beforehand |
| NCM rule dry run (`test`) | Wire-format probe against `TestRule` → `TestRule(rule, configText)` or `TestRuleOnBackedUpConfig(rule, configId)` per rule. Read-only; nothing is created |
| NCM fallback | Only after documented 400 rejections: nested `AddPolicyReport(report, importFlag)` in console-export XML, verified with `GetPolicyReport`; a nested report that fails verification is removed the way `remove` does it (after the `IN @ids` probe), skipping ids that existed before. If every wire format is refused, console-importable `.ncm-report.xml` files are written for the reports not yet imported |
| NCM undo (`remove`) | Name query on `Cirrus.PolicyReports` → permission preflight (not on `--dry-run`) → `IN @ids` sanity probe on the report → `GetPolicyReport(reportId, exportFlag)` per report → membership and sharing queries on `Cirrus.PolicyAssignment` and `Cirrus.PolicyRuleAssignment` → `DeletePolicyReports(ids, false)` → `DeletePolicies(unsharedIds, false)` → `DeletePolicyRules(unsharedIds)` → read-back of all three |
| SCM (server STIGs / `.yaml` / `.scm-policy.yaml` / legacy policy `.scm-profile`) | For converted STIGs, before any import: `Name`/`UniqueId` query per policy and, after the `IN @ids` probe, a rule `UniqueId` lookup on `Orion.PolicyEngine.Rule` → per policy: collision check query on `Orion.PolicyEngine.Policy` by `Name` **and** `UniqueId` → `ImportPolicy(yaml)` → rule-count read-back on `Orion.PolicyEngine.Rule` |
| SCM `evaluate` | Policy by `PolicyID` or `Name` on `Orion.PolicyEngine.Policy` (an unknown name: `Name LIKE` listing) → assignments and their counts on `Orion.PolicyEngine.AssignedPolicy` (`TOP 100`; when 100 rows come back, the assignment count for the default targets, or one assignment row per `--node-id` node outside them) → per node: `NodeID, Caption, MachineType, ObjectSubType, Uri` on `Orion.Nodes`. Then, unless `--no-poll` or `--dry-run`: `AssignToEntity(policyId, nodeUri, null)` per node not yet assigned → per node: `MAX(LastUpdate)` on `Orion.PolicyEngine.AssignedRule` joined to `Orion.PolicyEngine.Rule`, then `PollNowAndEvaluate(policyId, nodeUri)` → the same `MAX(LastUpdate)` query every 30 seconds until it moves or `--wait` runs out. Then per node: rule status rows (`StatusName`, `LastUpdate`, `DetailsUrl` with the rule's `RuleID`, `DisplayId`, `Name`, `Enabled`, `ConditionYAML`), error titles and counts on `Orion.PolicyEngine.AssignedRuleError`, and `Type, Message` on `Orion.SCM.Results.NodesPollingErrors` |
| NCM undo by a name that does not exist | `Name LIKE` listing on `Cirrus.PolicyReports` to name the reports that start with it (usually the same name with its suffix) |
| Test connection | `Orion.Engines` version query + `Metadata.Entity` counts for the `Cirrus.` and `Orion.PolicyEngine.` namespaces |

Everything the tool needs from the platform, verified against the 2026.2 schema and
verb contracts shipped in this repository (`data/schema/2026.2/`). Deeper treatments:
[docs/modules/ncm-compliance-reports.md](../../docs/modules/ncm-compliance-reports.md),
[docs/modules/scm-compliance-policies.md](../../docs/modules/scm-compliance-policies.md),
[docs/automation/disa-stig-import.md](../../docs/automation/disa-stig-import.md).

## Connection

| Item | Value |
| --- | --- |
| Endpoint | `https://<host>:17774/SolarWinds/InformationService/v3/Json` |
| Port | `17774` (platform 2023.1+; `17778` is the deprecated pre-2023 REST port, `17777` is SOAP) |
| Query | `POST /Query` with `{"query": …, "parameters": {…}}` |
| Invoke | `POST /Invoke/{Entity}/{Verb}` with a **positional JSON array** of arguments — order is the contract |
| Auth | HTTP Basic (Orion local or AD account); `Authorization: Bearer <API token>` for a SWIS API token (platform 2026.4+, `--api-token` / `-ApiToken` / the GUI field); or Windows Negotiate/SSPI for the current-user option |
| TLS | SWIS ships a self-signed certificate; trust it via a CA bundle rather than disabling verification outside a lab |

Required rights, from the 2026.2 verb descriptions: `AddPolicyRule`, `AddPolicy`,
`AddPolicyReport`, `GetPolicyReport`, the three `Delete*` verbs and the two `TestRule`
verbs need at least the NCM **WebDownloader** role; `StartCaching` and
`UpdateReportStatus` need **WebUploader**. When the server's "compliance only for
administrators" option is on, all of them are valid only for Orion administrators.
(Before 2.0.0 this README and the tool's verification error said WebUploader was the
minimum for an import, which was wrong.) SCM policy import/assignment requires the **manageNodes**
right on `Orion.PolicyEngine.Policy`.

**API tokens (platform 2026.4+).** The 2026.4 release notes say an API token can be
created for an individual user account and used instead of a password to authenticate
automation, and that a non-admin user can disable, regenerate or delete their token from
their profile. The wire format comes from a SolarWinds solutions architect's Thwack post
announcing SDK 3.4 ("JWT from an API Token", 2026-10-07): the token is a JWT, sent to the
same HTTPS JSON endpoint on port 17774 in the `Authorization: Bearer` header; admins
create tokens on the Manage Accounts page, tied to an existing account, and the user
manages it from the Profiles menu. The tool sends exactly that: every verb, path and
payload is unchanged, only the header differs, and the token carries the account's rights
(the same NCM roles above apply). The token is read from `SWIS_API_TOKEN` or a hidden
prompt in the CLI, or typed into the GUI's **API token** field, and is redacted like a
password. The SDK's separate OAuth sign-in (`Connect-SwisOAuth`, SWQL Studio's "Orion
(v3) OAuth", a browser authorization-code flow against `/oauth/authorize`) is interactive
and is not implemented here. **Unverified:** whether the JSON endpoint also accepts the
token as the Basic-auth password (the release notes' "instead of a password" wording),
and whether a disabled token is refused immediately; the Success Center has no page for
API tokens yet. To test: create a token for the import account on a 2026.4 server, run
`import --api-token` with `SWIS_API_TOKEN` set, and check that the run log's endpoint
line says `API token (bearer)` and the import verifies.

## NCM: entities and verbs used

The `Cirrus.Policy*` SWQL entities are read-only; all writes are Invoke verbs on
`Cirrus.PolicyReports`.

| Call | Signature (positional) | Used for |
| --- | --- | --- |
| Query | `SELECT PolicyReportID FROM Cirrus.PolicyReports WHERE Name = @n` | Collision check before import |
| Query | `SELECT PolicyID, Name FROM Cirrus.Policies WHERE Name = @n` | Collision check on the policy name |
| Query | `SELECT TOP 200 Name FROM Cirrus.PolicyReports WHERE Name LIKE @p` (and the same on `Cirrus.Policies`) | After a collision: the names sharing the base, for the next free suffix |
| Query | `SELECT COUNT(NodeID) AS N FROM Orion.Nodes WHERE Vendor = @vendor AND MachineType LIKE @machineType` | Scope preflight (without the `MachineType` condition for a Vendor-only scope) |
| Query | `SELECT TOP 25 Vendor, MachineType, COUNT(NodeID) AS N FROM Orion.Nodes WHERE Vendor = @vendor GROUP BY Vendor, MachineType ORDER BY MachineType` | Logs the `MachineType` values the vendor's nodes report, to check the Tentative platform table |
| `AddPolicyRule` | `(rule)` → new rule GUID (string) | One call per STIG check — the rules are created first |
| `AddPolicy` | `(policy, importFlag)` → new policy GUID (string) | One per benchmark, with `importFlag=false` and `AssignedRulesList` carrying the rule GUIDs just created |
| `AddPolicyReport` | `(report, importFlag)` → new report GUID (string) | Last, with `importFlag=false` and `AssignedPoliciesList` carrying the policy GUIDs |
| `GetPolicyReport` | `(reportId, exportFlag)` with `exportFlag=true` | Read-back verification: the import only reports success once the returned tree has the submitted policy count, rule count and rule names per policy. Also the permission preflight, for the nil GUID with `exportFlag=false` |
| `StartCaching` | `(selectedReportsIds)` — array of GUID strings → boolean | Activation; **always pass the specific GUID** — an empty array re-caches every report on the server. The result is logged |
| `UpdateReportStatus` | `(status, selectedReportsIds)` — `Enabled`/`Disabled` | `--disabled`: the verb that owns the field, said explicitly rather than trusting the payload to have carried it |
| `TestRule` / `TestRuleOnBackedUpConfig` | `(policyRule, config)` / `(policyRule, configId)` → string | The `test` command. Creates nothing, needs only WebDownloader, and takes the same contract type `AddPolicyRule` does, so the same wire-format probe applies |
| `DeletePolicyRules` / `DeletePolicies` / `DeletePolicyReports` | `(ruleIds)` / `(policyIds, deleteChildren)` / `(policyReportIds, deleteChildren)` | Rollback of a failed import, and the `remove` command; `deleteChildren` is always false |
| Query | `SELECT PolicyReportID, PolicyID FROM Cirrus.PolicyAssignment WHERE PolicyID IN @ids` | `remove`: a policy another report is assigned to is kept |
| Query | `SELECT PolicyID, PolicyRuleID FROM Cirrus.PolicyRuleAssignment WHERE PolicyRuleID IN @ids` | `remove`: a rule a surviving policy uses is kept |
| Query | `SELECT PolicyRuleID FROM Cirrus.PolicyRules WHERE PolicyRuleID IN @ids` | Pre-import snapshot so a rollback skips rules that already existed |
| Query | `SELECT TOP 1 PolicyRuleID FROM Cirrus.PolicyRules` / `SELECT TOP 1 PolicyID FROM Cirrus.Policies` | An id known to exist, for the `IN @ids` sanity probe before the snapshot (the report itself is the probe id for `remove` and the nested rollback) |
| `GetPolicy` / `GetPolicyRule` | `(policyId, exportFlag)` / `(ruleId)` | Per-item export |

The tool builds bottom-up (rules → policies → report, linked by ID lists) rather than
one nested `AddPolicyReport(report, importFlag)` call with `importFlag` true: the nested route is
documented to persist children, but has been observed in the field creating only the
report row over JSON REST — an empty report with no policies or rules. The explicit
route is unambiguous and verifiable.

`Cirrus.PolicyReports.CacheStatus` values, for watching an import become visible:
`0` not cached, `1` waiting in a queue, `2` caching now, `3` cached, `4` error
(`5` is defined but unused).

### The AddPolicyReport payload, field by field

Contract member names differ from the SWQL column names (`Comments`/`Group` vs
`Comment`/`Grouping`; `SimplePatternText` vs `Pattern`) — payloads use the contract
names below, never the column names.

**PolicyReport** (`SolarWinds.NCM.Contracts.Compliance.PolicyReport`):

| Field | Type | Notes |
| --- | --- | --- |
| `ID` | string GUID | Advisory only — the server always assigns a fresh GUID; resolve by `Name` afterwards |
| `Name`, `Comments`, `Group` | string | `Group` is the console folder |
| `ShowSummaryFlag`, `ShowRulesWithoutViolationFlag` | boolean | Report layout options |
| `AssignedPolicies` | array of Policy | The nested children `importFlag=true` persists |
| `AssignedPoliciesList` | array of string | ID-list alternative used with `importFlag=false` to link policies already on the server |
| `ReportStatus` | string | `Enabled` / `Disabled` in payloads (a boolean in SWQL) |

**Policy** (`…Compliance.Policy`): `PolicyName` (the identity — policies carry no GUID
in export files), `Comments`, `Grouping`, `ConfigTypes` (`Any`, `Running`,
`Startup`, …), `AssignedPolicyRules` / `AssignedRulesList` (same nested-vs-ID-list pair
as above), and `NodeSelectionString`. The tool writes it in the shape its code records
from 2026.2.2 console exports: the literal prefix `WebCriteria:`, the console
node-picker's `ArrayOfWebSelectionCriteria` XML (Vendor only, see
[node scope](#node-scope-vendor-and-cisco-platform)), then `SQL:Where ( … )`, the clause
that actually filters nodes, e.g.
`SQL:Where (Vendor = 'Cisco' AND MachineType LIKE '%IOS-XE%')`.

**PolicyRule** (`…Compliance.PolicyRule`), all 21 members:

| Field | Type | The tool sets |
| --- | --- | --- |
| `RuleId` | string GUID | uuid5 of the DISA rule id and the version suffix (stable across re-imports with the same suffix) |
| `RuleName`, `Comments`, `Grouping`, `Owner` | string | Name ≤200 chars (`NCM_PolicyRules.Name`: a 212-char name fails with SQL error 2628 on 2026.4.0, a 184-char one is stored); comments carry the identifiers (CCIs, SRG id, legacy ids), the draft or sentinel note, every description section, the check text and the Fix Text under `Fix:` |
| `SimplePatternText` | string | Sentinel or heuristic pattern |
| `PatternType` | string | `Like`, or `Regex` when a heuristic pattern carries `*` or `?` (see above). Regular expressions are evaluated by the .NET engine, and NCM reports the first line of a multi-line match as the violation |
| `PatternMustExist` | boolean | `true` = violation when the pattern is missing; a heuristic draft for a must-not check sets `false` (violation when found) |
| `AdvancedMode` | boolean | `false` — simple pattern, not `MultiLineRulePatterns` |
| `MultiLineRulePatterns` | array | Empty in the API payloads. The **console file** instead gives every simple-mode rule one placeholder `MultiLineRulePattern` (`PatternType` Regex, empty `Pattern`, `Criteria` true), because every real console export carries one and none carries an empty list (2.1.0). The contract's ten members are `{Pattern, PatternType, IsRegEx, Condition, Criteria, BeginBracket, EndBracket}` plus `RuleId`, `PatternId` and `FoundMatch`, which the server fills in. `Condition` is the `AND`/`OR` joining a pattern to the previous one and the brackets are the grouping parentheses |
| `ConfigBlockStart` / `ConfigBlockEnd` / `ConfigBlockPatternType` / `ConfigBlockMustExist` / `IsConfigBlockPatternRegEx` | string/boolean | Unused (`""` / `Like` / `false`) — restricts matching to a config stanza |
| `ErrorLevel` | number | `0` info, `1` warning, `2` critical. The console's *names* for these are editable per server (NCM Settings → Compliance Policy Report Management → Manage Violation Levels), so the words this tool prints may not match what an operator sees |
| `RemediateScript` | string | The Check Content and Fix Text as prose under `Check Content:` / `Fix Text:` headings, CCIs last (2.1.0; 2.0.0 sent it empty and kept the Fix Text in `Comments`). Sent empty, not left out, when a rule has neither: the contract (`types.json`) marks no member optional, and every rule in the audited console exports carries the element |
| `RemediateScriptType` | string | `CLI`, the value every audited rule carries, the one with an empty script included |
| `ExecuteScriptAutomatically` | boolean | **Always `false`** — `true` pushes remediation to failing devices on its own |
| `ExecuteRemediationScriptPerBlock`, `ExecuteScriptInConfigMode` | boolean | `false` |

## SCM: entities and verbs used

SCM compliance rides the policy engine namespace, `Orion.PolicyEngine.` (12 entities).
All verbs live on `Orion.PolicyEngine.Policy`; positional JSON bodies.

| Call | Signature (positional) | Used for |
| --- | --- | --- |
| Query | `SELECT PolicyID, Name, UniqueId, BuiltIn FROM Orion.PolicyEngine.Policy WHERE Name = @n OR UniqueId = @u` | Collision check — `ImportPolicy` always creates, and SolarWinds rejects a match on **either** field |
| Query | `SELECT UniqueId FROM Orion.PolicyEngine.Rule WHERE UniqueId IN @ids` (after `SELECT TOP 1 UniqueId FROM Orion.PolicyEngine.Rule` for the probe) | Converted STIGs: no rule `uniqueId` this run would create may exist already |
| Query | `SELECT TOP 200 Name FROM Orion.PolicyEngine.Policy WHERE Name LIKE @p` | After a collision: the names sharing the base, for the next free suffix |
| `ImportPolicy` | `(yaml)` → new `PolicyID` (number) | The import; the argument is the `!policy` YAML document text **verbatim** |
| `ExportPolicy` | `(policyId)` → YAML string | Round-trip/export |
| `AssignToEntity` | `(policyId, entityUri, data)` | Assignment; the URI must be a Node for SCM policies (`swis://…/Orion/Orion.Nodes/NodeID=42`) |
| `PollNowAndEvaluate` | `(policyId, entityUri)` | Collect and evaluate every rule against that node now |
| `UnassignFromEntity` | `(policyId, entityUri)` | Removal |

An import stops after the policy is created, because which nodes a STIG applies to is
an operator decision. Since 2.4.0 `evaluate` carries out that decision once it is made:
it assigns the policy to the nodes named with `--node-id`, never to nodes it chose, and
calls `PollNowAndEvaluate` ([Evaluating an SCM policy](#evaluating-an-scm-policy)). The
tool never calls `UnassignFromEntity`; an assignment is undone in the console or with that
verb.

The tool checks both `Name` and `UniqueId` before importing, then reads the rule count
back from `Orion.PolicyEngine.Rule`, because `ImportPolicy` returning an id is not by
itself evidence that the rules landed.

Useful readback entities: `Orion.PolicyEngine.Rule` holds each rule's `DisplayId`
(the `V-…` number), `Severity` (`100` low / `200` medium / `300` high — the YAML's
`Low`/`Medium`/`High` words), check/remediation text, and the condition **as YAML text**
in `ConditionYAML`/`PreconditionYAML`. `Orion.PolicyEngine.AssignedRule.Status` is
`0` unknown, `1` passed, `2` failed, `3` disabled. `Orion.PolicyEngine.PolicyCompliance`
is the per-policy rollup for alerting and reporting.

An assigned SCM policy is evaluated once a day and on demand
(`PollNowAndEvaluate`). For the manual-review rules this tool generates, the end state
of a check an engineer has verified by hand is a rule **disabled with a reason**
(`Enabled` plus `DisableReason`) rather than one that reports failed forever — and
disabling is global, never per node.

### The policy YAML, in brief

Root tag `!policy` with `name`, `uniqueId` (GUID, recognises the same policy across
servers), `pluginName: SCM`, `description`, `version`, `builtIn`, and `rules:`. Each
rule: `displayId`, `uniqueId`, `name`, `severity` (`High`/`Medium`/`Low`),
`description`, `remediationDescription`, `checkText`, optional `precondition`, and a
`condition` tree of `!all`/`!any`/`!none` combinators over `!equals` (`expected:`),
`!matches` (`expression:`) and `!notExists` comparisons, each reading a source:
`!scm.registry` (`key:`, `name:`) or `!scm.powershell` (`description:`, `script:`).
YAML anchors (`&o0`/`*o0`) share one source across several comparisons. Full format:
[docs/modules/scm-compliance-policies.md](../../docs/modules/scm-compliance-policies.md).
