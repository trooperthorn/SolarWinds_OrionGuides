<#
.SYNOPSIS
Offline tests for disa_stig_tool.ps1. No network, no Pester, no modules.

.DESCRIPTION
Parses the tool with the PowerShell language parser, dot-sources it with -NoGui
(which defines its functions and runs nothing), then exercises the pure
functions and, with Invoke-SwisQuery / Invoke-SwisVerbCall replaced by an
in-memory stub, the removal plan, rollback filtering and multi-report flow.

    powershell -NoProfile -ExecutionPolicy Bypass -File test_disa_stig_tool.ps1

With -ParityJson <in> -ParityOut <out> it instead reads conversion cases written
by test_disa_stig_tool.py, runs them through this edition, and writes the
results as UTF-8 JSON so the Python test can compare both editions byte for
byte. Exit code 0 means every check passed.
#>
param(
    [string]$ParityJson,
    [string]$ParityOut
)

$testsHere = Split-Path -Parent $MyInvocation.MyCommand.Path
$toolFile = Join-Path $testsHere 'disa_stig_tool.ps1'

# --- 1. the tool must parse with no errors ---------------------------------
$parseTokens = $null; $parseErrors = $null
[void][System.Management.Automation.Language.Parser]::ParseFile($toolFile, [ref]$parseTokens, [ref]$parseErrors)
if ($parseErrors.Count -gt 0) {
    foreach ($e in $parseErrors) { Write-Output ("PARSE ERROR line {0}: {1}" -f $e.Extent.StartLineNumber, $e.Message) }
    exit 1
}

# Defines the tool's functions in this scope. -NoGui with no -Path runs nothing.
. $toolFile -NoGui

# --- parity mode: run Python-supplied cases, write results -----------------
if ($ParityJson) {
    $spec = ConvertFrom-Json ([System.IO.File]::ReadAllText($ParityJson))
    $out = [ordered]@{ files = @(); memory = @() }
    # Per case: suffix (default _v1), OS family (default windows) and an optional
    # probe template text, so ids, names and SCM YAML are compared with all three.
    $caseArgs = {
        param($c)
        $sfx = '_v1'; if ($c.PSObject.Properties['suffix'] -and $c.suffix) { $sfx = [string]$c.suffix }
        $fam = 'windows'; if ($c.PSObject.Properties['family'] -and $c.family) { $fam = [string]$c.family }
        $tmpl = $null
        if ($c.PSObject.Properties['template'] -and $c.template) { $tmpl = ConvertFrom-ProbeTemplate ([string]$c.template) 'parity' }
        return @{ Suffix = $sfx; Family = $fam; Template = $tmpl }
    }
    $fileResults = New-Object System.Collections.ArrayList
    foreach ($c in @($spec.files)) {
        $a = & $caseArgs $c
        $benches = Get-StigBenchmarks $c.path
        $reports = New-NcmReports $benches (Get-ReportBaseName $c.path $c.name) $c.where $c.mode `
            $c.folder ([bool]$c.enabled) $c.configType $a.Suffix
        [void]$fileResults.Add([ordered]@{
            reports = @($reports)
            scm     = @($benches | ForEach-Object { ConvertTo-ScmPolicyYaml $_ $a.Suffix $a.Family $a.Template ([string]$c.mode) })
            scmIds  = @($benches | ForEach-Object { Get-ScmPolicyUniqueId $_ $a.Suffix })
        })
    }
    $memResults = New-Object System.Collections.ArrayList
    foreach ($c in @($spec.memory)) {
        $a = & $caseArgs $c
        $benches = @($c.benchmarks)
        $reports = New-NcmReports $benches $c.baseName $c.where $c.mode $c.folder ([bool]$c.enabled) $c.configType $a.Suffix
        [void]$memResults.Add([ordered]@{
            reports = @($reports)
            scm     = @($benches | ForEach-Object { ConvertTo-ScmPolicyYaml $_ $a.Suffix $a.Family $a.Template ([string]$c.mode) })
            scmIds  = @($benches | ForEach-Object { Get-ScmPolicyUniqueId $_ $a.Suffix })
        })
    }
    # Node scope decisions (Cisco platform table, vendor refusals, overrides), the
    # picker string, platform detection, probe templates and suffix helpers.
    $scopeResults = New-Object System.Collections.ArrayList
    foreach ($c in @($spec.scopes)) {
        try {
            $sc = Resolve-NcmScope @($c.benchmarks) ([string]$c.source) ([string]$c.where) ([string]$c.vendor) ([string]$c.machineType)
            $q = Get-ScopeSwql $sc
            $params = $null
            if ($q.Params) { $params = [ordered]@{}; foreach ($k in $q.Params.Keys) { $params[$k] = $q.Params[$k] } }
            [void]$scopeResults.Add([ordered]@{ where = $sc.Where; vendor = $sc.Vendor; machineType = $sc.MachineType
                platform = $sc.Platform; explicit = [bool]$sc.Explicit; swql = $q.Swql; params = $params
                selection = (New-NodeSelectionString $sc.Where) })
        } catch {
            [void]$scopeResults.Add([ordered]@{ error = [bool]$_.Exception.Data['ScopeError'] })
        }
    }
    $out['scopes'] = @($scopeResults)
    $out['platforms'] = @(@($spec.platforms) | ForEach-Object { , @(Get-CiscoPlatform $_) })
    $out['selections'] = @(@($spec.selections) | ForEach-Object { New-NodeSelectionString $_ })
    $out['templates'] = @(@($spec.templates) | ForEach-Object {
        try { $tl = ConvertFrom-ProbeTemplate ([string]$_) 'parity'; , [string[]]$tl } catch { , @() } })
    $out['suffixes'] = @(@($spec.suffixes) | ForEach-Object { try { [void](Test-Suffix ([string]$_)); $true } catch { $false } })
    $out['suffixed'] = @(@($spec.suffixed) | ForEach-Object { Get-SuffixedName ([string]$_.name) ([string]$_.suffix) })
    $out['nextFree'] = @(@($spec.nextFree) | ForEach-Object { Get-NextFreeSuffix @($_.names) ([string]$_.base) ([string]$_.current) })
    # Heuristic drafts (slice 4): pattern, polarity, source sentence and how, or the reason.
    $out['drafts'] = @(@($spec.drafts) | ForEach-Object {
        $d = Get-HeuristicDraft ([string]$_)
        if ($d.Pattern) { , @($d.Pattern, [bool]$d.MustExist, $d.Source, $d.How) } else { , @($null, $d.Reason) } })
    $out.files = @($fileResults)
    $out.memory = @($memResults)
    # Helpers that must give the same answer as their Python counterparts.
    $out['names'] = @(@($spec.names) | ForEach-Object { Get-SafeFileName $_.stem $_.suffix })
    $out['quoted'] = @(@($spec.quotes) | ForEach-Object { ConvertTo-PsSingleQuoted $_ })
    $out['probeIds'] = @(@($spec.probeIds) | ForEach-Object { Get-ScmProbeId $_ '' })
    # Import decisions that must match: which 400s are wire-format rejections, and
    # the read-back comparison text (one string per case, lines joined by LF).
    $out['wire'] = @(@($spec.wire) | ForEach-Object { Test-WireRejection $_ })
    $toTree = { param($Pairs) @{ Policies = @(@($Pairs) | ForEach-Object { [pscustomobject]@{ Policy = [string]$_[0]; Rules = [string[]]@($_[1]) } }) } }
    $out['trees'] = @(@($spec.trees) | ForEach-Object {
        (@(Compare-NcmReportTree (& $toTree $_.expected) (& $toTree $_.actual)) -join "`n") })
    # XML the Python edition refuses must be refused here too, with a logged reason.
    if ($spec.logFile) { [void](Initialize-ToolLog $spec.logFile 'info') }
    $out['refused'] = @(@($spec.refuse) | ForEach-Object {
        @(ConvertFrom-BenchmarkXml ([System.IO.File]::ReadAllBytes($_)) (Split-Path -Leaf $_)).Count })
    $json = ConvertTo-Json $out -Depth 30
    [System.IO.File]::WriteAllText($ParityOut, $json, (New-Object System.Text.UTF8Encoding($false)))
    exit 0
}

# --- harness ---------------------------------------------------------------
$script:Failures = New-Object System.Collections.ArrayList
$script:Passes = 0
function Assert-True($Condition, [string]$Label) {
    if ($Condition) { $script:Passes++ } else { [void]$script:Failures.Add($Label); Write-Output "FAIL: $Label" }
}
function Assert-Equal($Expected, $Actual, [string]$Label) {
    if ($Expected -ceq $Actual) { $script:Passes++ }
    else { [void]$script:Failures.Add($Label); Write-Output "FAIL: $Label`n  expected: $Expected`n  actual:   $Actual" }
}
function Assert-Throws([scriptblock]$Block, [string]$Pattern, [string]$Label) {
    try { & $Block; [void]$script:Failures.Add($Label); Write-Output "FAIL: $Label (no exception)" }
    catch {
        if ($_.Exception.Message -match $Pattern) { $script:Passes++ }
        else { [void]$script:Failures.Add($Label); Write-Output "FAIL: $Label`n  message: $($_.Exception.Message)" }
    }
}
$scratch = Join-Path ([System.IO.Path]::GetTempPath()) ('disa-stig-ps-test-' + [guid]::NewGuid().ToString('N'))
[void](New-Item -ItemType Directory -Path $scratch)
$utf8 = New-Object System.Text.UTF8Encoding($false)
$noteLog = New-Object System.Collections.ArrayList
$captureLog = { param($m) [void]$noteLog.Add($m) }

try {
    # --- 2. the tool file is pure ASCII (PS 5.1 reads BOM-less files as ANSI)
    $bytes = [System.IO.File]::ReadAllBytes($toolFile)
    $nonAscii = @($bytes | Where-Object { $_ -gt 127 }).Count
    Assert-Equal 0 $nonAscii 'disa_stig_tool.ps1 contains only ASCII bytes'

    # --- 2a. run log: line format, redaction, default path, override --------
    # The same expression test_disa_stig_tool.py checks the Python edition with.
    $lineRe = '^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z (DEBUG|INFO |WARN |ERROR) (main  |parse |route |scope |build |swis  |import|verify|rollbk|remove|scm   |file  |gui   ) .*$'
    $fixed = [datetime]::new(2026, 10, 9, 12, 3, 7, 123, [System.DateTimeKind]::Utc)
    Assert-Equal "2026-10-09T12:03:07.123Z WARN  rollbk two\nlines\nhere" (Format-ToolLogLine $fixed 'warn' 'rollbk' "two`r`nlines`nhere") 'log line format matches the contract'
    foreach ($lvl in @('debug', 'info', 'warn', 'error')) {
        foreach ($comp in $script:LogComponents) {
            Assert-True ((Format-ToolLogLine $fixed $lvl $comp 'm') -cmatch $lineRe) "log line regex: $lvl $comp"
        }
    }
    $winPath = Get-DefaultLogPath -NowUtc ([datetime]::new(1970, 1, 1, 0, 0, 0, [System.DateTimeKind]::Utc)) -Platform 'windows' -Environment @{ LOCALAPPDATA = 'C:\L' } -HomeDir 'C:\H'
    Assert-Equal ([System.IO.Path]::Combine('C:\L', 'DisaStigTool', 'logs', 'disa-stig-tool_19700101-000000.log')) $winPath 'default log path on Windows'
    $winNoEnv = Get-DefaultLogPath -NowUtc ([datetime]::new(1970, 1, 1, 0, 0, 0, [System.DateTimeKind]::Utc)) -Platform 'windows' -Environment @{} -HomeDir 'H'
    Assert-Equal ([System.IO.Path]::Combine('H', 'AppData', 'Local', 'DisaStigTool', 'logs', 'disa-stig-tool_19700101-000000.log')) $winNoEnv 'default log path without LOCALAPPDATA'
    $otherPath = Get-DefaultLogPath -NowUtc ([datetime]::new(1970, 1, 1, 0, 0, 0, [System.DateTimeKind]::Utc)) -Platform 'linux' -Environment @{} -HomeDir '/home/u'
    Assert-Equal ([System.IO.Path]::Combine('/home/u', '.local', 'state', 'disa-stig-tool', 'logs', 'disa-stig-tool_19700101-000000.log')) $otherPath 'default log path elsewhere'
    $logOverride = Join-Path $scratch 'nested\run.log'
    Assert-Equal $logOverride (Initialize-ToolLog $logOverride 'info') '-LogFile overrides the default path'
    Register-Secret 'PsSecret-Log-9182'
    Write-ToolLog main error 'server echoed PsSecret-Log-9182 back'
    Write-ToolLog swis debug 'dropped at info level'
    Write-ToolLog 'bogus' warn 'falls back to main'
    $logged = @([System.IO.File]::ReadAllText($logOverride) -split "`n" | Where-Object { $_ })
    Assert-Equal 2 $logged.Count 'info level drops debug lines'
    Assert-True (@($logged | Where-Object { $_ -cnotmatch $lineRe }).Count -eq 0) 'every written line matches the contract'
    Assert-True (-not ([System.IO.File]::ReadAllText($logOverride)).Contains('PsSecret-Log-9182')) 'a registered secret never reaches the log'
    Assert-True ($logged[1] -like '* WARN  main   falls back to main') 'unknown component logs as main'

    # --- 2b. one log line per SWIS call (Invoke-SwisRest stubbed) ------------
    $swisLog = Join-Path $scratch 'swis.log'
    [void](Initialize-ToolLog $swisLog 'debug')
    $script:RestCalls = 0
    $realRest = ${function:Invoke-SwisRest}
    function Invoke-SwisRest($Conn, [string]$Method, [string]$RestPath, $Body) {
        $script:RestCalls++
        if ($RestPath -like '*Fail*') { throw 'SWIS HTTP 400 from Invoke/X/Fail' }
        if ($RestPath -eq 'Query') { return [pscustomobject]@{ results = @([pscustomobject]@{ N = 1 }, [pscustomobject]@{ N = 2 }) } }
        return 'ok-id'
    }
    $conn = New-SwisConnection 'orion.example.com' 17774 'admin' 'PsSecret-Conn-4471' $false $false $null
    [void](Invoke-SwisQuery $conn 'SELECT PolicyReportID FROM Cirrus.PolicyReports WHERE Name = @n' @{ n = 'x' })
    [void](Invoke-SwisVerbCall $conn 'Cirrus.PolicyReports' 'AddPolicyRule' @([ordered]@{ RuleName = 'V-1 [high] rule'; RuleId = 'a' }))
    [void](Invoke-SwisVerbCall $conn 'Orion.PolicyEngine.Policy' 'ImportPolicy' @(('y' * 10000)))
    try { [void](Invoke-SwisVerbCall $conn 'X' 'Fail' @(1, $true)) } catch { }
    $swisText = [System.IO.File]::ReadAllText($swisLog)
    $swisLines = @($swisText -split "`n" | Where-Object { $_ -match ' swis   ' -and ($_ -match ' -> ok ' -or $_ -match ' -> error ') })
    Assert-Equal $script:RestCalls $swisLines.Count 'one log line per SWIS call'
    Assert-True ($swisLines[0] -match 'query SELECT .* params \{n="x"\} -> ok \d+ ms, 2 row\(s\)') 'query line carries the row count'
    Assert-True ($swisLines[1] -like '*Cirrus.PolicyReports.AddPolicyRule(<object V-1 `[high`] rule>) -> ok *') 'verb line names entity.verb and the rule'
    Assert-True ($swisLines[3] -like '* WARN  swis   X.Fail(1, true) -> error *SWIS HTTP 400*') 'failed call logged with the error'
    Assert-True ($swisText.Contains('[truncated, ')) 'debug bodies are cut to 4 KB'
    Assert-True ($swisText.Contains("as user 'admin'") -and -not $swisText.Contains('PsSecret-Conn-4471')) 'user and host logged, password never'
    Assert-True (@($swisText -split "`n" | Where-Object { $_ -and $_ -cnotmatch $lineRe }).Count -eq 0) 'debug lines match the contract too'
    Set-Item -Path function:Invoke-SwisRest -Value $realRest

    # --- 2b1. a one-row answer stays readable (StrictMode 2, Windows PowerShell 5.1)
    # Invoke-SwisQuery's one-row array leaves the function as the bare row, and a row read
    # from SWIS JSON is a PSCustomObject, which has no .Count under StrictMode 2. The
    # connection check and the SCM import's read-back once called .Count on it, so every
    # live -Evaluate stopped at "The property 'Count' cannot be found on this object". The
    # stubs further down return hashtables, whose .Count is their key count, so they could
    # not catch it; this stub answers at the REST layer with the objects the server sends.
    $script:OneRowCalls = New-Object System.Collections.ArrayList
    function Invoke-SwisRest($Conn, [string]$Method, [string]$RestPath, $Body) {
        if ($RestPath -ne 'Query') { [void]$script:OneRowCalls.Add($RestPath); return 77 }
        [void]$script:OneRowCalls.Add($Body.query)
        $row = $null
        if ($Body.query -like '*EngineVersion*') { $row = [pscustomobject]@{ EngineVersion = '2026.4.1.4002' } }
        elseif ($Body.query -like '*COUNT(FullName)*') { $row = [pscustomobject]@{ C = 12 } }
        elseif ($Body.query -like '*COUNT(RuleID)*') { $row = [pscustomobject]@{ N = 3 } }
        if ($null -eq $row) { return [pscustomobject]@{ results = @() } }
        return [pscustomobject]@{ results = @($row) }
    }
    $oneRow = Test-SwisConnection $conn
    Assert-Equal 'green' $oneRow.Status 'one-row answers: the connection check reads the version and both module counts'
    Assert-Equal 'connected - platform 2026.4.1.4002; NCM present, SCM policy engine present' $oneRow.Detail 'one-row answers: the connection detail names the platform'
    $oneYaml = "!policy`nname: 'One Row Policy'`nuniqueId: 0f6c2b1e-5d8a-4a7e-9a51-3c1d2e4f5a6b`npluginName: SCM`nrules:`n- displayId: V-1`n"
    $oneImport = Import-ScmPolicyYaml $conn $oneYaml $null
    Assert-Equal 3 $oneImport.Rules 'one-row answers: the SCM import reads the stored rule count back'
    Assert-Equal 77 $oneImport.PolicyId 'one-row answers: the SCM import returns the PolicyID ImportPolicy gave'
    Assert-True (@($script:OneRowCalls | Where-Object { $_ -like 'Invoke/Orion.PolicyEngine.Policy/ImportPolicy' }).Count -eq 1) 'one-row answers: ImportPolicy is called once'
    Set-Item -Path function:Invoke-SwisRest -Value $realRest

    # --- 2b2. API token auth (2026.4+): bearer header, exclusivity, redaction --
    # The same rules test_disa_stig_tool.py checks on SwisClient and auth_mode().
    Assert-Equal 'token' (Resolve-CliAuthMode $true '' $false) 'auth mode: -ApiToken alone is token'
    Assert-Equal 'basic' (Resolve-CliAuthMode $false 'admin' $false) 'auth mode: -Username alone is basic'
    Assert-Equal 'windows' (Resolve-CliAuthMode $false '' $true) 'auth mode: -WindowsAuth alone is windows'
    Assert-Throws { Resolve-CliAuthMode $true 'admin' $false } '-ApiToken and -Username are mutually exclusive' '-ApiToken excludes -Username'
    Assert-Throws { Resolve-CliAuthMode $true '' $true } 'mutually exclusive' '-ApiToken excludes -WindowsAuth'
    Assert-Throws { Resolve-CliAuthMode $false 'admin' $true } 'mutually exclusive' '-Username excludes -WindowsAuth'
    Assert-Throws { Resolve-CliAuthMode $false '' $false } 'pass -Username .* -ApiToken .* or -WindowsAuth' 'no credential choice is an error'
    $tokenLog = Join-Path $scratch 'token.log'
    [void](Initialize-ToolLog $tokenLog 'debug')
    $tokenConn = New-SwisConnection 'orion.example.com' 17774 '' '' $false $false $null 'PsSecret-Tok-6120'
    Assert-Equal 'PsSecret-Tok-6120' $tokenConn.Token 'the connection carries the token'
    Assert-Equal 'Bearer PsSecret-Tok-6120' (Get-SwisAuthHeader $tokenConn) 'token auth sends Authorization: Bearer'
    Assert-Equal ('Basic ' + [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes('admin:PsSecret-Conn-4471'))) (Get-SwisAuthHeader $conn) 'password auth still sends Authorization: Basic'
    $winConn = New-SwisConnection 'orion.example.com' 17774 '' '' $true $false $null
    Assert-True ($null -eq (Get-SwisAuthHeader $winConn)) 'the Windows login sets no Authorization header itself'
    Assert-Throws { New-SwisConnection 'orion.example.com' 17774 'admin' '' $false $false $null 'PsSecret-Tok-6120' } 'mutually exclusive' 'a token and a username are refused together'
    Assert-Throws { New-SwisConnection 'orion.example.com' 17774 '' 'pw' $false $false $null 'PsSecret-Tok-6120' } 'mutually exclusive' 'a token and a password are refused together'
    Assert-Throws { New-SwisConnection 'orion.example.com' 17774 '' '' $true $false $null 'PsSecret-Tok-6120' } 'mutually exclusive' 'a token and the Windows login are refused together'
    Write-ToolLog main error 'server echoed the token PsSecret-Tok-6120 back'
    $tokenText = [System.IO.File]::ReadAllText($tokenLog)
    Assert-True (-not $tokenText.Contains('PsSecret-Tok-6120')) 'the API token never reaches the log'
    Assert-True ($tokenText.Contains('with an API token (bearer)') -and -not $tokenText.Contains("as user ''")) 'the endpoint line names the auth method, not a user'
    Assert-True ($swisText.Contains("as user 'admin' (basic auth)")) 'a password connection says basic auth'

    # --- 2c. XML: DTD/XXE refused with a logged reason; declared encoding ----
    $xmlLog = Join-Path $scratch 'xml.log'
    [void](Initialize-ToolLog $xmlLog 'info')
    $xxe = [System.Text.Encoding]::UTF8.GetBytes('<?xml version="1.0" encoding="UTF-8"?>' + "`n" +
        '<!DOCTYPE Benchmark [<!ENTITY xxe SYSTEM "file:///C:/Windows/win.ini">]>' + "`n" +
        '<Benchmark xmlns="http://checklists.nist.gov/xccdf/1.1" id="XXE_STIG"><title>&xxe;</title></Benchmark>')
    $dtdOnly = [System.Text.Encoding]::UTF8.GetBytes('<?xml version="1.0"?><!DOCTYPE Benchmark [<!ENTITY a "aaaa">]>' +
        '<Benchmark xmlns="http://checklists.nist.gov/xccdf/1.1" id="DTD_STIG"><title>&a;</title></Benchmark>')
    Assert-Equal 0 @(ConvertFrom-BenchmarkXml $xxe 'evil-xccdf.xml').Count 'external-entity document is refused'
    Assert-Equal 0 @(ConvertFrom-BenchmarkXml $dtdOnly 'dtd-xccdf.xml').Count 'any DTD is refused'
    $xmlText = [System.IO.File]::ReadAllText($xmlLog)
    Assert-True ($xmlText -match 'WARN  parse  skipped evil-xccdf\.xml: refused: the document declares a DTD') 'the refusal reason is logged'
    $eacute = [string][char]0xE9
    $cp1252 = [System.Text.Encoding]::GetEncoding(1252).GetBytes('<?xml version="1.0" encoding="windows-1252"?>' +
        '<Benchmark xmlns="http://checklists.nist.gov/xccdf/1.1" id="Enc_STIG"><title>Caf' + $eacute + ' STIG</title></Benchmark>')
    Assert-Equal ('Caf' + $eacute + ' STIG') @(ConvertFrom-BenchmarkXml $cp1252 'enc.xml')[0].Title 'declared windows-1252 encoding is honoured'
    $utf16 = [System.Text.Encoding]::Unicode.GetPreamble() + [System.Text.Encoding]::Unicode.GetBytes('<?xml version="1.0" encoding="UTF-16"?>' +
        '<Benchmark xmlns="http://checklists.nist.gov/xccdf/1.1" id="U16_STIG"><title>Caf' + $eacute + ' STIG</title></Benchmark>')
    Assert-Equal ('Caf' + $eacute + ' STIG') @(ConvertFrom-BenchmarkXml ([byte[]]$utf16) 'u16.xml')[0].Title 'UTF-16 with BOM is read'

    # --- 2d. SCM probe: ids validated, single-quoted literal ----------------
    $tick = [string][char]0x60
    $rsquo = [string][char]0x2019
    Assert-Equal "'it''s'" (ConvertTo-PsSingleQuoted "it's") 'single quote doubled'
    Assert-Equal ("'a" + $tick + 'b $(c) "d"' + "'") (ConvertTo-PsSingleQuoted ('a' + $tick + 'b $(c) "d"')) 'backtick, $( ) and " stay literal'
    Assert-Equal ("'x" + $rsquo + $rsquo + "y'") (ConvertTo-PsSingleQuoted ('x' + $rsquo + 'y')) 'typographic quote doubled'
    Assert-Equal 'V-123' (Get-ScmProbeId 'xccdf_mil.disa.stig_group_V-123' 'xccdf_mil.disa.stig_rule_SV-123r2_rule') 'SCAP prefixes are accepted'
    $nasty = 'V-77$(Remove-Item C:\x)' + $tick + '"' + "'" + $rsquo
    $probeBench = @{ BenchmarkId = 'Probe_STIG'; Title = 'Probe'; Version = '1'; Release = 'R'; StatusDate = ''; Source = 's.xml'; Edition = 'manual'
        Rules = @(@{ VulnId = 'V-1'; RuleId = 'SV-1r1_rule'; StigId = 'X-1'; Severity = 'medium'; Title = 't'; Discussion = ''; CheckContent = ''; OvalRef = ''; FixText = ''; Ccis = @() },
                  @{ VulnId = $nasty; RuleId = 'SV-2$(x)'; StigId = 'X-2'; Severity = 'low'; Title = 't'; Discussion = ''; CheckContent = ''; OvalRef = ''; FixText = ''; Ccis = @() }) }
    $probeYaml = ConvertTo-ScmPolicyYaml $probeBench
    $scripts = @($probeYaml -split "`n" | Where-Object { $_.StartsWith('      script: ') })
    Assert-Equal "      script: `"Write-Host 'V-1 reviewed: False'`"" $scripts[0] 'valid id probe is a single-quoted literal'
    Assert-Equal "      script: `"Write-Host 'V-77_Remove-Item_C_x_ reviewed: False'`"" $scripts[1] 'hostile id is sanitized'
    Assert-True (@($scripts | Where-Object { $_.Contains('$(') -or $_.Contains($tick) }).Count -eq 0) 'no $( or backtick reaches probe source'

    # --- 2e. file names: one sanitizer, 200-character cap -------------------
    Assert-Equal '_.._x.ncm-report.xml' (Get-SafeFileName '../../x' '.ncm-report.xml') '../../x cannot climb out'
    $longName = Get-SafeFileName ('T' * 300) '.scm-policy.yaml'
    Assert-Equal 200 $longName.Length 'a 300-character title is capped at 200'
    Assert-True ($longName.EndsWith('.scm-policy.yaml')) 'the suffix survives the cap'
    Assert-Equal '_CON.ncm-report.xml' (Get-SafeFileName 'CON' '.ncm-report.xml') 'reserved device names are prefixed'
    $outDir = Join-Path $scratch 'out'
    [void](New-Item -ItemType Directory -Path $outDir)
    foreach ($reportName in @('../../evil', ('N' * 250))) {
        $rep = (New-NcmReports @($probeBench) $reportName "(Vendor = 'Cisco')" 'manual' 'DISA STIG' $true)[0]
        $written = Write-ConsoleReportFile $rep $outDir
        Assert-Equal $outDir (Split-Path -Parent $written) "console file for '$($reportName.Substring(0, 5))...' stays in its folder"
        Assert-True (Test-Path -LiteralPath $written) "console file for '$($reportName.Substring(0, 5))...' is written"
    }
    $script:LogState.Path = $null   # later sections do not need the log

    # --- 3. seeds match the Python scheme (benchmark id, else title, then suffix)
    $withId = @{ BenchmarkId = 'Cisco_IOS_Router_NDM_STIG'; Title = 'Cisco IOS Router NDM' }
    $noId = @{ BenchmarkId = ''; Title = 'Untitled Benchmark' }
    Assert-Equal (Get-DeterministicGuid 'stig2ncm-policy:Cisco_IOS_Router_NDM_STIG_v1') (Get-NcmPolicyId $withId) 'NCM PolicyId seeds on the benchmark id and _v1'
    Assert-Equal (Get-DeterministicGuid 'stig2ncm-policy:Untitled Benchmark_v1') (Get-NcmPolicyId $noId) 'NCM PolicyId falls back to the title'
    Assert-Equal (Get-DeterministicGuid 'stig2ncm-scm:Cisco_IOS_Router_NDM_STIG_v1') (Get-ScmPolicyUniqueId $withId) 'SCM uniqueId seeds on the benchmark id and _v1'
    Assert-Equal (Get-DeterministicGuid 'stig2ncm-scm:Untitled Benchmark_v2') (Get-ScmPolicyUniqueId $noId '_v2') 'SCM uniqueId falls back to the title, with the suffix'
    $scapId = @{ BenchmarkId = 'Cisco_IOS_Router_NDM_STIG'; Title = 'Cisco IOS Router NDM'; Edition = 'scap' }
    Assert-Equal (Get-DeterministicGuid 'stig2ncm-scm-scap:Cisco_IOS_Router_NDM_STIG_v1') (Get-ScmPolicyUniqueId $scapId) 'a SCAP Benchmark edition takes its own SCM policy seed'
    Assert-Equal (Get-DeterministicGuid 'stig2ncm-scm-scap-rule:SV-1r1_rule_v1') (Get-ScmRuleUniqueId @{ RuleId = 'SV-1r1_rule' } '_v1' $true) 'and its own SCM rule seed'
    Assert-Equal (Get-DeterministicGuid 'stig2ncm-scm-rule:SV-1r1_rule_v1') (Get-ScmRuleUniqueId @{ RuleId = 'SV-1r1_rule' }) 'a manual STIG rule keeps the earlier seed'
    Assert-True ((Get-NcmPolicyId $withId) -ne (Get-DeterministicGuid 'stig2ncm-policy:Cisco_IOS_Router_NDM_STIGCisco IOS Router NDM')) 'old id+title seed is no longer used'
    Assert-True ((Get-NcmPolicyId $withId) -ne (Get-DeterministicGuid 'stig2ncm-policy:Cisco_IOS_Router_NDM_STIG')) 'the pre-2.0.0 unsuffixed seed is no longer used'

    # --- 3a. version suffix: validation, names, fresh ids per suffix ----------
    foreach ($good in @('_v1', '_v2', '_v10', '')) { Assert-True ($null -ne (Test-Suffix $good)) "suffix '$good' is accepted" }
    foreach ($bad in @('v1', '_V1', '_v', '_v1a', '_v-1', "_v1`n", '_v1 ')) { Assert-Throws { Test-Suffix $bad } 'not valid' "suffix '$($bad.Trim())...' is refused" }
    Assert-Equal ('N' * 247 + '_v1') (Get-SuffixedName ('N' * 300) '_v1') 'a long name keeps its suffix within 250 characters'
    Assert-Equal '_v3' (Get-NextFreeSuffix @('Base_v1', 'Base_v2', 'Other_v9', 'Base') 'Base' '_v1') 'next free suffix is one above the highest for the same base'
    Assert-Equal '_v5' (Get-NextFreeSuffix @('Base_v1') 'Base' '_v4') 'next free suffix is above the one that collided'
    $sfxRule = @{ VulnId = 'V-1'; RuleId = 'SV-1r1_rule'; StigId = 'X-1'; Severity = 'high'; Title = 'r'; Discussion = ''; CheckContent = ''; OvalRef = ''; FixText = ''; Ccis = @() }
    $sfxBench = @{ BenchmarkId = 'Sfx_STIG'; Title = 'Sfx'; Version = '1'; Release = 'R1'; StatusDate = ''; Source = 's.xml'; Edition = 'manual'; Rules = @($sfxRule) }
    $v1 = (New-NcmReports @($sfxBench) 'Pkg' "(Vendor = 'Cisco')" 'manual' 'DISA STIG' $true 'Any')[0]
    $v2 = (New-NcmReports @($sfxBench) 'Pkg' "(Vendor = 'Cisco')" 'manual' 'DISA STIG' $true 'Any' '_v2')[0]
    Assert-Equal 'Pkg - Sfx_STIG_v1' $v1.Name 'report name ends in _v1 by default'
    Assert-Equal 'Sfx V1 (R1)_v2' $v2.AssignedPolicies[0].PolicyName 'policy name ends in the suffix'
    Assert-Equal (Get-DeterministicGuid 'stig2ncm:SV-1r1_rule_v1') $v1.AssignedPolicies[0].AssignedPolicyRules[0].RuleId 'RuleId seed carries the suffix'
    Assert-True ($v1.AssignedPolicies[0].PolicyId -ne $v2.AssignedPolicies[0].PolicyId -and
        $v1.AssignedPolicies[0].AssignedPolicyRules[0].RuleId -ne $v2.AssignedPolicies[0].AssignedPolicyRules[0].RuleId) '_v2 gives entirely fresh ids'
    $sfxYaml = ConvertTo-ScmPolicyYaml $sfxBench '_v2'
    Assert-True ($sfxYaml.Contains('name: "Sfx V1 (R1)_v2"') -and $sfxYaml.Contains('  uniqueId: ' + (Get-DeterministicGuid 'stig2ncm-scm-rule:SV-1r1_rule_v2'))) 'SCM name and rule uniqueId carry the suffix'

    # --- 3b. NCM scope: Cisco platform table (Tentative), refusals, escaping --
    $platformCases = [ordered]@{
        'U_Cisco_IOS-XE_Router_NDM_STIG' = 'IOS-XE'; 'Cisco IOS XE Switch L2S' = 'IOS-XE'; 'Cisco_IOS_XE_Switch_RTR_STIG' = 'IOS-XE'
        'Cisco IOS XR Router' = 'IOS-XR'; 'Cisco_IOS-XR_Router_RTR_STIG' = 'IOS-XR'; 'Cisco NX OS Switch' = 'NX-OS'
        'U_Cisco_NX-OS_Switch_Y26M07_STIG' = 'NX-OS'; 'Cisco ASA Firewall' = 'ASA'; 'Cisco IOS Router NDM' = 'IOS'; 'Cisco ISE NAC' = ''
    }
    foreach ($k in $platformCases.Keys) { $pc = @(Get-CiscoPlatform $k); Assert-Equal $platformCases[$k] ([string]$pc[0]) "platform of '$k'" }
    $mkBench = { param($id, $title) @{ BenchmarkId = $id; Title = $title; Source = "$id-xccdf.xml"; Version = '1'; Release = 'R'; StatusDate = ''; Edition = 'manual'; Rules = @() } }
    $xe = Resolve-NcmScope @(& $mkBench 'Cisco_IOS_XE_Router_NDM_STIG' 'Cisco IOS XE Router NDM') 'U_Cisco_IOS-XE_Router_Y26M07_STIG.zip' 'auto' '' ''
    Assert-Equal "(Vendor = 'Cisco' AND MachineType LIKE '%IOS-XE%')" $xe.Where 'Cisco IOS XE scope adds the MachineType pattern'
    # 2.3.0: SCM registry checks, drafted only in heuristic mode from one exact HKLM REG_DWORD value.
    $regText = "If not configured, this is a finding:`r`n`r`nRegistry Hive: HKEY_LOCAL_MACHINE `r`nRegistry Path: \SOFTWARE\Policies\Test\`r`n`r`nValue Name: TestValue`r`n`r`nValue Type: REG_DWORD`r`nValue: 0x00000001 (1)`r`n"
    $rc = Get-ScmRegistryCheck $regText
    Assert-True ($rc -and $rc.Key -ceq 'HKEY_LOCAL_MACHINE\SOFTWARE\Policies\Test\' -and $rc.Name -ceq 'TestValue' -and $rc.Expected -eq 1 -and -not $rc.AllowMissing) 'a single exact DWORD becomes a registry check'
    $rcMissing = Get-ScmRegistryCheck ($regText.Replace('0x00000001 (1)', '0 (or if the Value Name does not exist)'))
    Assert-True ($rcMissing -and $rcMissing.Expected -eq 0 -and $rcMissing.AllowMissing) 'a value that may be missing is recognized'
    Assert-True ($null -eq (Get-ScmRegistryCheck ($regText.Replace('0x00000001 (1)', '0x00000001 (1) (or greater)')))) 'a range stays an attestation'
    Assert-True ($null -eq (Get-ScmRegistryCheck ($regText.Replace('HKEY_LOCAL_MACHINE', 'HKEY_CURRENT_USER')))) 'HKEY_CURRENT_USER stays an attestation'
    Assert-True ($null -eq (Get-ScmRegistryCheck ($regText.Replace('TestValue', 'Bad$(x)')))) 'a value name outside the allow-list stays an attestation'
    Assert-True ($null -eq (Get-ScmRegistryCheck ($regText + "Value Name: Second`r`nValue: 1`r`n"))) 'two values stay an attestation'
    Assert-True ($null -eq (Get-ScmRegistryCheck ("It is NA for other systems.`r`n" + $regText))) 'an NA clause stays an attestation'
    Assert-True ($null -eq (Get-ScmRegistryCheck ("This is not applicable for Domain Controllers.`r`n" + $regText))) 'a not applicable clause stays an attestation'
    Assert-True ($null -ne (Get-ScmRegistryCheck ("Verify the NAS and DNA settings.`r`n" + $regText))) 'NA inside a longer word is not an applicability clause'
    $regBench = @{ BenchmarkId = 'Reg_STIG'; Title = 'Reg STIG'; Source = 'reg-xccdf.xml'; Version = '1'; Release = 'R'; StatusDate = ''; Edition = 'manual'
                   Rules = @(@{ VulnId = 'V-41'; RuleId = 'SV-41r1_rule'; StigId = 'T-41'; Severity = 'medium'; Title = 'Reg rule'; Discussion = 'd'; CheckContent = $regText; OvalRef = ''; FixText = 'f'; Ccis = @() },
                             @{ VulnId = 'V-42'; RuleId = 'SV-42r1_rule'; StigId = 'T-42'; Severity = 'medium'; Title = 'Manual rule'; Discussion = 'd'; CheckContent = 'Verify it by hand.'; OvalRef = ''; FixText = 'f'; Ccis = @() }) }
    $regManual = ConvertTo-ScmPolicyYaml $regBench
    Assert-True (-not $regManual.Contains('!scm.registry')) 'manual mode drafts no registry check'
    $regYaml = ConvertTo-ScmPolicyYaml $regBench '_v1' 'windows' $null 'heuristic'
    Assert-True ($regYaml.Contains("  condition: !equals`n    expected: 1`n    source: !scm.registry`n      key: `"HKEY_LOCAL_MACHINE\\SOFTWARE\\Policies\\Test\\`"`n      name: `"TestValue`"`n")) 'heuristic mode writes the registry condition'
    Assert-True ($regYaml.Contains('1 of 2 rules read one registry value') -and $regYaml.Contains("V-42 reviewed: False")) 'the policy says how many rules are registry checks and keeps the rest as attestations'
    Assert-True (-not (ConvertTo-ScmPolicyYaml $regBench '_v1' 'linux' $null 'heuristic').Contains('!scm.registry')) 'a Linux policy drafts no registry check'
    # 2.2.1: classic IOS carries no MachineType pattern (a live 2026.4.1 server reports the
    # hardware model there), so the scope is the vendor alone and -MachineType narrows it.
    $ios = Resolve-NcmScope @(& $mkBench 'Cisco_IOS_Router_NDM_STIG' 'Cisco IOS Router NDM') 'U_Cisco_IOS_Router_Y26M10_STIG.zip' 'auto' '' ''
    Assert-Equal "(Vendor = 'Cisco')" $ios.Where 'classic Cisco IOS scope is Vendor only'
    Assert-True ($ios.Platform -eq 'IOS' -and -not $ios.MachineType) 'classic IOS keeps its platform and has no MachineType pattern'
    $iosNarrow = Resolve-NcmScope @(& $mkBench 'Cisco_IOS_Router_NDM_STIG' 'Cisco IOS Router NDM') 'U_Cisco_IOS_Router_Y26M10_STIG.zip' 'auto' '' 'Cisco 19%'
    Assert-Equal "(Vendor = 'Cisco' AND MachineType LIKE 'Cisco 19%')" $iosNarrow.Where '-MachineType narrows a classic IOS scope'
    $sel = New-NodeSelectionString $xe.Where
    Assert-True ($sel.Contains('<SelectedValue>Cisco</SelectedValue>') -and -not $sel.Substring(0, $sel.IndexOf('SQL:')).Contains('MachineType')) 'the picker stays Vendor-only'
    $jun = Resolve-NcmScope @(& $mkBench 'Juniper_SRX_STIG' 'Juniper SRX SG NDM') 'U_Juniper_SRX.zip' 'auto' '' ''
    Assert-Equal "(Vendor = 'Juniper')" $jun.Where 'other vendors keep a Vendor-only scope'
    Assert-Throws { Resolve-NcmScope @(& $mkBench 'Router_SRG' 'Router Security Requirements Guide') 'U_Router_V5R2_SRG.zip' 'auto' '' '' } 'no longer assumes Cisco' 'an unrecognized network STIG is refused'
    Assert-Throws { Resolve-NcmScope @(& $mkBench 'Cisco_ISE_STIG' 'Cisco ISE NAC') 'U_Cisco_ISE.zip' 'auto' '' '' } 'MachineType PATTERN' 'a Cisco STIG without a platform is refused'
    Assert-Throws { Resolve-NcmScope @((& $mkBench 'A' 'Cisco IOS XE Router'), (& $mkBench 'B' 'Cisco ASA Firewall')) 'U_Cisco_Mixed.zip' 'auto' '' '' } 'different Cisco platforms' 'mixed platforms are refused'
    $over = Resolve-NcmScope @(& $mkBench 'Router_SRG' 'Router SRG') 'U_Router_SRG.zip' 'auto' "O'Brien" "%x'y%"
    Assert-Equal "(Vendor = 'O''Brien' AND MachineType LIKE '%x''y%')" $over.Where 'single quotes are doubled in the WHERE fragment'
    Assert-True ((New-NodeSelectionString "(Vendor = 'A&B <x>')").Contains('<SelectedValue>A&amp;B &lt;x&gt;</SelectedValue>')) 'the picker vendor is XML-escaped'
    Assert-Throws { Resolve-NcmScope @(& $mkBench 'X' 'Cisco IOS Router') 'x.zip' "(Vendor = 'Cisco')" 'Cisco' '' } 'not both' '-NodeWhere with -Vendor is refused'

    # --- 3c. SCM probe template validation and substitution ------------------
    $goodTemplate = "!scm.powershell`ndescription: `"probe {id}`"`nscript: 'Write-Host ''{id} reviewed: False'''`n"
    $lines = ConvertFrom-ProbeTemplate $goodTemplate 't'
    Assert-Equal 3 $lines.Count 'a valid template parses'
    $probed = Get-ScmProbeLines 'V-9' 'X-9' $lines
    Assert-Equal "      script: 'Write-Host ''V-9 reviewed: False'''" $probed[2] '{id} becomes the validated id'
    foreach ($badTemplate in @("description: x`n", "!scm.powershell`nscript: Write-Host {id}`n", "!scm.powershell`n{id}: x`n",
                               "!scm.powershell`n- item`n", "!scm.powershell`nscript: |`n  x`n", "!scm.powershell`nscript: &a x`n",
                               "!scm.powershell`n`tscript: x`n", "!scm.powershell`nscript: `"\{id}`"`n", "!scm.powershell`n  script: x`n",
                               ("!scm.powershell`nscript: `"" + ('x' * 5000) + "`"`n"))) {
        Assert-Throws { ConvertFrom-ProbeTemplate $badTemplate 't' } '.' ('a bad template is refused: ' + ($badTemplate -replace "`n", ' | ').Substring(0, [Math]::Min(40, $badTemplate.Length)))
    }
    $linuxLog = Join-Path $scratch 'linux.log'
    [void](Initialize-ToolLog $linuxLog 'info')
    Write-ScmProbePlan 'linux' $null '' $null
    Assert-True ([System.IO.File]::ReadAllText($linuxLog) -match "WARN  scm    \[SCM\] warning: Linux STIG routed to SCM.*Testing Linux STIGs in SCM") 'Linux logs a WARN pointing to the README'
    $script:LogState.Path = $null

    # --- 4. uniqueId / name preflight survives CRLF -------------------------
    $lf = "!policy`nname: 'IIS Test Policy'`nuniqueId: 81d7a7f2-d976-486d-a6b9-39f2298c2348`npluginName: SCM`nrules:`n- displayId: V-1`n"
    $crlf = $lf -replace "`n", "`r`n"
    foreach ($case in @(@('LF', $lf), @('CRLF', $crlf))) {
        $info = Get-ScmPolicyInfo $case[1]
        Assert-Equal '81d7a7f2-d976-486d-a6b9-39f2298c2348' $info.UniqueId "uniqueId found ($($case[0]))"
        Assert-Equal 'IIS Test Policy' $info.Name "name found ($($case[0]))"
        Assert-True $info.IsPolicy "recognized as a policy ($($case[0]))"
    }
    $oldRegex = [regex]::Match($crlf, '(?m)^uniqueId:\s*(\S+)$')
    Assert-True (-not $oldRegex.Success) 'the pre-fix regex really does miss CRLF (guards the test itself)'

    # --- 5. SCM file routing: .scm-policy.yaml, legacy .scm-profile, JSON profile
    $policyNew = Join-Path $scratch 'x.scm-policy.yaml'
    [System.IO.File]::WriteAllText($policyNew, $lf, $utf8)
    Assert-Equal $lf (Read-ScmPolicyFile $policyNew $captureLog) 'reads .scm-policy.yaml'
    Assert-Equal 'SCM' (Get-FileModule $policyNew) '.scm-policy.yaml routes to SCM'

    $legacy = Join-Path $scratch 'legacy.scm-profile'
    [System.IO.File]::WriteAllText($legacy, $crlf, $utf8)
    $noteLog.Clear()
    Assert-Equal $crlf (Read-ScmPolicyFile $legacy $captureLog) 'legacy .scm-profile policy YAML is accepted'
    Assert-True ((@($noteLog) -join ' ') -match 'older build') 'legacy .scm-profile prints a deprecation note'

    $utf16Policy = Join-Path $scratch 'exported.yaml'
    [System.IO.File]::WriteAllText($utf16Policy, $lf, [System.Text.Encoding]::Unicode)   # UTF-16LE + BOM
    Assert-Equal $lf (Read-ScmPolicyFile $utf16Policy $null) 'UTF-16LE policy YAML with BOM decodes'

    $profileJson = '{"name":"Scheduled Task Profile","uniqueId":"ce741ac1-d041-49cb-bb86-613ef130b6bf","profileElements":[{"type":"powershell","settings":"{\"path\":\"Get-ScheduledTask\"}"}]}'
    $profile = Join-Path $scratch 'Scheduled_Task_Profile.scm-profile'
    [System.IO.File]::WriteAllText($profile, $profileJson, [System.Text.Encoding]::Unicode)
    Assert-Throws { Read-ScmPolicyFile $profile $null } 'collection profile' 'JSON .scm-profile is refused as a collection profile'
    Assert-Throws { Get-FileModule $profile } 'collection profile' 'Get-FileModule refuses a JSON .scm-profile'

    # --- 5b. a zip of SCM policy YAML is an SCM input (2.1.0) ---------------
    Add-Type -AssemblyName System.IO.Compression
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    function New-TestZip([string]$ZipPath, $Members) {
        # $Members: array of @(name, bytes)
        if (Test-Path -LiteralPath $ZipPath) { Remove-Item -LiteralPath $ZipPath }
        $fs = [System.IO.File]::Open($ZipPath, 'CreateNew')
        $za = New-Object System.IO.Compression.ZipArchive($fs, 'Create')
        foreach ($m in $Members) {
            $e = $za.CreateEntry($m[0]); $s = $e.Open(); $s.Write($m[1], 0, $m[1].Length); $s.Dispose()
        }
        $za.Dispose(); $fs.Dispose()
    }
    $policy2 = $lf.Replace('IIS Test Policy', 'SQL Test Policy').Replace('81d7a7f2-d976-486d-a6b9-39f2298c2348', '2c5417c0-eec4-441f-b1cc-3144cdbafddc')
    # UTF-8 with a BOM and CRLF, exactly as SolarWinds ships policy packs.
    $crlfBom = [byte[]]@(0xEF, 0xBB, 0xBF) + [System.Text.Encoding]::UTF8.GetBytes($crlf)
    $policyZip = Join-Path $scratch 'Policies.zip'
    New-TestZip $policyZip @(
        @('IIS_8.5_Server_STIG_(version_1,_rel._10).yaml', $crlfBom),
        @('sub/SQL.yml', [System.Text.Encoding]::UTF8.GetBytes($policy2)),
        @('Readme.pdf', [System.Text.Encoding]::ASCII.GetBytes('%PDF-1.4')))
    Assert-Equal 'SCM' (Get-FileModule $policyZip) 'a zip of policy YAML routes to SCM'
    $zipItems = Get-ScmInputs $policyZip $null   # one array object; see Get-ScmInputs
    Assert-Equal 2 $zipItems.Count 'both policy members are read and the PDF is skipped'
    Assert-Equal 'IIS_8.5_Server_STIG_(version_1,_rel._10).yaml' $zipItems[0].Member 'members come in ordinal order'
    Assert-Equal $crlf $zipItems[0].Text 'BOM stripped, CRLF kept: ImportPolicy gets the member text verbatim'
    Assert-Equal 'sub/SQL.yml' $zipItems[1].Member 'a member in a folder is read too'
    $unpackDir = Join-Path $scratch 'unpacked'
    New-Item -ItemType Directory -Path $unpackDir | Out-Null
    $unpacked = Write-ScmPolicyMembers $zipItems $unpackDir $null   # one array object, like Get-ScmInputs
    Assert-Equal 'IIS_8.5_Server_STIG__version_1__rel._10_.yaml' (Split-Path -Leaf $unpacked[0]) 'unpacked member name is sanitized like Python'
    Assert-Equal ([Convert]::ToBase64String($crlfBom)) ([Convert]::ToBase64String([System.IO.File]::ReadAllBytes($unpacked[0]))) 'unpacked bytes are unchanged'
    $mixedZip = Join-Path $scratch 'mixed.zip'
    New-TestZip $mixedZip @(@('a.yaml', $crlfBom), @('U_X-xccdf.xml', [System.Text.Encoding]::UTF8.GetBytes('<x/>')))
    Assert-Throws { Get-ScmInputs $mixedZip $null } 'mixes SCM policy YAML' 'a zip mixing policy YAML and XCCDF is refused'
    $noneZip = Join-Path $scratch 'none.zip'
    New-TestZip $noneZip @(@('notes.yaml', [System.Text.Encoding]::UTF8.GetBytes("a: 1`n")), @('p.yml', [System.Text.Encoding]::UTF8.GetBytes($profileJson)))
    Assert-Throws { Get-ScmInputs $noneZip $null } 'none of its 2' 'a zip whose YAML members are not policies is refused'
    $xmlOnlyZip = Join-Path $scratch 'stig.zip'
    New-TestZip $xmlOnlyZip @(, @('U_X-xccdf.xml', [System.Text.Encoding]::UTF8.GetBytes('<x/>')))   # @(, …): one member, not flattened
    Assert-True ($null -eq (Get-ScmInputs $xmlOnlyZip $null)) 'a zip without YAML members is left to the XCCDF reader'

    # --- 6. Import-ScmPolicyYaml validates !policy before any SWIS call -----
    $script:Calls = New-Object System.Collections.ArrayList
    function Invoke-SwisVerbCall($Conn, [string]$Entity, [string]$SwisVerb, [array]$Arguments) {
        [void]$script:Calls.Add("$SwisVerb"); return $null
    }
    function Invoke-SwisQuery($Conn, [string]$Swql, $Parameters) { [void]$script:Calls.Add('query'); return @() }
    Assert-Throws { Import-ScmPolicyYaml @{} 'name: not a policy' $captureLog } 'not an SCM compliance policy' 'Import-ScmPolicyYaml rejects text without !policy'
    Assert-Equal 0 $script:Calls.Count 'no SWIS call made for rejected text'

    # --- 6b. Import-ScmPolicyItems checks every member before the first import
    function Invoke-SwisQuery($Conn, [string]$Swql, $Parameters) {
        [void]$script:Calls.Add('query')
        if ($Swql -match 'FROM Orion.PolicyEngine.Policy WHERE' -and $Parameters.n -eq 'SQL Test Policy') {
            return @(@{ PolicyID = 7; Name = 'SQL Test Policy'; UniqueId = 'other'; BuiltIn = $true })
        }
        return @()
    }
    $script:Calls.Clear()
    Assert-Throws { Import-ScmPolicyItems @{} $zipItems $null $null } 'SQL\.yml: a policy with the same name already exists.*built in.*Nothing was imported' 'a collision on the second member refuses the whole zip'
    Assert-Equal 0 (@($script:Calls | Where-Object { $_ -eq 'ImportPolicy' })).Count 'no ImportPolicy call was made for the refused zip'
    function Invoke-SwisQuery($Conn, [string]$Swql, $Parameters) { [void]$script:Calls.Add('query'); return @() }

    # --- 6c. Get-NcmServerAudit is read-only and finds orphan rules (2.1.0) --
    function Invoke-SwisQuery($Conn, [string]$Swql, $Parameters) {
        [void]$script:Calls.Add('query')
        if ($Swql -match 'FROM Cirrus.PolicyRules WHERE Owner = @o') {
            return @(@{ PolicyRuleID = 'aaaa'; Name = 'linked'; Grouping = 'g' }, @{ PolicyRuleID = 'bbbb'; Name = 'orphan'; Grouping = 'g' })
        }
        if ($Swql -match 'FROM Cirrus.PolicyRuleAssignment WHERE PolicyRuleID IN @ids') { return @(@{ PolicyID = 'p1'; PolicyRuleID = 'AAAA' }) }
        if ($Swql -match 'FROM Cirrus.PolicyReports WHERE Name = @n') { return @(@{ PolicyReportID = 'r1'; Name = $Parameters.n; Grouping = 'g' }) }
        if ($Swql -match 'FROM Cirrus.PolicyAssignment WHERE PolicyReportID IN @ids') { return @(@{ PolicyReportID = 'r1'; PolicyID = 'p1' }) }
        if ($Swql -match 'FROM Cirrus.Policies WHERE PolicyID IN @ids') { return @(@{ PolicyID = 'p1'; Name = 'pol' }) }
        return @()
    }
    $script:Calls.Clear()
    $serverAudit = Get-NcmServerAudit @{} @('Rep') @() @() @('x') @('linked')
    Assert-Equal 1 (@($serverAudit.reports)).Count 'audit finds the report by name'
    Assert-Equal 1 (@($serverAudit.policies)).Count 'audit finds the policy through the assignment'
    Assert-Equal 'bbbb' (@($serverAudit.orphans))[0].PolicyRuleID 'the tool-owned rule no policy references is an orphan (id match is case-insensitive)'
    Assert-Equal 0 (@($script:Calls | Where-Object { $_ -ne 'query' })).Count 'the audit only queries'
    function Invoke-SwisQuery($Conn, [string]$Swql, $Parameters) { [void]$script:Calls.Add('query'); return @() }

    # --- 6e. JSON objects take the server's member shape (2.1.0) ------------
    $script:NcmShapes.Clear()
    $script:NcmShapes['rule'] = [ordered]@{ Comments = $null; Flag = $true; N = 2; L = @(); O = (New-Object PSObject) }
    $shaped = ConvertTo-ServerShape ([ordered]@{ RuleId = 'x'; comments = 'c'; Odd = 1 }) 'rule'
    Assert-Equal 'Comments,Flag,N,L,O' (@($shaped.Keys) -join ',') 'server member order; the tool''s members the server does not show are dropped'
    Assert-Equal 'c' $shaped['Comments'] 'the tool''s value is kept regardless of key case'
    foreach ($pair in @(@('RuleId', 'ID'), @('RuleName', 'Name'), @('PolicyId', 'ID'), @('PolicyName', 'Name'),
                        @('AssignedRulesList', 'AssgnedPolicyRulesList'), @('AssignedPolicyRules', 'AssgnedPolicyRules'),
                        @('NodeSelectionCriterias', 'SelectionCriterias'), @('AssignedPolicies', 'Policies'))) {
        Assert-Equal (Get-MemberStem $pair[1]) (Get-MemberStem $pair[0]) "stem of $($pair[0]) matches the server's $($pair[1])"
    }
    Assert-True ((Get-MemberStem 'AssignedPoliciesList') -ne (Get-MemberStem 'Policies')) 'the id list and the nested list keep distinct stems'
    Assert-Equal $false $shaped['Flag'] 'a missing boolean member is sent false'
    Assert-Equal 0 $shaped['N'] 'a missing numeric member is sent 0'
    Assert-Equal 0 (@($shaped['L'])).Count 'a missing array member is sent empty'
    Assert-True ($null -eq $shaped['O']) 'a missing object member is sent null'
    $script:NcmShapes.Clear()
    $plain = [ordered]@{ RuleId = 'x' }
    Assert-True ([object]::ReferenceEquals($plain, (ConvertTo-ServerShape $plain 'rule'))) 'without a learned shape the object is sent as it is'
    function Invoke-SwisVerbCall($Conn, [string]$Entity, [string]$SwisVerb, [array]$Arguments) {
        [void]$script:Calls.Add("$SwisVerb")
        if ($SwisVerb -eq 'GetPolicyRule') { return [PSCustomObject]@{ ID = $Arguments[0]; ServerOnlyMember = $null; Name = 'existing' } }
        return $null
    }
    function Invoke-SwisQuery($Conn, [string]$Swql, $Parameters) {
        [void]$script:Calls.Add('query')
        if ($Swql -eq 'SELECT TOP 1 PolicyRuleID FROM Cirrus.PolicyRules') { return @(@{ PolicyRuleID = 'r0' }) }
        return @()
    }
    Initialize-NcmShapes @{} $null
    Assert-Equal 'ID,ServerOnlyMember,Name' (@($script:NcmShapes['rule'].Keys) -join ',') 'the rule shape is read from GetPolicyRule on an existing rule'
    Assert-True (-not $script:NcmShapes.ContainsKey('policy')) 'a table without rows leaves that kind to the published contract'
    $wire = Get-WireArgument 'json' 'rule' ([ordered]@{ RuleName = 'n'; RuleId = 'id'; IsConfigBlockPatternRegEx = $false }) $null
    Assert-Equal 'ID,ServerOnlyMember,Name' (@($wire.Keys) -join ',') 'the JSON wire argument follows the learned shape'
    Assert-Equal 'id' $wire['ID'] 'RuleId is sent as the server''s ID'
    Assert-Equal 'n' $wire['Name'] 'RuleName is sent as the server''s Name'
    Assert-Equal '' $wire['ServerOnlyMember'] 'the server-only member is sent empty'
    $script:NcmShapes.Clear()
    function Invoke-SwisVerbCall($Conn, [string]$Entity, [string]$SwisVerb, [array]$Arguments) { [void]$script:Calls.Add("$SwisVerb"); return $null }
    function Invoke-SwisQuery($Conn, [string]$Swql, $Parameters) { [void]$script:Calls.Add('query'); return @() }

    # --- 6d. import summaries name the route and the totals (2.1.0) -------
    $sumReport = @{ Name = 'Rep_v1'; AssignedPolicies = @(@{ PolicyName = 'P'; AssignedPolicyRules = @(@{ RuleId = 'a' }, @{ RuleId = 'b' }) }) }
    $script:NcmImportRoutes['Rep_v1'] = 'API, per item (JSON contract objects)'
    $sumLines = Get-NcmImportSummary @($sumReport) @(@{ Report = $sumReport; ReportId = 'abc'; Rules = 2 }) @()
    Assert-Equal 'imported via API, per item (JSON contract objects): "Rep_v1" (abc) - 1 policy(ies), 2 rules' $sumLines[0] 'summary names the route, id and counts'
    Assert-Equal 'NCM totals: 1 of 1 report(s), 1 of 1 policy(ies), 2 of 2 rule(s) imported and verified on the server' $sumLines[-1] 'NCM totals line'
    $sumLines = Get-NcmImportSummary @($sumReport) @() @($sumReport) $true
    Assert-True ($sumLines[0].StartsWith('console-importable file written; import it through the web console: "Rep_v1"')) 'a report the API refused is listed with its console file'
    Assert-True ((Get-NcmOfflineSummary @($sumReport) @('a.xml')).StartsWith('NCM totals: 1 console file(s) written for 1 report(s), 1 policy(ies), 2 rule(s)')) 'offline totals'
    $scmLines = Get-ScmImportSummary @(@{ Name = 'IIS Test Policy'; PolicyId = 7; Rules = 18 }, @{ Name = 'SQL'; PolicyId = $null; Rules = 79 })
    Assert-Equal 'SCM policy "IIS Test Policy" (PolicyID 7) - 18 rules defined' $scmLines[0] 'SCM line with id'
    Assert-Equal 'SCM policy "SQL" - 79 rules defined' $scmLines[1] 'SCM line without id'
    Assert-Equal 'SCM totals: 2 policy(ies), 97 rule(s) imported' $scmLines[-1] 'SCM totals line'
    Assert-Equal 1 (Get-ScmRuleCount $crlf) 'rule count survives CRLF'

    # --- 7. report naming and truncation match Python ----------------------
    $bench = @{ BenchmarkId = 'B1'; Title = 'T' * 300; Version = '1'; Release = 'Release: 1'; StatusDate = '';
                Source = 's.xml'; Edition = 'manual'; Rules = @(@{ VulnId = 'V-1'; RuleId = 'SV-1r1_rule'; StigId = 'X-1';
                Severity = 'high'; Title = 'rule'; Discussion = ''; CheckContent = ''; OvalRef = ''; FixText = ''; Ccis = @() }) }
    Assert-Equal '' (Get-ReportBaseName 'C:\x\U_Foo-xccdf.xml' '') '.xml input has no base name'
    Assert-Equal 'U_Foo_STIG' (Get-ReportBaseName 'C:\x\U_Foo_STIG.zip' '') '.zip input uses its file name'
    Assert-Equal 'Mine' (Get-ReportBaseName 'C:\x\U_Foo_STIG.zip' 'Mine') '-Name wins'
    # New-NcmReports returns its array with a unary comma, so assign it rather
    # than wrapping the call in @() (which would nest the array one level).
    $built = New-NcmReports @($bench) '' "(Vendor = 'Cisco')" 'manual' 'DISA STIG' $true 'Running'; $r = $built[0]
    Assert-Equal 250 $r.Name.Length 'report named after a long title is cut to 250'
    Assert-Equal 100 $r.AssignedPolicies[0].PolicyName.Length 'a policy name over the limit is shortened and cut to 100 (Python POLICY_NAME_LIMIT)'
    $longBench = @{ BenchmarkId = 'NDM'; Title = 'Cisco IOS Router NDM Security Technical Implementation Guide'; Version = '3'; Release = 'Release: 8 Benchmark Date: 01 Jul 2026'; StatusDate = ''; Source = 's.xml'; Edition = 'manual'; Rules = @() }
    Assert-Equal 'Cisco IOS Router NDM Security Technical Implementation Guide V3 R8_v1' (Get-NcmPolicyName $longBench '_v1') 'a long policy name carries R<n> instead of the full release text'
    Assert-Equal 'limits for SSH - HTTPS - and root' (Get-NcmSafeName 'limits for SSH, HTTPS, and root') 'commas become " -" (NCM refuses a name with a comma)'
    $serverStored = [PSCustomObject]@{ Name = 'Rep_v1'; AssignedPoliciesList = @('p'); Policies = @([PSCustomObject]@{
        Name = 'Pol_v1'; NodeSelectionString = "WebCriteria:<x/>SQL:Where (Vendor = 'Cisco') "
        AssgnedPolicyRules = @([PSCustomObject]@{ Name = 'V-1 [medium] A' }, [PSCustomObject]@{ Name = 'V-2 [low] B' }) }) }
    $readTree = Get-ReadBackTree $serverStored
    Assert-Equal 'Pol_v1' $readTree.Policies[0].Policy 'read-back accepts the server''s Policies / Name members'
    Assert-Equal 'V-1 [medium] A,V-2 [low] B' (@($readTree.Policies[0].Rules) -join ',') 'read-back accepts AssgnedPolicyRules / Name'
    Assert-Equal "Where (Vendor = 'Cisco')" (Get-StoredScopeSql $serverStored) 'the stored scope SQL is read back'
    # --- 6f. -Mode blocks and the pattern-drafts file (2.1.0) ---------------
    $ipv6Check = ("Review the router configuration to determine if it is compliant with this requirement.`n`n" +
        "Step 1: Verify that an inbound IPv6 ACL has been configured on the external interface.`n`n" +
        "interface gigabitethernet1/0`n ipv6 address 2001::1:0:22/64`n ipv6 traffic-filter FILTER_IPV6 in`n`n" +
        "ipv6 access-list FILTER_IPV6`n deny 60 any any dest-option log`n deny hbh any any dest-option log`n" +
        " permit ipv6 " + [char]0x2026 + "`n " + [char]0x2026 + "`n deny ipv6 any any log`n`n" +
        'If the router is not configured to drop IPv6 packets, this is a finding.')
    $cfgBlocks = Get-ConfigBlocks $ipv6Check
    Assert-Equal 3 @($cfgBlocks).Count 'three example blocks, prose and ellipses left out'
    Assert-Equal "interface gigabitethernet1/0`n ipv6 address 2001::1:0:22/64`n ipv6 traffic-filter FILTER_IPV6 in" (@($cfgBlocks[0]) -join "`n") 'the first block keeps its indentation'
    Assert-Equal ' permit ipv6' (@($cfgBlocks[1])[-1]) 'a trailing ellipsis is cut'
    $blockRule = @{ VulnId = 'V-1'; RuleId = 'SV-1r1_rule'; StigId = 'T-1'; Severity = 'medium'; Title = 'T'; Discussion = 'd'; CheckContent = $ipv6Check; OvalRef = ''; FixText = 'Fix it.'; Ccis = @('CCI-000001'); DisplayId = 'V-1'; LegacyIds = @(); SrgId = ''; Sections = @() }
    $built = New-NcmRule $blockRule 'G' 'blocks'
    Assert-True ([bool]$built.AdvancedMode) 'blocks mode sets AdvancedMode'
    Assert-Equal 3 @($built.MultiLineRulePatterns).Count 'one pattern per block'
    Assert-Equal ',AND,AND' (@($built.MultiLineRulePatterns | ForEach-Object { $_.Condition }) -join ',') 'blocks are AND-joined'
    Assert-Equal '' $built.SimplePatternText 'no simple pattern in advanced mode'
    Assert-Equal "Fix Text:`nFix it.`n`nCCI: CCI-000001" $built.RemediateScript 'the Remediation field holds the Fix Text and CCIs only'
    Assert-True ($built.Comments.Contains('DRAFT BLOCKS: 3 configuration example block(s)')) 'the note says where the patterns came from'
    $draftsPath = Join-Path $scratch 'drafts.json'
    [System.IO.File]::WriteAllText($draftsPath, ('{"schema":"disa-stig-tool/pattern-drafts/1","rules":{"V-1":{"advanced":true,"must_exist":true,"note":"reviewed",' +
        '"patterns":[{"pattern":"ipv6 traffic-filter FILTER_IPV6 in","type":"Like","must_contain":true}]},' +
        '"V-2":{"pattern":"ip http server","type":"Like","must_exist":false},"V-3":{"skip":true}}}'), $utf8)
    $loaded = Read-PatternDrafts $draftsPath
    Assert-Equal 2 $loaded.Count 'two drafts loaded, the skipped rule left out'
    $fromDraft = New-NcmRule $blockRule 'G' 'manual' '_v1' $loaded
    Assert-Equal 'ipv6 traffic-filter FILTER_IPV6 in' (@($fromDraft.MultiLineRulePatterns)[0].Pattern) 'the drafts file wins over the mode'
    Assert-True ($fromDraft.Comments.Contains('PATTERN FROM DRAFTS FILE: reviewed')) 'the drafts note is carried'
    Assert-Equal 'drafts' (Get-RuleDraftOrigin $fromDraft $loaded) 'origin: drafts'
    Assert-Equal 'blocks' (Get-RuleDraftOrigin $built $null) 'origin: blocks'
    [System.IO.File]::WriteAllText($draftsPath, '{"schema":"disa-stig-tool/pattern-drafts/1","rules":{"V-9":{"patterns":[{"type":"Like"}]}}}', $utf8)
    Assert-Throws { Read-PatternDrafts $draftsPath } 'rule V-9: pattern 1 needs a "pattern"' 'a bad drafts file is refused with the rule named'
    # Schema 2 (2.2.0): confidence, review_reason and config_block; a schema-1 file still loads.
    Assert-Equal 'disa-stig-tool/pattern-drafts/2' $script:PatternDraftsSchema 'the writer emits schema 2'
    $schema2 = ('{"schema":"disa-stig-tool/pattern-drafts/2","rules":{"V-1":{"advanced":true,"must_exist":true,"note":"reviewed by the task",' +
        '"confidence":"medium","review_reason":"scope inferred from ''all interfaces''",' +
        '"config_block":{"start":"^interface \\S+","end":"!","type":"Regex","must_exist":true},' +
        '"patterns":[{"pattern":"ipv6 traffic-filter \\S+ in","type":"Regex","must_contain":true}]},' +
        '"V-2":{"skip":true,"confidence":"low","review_reason":"an interview"}}}')
    [System.IO.File]::WriteAllText($draftsPath, $schema2, $utf8)
    $loaded2 = Read-PatternDrafts $draftsPath
    Assert-Equal 1 $loaded2.Count 'schema 2: the skipped rule is left out'
    Assert-Equal 'medium' $loaded2['V-1'].Confidence 'schema 2: confidence is read'
    $fromDraft2 = New-NcmRule $blockRule 'G' 'manual' '_v1' $loaded2
    Assert-Equal '^interface \S+,!,Regex,True,True' (@($fromDraft2.ConfigBlockStart, $fromDraft2.ConfigBlockEnd, $fromDraft2.ConfigBlockPatternType, $fromDraft2.ConfigBlockMustExist, $fromDraft2.IsConfigBlockPatternRegEx) -join ',') 'config_block maps onto the ConfigBlock members'
    Assert-True ($fromDraft2.Comments.Contains("PATTERN FROM DRAFTS FILE: reviewed by the task Review confidence: medium. Review reason: scope inferred from 'all interfaces'")) 'confidence and reason are carried into the note'
    Assert-Equal '' $fromDraft.ConfigBlockStart 'no config_block: the ConfigBlock members stay empty'
    $bench2 = @{ BenchmarkId = 'B'; Title = 'B'; Version = '1'; Release = 'Release: 1 Benchmark Date: 01 Jan 2026'; StatusDate = ''; Source = 's'; Edition = 'manual'; Rules = @($blockRule) }
    $rep2 = @{ AssignedPolicies = @(@{ AssignedPolicyRules = @($fromDraft2) }) }
    $outPath = Join-Path $scratch 'drafts-out.json'
    [void](Write-PatternDrafts $outPath @($bench2) @($rep2) $loaded2 { param($m) })
    $written = ConvertFrom-Json ([System.IO.File]::ReadAllText($outPath))
    Assert-Equal 'disa-stig-tool/pattern-drafts/2' $written.schema 'the written file is schema 2'
    Assert-Equal '^interface \S+' $written.rules.'V-1'.config_block.start 'config_block is written back'
    Assert-Equal 'Regex' $written.rules.'V-1'.config_block.type 'config_block type is written back'
    Assert-Equal 'medium' $written.rules.'V-1'.confidence 'confidence is written back'
    Assert-Equal "scope inferred from 'all interfaces'" $written.rules.'V-1'.review_reason 'review_reason is written back'
    [System.IO.File]::WriteAllText($draftsPath, ($schema2 -replace 'pattern-drafts/2', 'pattern-drafts/1'), $utf8)
    Assert-Equal 1 (Read-PatternDrafts $draftsPath).Count 'a schema-1 file still loads'
    [System.IO.File]::WriteAllText($draftsPath, '{"schema":"disa-stig-tool/pattern-drafts/2","rules":{"V-9":{"pattern":"x","confidence":"sure"}}}', $utf8)
    Assert-Throws { Read-PatternDrafts $draftsPath } 'rule V-9: confidence must be low, medium or high' 'a bad confidence is refused'
    [System.IO.File]::WriteAllText($draftsPath, '{"schema":"disa-stig-tool/pattern-drafts/2","rules":{"V-9":{"pattern":"x","config_block":{"end":"!"}}}}', $utf8)
    Assert-Throws { Read-PatternDrafts $draftsPath } 'rule V-9: "config_block" must be an object with a non-empty "start"' 'a config_block without a start is refused'
    [System.IO.File]::WriteAllText($draftsPath, '{"schema":"disa-stig-tool/pattern-drafts/2","rules":{"V-9":{"pattern":"x","config_block":{"start":"interface","type":"Glob"}}}}', $utf8)
    Assert-Throws { Read-PatternDrafts $draftsPath } 'rule V-9: config_block type must be Like or Regex' 'a bad config_block type is refused'
    [System.IO.File]::WriteAllText($draftsPath, '{"schema":"disa-stig-tool/pattern-drafts/3","rules":{}}', $utf8)
    Assert-Throws { Read-PatternDrafts $draftsPath } 'is not disa-stig-tool/pattern-drafts/1 or disa-stig-tool/pattern-drafts/2' 'an unknown schema is refused'
    $crit = New-NodeSelectionCriterias "(Vendor = 'Cisco' AND MachineType LIKE '%IOS%')"
    Assert-Equal 2 $crit.CriteriaType 'typed criteria: web picker'
    Assert-Equal 'Cisco' $crit.WebSelectionCriterias[0].SelectedValue 'typed criteria carry the vendor'
    Assert-True ((New-NodeSelectionString "(Vendor = 'Cisco')").Contains("<Id>$($crit.WebSelectionCriterias[0].Id)</Id>")) 'typed criteria share the Id of the XML form'
    Assert-True ($null -eq (New-NodeSelectionCriterias "(MachineType LIKE '%IOS%')")) 'no vendor, no typed criteria'
    $commaBench = @{ BenchmarkId = 'NDM'; Title = 'T, Inc'; Version = '3'; Release = 'Release: 8 Benchmark Date: 01 Jul 2026' }
    Assert-Equal 'T - Inc V3 (Release: 8 Benchmark Date: 01 Jul 2026)_v1' (Get-NcmPolicyName $commaBench '_v1') 'a policy name loses its commas'
    $shortBench = @{ BenchmarkId = 'NDM'; Title = 'Short'; Version = '3'; Release = 'Release: 8 Benchmark Date: 01 Jul 2026' }
    Assert-Equal 'Short V3 (Release: 8 Benchmark Date: 01 Jul 2026)_v1' (Get-NcmPolicyName $shortBench '_v1') 'a policy name that fits keeps the full release text'
    Assert-Equal 'Running' $r.AssignedPolicies[0].ConfigTypes '-ConfigType reaches the policy'
    $built = New-NcmReports @($bench) 'Base' "(Vendor = 'Cisco')" 'manual' 'DISA STIG' $false; $r = $built[0]
    Assert-Equal 'Base - B1_v1' $r.Name 'base name plus benchmark id plus the suffix'
    Assert-Equal 'Disabled' $r.ReportStatus 'Enabled=$false gives ReportStatus Disabled'
    $bench.BenchmarkId = ''
    $built = New-NcmReports @($bench) 'Base' "(Vendor = 'Cisco')" 'manual' 'DISA STIG' $true; $r = $built[0]
    Assert-Equal 'Base_v1' $r.Name 'base name alone (plus the suffix) when the benchmark has no id'

    # --- 8. YAML scalar quoting matches json.dumps for \b and \f -----------
    Assert-Equal '"a\bb\fc\u0001"' (Y ("a" + [char]8 + "b" + [char]12 + "c" + [char]1)) 'Y escapes like json.dumps'

    # --- 8a. content fidelity (2.0.0 slice 4) --------------------------------
    # YAML escapes beyond JSON's (DEL, C1, U+2028/2029, U+FEFF, U+FFFE/FFFF).
    $bs = [string][char]92
    Assert-Equal ('"a' + $bs + 'u007f' + $bs + 'u0085' + $bs + 'u2028' + $bs + 'ufeffz"') (Y ('a' + [char]0x7f + [char]0x85 + [char]0x2028 + [char]0xfeff + 'z')) 'Y escapes DEL, C1, U+2028 and U+FEFF'
    # Truncation counts code points, so a surrogate pair is never split.
    $smile = [char]::ConvertFromUtf32(0x1F600)
    Assert-Equal ('ab' + $smile) (Limit-Text ('ab' + $smile * 3) 3) 'Limit-Text keeps a surrogate pair whole'
    Assert-Equal 250 (Get-SuffixedName ('x' * 300) '_v1').Length 'Get-SuffixedName still cuts plain names to 250'
    Assert-Equal ('n' * 240 + $smile * 7 + '_v1') (Get-SuffixedName ('n' * 240 + $smile * 20) '_v1') 'Get-SuffixedName cuts at 247 code points'
    # Severity: missing, unknown and info become medium with a note.
    Assert-Equal 'medium' (Get-NormalizedSeverity '').Severity 'a missing severity is medium'
    Assert-Equal "'info'" (Get-NormalizedSeverity 'INFO').Note 'info is noted'
    Assert-True ($null -eq (Get-NormalizedSeverity 'High').Note) 'high is kept without a note'
    # Heuristic polarity: the research examples.
    $hx = Get-HeuristicDraft "Review the router configuration.`nIf ip source-route is configured, this is a finding."
    Assert-True ($hx.Pattern -ceq 'ip source-route' -and $hx.MustExist -eq $false) 'If ip source-route is configured: must not exist'
    $hx = Get-HeuristicDraft "Verify:`nsnmp-server host <ip-address> version 3`nIf it is missing, this is a finding."
    Assert-True ($null -eq $hx.Pattern -and $hx.Reason -like 'no config line*') 'a placeholder line keeps the sentinel'
    # Zips: two nesting levels read, a third skipped; member and total limits; dedupe.
    Add-Type -AssemblyName System.IO.Compression
    function New-TestZipBytes($Members) {
        $zms = New-Object System.IO.MemoryStream
        $za = New-Object System.IO.Compression.ZipArchive($zms, [System.IO.Compression.ZipArchiveMode]::Create, $true)
        foreach ($k in $Members.Keys) {
            $v = $Members[$k]; if ($v -is [string]) { $v = $utf8.GetBytes($v) }
            $ze = $za.CreateEntry($k); $zs = $ze.Open(); $zs.Write($v, 0, $v.Length); $zs.Dispose()
        }
        $za.Dispose()
        return , $zms.ToArray()
    }
    function New-TestBenchXml([string]$Id, [int]$Rel) {
        return ('<?xml version="1.0"?><Benchmark xmlns="http://checklists.nist.gov/xccdf/1.1" id="' + $Id + '">' +
            '<title>T ' + $Id + '</title><plain-text id="release-info">Release: ' + $Rel + ' Benchmark Date: x</plain-text>' +
            '<version>1</version><Group id="V-1"><title>SRG-NET-1</title>' +
            '<Rule id="SV-1r1_rule" severity="high"><title>a</title><fixtext>f</fixtext></Rule>' +
            '<Rule id="SV-1r2_rule"><title>b</title><ident system="http://cyber.mil/legacy">V-9</ident></Rule></Group></Benchmark>')
    }
    $deep = New-TestZipBytes ([ordered]@{ 'deep-xccdf.xml' = (New-TestBenchXml 'Deep_STIG' 1) })
    $lvl2 = New-TestZipBytes ([ordered]@{ 'l2-xccdf.xml' = (New-TestBenchXml 'L2_STIG' 1); 'l3.zip' = $deep })
    $lvl1 = New-TestZipBytes ([ordered]@{ 'l1-xccdf.xml' = (New-TestBenchXml 'L1_STIG' 1); 'l2.zip' = $lvl2 })
    $outer = New-TestZipBytes ([ordered]@{ 'b/U_Dup_V1R1-xccdf.xml' = (New-TestBenchXml 'Dup_STIG' 1)
        'a/U_Dup_V1R2-xccdf.xml' = (New-TestBenchXml 'Dup_STIG' 2); 'lib/l1.zip' = $lvl1; 'readme.txt' = 'x' })
    $zipPath = Join-Path $scratch 'U_S4_Test.zip'
    [System.IO.File]::WriteAllBytes($zipPath, $outer)
    $s4Log = Join-Path $scratch 's4.log'
    [void](Initialize-ToolLog $s4Log 'debug')
    $s4 = Get-StigBenchmarks $zipPath
    Assert-Equal 'Dup_STIG,L1_STIG,L2_STIG' ((@($s4) | ForEach-Object { $_.BenchmarkId } | Sort-Object) -join ',') 'two nesting levels read, the third skipped, one Dup_STIG kept'
    $dup = @($s4 | Where-Object { $_.BenchmarkId -eq 'Dup_STIG' })[0]
    Assert-Equal 'U_Dup_V1R2-xccdf.xml' $dup.Source 'dedupe keeps the highest release'
    Assert-Equal 2 @($dup.Rules).Count 'both rules of the Group are read'
    Assert-Equal 'V-1/SV-1r1_rule,V-1/SV-1r2_rule' ((@($dup.Rules) | ForEach-Object { $_.DisplayId }) -join ',') 'a shared V- id names each rule by V-id/rule id'
    Assert-Equal 'medium' @($dup.Rules)[1].Severity 'a missing severity is medium'
    Assert-Equal 'V-9' (@(@($dup.Rules)[1].LegacyIds) -join ',') 'legacy idents are kept'
    $s4Text = [System.IO.File]::ReadAllText($s4Log)
    Assert-True ($s4Text -match 'WARN  parse  dedupe Dup_STIG: kept V1R2 manual edition from U_Dup_V1R2-xccdf.xml, dropped V1R1') 'the dropped release is a warning'
    Assert-True ($s4Text -match 'WARN  parse  skipped lib/l1.zip/l2.zip/l3.zip: a zip nested more than 2 levels deep') 'a third nesting level is a warning'
    Assert-True ($s4Text -match 'WARN  parse  skipped readme.txt: not an .xml or .zip member') 'a skipped member is a warning'
    $savedMember = $script:ZipMemberMax; $savedTotal = $script:ZipTotalMax
    try {
        $script:ZipMemberMax = 600
        $small = @(Get-StigBenchmarks $zipPath)
        Assert-Equal 1 $small.Count 'members over the member limit are skipped (the nested zip here)'
        Assert-True ([System.IO.File]::ReadAllText($s4Log) -match 'skipped lib/l1.zip: refused: \d+ bytes uncompressed is over the 600-byte member limit') 'the member limit is logged'
        $script:ZipMemberMax = $savedMember; $script:ZipTotalMax = 1000
        Assert-Throws { Get-StigBenchmarks $zipPath } 'total limit' 'the total limit refuses the input'
    } finally { $script:ZipMemberMax = $savedMember; $script:ZipTotalMax = $savedTotal }
    # Check Content and Fix Text in the Remediation field as prose (2.1.0), CLI kept, never auto-executed.
    $fixRule = New-NcmRule @($dup.Rules)[0] 'G' 'manual'
    Assert-True ($fixRule.RemediateScript.StartsWith("Check Content:`n") -or $fixRule.RemediateScript.StartsWith("Fix Text:`n")) 'the Remediation field carries the STIG prose under its headings'
    Assert-True ($fixRule.RemediateScript.Contains("Fix Text:`nf")) 'the Fix Text is in the Remediation field'
    Assert-Equal 'CLI' $fixRule.RemediateScriptType 'RemediateScriptType stays CLI'
    Assert-True (-not $fixRule.ExecuteScriptAutomatically) 'nothing is auto-executed'
    Assert-True (-not $fixRule.Comments.Contains("Fix:`n")) 'the Fix Text is no longer in the Comments'
    Assert-True ($fixRule.Comments.StartsWith('V-1 / SV-1r1_rule / STIG ID  / SRG SRG-NET-1')) 'the SRG id is in the reference line'

    # --- 9. stubbed SWIS: removal plan keeps shared policies and rules ------
    # Report rA: policies p1 (rules r1, r2) and p2 (rule r3). Report rB shares
    # p2 and has p3 (rules r2, r4). Removing rA must delete p1 and r1 only.
    $script:Model = @{
        Reports  = [ordered]@{ 'rA' = @('p1', 'p2'); 'rB' = @('p2', 'p3') }
        Policies = [ordered]@{ 'p1' = @('r1', 'r2'); 'p2' = @('r3'); 'p3' = @('r2', 'r4') }
        Rules    = @('r1', 'r2', 'r3', 'r4')
    }
    $script:Calls = New-Object System.Collections.ArrayList
    function Invoke-SwisQuery($Conn, [string]$Swql, $Parameters) {
        [void]$script:Calls.Add("query: $Swql")
        $ids = @(); if ($Parameters -and $Parameters.ContainsKey('ids')) { $ids = @($Parameters.ids) }
        $rows = New-Object System.Collections.ArrayList
        $m = $script:Model
        if ($Swql -match 'FROM Cirrus\.PolicyAssignment WHERE PolicyReportID IN') {
            foreach ($rep in $ids) { if ($m.Reports.Contains($rep)) { foreach ($p in $m.Reports[$rep]) { [void]$rows.Add([pscustomobject]@{ PolicyID = $p }) } } }
        } elseif ($Swql -match 'FROM Cirrus\.PolicyAssignment WHERE PolicyID IN') {
            foreach ($rep in $m.Reports.Keys) { foreach ($p in $m.Reports[$rep]) { if ($ids -contains $p) { [void]$rows.Add([pscustomobject]@{ PolicyReportID = $rep; PolicyID = $p }) } } }
        } elseif ($Swql -match 'FROM Cirrus\.PolicyRuleAssignment WHERE PolicyID IN') {
            foreach ($p in $ids) { if ($m.Policies.Contains($p)) { foreach ($x in $m.Policies[$p]) { [void]$rows.Add([pscustomobject]@{ PolicyRuleID = $x }) } } }
        } elseif ($Swql -match 'FROM Cirrus\.PolicyRuleAssignment WHERE PolicyRuleID IN') {
            foreach ($p in $m.Policies.Keys) { foreach ($x in $m.Policies[$p]) { if ($ids -contains $x) { [void]$rows.Add([pscustomobject]@{ PolicyID = $p; PolicyRuleID = $x }) } } }
        } elseif ($Swql -match 'FROM Cirrus\.PolicyReports WHERE PolicyReportID IN') {
            foreach ($rep in $ids) { if ($m.Reports.Contains($rep)) { [void]$rows.Add([pscustomobject]@{ PolicyReportID = $rep; Name = $rep; ReportStatus = $false }) } }
        } elseif ($Swql -match 'FROM Cirrus\.Policies WHERE PolicyID IN') {
            foreach ($p in $ids) { if ($m.Policies.Contains($p)) { [void]$rows.Add([pscustomobject]@{ PolicyID = $p }) } }
        } elseif ($Swql -match 'FROM Cirrus\.PolicyRules WHERE PolicyRuleID IN') {
            foreach ($x in $ids) { if ($m.Rules -contains $x) { [void]$rows.Add([pscustomobject]@{ PolicyRuleID = $x }) } }
        }
        return @($rows)
    }
    function Invoke-SwisVerbCall($Conn, [string]$Entity, [string]$SwisVerb, [array]$Arguments) {
        [void]$script:Calls.Add("verb: $SwisVerb " + (ConvertTo-Json $Arguments -Compress -Depth 5))
        $m = $script:Model
        switch ($SwisVerb) {
            'GetPolicyReport' {
                # The export tree carries names but (like console files) no PolicyId,
                # so membership must come from the SWQL link tables.
                $rep = $Arguments[0]
                $pols = @($m.Reports[$rep] | ForEach-Object {
                    $pid2 = $_
                    [pscustomobject]@{ PolicyName = "Policy $pid2"
                        AssignedPolicyRules = @($m.Policies[$pid2] | ForEach-Object { [pscustomobject]@{ RuleId = $_; RuleName = "Rule $_" } }) }
                })
                return [pscustomobject]@{ Name = $rep; AssignedPolicies = $pols }
            }
            'DeletePolicyReports' { foreach ($x in @($Arguments[0])) { $m.Reports.Remove($x) }; return 1 }
            'DeletePolicies' { foreach ($x in @($Arguments[0])) { $m.Policies.Remove($x) }; return 1 }
            'DeletePolicyRules' { $m.Rules = @($m.Rules | Where-Object { @($Arguments[0]) -notcontains $_ }); return 1 }
            'UpdateReportStatus' { return $null }
            'StartCaching' { return $null }
        }
        return $null
    }
    $plan = Get-NcmRemovalPlan @{} @('rA') $captureLog
    Assert-Equal 'p1' (@($plan.DeletePolicies) -join ',') 'removal deletes only the unshared policy'
    Assert-Equal 'p2' (@($plan.KeepPolicies.Keys) -join ',') 'removal keeps the policy report rB shares'
    Assert-Equal 'r1' (@($plan.DeleteRules) -join ',') 'removal deletes only the unshared rule'
    Assert-Equal 'r2,r3' ((@($plan.KeepRules.Keys) | Sort-Object) -join ',') 'removal keeps rules other policies use'
    $script:Calls.Clear()
    $left = Remove-NcmReports @{} $plan $captureLog
    $verbs = @($script:Calls | Where-Object { $_ -like 'verb:*' })
    Assert-Equal 'verb: DeletePolicyReports [["rA"],false]' $verbs[0] 'report row deleted first, deleteChildren false'
    Assert-Equal 'verb: DeletePolicies [["p1"],false]' $verbs[1] 'then the policies, deleteChildren false'
    Assert-Equal 'verb: DeletePolicyRules [["r1"]]' $verbs[2] 'then the rules'
    Assert-Equal 0 ($left.reports.Count + $left.policies.Count + $left.rules.Count) 'read-back finds nothing left'
    Assert-True ($script:Model.Policies.Contains('p2') -and ($script:Model.Rules -contains 'r2')) 'shared objects survive'

    # --- 10. rollback skips ids that existed before the run ----------------
    $script:Calls.Clear()
    $pre = @{ Rules = @{ 'aaaa-1' = $true }; Policies = @{} }
    $noteLog.Clear()
    Undo-NcmImport @{} @('AAAA-1', 'bbbb-2') @('pol-new') 'rep-new' $captureLog $pre
    $verbs = @($script:Calls | Where-Object { $_ -like 'verb:*' })
    Assert-Equal 'verb: DeletePolicyRules [["bbbb-2"]]' $verbs[2] 'rollback deletes only rules this run created'
    Assert-True ((@($noteLog) -join ' ') -match 'skipped rule AAAA-1') 'rollback says which rule it skipped'

    # --- 11. multi-report: earlier imports are kept and finished -----------
    $realImport = ${function:Import-NcmReport}
    function Import-NcmReport($Conn, $Report, [scriptblock]$Log, [bool]$Rollback = $true) {
        if ($Report.Name -eq 'second') {
            $e = New-Object System.Exception 'no wire format accepted'; $e.Data['WireFailure'] = $true; throw $e
        }
        return @{ ReportId = 'id-' + $Report.Name; Policies = 1; Rules = 3 }
    }
    $reports = @([ordered]@{ Name = 'first'; AssignedPolicies = @(@{ AssignedPolicyRules = @(1, 2, 3) }) },
                 [ordered]@{ Name = 'second'; AssignedPolicies = @(@{ AssignedPolicyRules = @(1) }) },
                 [ordered]@{ Name = 'third'; AssignedPolicies = @(@{ AssignedPolicyRules = @(1) }) })
    $run = Import-NcmReports @{} $reports $captureLog $true
    Set-Item -Path function:Import-NcmReport -Value $realImport
    Assert-Equal 'first' (@($run.Imported | ForEach-Object { $_.Report.Name }) -join ',') 'the report before the failure counts as imported'
    Assert-Equal 'second,third' (@($run.Remaining | ForEach-Object { $_.Name }) -join ',') 'only unimported reports remain for console files'
    Assert-True ([bool]$run.Failure.Data['WireFailure']) 'the wire failure is reported'
    $script:Model.Reports['id-first'] = @()
    $script:Calls.Clear()
    Assert-True (Complete-NcmImport @{} @('id-first') $true $false $captureLog) 'disabled state confirmed by read-back'
    Assert-True ($script:Calls[0] -like 'verb: UpdateReportStatus*') 'UpdateReportStatus called'
    Assert-True ($script:Calls[1] -like 'query: SELECT Name, ReportStatus FROM Cirrus.PolicyReports*') 'ReportStatus read back'
    $script:Calls.Clear()
    [void](Complete-NcmImport @{} @('id-first') $false $false $captureLog)
    Assert-Equal 'verb: StartCaching [["id-first"]]' $script:Calls[0] 'caching started for exactly the imported id'
    $script:Calls.Clear()
    [void](Complete-NcmImport @{} @('id-first') $false $true $captureLog)
    Assert-Equal 0 $script:Calls.Count '-NoCache makes no call'

    # --- 12. import reliability (a stateful stub of Cirrus.PolicyReports) ----
    $relLog = Join-Path $scratch 'reliability.log'
    [void](Initialize-ToolLog $relLog 'info')
    $wireCases = @(
        @("SWIS HTTP 400 from Invoke/Cirrus.PolicyReports/AddPolicyRule`nValue cannot be null. Parameter name: input", $true),
        @("SWIS HTTP 400 from Invoke/Cirrus.PolicyReports/AddPolicy`nVerb Cirrus.PolicyReports.AddPolicy cannot unpackage parameter 0", $true),
        @("SWIS HTTP 400 from Invoke/Cirrus.PolicyReports/AddPolicyRule`nRule name must not be empty.", $false),
        @("SWIS HTTP 400 from Invoke/X`nValue cannot be null. (Parameter 'input')", $false),
        @("SWIS HTTP 403 from Invoke/X`nAccess is denied.", $false),
        @("SWIS HTTP 500 from Invoke/X`ncannot unpackage parameter 0", $false),
        @('SWIS transport error calling Query: WebException: The operation has timed out', $false))
    foreach ($case in $wireCases) {
        Assert-Equal $case[1] (Test-WireRejection $case[0]) ('wire rejection: ' + @($case[0] -split "`n")[-1])
    }

    $treeP = [pscustomobject]@{ Policy = 'P'; Rules = [string[]]@('a', 'b', 'c') }
    $treeQ = [pscustomobject]@{ Policy = 'Q'; Rules = [string[]]@('d') }
    $exp = @{ Policies = @($treeP, $treeQ) }
    Assert-Equal 0 @(Compare-NcmReportTree $exp $exp).Count 'identical trees compare equal'
    $short = @{ Policies = @([pscustomobject]@{ Policy = 'P'; Rules = [string[]]@('a', 'b') }) }
    Assert-Equal ('policies: expected 2, stored 1|rules: expected 4, stored 2|policy "P": expected 3 rules, stored 2 (missing "c")|policy "Q" missing') `
        (@(Compare-NcmReportTree $exp $short) -join '|') 'tree differences match the Python text'
    Assert-True ($null -eq (Get-ReadBackTree '<PolicyReport />')) 'a string read-back cannot be compared'
    Assert-True ($null -eq (Get-ReadBackTree ([pscustomobject]@{ AssignedPoliciesList = @('x') }))) 'a tree without its policies cannot be compared'
    Assert-Equal 0 (Get-ReadBackTree ([pscustomobject]@{ Name = 'r' })).Policies.Count 'a report object with no policies is an empty tree'

    function Reset-Fake {
        $script:F = @{
            Reports = [ordered]@{}; Policies = [ordered]@{}; Rules = [ordered]@{}
            Fail = @{}; Results = @{}; RejectItems = $false; Nested = $null; InIdsBroken = $false; DropRule = $false
            Nodes = @(@('Cisco', 'Cisco IOS Software C2960'), @('Cisco', 'Cisco IOS-XE C9300'))
            Calls = New-Object System.Collections.ArrayList
        }
    }
    function Invoke-FakeFail([string]$Key) {
        if (-not $script:F.Fail.ContainsKey($Key)) { return }
        $spec = $script:F.Fail[$Key]
        if ($spec -is [System.Collections.ArrayList]) {
            if ($spec.Count -eq 0) { return }
            $next = $spec[0]; $spec.RemoveAt(0)
            if ($null -ne $next) { throw $next }
            return
        }
        throw $spec
    }
    function Invoke-SwisQuery($Conn, [string]$Swql, $Parameters) {
        [void]$script:F.Calls.Add("query: $Swql")
        Invoke-FakeFail 'query'
        $ids = @(); if ($Parameters -and $Parameters.ContainsKey('ids')) { $ids = @($Parameters.ids | ForEach-Object { Get-NormId $_ }) }
        $rows = New-Object System.Collections.ArrayList
        if ($Swql -match 'IN @ids' -and $script:F.InIdsBroken) { return @() }
        if ($Swql -eq 'SELECT TOP 1 PolicyRuleID FROM Cirrus.PolicyRules') {
            foreach ($k in @($script:F.Rules.Keys) | Select-Object -First 1) { [void]$rows.Add([pscustomobject]@{ PolicyRuleID = $k }) }
        } elseif ($Swql -eq 'SELECT TOP 1 PolicyID FROM Cirrus.Policies') {
            foreach ($k in @($script:F.Policies.Keys) | Select-Object -First 1) { [void]$rows.Add([pscustomobject]@{ PolicyID = $k }) }
        } elseif ($Swql -match 'FROM Cirrus\.PolicyReports WHERE Name = @n') {
            foreach ($k in @($script:F.Reports.Keys)) { if ($script:F.Reports[$k].Name -eq $Parameters.n) { [void]$rows.Add([pscustomobject]@{ PolicyReportID = $k; Name = $script:F.Reports[$k].Name }) } }
        } elseif ($Swql -match 'FROM Cirrus\.PolicyReports WHERE PolicyReportID IN') {
            foreach ($k in @($script:F.Reports.Keys)) { if ($ids -contains (Get-NormId $k)) { [void]$rows.Add([pscustomobject]@{ PolicyReportID = $k; Name = $script:F.Reports[$k].Name; ReportStatus = $script:F.Reports[$k].Enabled }) } }
        } elseif ($Swql -match 'FROM Cirrus\.PolicyRules WHERE PolicyRuleID IN') {
            foreach ($k in @($script:F.Rules.Keys)) { if ($ids -contains (Get-NormId $k)) { [void]$rows.Add([pscustomobject]@{ PolicyRuleID = $k }) } }
        } elseif ($Swql -match 'FROM Cirrus\.Policies WHERE PolicyID IN') {
            foreach ($k in @($script:F.Policies.Keys)) { if ($ids -contains (Get-NormId $k)) { [void]$rows.Add([pscustomobject]@{ PolicyID = $k }) } }
        } elseif ($Swql -match 'FROM Cirrus\.PolicyAssignment WHERE PolicyReportID IN') {
            foreach ($k in @($script:F.Reports.Keys)) { if ($ids -contains (Get-NormId $k)) { foreach ($p in $script:F.Reports[$k].Policies) { [void]$rows.Add([pscustomobject]@{ PolicyID = $p }) } } }
        } elseif ($Swql -match 'FROM Cirrus\.PolicyAssignment WHERE PolicyID IN') {
            foreach ($k in @($script:F.Reports.Keys)) { foreach ($p in $script:F.Reports[$k].Policies) { if ($ids -contains (Get-NormId $p)) { [void]$rows.Add([pscustomobject]@{ PolicyReportID = $k; PolicyID = $p }) } } }
        } elseif ($Swql -match 'FROM Cirrus\.PolicyRuleAssignment WHERE PolicyID IN') {
            foreach ($k in @($script:F.Policies.Keys)) { if ($ids -contains (Get-NormId $k)) { foreach ($x in $script:F.Policies[$k].Rules) { [void]$rows.Add([pscustomobject]@{ PolicyRuleID = $x }) } } }
        } elseif ($Swql -match 'FROM Cirrus\.PolicyRuleAssignment WHERE PolicyRuleID IN') {
            foreach ($k in @($script:F.Policies.Keys)) { foreach ($x in $script:F.Policies[$k].Rules) { if ($ids -contains (Get-NormId $x)) { [void]$rows.Add([pscustomobject]@{ PolicyID = $k; PolicyRuleID = $x }) } } }
        } elseif ($Swql -eq 'SELECT PolicyID, Name FROM Cirrus.Policies WHERE Name = @n') {
            foreach ($k in @($script:F.Policies.Keys)) { if ($script:F.Policies[$k].Name -ceq $Parameters.n) { [void]$rows.Add([pscustomobject]@{ PolicyID = $k; Name = $script:F.Policies[$k].Name }) } }
        } elseif ($Swql -match 'WHERE Name LIKE @p') {
            $prefix = ($Parameters.p -replace '%$', '')
            $names = @($script:F.Reports.Values | ForEach-Object { $_.Name })
            if ($Swql -match 'Cirrus\.Policies') { $names = @($script:F.Policies.Values | ForEach-Object { $_.Name }) }
            foreach ($n in $names) { if ($n.StartsWith($prefix)) { [void]$rows.Add([pscustomobject]@{ Name = $n }) } }
        } elseif ($Swql -like 'SELECT COUNT(NodeID) AS N FROM Orion.Nodes WHERE Vendor = @vendor*') {
            $n = 0
            foreach ($node in $script:F.Nodes) {
                if ($node[0] -ceq $Parameters.vendor -and (-not $Parameters.ContainsKey('machineType') -or $node[1] -like ($Parameters.machineType -replace '%', '*'))) { $n++ }
            }
            [void]$rows.Add([pscustomobject]@{ N = $n })
        } elseif ($Swql -eq $script:ScopeSampleSwql) {
            foreach ($node in $script:F.Nodes) { if ($node[0] -ceq $Parameters.vendor) { [void]$rows.Add([pscustomobject]@{ Vendor = $node[0]; MachineType = $node[1]; N = 1 }) } }
        } elseif ($Swql -like 'SELECT COUNT(NodeID) AS N FROM Orion.Nodes WHERE *') {
            throw "SWIS HTTP 400 from Query`nmismatched input"
        } else { throw "fake has no answer for: $Swql" }
        return @($rows)
    }
    function Invoke-SwisVerbCall($Conn, [string]$Entity, [string]$SwisVerb, [array]$Arguments) {
        [void]$script:F.Calls.Add("verb: $SwisVerb")
        Invoke-FakeFail $SwisVerb
        $result = $null
        switch ($SwisVerb) {
            'AddPolicyRule' {
                $rule = $Arguments[0]
                if ($script:F.RejectItems -or $rule -is [string]) { throw "SWIS HTTP 400 from Invoke/Cirrus.PolicyReports/AddPolicyRule`nValue cannot be null. Parameter name: input" }
                $script:F.Rules[$rule.RuleId] = $rule.RuleName
                $result = '"' + $rule.RuleId + '"'
            }
            'AddPolicy' {
                $pid2 = [guid]::NewGuid().ToString()
                $script:F.Policies[$pid2] = @{ Name = $Arguments[0].PolicyName; Rules = @($Arguments[0].AssignedRulesList) }
                $result = $pid2
            }
            'AddPolicyReport' {
                $rep = $Arguments[0]
                $rid = [guid]::NewGuid().ToString()
                if ($rep -is [string]) {
                    if (-not $script:F.Nested) { throw "SWIS HTTP 400 from Invoke/Cirrus.PolicyReports/AddPolicyReport`ncannot unpackage parameter 0" }
                    $x = [xml]$rep
                    $script:F.Reports[$rid] = @{ Name = $x.PolicyReport.Name; Policies = @(); Enabled = $true }
                } else {
                    $script:F.Reports[$rid] = @{ Name = $rep.Name; Policies = @($rep.AssignedPoliciesList); Enabled = $true }
                }
                $result = $rid
            }
            'GetPolicyReport' {
                $rid = [string]$Arguments[0]
                if ($script:F.Reports.Contains($rid)) {
                    $pols = @(foreach ($p in $script:F.Reports[$rid].Policies) {
                        $ruleIds = @($script:F.Policies[$p].Rules)
                        if ($script:F.DropRule -and $ruleIds.Count -gt 0) { $ruleIds = @($ruleIds | Select-Object -First ($ruleIds.Count - 1)) }
                        [pscustomobject]@{ PolicyName = $script:F.Policies[$p].Name; PolicyId = $p
                            AssignedPolicyRules = @($ruleIds | ForEach-Object { [pscustomobject]@{ RuleId = $_; RuleName = $script:F.Rules[$_] } }) }
                    })
                    $result = [pscustomobject]@{ Name = $script:F.Reports[$rid].Name; AssignedPolicies = $pols }
                }
            }
            'DeletePolicyReports' { foreach ($x in @($Arguments[0])) { $script:F.Reports.Remove($x) }; $result = 1 }
            'DeletePolicies' { foreach ($x in @($Arguments[0])) { $script:F.Policies.Remove($x) }; $result = 1 }
            'DeletePolicyRules' { foreach ($x in @($Arguments[0])) { $script:F.Rules.Remove($x) }; $result = 1 }
            'StartCaching' { $result = $true }
            'UpdateReportStatus' { foreach ($x in @($Arguments[1])) { if ($script:F.Reports.Contains($x)) { $script:F.Reports[$x].Enabled = ($Arguments[0] -ne 'Disabled') } } }
        }
        if ($script:F.Results.ContainsKey($SwisVerb)) { return $script:F.Results[$SwisVerb] }
        return $result
    }
    function Get-FakeVerbCount([string]$Verb) { return @($script:F.Calls | Where-Object { $_ -eq "verb: $Verb" }).Count }
    $relRules = @(1, 2, 3 | ForEach-Object { @{ VulnId = "V-$_"; RuleId = "SV-$($_)r1_rule"; StigId = "X-$_"; Severity = 'medium'; Title = "Rule $_"; Discussion = ''; CheckContent = ''; OvalRef = ''; FixText = ''; Ccis = @() } })
    $relBench = @{ BenchmarkId = 'Rel_STIG'; Title = 'Reliability'; Version = '1'; Release = 'R1'; StatusDate = ''; Source = 'r.xml'; Edition = 'manual'; Rules = $relRules }
    $relReports = New-NcmReports @($relBench) 'Rel' "(Vendor = 'Cisco')" 'manual' 'DISA STIG' $true
    $relReport = $relReports[0]
    $relRuleIds = @($relReport.AssignedPolicies[0].AssignedPolicyRules | ForEach-Object { $_.RuleId })

    Reset-Fake
    $res = Import-NcmReports @{} @($relReport) $captureLog $true
    Assert-Equal 1 $res.Imported.Count 'a clean import is verified by name and count'
    Assert-Equal 3 $res.Imported[0].Rules 'verified rule count comes from the read-back'

    # Only a documented 400 moves on; anything else stops the report.
    foreach ($message in @("SWIS HTTP 400 from Invoke/Cirrus.PolicyReports/AddPolicyRule`nRule name must not be empty.",
                           "SWIS HTTP 403 from Invoke/Cirrus.PolicyReports/AddPolicyRule`nAccess is denied.",
                           "SWIS HTTP 500 from Invoke/Cirrus.PolicyReports/AddPolicyRule`nObject reference not set")) {
        Reset-Fake
        $script:F.Fail['AddPolicyRule'] = $message
        $res = Import-NcmReports @{} @($relReport) $captureLog $true
        $label = @($message -split "`n")[0]
        Assert-True ($null -ne $res.Failure -and -not $res.Failure.Data['WireFailure']) "$label stops the report without console files"
        Assert-Equal 1 (Get-FakeVerbCount 'AddPolicyRule') "$label tries no other wire format"
        Assert-Equal 0 (Get-FakeVerbCount 'AddPolicyReport') "$label does not fall back to the nested call"
    }

    # A transport error mid-import is rolled back and recorded.
    Reset-Fake
    $script:F.Fail['AddPolicy'] = 'SWIS transport error calling Invoke/Cirrus.PolicyReports/AddPolicy: WebException: The operation has timed out'
    $noteLog.Clear()
    $res = Import-NcmReports @{} @($relReport) $captureLog $true
    Assert-True ($res.Failure.Message -match 'timed out') 'the transport failure is recorded'
    Assert-Equal 0 $script:F.Rules.Count 'the rules created before the timeout are rolled back'
    Assert-True ((@($noteLog) -join ' ') -match 'outcome of the failed call is unknown') 'an unknown outcome is called out'

    # A rollback carries on past a failing delete.
    Reset-Fake
    $script:F.Fail['AddPolicyReport'] = "SWIS HTTP 500 from Invoke/Cirrus.PolicyReports/AddPolicyReport`nsimulated"
    $script:F.Fail['DeletePolicies'] = 'SWIS transport error calling Invoke/Cirrus.PolicyReports/DeletePolicies: WebException: timed out'
    $noteLog.Clear()
    [void](Import-NcmReports @{} @($relReport) $captureLog $true)
    Assert-Equal 0 $script:F.Rules.Count 'rules are deleted even after the policy delete failed'
    Assert-True ((@($noteLog) -join ' ') -match 'DeletePolicies failed, clean up by hand') 'the failed delete is reported'

    # Read-back: a string, or a partial tree, is a failed import that is rolled back.
    Reset-Fake
    $script:F.Results['GetPolicyReport'] = '<PolicyReport />'
    $res = Import-NcmReports @{} @($relReport) $captureLog $true
    Assert-True ($res.Failure.Message -match 'instead of a readable report object') 'a string read-back fails verification'
    Assert-Equal 0 ($script:F.Reports.Count + $script:F.Policies.Count + $script:F.Rules.Count) 'and everything it created is rolled back'
    Reset-Fake
    $script:F.DropRule = $true
    $res = Import-NcmReports @{} @($relReport) $captureLog $true
    Assert-True ($res.Failure.Message -match 'rules: expected 3, stored 2') 'a partial tree fails verification'
    Assert-True ($res.Failure.Message -match 'WebDownloader' -and $res.Failure.Message -notmatch 'WebUploader or higher') 'the role named is the right one'
    Assert-Equal 0 $script:F.Rules.Count 'a partial import is rolled back'

    # Nested fallback: a report row alone is deleted, then console files are due.
    Reset-Fake
    $script:F.RejectItems = $true; $script:F.Nested = 'report-only'
    $res = Import-NcmReports @{} @($relReport) $captureLog $true
    Assert-True ([bool]$res.Failure.Data['WireFailure']) 'nested report-only falls through to console files'
    Assert-Equal 0 $script:F.Reports.Count 'the bare nested report row is deleted'
    Assert-Equal 1 (Get-FakeVerbCount 'DeletePolicyReports') 'one report delete for the nested rollback'
    Reset-Fake
    $script:F.RejectItems = $true
    $script:F.Fail['AddPolicyReport'] = 'SWIS transport error calling Invoke/Cirrus.PolicyReports/AddPolicyReport: WebException: timed out'
    $noteLog.Clear()
    $res = Import-NcmReports @{} @($relReport) $captureLog $true
    Assert-True ($null -ne $res.Failure -and -not $res.Failure.Data['WireFailure']) 'a nested timeout stops the report without console files'
    Assert-True ((@($noteLog) -join ' ') -match 'outcome of the failed AddPolicyReport is unknown') 'the nested timeout is called out as an unknown outcome'
    Reset-Fake
    $script:F.RejectItems = $true; $script:F.Nested = 'report-only'; $script:F.InIdsBroken = $true
    $res = Import-NcmReports @{} @($relReport) $captureLog $true
    Assert-True ([bool]$res.Failure.Data['InIdsProbe'] -and -not $res.Failure.Data['WireFailure']) 'a broken IN @ids stops the nested rollback'
    Assert-Equal 1 $script:F.Reports.Count 'nothing is deleted on an unverified basis'
    Assert-Equal 0 (Get-FakeVerbCount 'DeletePolicyReports') 'no delete call was made'

    # IN @ids probe before the existing-id snapshot.
    Reset-Fake
    $script:F.Rules['old-r'] = 'old'; $script:F.InIdsBroken = $true
    $res = Import-NcmReports @{} @($relReport) $captureLog $true
    Assert-True ([bool]$res.Failure.Data['InIdsProbe']) 'a broken IN @ids stops the import before anything is created'
    Assert-Equal 0 (Get-FakeVerbCount 'AddPolicyRule') 'no rule was created'
    Reset-Fake
    $script:F.Reports['rA'] = @{ Name = 'Report A'; Policies = @(); Enabled = $true }
    $script:F.InIdsBroken = $true
    Assert-Throws { Get-NcmRemovalPlan @{} @('rA') $captureLog } 'IN @ids sanity probe failed' 'removal planning stops when IN @ids misses the report'

    # Collision check: a second import with the same suffix is refused before any
    # write, naming the next free suffix; the next suffix goes through.
    Reset-Fake
    [void](Import-NcmReports @{} @($relReport) $captureLog $true)
    $before = $script:F.Calls.Count
    Assert-Throws { Test-NcmCollision @{} @($relReport) '_v1' $captureLog } 'next free suffix is _v2' 'a repeated suffix is refused with the next free suffix'
    Assert-Equal 0 @($script:F.Calls | Select-Object -Skip $before | Where-Object { $_ -like 'verb: Add*' -or $_ -like 'verb: Delete*' }).Count 'the collision check writes nothing'
    $relV2 = (New-NcmReports @($relBench) 'Rel' "(Vendor = 'Cisco')" 'manual' 'DISA STIG' $true 'Any' '_v2')[0]
    try { Test-NcmCollision @{} @($relV2) '_v2' $captureLog; $script:Passes++ } catch { [void]$script:Failures.Add('a fresh suffix passes the collision check'); Write-Output "FAIL: $($_.Exception.Message)" }
    $renamed = $script:F.Reports[@($script:F.Reports.Keys)[0]]; $renamed.Name = 'Renamed in the console'
    foreach ($pk in @($script:F.Policies.Keys)) { $script:F.Policies[$pk].Name = 'renamed' }
    Assert-Throws { Test-NcmCollision @{} @($relReport) '_v1' $captureLog } 'RuleId\(s\)' 'an id collision without a name collision is refused too'

    # Scope preflight: zero nodes refuses unless -AllowEmptyScope; NCM SQL that is
    # not valid SWQL is inconclusive and goes on.
    Reset-Fake
    $xeScope = @{ Where = "(Vendor = 'Cisco' AND MachineType LIKE '%IOS-XE%')"; Vendor = 'Cisco'; MachineType = '%IOS-XE%'; Platform = 'IOS-XE'; Explicit = $false }
    Assert-Equal 1 (Invoke-ScopePreflight @{} $xeScope $false $captureLog) 'the scope preflight counts matching nodes'
    $nxScope = @{ Where = "(Vendor = 'Cisco' AND MachineType LIKE '%NX-OS%')"; Vendor = 'Cisco'; MachineType = '%NX-OS%'; Platform = 'NX-OS'; Explicit = $false }
    Assert-Throws { Invoke-ScopePreflight @{} $nxScope $false $captureLog } 'matches no node' 'an empty scope is refused'
    Assert-Equal 0 (Invoke-ScopePreflight @{} $nxScope $true $captureLog) '-AllowEmptyScope imports an empty scope anyway'
    $sqlScope = @{ Where = "(Nodes.SysName LIKE 'core%')"; Vendor = $null; MachineType = $null; Platform = $null; Explicit = $true }
    Assert-True ($null -eq (Invoke-ScopePreflight @{} $sqlScope $false $captureLog)) 'a scope SWQL cannot count is inconclusive'
    Assert-True (@($script:F.Calls | Where-Object { $_ -like "query: SELECT COUNT(NodeID) AS N FROM Orion.Nodes WHERE (SysName LIKE 'core%')" }).Count -eq 1) 'an explicit scope is counted with the Nodes. prefix dropped'

    # Permission preflight.
    Reset-Fake
    Assert-Equal 'ok' (Invoke-NcmPreflight @{} $captureLog) 'preflight ok when GetPolicyReport answers'
    $script:F.Fail['GetPolicyReport'] = "SWIS HTTP 403 from Invoke/Cirrus.PolicyReports/GetPolicyReport`nAccess is denied."
    Assert-Throws { Invoke-NcmPreflight @{} $captureLog } 'WebDownloader NCM role' 'preflight refuses a 403 and names the role'
    $script:F.Fail['GetPolicyReport'] = "SWIS HTTP 500 from Invoke/Cirrus.PolicyReports/GetPolicyReport`nnot found"
    Assert-Equal 'inconclusive' (Invoke-NcmPreflight @{} $captureLog) 'preflight is inconclusive on other errors'

    # StartCaching / UpdateReportStatus refused: logged, not thrown, $false returned.
    Reset-Fake
    $script:F.Reports['id-1'] = @{ Name = 'one'; Policies = @(); Enabled = $true }
    Assert-True (Complete-NcmImport @{} @('id-1') $false $false $captureLog) 'StartCaching true is confirmed'
    $script:F.Fail['StartCaching'] = "SWIS HTTP 403 from Invoke/Cirrus.PolicyReports/StartCaching`nAccess is denied."
    $noteLog.Clear()
    Assert-Equal $false (Complete-NcmImport @{} @('id-1') $false $false $captureLog) 'a refused StartCaching returns false'
    Assert-True ((@($noteLog) -join ' ') -match '(?s)StartCaching failed .*WebUploader') 'the refusal names WebUploader'
    $script:F.Fail.Remove('StartCaching'); $script:F.Results['StartCaching'] = $false
    Assert-Equal $false (Complete-NcmImport @{} @('id-1') $false $false $captureLog) 'StartCaching false is not confirmed'
    $script:F.Fail['UpdateReportStatus'] = "SWIS HTTP 403 from Invoke/Cirrus.PolicyReports/UpdateReportStatus`nAccess is denied."
    Assert-Equal $false (Complete-NcmImport @{} @('id-1') $true $false $captureLog) 'a refused UpdateReportStatus returns false'
    $relText = [System.IO.File]::ReadAllText($relLog)
    Assert-True ($relText.Contains('StartCaching returned true') -and $relText.Contains('StartCaching returned false')) "StartCaching's result is logged"
    Assert-True ($relText.Contains('NCM role needed (2026.2 verb descriptions): WebUploader or higher for StartCaching, UpdateReportStatus')) 'the role table is logged'
    Assert-True ($relText.Contains('IN @ids sanity probe ok before')) 'a passing probe is logged'
    Assert-True (@($relText -split "`n" | Where-Object { $_ -and $_ -cnotmatch $lineRe }).Count -eq 0) 'reliability log lines match the contract'
    $script:LogState.Path = $null

    # --- 13. transport: UTF-8 body, fail-closed pin, scoped callback ---------
    $bodyText = 'Caf' + [char]0xE9 + ' ' + [char]0x2014 + ' ' + [char]0x2713
    $req = New-SwisRequestBody @([ordered]@{ RuleName = $bodyText })
    Assert-Equal 'application/json; charset=utf-8' $req.ContentType 'the body says charset=utf-8'
    Assert-Equal ([System.Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($req.Text))) ([System.Convert]::ToBase64String($req.Bytes)) 'the body is the UTF-8 bytes of the JSON'
    Assert-True ($req.Text.Contains($bodyText)) 'non-Latin-1 text survives into the body'
    Assert-True ($null -eq (New-SwisRequestBody $null)) 'no body for a call without one'

    $pinnedConn = New-SwisConnection '127.0.0.1' 1 'admin' 'PsSecret-Pin-3307' $false $true ('AB' * 32)
    $plainConn = New-SwisConnection '127.0.0.1' 1 'admin' 'PsSecret-Pin-3307' $false $false $null
    $insecureConn = New-SwisConnection '127.0.0.1' 1 'admin' 'PsSecret-Pin-3307' $false $true $null
    $p7 = Get-SwisTransportPlan $pinnedConn $true
    Assert-True ($p7.Path -eq 'HttpClient' -and -not $p7.SkipCertificateCheck) 'PS 7 pinned: HttpClient, never SkipCertificateCheck (even with -Insecure)'
    $p5 = Get-SwisTransportPlan $pinnedConn $false
    Assert-True ($p5.Path -eq 'RestMethod' -and $p5.ScopedCallback -and -not $p5.SkipCertificateCheck) 'PS 5.1 pinned: Invoke-RestMethod with a scoped callback'
    $i7 = Get-SwisTransportPlan $insecureConn $true
    Assert-True ($i7.Path -eq 'RestMethod' -and $i7.SkipCertificateCheck) 'PS 7 -Insecure without a pin: SkipCertificateCheck'
    $i5 = Get-SwisTransportPlan $insecureConn $false
    Assert-True ($i5.ScopedCallback -and -not $i5.SkipCertificateCheck) 'PS 5.1 -Insecure: scoped accept-all callback'
    $n7 = Get-SwisTransportPlan $plainConn $true
    Assert-True ($n7.Path -eq 'RestMethod' -and -not $n7.SkipCertificateCheck -and -not $n7.ScopedCallback) 'no pin, no -Insecure: the system trust store'

    $sentinel = [System.Net.Security.RemoteCertificateValidationCallback] { param($a, $b, $c, $d) $false }
    [System.Net.ServicePointManager]::ServerCertificateValidationCallback = $sentinel
    Assert-Throws { Invoke-SwisRest $pinnedConn 'Post' 'Query' @{ query = 'x' } } 'SWIS transport error' 'an unreachable pinned server is a transport error'
    Assert-True ([object]::ReferenceEquals([System.Net.ServicePointManager]::ServerCertificateValidationCallback, $sentinel)) 'the previous ServicePointManager callback is restored after the call'
    $script:ForceHttpClient = $true
    $forcedConn = New-SwisConnection '127.0.0.1' 1 'admin' 'PsSecret-Pin-3307' $false $false ('AB' * 32)
    Assert-Throws { Invoke-SwisRest $forcedConn 'Post' 'Query' @{ query = 'x' } } 'SWIS transport error' 'the HttpClient path reports a transport error too'
    Assert-True ($null -ne $forcedConn.HttpClient -and $null -ne $forcedConn.PinCheck) 'the HttpClient path installs the pin check'
    Assert-True ([object]::ReferenceEquals([System.Net.ServicePointManager]::ServerCertificateValidationCallback, $sentinel)) 'the HttpClient path leaves ServicePointManager alone'
    $script:ForceHttpClient = $false
    [System.Net.ServicePointManager]::ServerCertificateValidationCallback = $null

    if ('System.Security.Cryptography.X509Certificates.CertificateRequest' -as [type]) {
        $rsa = [System.Security.Cryptography.RSA]::Create(2048)
        $csr = New-Object System.Security.Cryptography.X509Certificates.CertificateRequest('CN=SolarWinds-Orion', $rsa,
            [System.Security.Cryptography.HashAlgorithmName]::SHA256, [System.Security.Cryptography.RSASignaturePadding]::Pkcs1)
        $cert = $csr.CreateSelfSigned([DateTimeOffset]::UtcNow.AddDays(-1), [DateTimeOffset]::UtcNow.AddDays(1))
        $thumb = [BitConverter]::ToString([System.Security.Cryptography.SHA256]::Create().ComputeHash($cert.RawData)) -replace '-', ''
        Assert-True ((New-PinCheck $thumb).Matches($cert)) 'the pin check accepts the pinned certificate'
        Assert-True ((New-PinCheck ('0' * 64)).Matches($cert) -eq $false) 'the pin check refuses any other certificate (fails closed)'
        Assert-True ((New-PinCheck '').Matches($cert) -eq $false) 'an empty pin refuses everything'
        Assert-True ((New-PinCheck ($thumb -replace '(..)(?!$)', '$1:')).Matches($cert)) 'colon-separated fingerprints are accepted'
    }

    # --- 14. 2.4.0: import hint, rule mode, route note, SCM node query, count split
    Assert-Equal '2.4.0' $script:ToolVersion 'tool version is 2.4.0'
    $hintDefaults = @{ Target = 'auto'; Name = ''; Grouping = 'DISA STIG'; NodeWhere = 'auto'; Vendor = ''; MachineType = ''; Suffix = '_v1'
                       ScmProbeTemplate = ''; ConfigType = 'Any'; Mode = 'manual'; PatternDrafts = ''; ImportDisabled = $false; WritePatternDrafts = 'drafts.json' }
    Assert-Equal ".\disa_stig_tool.ps1 -Path 'C:\stig\U_MS_Windows_Server_2022_STIG.zip' -Server <server> -ApiToken" `
        (Get-ImportHint 'C:\stig\U_MS_Windows_Server_2022_STIG.zip' $hintDefaults) 'a default run hints the path and the connection only'
    $hintAll = @{ Target = 'network'; Name = "Core's report"; Grouping = 'DISA STIG/Core'; NodeWhere = "(Vendor = 'Cisco')"; Vendor = ''
                  MachineType = ''; Suffix = '_v2'; ScmProbeTemplate = 'probe.yaml'; ConfigType = 'Running'; Mode = 'heuristic'
                  PatternDrafts = 'C:\My Drafts\d.json'; ImportDisabled = $true; WritePatternDrafts = 'out.json' }
    Assert-Equal (".\disa_stig_tool.ps1 -Path 'C:\stig\a b.zip' -Target network -Name 'Core''s report' -Grouping 'DISA STIG/Core' " +
                  "-NodeWhere '(Vendor = ''Cisco'')' -Suffix _v2 -ScmProbeTemplate probe.yaml -ConfigType Running -Mode heuristic " +
                  "-PatternDrafts 'C:\My Drafts\d.json' -ImportDisabled -Server <server> -ApiToken") `
        (Get-ImportHint 'C:\stig\a b.zip' $hintAll) 'the hint repeats every non-default option in order, quoted as needed, and never -WritePatternDrafts'
    $hintVendor = $hintDefaults.Clone(); $hintVendor.Vendor = 'Cisco'; $hintVendor.MachineType = 'Cisco 19%'
    Assert-Equal ".\disa_stig_tool.ps1 -Path 'x.xml' -Vendor Cisco -MachineType 'Cisco 19%' -Server <server> -ApiToken" `
        (Get-ImportHint 'x.xml' $hintVendor) 'vendor and MachineType are repeated'
    Assert-Equal "'-x'" (Format-HintValue '-x') 'a value that reads as a parameter is quoted'
    Assert-Equal ("'a" + [char]0x2019 + [char]0x2019 + "b'") (Format-HintValue ('a' + [char]0x2019 + 'b')) 'a typographic quote is doubled inside the quotes'

    Assert-Equal 3 $script:RuleModeChoices.Count 'the GUI offers three rule modes'
    Assert-Equal 'manual - every rule flags for review (recommended)' $script:RuleModeChoices[0] 'GUI mode entry: manual'
    Assert-Equal 'heuristic - NCM: draft patterns; Windows SCM: registry checks' $script:RuleModeChoices[1] 'GUI mode entry: heuristic'
    Assert-Equal 'blocks - NCM: Advanced Config Search; SCM: as manual' $script:RuleModeChoices[2] 'GUI mode entry: blocks'
    Assert-Equal 'manual,heuristic,blocks' ((@($script:RuleModeChoices | ForEach-Object { Get-RuleModeChoice $_ })) -join ',') 'each GUI entry names its -Mode value'
    Assert-Equal 'manual' (Get-RuleModeChoice '') 'an empty GUI choice is manual'
    $toolAst = [System.Management.Automation.Language.Parser]::ParseFile($toolFile, [ref]$null, [ref]$null)
    $guiAst = $toolAst.Find({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Show-StigGui' }, $true)
    foreach ($call in @('Write-ScmPolicyFile', 'Import-ScmBenchmark', 'New-NcmReports')) {
        $sites = @($guiAst.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] -and $n.GetCommandName() -eq $call }, $true))
        Assert-True ($sites.Count -gt 0 -and @($sites | Where-Object { $_.Extent.Text -notmatch '\$guiMode\b' }).Count -eq 0) "the GUI passes its rule mode to $call"
    }

    Assert-Equal '10 rules (3 registry checks, 7 manual-review attestations)' (Format-ScmRuleCount 10 3) 'count text with registry checks'
    Assert-Equal '5 manual-review rules' (Format-ScmRuleCount 5 0) 'count text without registry checks'
    Assert-Equal 1 (Get-ScmRegistryChecks $regBench 'windows' 'heuristic').Count 'one helper finds the registry checks'
    Assert-True ((Get-ScmRegistryChecks $regBench 'windows' 'heuristic').ContainsKey(0)) 'the helper keys checks by rule index'
    Assert-Equal 0 (Get-ScmRegistryChecks $regBench 'windows' 'manual').Count 'manual mode has no registry checks'
    Assert-Equal 0 (Get-ScmRegistryChecks $regBench 'linux' 'heuristic').Count 'a Linux policy has no registry checks'
    $splitLines = Get-ScmImportSummary @(@{ Name = 'Win'; PolicyId = 9; Rules = 2; Checks = 1 }, @{ Name = 'Old'; PolicyId = $null; Rules = 5 })
    Assert-Equal 'SCM policy "Win" (PolicyID 9) - 2 rules (1 registry checks, 1 manual-review attestations) defined' $splitLines[0] 'an import summary line states the split'
    Assert-Equal 'SCM policy "Old" - 5 rules defined' $splitLines[1] 'a ready-made policy keeps "N rules"'
    # The totals mirror Python scm_import_summary for the same entries (review fix C11): the
    # split only when every entry has Checks, the manual-review wording when none is a check.
    Assert-Equal 'SCM totals: 2 policy(ies), 7 rule(s) imported' $splitLines[-1] 'a total that includes a ready-made policy keeps the plain count'
    $manualLines = Get-ScmImportSummary @(, @{ Name = 'Man'; PolicyId = 4; Rules = 3; Checks = 0 })
    Assert-Equal 'SCM policy "Man" (PolicyID 4) - 3 manual-review rules defined' $manualLines[0] 'a policy without registry checks says manual-review rules'
    Assert-Equal 'SCM totals: 1 policy(ies), 3 manual-review rule(s) imported' $manualLines[-1] 'totals without registry checks say manual-review rule(s)'
    $pyLines = Get-ScmImportSummary @(@{ Name = 'A'; PolicyId = 1; Rules = 10; Checks = 4 }, @{ Name = 'B'; PolicyId = 2; Rules = 5; Checks = 0 })
    Assert-Equal ('SCM policy "A" (PolicyID 1) - 10 rules (4 registry checks, 6 manual-review attestations) defined|' +
                  'SCM policy "B" (PolicyID 2) - 5 manual-review rules defined|' +
                  'SCM totals: 2 policy(ies), 15 rule(s) (4 registry checks, 11 manual-review attestations) imported') ($pyLines -join '|') 'the totals state the split when every policy was converted'
    Assert-Equal 'SCM totals: 1 policy(ies), 3 manual-review rule(s) written' (Get-ScmImportSummary @(, @{ Name = 'A'; PolicyId = $null; Rules = 3; Checks = 0 }) 'written')[-1] 'offline totals without registry checks'
    Assert-Equal 'SCM totals: 2 policy(ies), 22 rule(s) imported' (Get-ScmImportSummary @(@{ Name = 'P'; PolicyId = 7; Rules = 12 }, @{ Name = 'A'; PolicyId = 1; Rules = 10; Checks = 4 }))[-1] 'a ready-made policy first keeps the plain total too'
    Assert-Equal 'SCM totals: 0 policy(ies), 0 rule(s) imported' (Get-ScmImportSummary @())[-1] 'no entry: the plain total'

    $winOs = $script:ServerOses['windows']
    $nodeWhereCases = [ordered]@{
        'Microsoft Windows Server 2022 Security Technical Implementation Guide' = "MachineType LIKE '%Windows%2022%' AND ObjectSubType = 'Agent'"
        'MICROSOFT WINDOWS SERVER 2019 STIG' = "MachineType LIKE '%Windows%2019%' AND ObjectSubType = 'Agent'"
        'Microsoft Windows 2012 Server' = "MachineType LIKE '%Windows%2012%' AND ObjectSubType = 'Agent'"
        'Microsoft Windows 11 Security Technical Implementation Guide' = "MachineType LIKE '%Windows 11%' AND ObjectSubType = 'Agent'"
        'Microsoft Windows 10 STIG' = "MachineType LIKE '%Windows 10%' AND ObjectSubType = 'Agent'"
        'Microsoft Windows 100 Future' = "MachineType LIKE '%Windows%' AND ObjectSubType = 'Agent'"
        'Microsoft IIS 10.0 Server STIG' = "MachineType LIKE '%Windows%' AND ObjectSubType = 'Agent'"
    }
    foreach ($title in $nodeWhereCases.Keys) {
        Assert-Equal $nodeWhereCases[$title] (Get-ScmNodeWhere @{ Title = $title } $winOs) "SCM node query for '$title'"
    }
    Assert-Equal "MachineType LIKE '%Red Hat%'" (Get-ScmNodeWhere @{ Title = 'Red Hat Enterprise Linux 9 STIG' } $script:ServerOses['red hat']) 'other families keep their condition'
    Assert-Equal 'windows' (Get-ScmOsInfo @(@{ Title = 'Microsoft Windows Server 2022 STIG'; Source = 'x.xml' }) 'U_MS_Windows_Server_2022_STIG.zip')[2] 'Get-ScmOsInfo finds the Windows family'
    Assert-Equal 'unknown' (Get-ScmOsInfo @(@{ Title = 'Something'; Source = 'x.xml' }) 'x.zip')[2] 'Get-ScmOsInfo falls back to the unknown OS'
    $advice = Get-ScmAssignAdvice @(@{ Title = 'Microsoft Windows Server 2022 STIG' }, @{ Title = 'Windows Server 2022 Defender' }, @{ Title = 'Microsoft Windows 11 STIG' }) $winOs @(@{ PolicyId = 12 }, @{ PolicyId = 13 }, @{ PolicyId = 14 })
    Assert-Equal 'Assign to your Windows nodes under Settings > SCM Settings > Policies (or Orion.PolicyEngine.Policy.AssignToEntity). Find them with:' $advice[0] 'advice names where to assign'
    Assert-Equal "  SELECT NodeID, Caption, MachineType, ObjectSubType FROM Orion.Nodes WHERE MachineType LIKE '%Windows%2022%' AND ObjectSubType = 'Agent'" $advice[1] 'advice prints the node query'
    Assert-Equal "  SELECT NodeID, Caption, MachineType, ObjectSubType FROM Orion.Nodes WHERE MachineType LIKE '%Windows 11%' AND ObjectSubType = 'Agent'" $advice[2] 'one node query per distinct condition'
    Assert-Equal $script:AgentOnlyNote $advice[3] 'Windows advice says agent nodes only'
    Assert-Equal 'assign and evaluate with:  .\disa_stig_tool.ps1 -Evaluate -PolicyId 12 -NodeId <NodeID> -Server <server> -ApiToken' $advice[4] 'advice prints the evaluate command per policy'
    Assert-True ($advice[6].Contains('-PolicyId 14 ') -and $advice[7].StartsWith('SCM evaluates an assigned policy once a day') -and $advice[7].Contains('DisableReason') -and $advice.Count -eq 8) 'advice keeps the daily-evaluation and disabling text last'
    $linuxAdvice = Get-ScmAssignAdvice @(@{ Title = 'Red Hat Enterprise Linux 9 STIG' }) $script:ServerOses['red hat'] @(@{ PolicyId = 3 })
    Assert-True (($linuxAdvice -join "`n").Contains("WHERE MachineType LIKE '%Red Hat%'`n") -and -not ($linuxAdvice -join "`n").Contains('agent nodes only')) 'Linux advice has no agent note'

    Assert-True ($null -eq $xe.Note -and $null -eq $iosNarrow.Note -and $null -eq $jun.Note -and $null -eq $over.Note) 'only a vendor-only Cisco platform scope carries a note'
    Assert-True ($ios.Note.StartsWith("target: NCM - vendor Cisco, platform IOS detected, node scope (Vendor = 'Cisco'): every Cisco node, routers and switches alike") -and
                 $ios.Note.Contains('-MachineType') -and $ios.Note.Contains('-NodeWhere')) 'the vendor-only note names -MachineType and -NodeWhere'
    $noteLog.Clear(); Write-ScopeNote $ios $captureLog
    Assert-True ($noteLog.Count -eq 1 -and $noteLog[0] -eq $ios.Note) 'Write-ScopeNote shows the vendor-only note'
    $noteLog.Clear(); Write-ScopeNote $xe $captureLog
    Assert-Equal 0 $noteLog.Count 'Write-ScopeNote is silent for a platform pattern scope'
    # The GUI shows the note and where to narrow the scope in its window (review fix C14),
    # the same two lines as Python gui_scope_notice.
    $guiNotice = Get-GuiScopeNotice $ios
    Assert-Equal 2 $guiNotice.Count 'the GUI notice of a classic IOS scope has two lines'
    Assert-Equal $ios.Note $guiNotice[0] 'the GUI notice starts with the route note'
    Assert-Equal "In this window, type a narrower scope into the NCM node scope box, for example (Vendor = 'Cisco' AND MachineType LIKE 'Cisco 19%')." `
        $guiNotice[1] 'the GUI notice says where to narrow the scope in the window'
    Assert-Equal 0 (Get-GuiScopeNotice $xe).Count 'no GUI notice for a scope without a note'
    Assert-Equal 0 (Get-GuiScopeNotice $iosNarrow).Count 'no GUI notice once -MachineType narrows the scope'
    $noticeSites = @($guiAst.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] -and $n.GetCommandName() -eq 'Get-GuiScopeNotice' }, $true))
    Assert-True ($noticeSites.Count -eq 1 -and -not $guiAst.Extent.Text.Contains('$scope.Note')) 'the GUI shows the scope through Get-GuiScopeNotice'
    Reset-Fake
    $noteLog.Clear()
    $iosScope = @{ Where = "(Vendor = 'Cisco')"; Vendor = 'Cisco'; MachineType = $null; Platform = 'IOS'; Explicit = $false }
    Assert-Equal 2 (Invoke-ScopePreflight @{} $iosScope $false $captureLog) 'a vendor-only scope counts every vendor node'
    Assert-True (@($noteLog) -contains "[NCM] Vendor 'Cisco' nodes by MachineType: Cisco IOS Software C2960 (1); Cisco IOS-XE C9300 (1)") 'a vendor-only scope prints the MachineType sample'
    $noteLog.Clear()
    [void](Invoke-ScopePreflight @{} $xeScope $false $captureLog)
    Assert-True (-not (@($noteLog) -join "`n").Contains('nodes by MachineType')) 'a MachineType scope keeps the sample in the log'

    $toolHelp = Get-Help $toolFile -Full
    $helpCode = @($toolHelp.examples.example | ForEach-Object { [string]$_.code }) -join "`n"
    $helpDescription = (@($toolHelp.description | ForEach-Object { [string]$_.Text }) -join ' ') -replace '\s+', ' '
    Assert-True ($helpCode.Contains('-Evaluate -PolicyId 12 -NodeId 41 -Server orion.example.com -ApiToken') -and $helpCode.Contains('-Evaluate -PolicyName')) 'the help examples show -Evaluate'
    Assert-True ($helpDescription.Contains('-Evaluate (SCM) assigns an imported policy (-PolicyId or -PolicyName) to nodes')) 'the help describes -Evaluate'
    # Windows PowerShell and pwsh 7 split an example between code and remarks differently,
    # so the example text is read from both.
    $helpExamples = (@($toolHelp.examples.example | ForEach-Object {
        [string]$_.code; @($_.remarks) | ForEach-Object { [string]$_.Text } }) -join ' ') -replace '\s+', ' '
    Assert-True ($helpDescription.Contains('(-NodeId; default: the nodes the policy is already assigned to, up to 100)')) 'the help description gives the -NodeId default with its limit of 100'
    Assert-True ($helpExamples.Contains('the nodes the policy (its exact name) is already assigned to, up to 100,')) 'the -NoPoll help example gives the limit of 100'
    Assert-True (-not ($helpDescription + ' ' + $helpExamples).Contains('every node')) 'the help no longer says every node'
    $Path = @(Join-Path $scratch 'missing-xccdf.xml')
    try { Invoke-CliRun; $usage = '(no exception)' } catch { $usage = $_.Exception.Message }
    $Path = $null
    Assert-True ($usage.Contains('-Evaluate -PolicyId <id> -Server <host> ...  assign, evaluate and report an SCM policy')) 'the file-not-found usage names -Evaluate'

    # The CLI end to end, in a child process: -Convert prints the import hint and the
    # count split; a vendor-only NCM scope shows its note; -Test refuses SCM and points at
    # -Evaluate; -Evaluate checks its arguments before connecting.
    $psExe = (Get-Process -Id $PID).Path
    function Invoke-ToolProcess([string[]]$ToolArgs) {
        $ErrorActionPreference = 'Continue'
        $lines = & $psExe -NoProfile -ExecutionPolicy Bypass -File $toolFile @ToolArgs 2>&1 |
            ForEach-Object { if ($_ -is [System.Management.Automation.ErrorRecord]) { $_.Exception.Message } else { [string]$_ } }
        return @{ Code = $LASTEXITCODE; Text = (@($lines) -join "`n") }
    }
    function New-TestXccdf([string]$Title, [string]$Id, $Rules) {
        $groups = foreach ($r in $Rules) {
            "  <Group id=`"$($r[0])`"><title>SRG-OS-000001</title><Rule id=`"S$($r[0])r1_rule`" severity=`"medium`"><version>T-$($r[0])</version>" +
            "<title>$($r[1])</title><description>&lt;VulnDiscussion&gt;Why.&lt;/VulnDiscussion&gt;</description>" +
            "<ident system=`"http://cyber.mil/cci`">CCI-000001</ident><fixtext fixref=`"F-1`">Fix it.</fixtext>" +
            "<check system=`"C-1`"><check-content>$([System.Security.SecurityElement]::Escape($r[2]))</check-content></check></Rule></Group>"
        }
        return ("<?xml version=`"1.0`" encoding=`"UTF-8`"?>`n<Benchmark xmlns=`"http://checklists.nist.gov/xccdf/1.1`" id=`"$Id`" xml:lang=`"en`">`n" +
            "  <status date=`"2026-07-01`">accepted</status>`n  <title>$Title</title>`n" +
            "  <plain-text id=`"release-info`">Release: 1 Benchmark Date: 01 Jul 2026</plain-text>`n  <version>2</version>`n" +
            ($groups -join "`n") + "`n</Benchmark>`n")
    }
    $cliDir = Join-Path $scratch 'cli'
    [void](New-Item -ItemType Directory -Path $cliDir)
    $winXml = Join-Path $cliDir 'U_MS_Windows_Server_2022_STIG_V2R1_Manual-xccdf.xml'
    [System.IO.File]::WriteAllText($winXml, (New-TestXccdf 'Microsoft Windows Server 2022 Security Technical Implementation Guide' 'MS_Windows_Server_2022_STIG' `
        @(@('V-41', 'Registry rule', $regText), @('V-42', 'Manual rule', 'Verify it by hand.'))), $utf8)
    $iosXml = Join-Path $cliDir 'U_Cisco_IOS_Router_NDM_STIG_V3R1_Manual-xccdf.xml'
    [System.IO.File]::WriteAllText($iosXml, (New-TestXccdf 'Cisco IOS Router NDM Security Technical Implementation Guide' 'Cisco_IOS_Router_NDM_STIG' `
        @(, @('V-1001', 'Disable the HTTP server', "Review the configuration:`nip http server`nIf it is present, this is a finding."))), $utf8)

    # The messages of a run log, without the timestamp, level and component (38 characters).
    function Get-LogMessages([string]$LogPath) {
        return , @([System.IO.File]::ReadAllText($LogPath) -split "`n" | Where-Object { $_.Length -ge 38 } | ForEach-Object { $_.Substring(38) })
    }

    $cliLog = Join-Path $cliDir 'scm-convert.log'
    $run = Invoke-ToolProcess @('-Convert', '-Path', $winXml, '-Mode', 'heuristic', '-Suffix', '_v2', '-LogFile', $cliLog)
    $runLog = [System.IO.File]::ReadAllText($cliLog)
    Assert-Equal 0 $run.Code 'SCM -Convert exits 0'
    Assert-True (($run.Text -replace '\r?\n', '') -match '\[SCM\] wrote .+\.scm-policy\.yaml - 2 rules \(1 registry checks, 1 manual-review attestations\)') 'SCM -Convert states the registry check split'
    # Two lines, as the Python edition prints them (review fix C12).
    $messages = Get-LogMessages $cliLog
    $at = [array]::IndexOf($messages, "import with:  .\disa_stig_tool.ps1 -Path '$winXml' -Suffix _v2 -Mode heuristic -Server <server> -ApiToken")
    Assert-True ($at -ge 0 -and $messages[$at + 1] -ceq '  or through the web console: Settings > SCM Settings > Policies > Import') 'SCM -Convert prints the import hint with this run''s options, then the console route'

    $cliLog = Join-Path $cliDir 'ncm-convert.log'
    $run = Invoke-ToolProcess @('-Convert', '-Path', $iosXml, '-LogFile', $cliLog)
    $runLog = [System.IO.File]::ReadAllText($cliLog)
    Assert-Equal 0 $run.Code 'NCM -Convert exits 0'
    Assert-True ($runLog -match "WARN  route  target: NCM - vendor Cisco, platform IOS detected, node scope \(Vendor = 'Cisco'\): every Cisco node") 'NCM -Convert shows the vendor-only note'
    Assert-True (($run.Text -replace '\r?\n', '') -match 'Pass -MachineType with a hardware model') 'the vendor-only note reaches the console'
    $messages = Get-LogMessages $cliLog
    $at = [array]::IndexOf($messages, "import via the API with:  .\disa_stig_tool.ps1 -Path '$iosXml' -Server <server> -ApiToken")
    Assert-True ($at -ge 0 -and $messages[$at + 1] -ceq '  or through the web console: Compliance > Manage Policy Reports > Import') 'NCM -Convert prints the import hint, then the console route'

    # -Test refuses SCM with the Python edition's two messages, before connecting (C13).
    $cliLog = Join-Path $cliDir 'scm-test.log'
    $run = Invoke-ToolProcess @('-Test', '-Path', $winXml, '-Server', 'orion.example.com', '-ApiToken', '-LogFile', $cliLog)
    $runLog = [System.IO.File]::ReadAllText($cliLog)
    Assert-True ($run.Code -eq 1 -and $runLog.Contains("error: this benchmark routes to SCM, which has no TestRule verb. Force NCM with -Target network if you meant to test it there.`n") -and
                 -not $runLog.Contains('connecting to')) '-Test refuses a benchmark that routes to SCM and says how to force NCM'
    $policyFile = @(Get-ChildItem -LiteralPath $cliDir -Filter '*.scm-policy.yaml')[0].FullName
    $cliLog = Join-Path $cliDir 'scm-policy-test.log'
    $run = Invoke-ToolProcess @('-Test', '-Path', $policyFile, '-Server', 'orion.example.com', '-ApiToken', '-LogFile', $cliLog)
    $runLog = [System.IO.File]::ReadAllText($cliLog)
    Assert-True ($run.Code -eq 1 -and $runLog.Contains("error: rule testing is an NCM feature; for an SCM policy, import it and run -Evaluate (assigns it to nodes, evaluates now and reports the results)`n") -and
                 -not $runLog.Contains('connecting to')) '-Test refuses an SCM policy file and points at -Evaluate'

    $cliLog = Join-Path $cliDir 'evaluate-args.log'
    $run = Invoke-ToolProcess @('-Evaluate', '-PolicyId', '12', '-PolicyName', 'x', '-Server', 'orion.example.com', '-ApiToken', '-LogFile', $cliLog)
    $runLog = [System.IO.File]::ReadAllText($cliLog)
    Assert-True ($run.Code -eq 1 -and $runLog.Contains('error: give exactly one of -PolicyId or -PolicyName') -and -not $runLog.Contains('connecting to')) '-Evaluate checks its arguments before connecting'
    $cliLog = Join-Path $cliDir 'evaluate-id0.log'
    $run = Invoke-ToolProcess @('-Evaluate', '-PolicyId', '0', '-Server', 'orion.example.com', '-ApiToken', '-LogFile', $cliLog)
    $runLog = [System.IO.File]::ReadAllText($cliLog)
    Assert-True ($run.Code -eq 1 -and $runLog.Contains('error: -PolicyId must be above 0 (got 0)') -and -not $runLog.Contains('connecting to')) '-Evaluate -PolicyId 0 is refused as a PolicyID, as Python refuses --policy-id 0'
    # -NodeId 41 42 binds 42 to -Path (position 0); -Evaluate refuses it before connecting (C10).
    $cliLog = Join-Path $cliDir 'evaluate-path.log'
    $run = Invoke-ToolProcess @('-Evaluate', '-PolicyId', '12', '-NodeId', '41', '42', '-Server', 'orion.example.com', '-ApiToken', '-LogFile', $cliLog)
    $runLog = [System.IO.File]::ReadAllText($cliLog)
    Assert-True ($run.Code -eq 1 -and $runLog.Contains("error: -Evaluate takes no -Path (got '42'); give several NodeIDs as one comma-separated -NodeId value, for example -NodeId 41,42`n") -and
                 -not $runLog.Contains('connecting to')) '-Evaluate refuses a NodeID that bound to -Path'
    $Path = @('a.xml', 'b.xml')
    try { [void](Invoke-CliEvaluate); $pathError = '(no exception)' } catch { $pathError = $_.Exception.Message }
    $Path = $null
    Assert-Equal "-Evaluate takes no -Path (got 'a.xml', 'b.xml'); give several NodeIDs as one comma-separated -NodeId value, for example -NodeId 41,42" $pathError '-Evaluate names every -Path value it refuses'
    # Every parameter that existed before 2.4.0 keeps its position (HEAD of 2.3.0).
    $headPositions = @('Path', 'Server', 'Port', 'Username', 'Target', 'NodeWhere', 'Vendor', 'MachineType', 'Suffix', 'ScmProbeTemplate',
        'Mode', 'PatternDrafts', 'WritePatternDrafts', 'Name', 'Grouping', 'ConfigType', 'ConfigFile', 'ConfigId', 'Limit', 'LogFile',
        'LogLevel', 'LogBodyLimit')
    $toolParams = (Get-Command $toolFile).Parameters
    $positions = @($headPositions | ForEach-Object { $toolParams[$_].ParameterSets['__AllParameterSets'].Position })
    Assert-Equal 0 $positions[0] '-Path keeps position 0'
    Assert-Equal 1 $positions[1] '-Server keeps position 1'
    Assert-Equal ((0..21) -join ',') ($positions -join ',') 'every parameter from before 2.4.0 keeps its position'
    $cliLog = Join-Path $cliDir 'evaluate-server.log'
    $run = Invoke-ToolProcess @('-Evaluate', '-PolicyId', '12', '-NodeId', '41,42', '-LogFile', $cliLog)
    $runLog = [System.IO.File]::ReadAllText($cliLog)
    Assert-True ($run.Code -eq 1 -and $runLog.Contains('evaluate requested: PolicyID 12') -and $runLog.Contains('node(s) 41, 42') -and $runLog.Contains('error: pass -Server')) '-Evaluate is dispatched and needs -Server'

    # --- 15. -Evaluate (2.4.0): normalizer, kinds, arguments, CSV, stubbed SWIS flow
    # (input, expected) pairs, not a hashtable: two inputs differ only in the case of Z.
    $tsCases = @(
        @('2026-12-07T04:10:59.2959679Z', '2026-12-07T04:10:59.295'), @('2026-12-07T04:10:59.2959679', '2026-12-07T04:10:59.295'),
        @('2026-12-07T04:10:59.2950000', '2026-12-07T04:10:59.295'), @('2026-12-07T04:10:59.', '2026-12-07T04:10:59.000'),
        @('2026-12-07T04:10:59', '2026-12-07T04:10:59.000'), @('2026-12-07T04:10:59Z', '2026-12-07T04:10:59.000'),
        @('2026-12-07T04:10:59.5Z', '2026-12-07T04:10:59.500'), @(' 2026-12-07T04:10:59.12 ', '2026-12-07T04:10:59.120'),
        # The table test_disa_stig_tool.py asserts for normalize_swis_time, input for input
        # (review fix C3): the canonical forms, then text of any other shape trimmed and
        # otherwise unchanged (a lower-case z is not the UTC marker the server writes).
        @('  2026-12-07T04:10:59.1Z  ', '2026-12-07T04:10:59.100'), @('2026-12-07T04:10:59.2Z', '2026-12-07T04:10:59.200'),
        @('2026-12-07T04:10:59.Z', '2026-12-07T04:10:59.000'), @(' 2026-12-07T04:10:59.1 ', '2026-12-07T04:10:59.100'),
        @('not a time', 'not a time'), @('  not a time  ', 'not a time'), @('12345', '12345'),
        @('2026-12-07T04:10:59.2959679+00:00', '2026-12-07T04:10:59.2959679+00:00'),
        @('2026-12-07T04:10:59.2959679z', '2026-12-07T04:10:59.2959679z'),
        @('2026-12-07T04:10', '2026-12-07T04:10'), @('/Date(1796616659295)/', '/Date(1796616659295)/'))
    foreach ($c in $tsCases) { Assert-Equal $c[1] (ConvertTo-ScmTimestamp $c[0]) "timestamp '$($c[0])'" }
    foreach ($blank in @('', '  ', "`t")) { Assert-True ($null -eq (ConvertTo-ScmTimestamp $blank)) "blank timestamp '$blank' is `$null" }
    Assert-True ([string]::CompareOrdinal((ConvertTo-ScmTimestamp '2026-12-07T04:10:59Z'), (ConvertTo-ScmTimestamp '2026-12-07T04:10:59.001')) -lt 0) 'a whole second sorts before the next millisecond'
    $parsedTs = [datetime]::ParseExact('2026-12-07T04:10:59.2959679', 'yyyy-MM-ddTHH:mm:ss.fffffff', [System.Globalization.CultureInfo]::InvariantCulture)
    Assert-Equal '2026-12-07T04:10:59.295' (ConvertTo-ScmTimestamp $parsedTs) 'a [datetime] is formatted, the fraction cut to milliseconds'
    Assert-Equal '2026-12-07T04:10:59.295' (ConvertTo-ScmTimestamp ([datetime]::SpecifyKind($parsedTs, [System.DateTimeKind]::Utc))) 'a UTC [datetime] is not converted'
    Assert-Equal '2026-12-07T04:10:59.295' (ConvertTo-ScmTimestamp ([datetime]::SpecifyKind($parsedTs, [System.DateTimeKind]::Local))) 'a local [datetime] is not converted'
    Assert-Equal '2026-12-07T04:10:59.295' (ConvertTo-ScmTimestamp ([System.DateTimeOffset]::new($parsedTs, [TimeSpan]::FromHours(5)))) 'a DateTimeOffset keeps its clock time'
    Assert-True ($null -eq (ConvertTo-ScmTimestamp $null) -and $null -eq (ConvertTo-ScmTimestamp '')) 'no time is $null'
    Assert-True (-not (Test-ScmNodeEvaluated $null '2026-12-07T04:10:59.295')) 'no rule time: not evaluated'
    Assert-True (Test-ScmNodeEvaluated '2026-12-07T04:10:59.295' $null) 'a first rule time with no baseline: evaluated'
    Assert-True (-not (Test-ScmNodeEvaluated '2026-12-07T04:10:59.295' '2026-12-07T04:10:59.295')) 'the same time: not evaluated'
    Assert-True (Test-ScmNodeEvaluated '2026-12-07T04:14:02.500' '2026-12-07T04:10:59.295') 'a later time: evaluated'

    Assert-Equal 'registry' (Get-ScmRuleKind "!equals`nexpected: 1`nsource: !scm.registry`n  key: HKEY_LOCAL_MACHINE\x") 'a registry condition is a registry check'
    Assert-Equal 'attestation' (Get-ScmRuleKind "!matches`nexpression: 'V-42 reviewed: True'`nsource: !scm.powershell") 'the server''s single-quoted attestation'
    Assert-Equal 'attestation' (Get-ScmRuleKind $regManual) 'the generated (double-quoted) attestation'
    $templated = ConvertTo-ScmPolicyYaml $regBench '_v1' 'windows' (ConvertFrom-ProbeTemplate $goodTemplate 't')
    Assert-Equal 'attestation' (Get-ScmRuleKind $templated) 'a -ScmProbeTemplate policy is an attestation too'
    Assert-Equal 'other' (Get-ScmRuleKind "!matches`nexpression: 'Enabled'`nsource: !scm.powershell") 'a hand-made rule is other'
    Assert-Equal 'other' (Get-ScmRuleKind "script: Write-Host 'V-1 reviewed: False'") 'the probe output alone is not an attestation'
    Assert-Equal 'other' (Get-ScmRuleKind $null) 'no condition is other'
    Assert-Equal 'attestation' (Get-ScmRuleKind "!matches`r`nexpression: 'V-42 reviewed: True'`r`nsource: !scm.powershell`r`n") 'an attestation with CRLF line ends'
    Assert-Equal 'other' (Get-ScmRuleKind "!matches`nexpression: 'V-1 reviewed: True or later'`n") 'more text after the marker is other'
    # The rule-kind table test_disa_stig_tool.py asserts with the same inputs (RULE_KIND_CASES,
    # review fix C2): the attestation test comes first, so an attestation whose probe reads
    # the registry is still an attestation.
    $registryAttestation = "!matches`nexpression: `"V-1 reviewed: True`"`nsource: !scm.registry`nkey: HKEY_LOCAL_MACHINE\SOFTWARE\X`nname: `"V-1`"`n"
    $kindCases = @(
        @("!matches`nexpression: `"V-1 reviewed: True`"`nsource: !scm.powershell.script`n...", 'attestation'),
        @("  condition: !matches`n    expression: 'V-1 reviewed: True'`n    source: !scm.powershell`n      script: Write-Host 'V-1 reviewed: False'`n", 'attestation'),
        @($registryAttestation, 'attestation'),
        @($registryAttestation.Replace('"', "'"), 'attestation'),
        @("!equals`nexpected: 1`nsource: !scm.registry`nkey: ...`nname: ...`n", 'registry'),
        @("!equals`nexpression: 'V-1 reviewed: True'`n", 'other'),
        @("!contains`nvalue: 'x reviewed: True'`n", 'other'),
        @("!matches {expression: 'V-1 reviewed: True', source: x}", 'other'),
        @("!matches`nexpression: 'V-1 reviewed: True' # note`n", 'other'),
        @('', 'other'),
        @($null, 'other'))
    foreach ($c in $kindCases) { Assert-Equal $c[1] (Get-ScmRuleKind $c[0]) ("rule kind of '" + ([string]$c[0] -replace "`n", '\n') + "'") }
    # A -ScmProbeTemplate whose source is !scm.registry still makes attestations.
    $registryTemplated = ConvertTo-ScmPolicyYaml $regBench '_v1' 'windows' (ConvertFrom-ProbeTemplate "!scm.registry`nkey: HKEY_LOCAL_MACHINE\SOFTWARE\X`nname: `"{id}`"`n" 't')
    Assert-True ($registryTemplated.Contains('source: !scm.registry')) 'the registry-sourced template reads the registry'
    # Each piece after '  condition: ' is one rule's condition (then the next rule's header).
    Assert-Equal 'attestation' (Get-ScmRuleKind (($registryTemplated -split '  condition: ')[1])) 'a registry-sourced -ScmProbeTemplate policy is an attestation'
    Assert-Equal 'registry' (Get-ScmRuleKind (($regYaml -split '  condition: ')[1])) 'a heuristic registry check is a registry check'
    Assert-Equal 'attestation' (Get-ScmRuleKind (($regYaml -split '  condition: ')[2])) 'the rule a heuristic policy keeps as an attestation is one'

    Assert-Throws { Test-EvaluateArgs 0 '' @() 600 } '^give exactly one of -PolicyId or -PolicyName$' 'neither -PolicyId nor -PolicyName is refused'
    Assert-Throws { Test-EvaluateArgs 12 'x' @() 600 } '^give exactly one of -PolicyId or -PolicyName$' 'both -PolicyId and -PolicyName are refused'
    Assert-Throws { Test-EvaluateArgs -3 '' @() 600 } '^-PolicyId must be above 0 \(got -3\)$' 'a negative -PolicyId is refused'
    # -PolicyId 0 on the command line is a PolicyID, not a missing one (Python --policy-id 0).
    Assert-Throws { Test-EvaluateArgs 0 '' @() 600 $true } '^-PolicyId must be above 0 \(got 0\)$' 'a -PolicyId of 0 that was given is refused as a PolicyID'
    Assert-Throws { Test-EvaluateArgs 0 'x' @() 600 $true } '^give exactly one of -PolicyId or -PolicyName$' '-PolicyId 0 with -PolicyName is two choices'
    Assert-Equal 0 (Test-EvaluateArgs 0 'P' @() 600 $false).Count '-PolicyName alone passes when -PolicyId was not given'
    Assert-Throws { Test-EvaluateArgs 12 '' @(41, 0) 600 } '^-NodeId must be above 0 \(got 0\)$' 'a zero -NodeId is refused'
    Assert-Equal '41,42,43' ((Test-EvaluateArgs 12 '' @(41, 42, 41, 43, 42) 600) -join ',') 'duplicate -NodeId values are dropped, order kept'
    Assert-Equal '41,42,43' ((Test-EvaluateArgs 12 '' @('41, 42', '43,41') 600) -join ',') 'a -NodeId value may hold several comma-separated NodeIDs (powershell -File)'
    Assert-True ((Test-EvaluateArgs 12 '' @('41') 600) -is [int[]]) 'the NodeIDs come back as integers'
    Assert-Throws { Test-EvaluateArgs 12 '' @('41x') 600 } "-NodeId takes whole NodeID numbers \(got '41x'\)" 'a -NodeId that is not a number is refused'
    Assert-Throws { Test-EvaluateArgs 12 '' @('41,') 600 } "-NodeId takes whole NodeID numbers \(got ''\)" 'an empty NodeID in a list is refused'
    Assert-Equal 0 (Test-EvaluateArgs 0 'P' $null 0).Count 'no -NodeId is an empty list'
    Assert-Equal 100 (Test-EvaluateArgs 12 '' (@(1..100) + @(1..100)) 7200).Count '100 distinct nodes are allowed'
    Assert-Throws { Test-EvaluateArgs 12 '' @(1..101) 600 } '^at most 100 -NodeId values per run \(got 101\)$' '101 nodes are refused'
    Assert-Throws { Test-EvaluateArgs 12 '' @() -1 } '^-Wait must be from 0 to 7200 seconds \(got -1\)$' 'a negative -Wait is refused'
    Assert-Throws { Test-EvaluateArgs 12 '' @() 7201 } '^-Wait must be from 0 to 7200 seconds \(got 7201\)$' 'a -Wait over 7200 is refused'

    $csvCases = @(@('=1+1', "`"'=1+1`""), @('+1', "`"'+1`""), @('-V-1', "`"'-V-1`""), @('@SUM', "`"'@SUM`""), @("`tx", "`"'`tx`""),
                  @("`rx", "`"'`rx`""), @('a"b', '"a""b"'), @('x=1', '"x=1"'), @($true, '"True"'), @($false, '"False"'), @(41, '"41"'),
                  @($null, '""'), @('', '""'))
    foreach ($c in $csvCases) { Assert-Equal $c[1] (ConvertTo-CsvField $c[0]) ("CSV field for '" + [string]$c[0] + "'") }
    Assert-True ((Test-SwisFalse $false) -and (Test-SwisFalse 'False') -and (Test-SwisFalse 0) -and -not (Test-SwisFalse $true) -and
                 -not (Test-SwisFalse 'True') -and -not (Test-SwisFalse $null)) 'Enabled false is read from a boolean, a string or a number'

    $extra = Format-ScmNodeResult @{ Node = @{ NodeId = 7; Caption = 'n7' }; LastUpdate = $null; Errors = @(); Polling = @(@{ Type = 4; Message = 'plugin down' })
        Rules = @(@{ Status = 'Passed'; Kind = 'other' }, @{ Status = 'Error'; Kind = 'other' }, @{ Status = 'Error'; Kind = 'registry' }, @{ Status = 'NotApplicable'; Kind = 'other' }) }
    Assert-Equal ("node 7 n7: 1 passed, 0 failed, 0 unknown, 2 Error, 1 NotApplicable of 4 rule(s), evaluated never (server time)`n" +
                  "  registry checks: 0 passed, 0 failed, 0 unknown`n  other rules: 1 passed, 0 failed, 0 unknown`n" +
                  "  SCM polling error on this node: type 4 (SCM plugin issue): plugin down") ($extra -join "`n") 'other statuses, never, an empty kind and a labelled polling error'
    # Other statuses keep the server's name (review fix C7), the same case as
    # test_disa_stig_tool.py: rules handed over out of RuleID order on purpose, since the
    # name shown is the form seen first in RuleID order.
    $c7Status = @{ 1 = 'Failed'; 2 = 'NotApplicable'; 3 = 'ERROR'; 4 = 'error'; 5 = 'Passed' }
    $c7Rules = @(4, 1, 5, 3, 2 | ForEach-Object { @{ RuleId = $_; Status = $c7Status[$_]; Kind = 'registry' } })
    $c7Lines = Format-ScmNodeResult @{ Node = @{ NodeId = 41; Caption = 'WEB01' }; LastUpdate = '2026-12-07T04:13:59.100'; Errors = @(); Polling = @(); Rules = $c7Rules }
    Assert-Equal 'node 41 WEB01: 1 passed, 1 failed, 0 unknown, 2 ERROR, 1 NotApplicable of 5 rule(s), evaluated 2026-12-07 04:13:59.100 (server time)' `
        $c7Lines[0] 'other statuses keep the first name seen in RuleID order, merged across case'
    $c7Rules = @(@(1, 'PASSED'), @(2, ' failed '), @(3, 'UNKNOWN'), @(4, ''), @(5, ' NotApplicable '), @(6, $null)) |
        ForEach-Object { @{ RuleId = $_[0]; Status = $_[1]; Kind = 'registry' } }
    $c7Lines = Format-ScmNodeResult @{ Node = @{ NodeId = 41; Caption = 'WEB01' }; LastUpdate = $null; Errors = @(); Polling = @(); Rules = @($c7Rules) }
    Assert-True ($c7Lines[0].StartsWith('node 41 WEB01: 1 passed, 1 failed, 3 unknown, 1 NotApplicable of 6 rule(s), ')) 'passed, failed and unknown match in any case after trimming; no status is unknown'
    Assert-Equal '  registry checks: 1 passed, 1 failed, 3 unknown' $c7Lines[1] 'the kind line counts the same way'
    $c7Csv = ConvertTo-EvaluateCsv @(@{ Node = @{ NodeId = 41; Caption = 'WEB01' }; Rules = @(
        @{ RuleId = 4; DisplayId = 'V-4'; Name = 'Rule 4'; Kind = 'registry'; Status = 'error'; Enabled = $true; DetailsUrl = $null },
        @{ RuleId = 3; DisplayId = 'V-3'; Name = 'Rule 3'; Kind = 'registry'; Status = 'ERROR'; Enabled = $true; DetailsUrl = $null }) })
    Assert-Equal '"ERROR"|"error"' ((@($c7Csv.Text -split "`r`n")[1..2] | ForEach-Object { ($_ -split ',')[6] }) -join '|') 'the CSV keeps the raw StatusName, rules by RuleID'
    Assert-Equal '  SCM polling error on this node: type (none)' (Format-ScmNodeResult @{ Node = @{ NodeId = 45; Caption = '(no caption)' }; LastUpdate = $null; Errors = @()
        Polling = @(@{ Type = ''; Message = '' }); Rules = @() })[-1] 'an empty polling error Type reads (none)'
    $zeroErrors = Format-ScmNodeResult @{ Node = @{ NodeId = 46; Caption = 'n46' }; LastUpdate = $null; Polling = @(); Rules = @()
        Errors = @(@{ Title = 'Script failed'; Count = 0 }) }
    Assert-True (-not ($zeroErrors -join "`n").Contains('rule evaluation errors')) 'error rows that count no errors print no line, as in Python'

    # A stateful stub of Orion.PolicyEngine and Orion.Nodes. Times[node] is the newest rule
    # time each MAX(LastUpdate) read returns in turn (the last one stays).
    function Reset-EvalFake {
        $script:E = @{
            Policies = @(
                @{ PolicyID = 12; Name = 'Win 2022 STIG_v1'; PluginName = 'SCM'; BuiltIn = $false },
                @{ PolicyID = 13; Name = 'Win 2022 STIG_v2'; PluginName = 'SCM'; BuiltIn = $false },
                @{ PolicyID = 14; Name = 'win 2022 stig_v3'; PluginName = 'SCM'; BuiltIn = $false },
                @{ PolicyID = 20; Name = 'Twin'; PluginName = 'SCM'; BuiltIn = $false },
                @{ PolicyID = 21; Name = 'Twin'; PluginName = 'SCM'; BuiltIn = $false })
            Nodes = @{
                '41' = @{ Caption = 'win-01'; MachineType = 'Windows 2022 Server'; ObjectSubType = 'Agent' }
                '42' = @{ Caption = 'win-02'; MachineType = 'Windows 2022 Server'; ObjectSubType = 'WMI' }
                '43' = @{ Caption = 'win-03'; MachineType = 'Windows 2022 Server'; ObjectSubType = 'Agent' } }
            Assigned = @{ '12' = [System.Collections.ArrayList]@('41') }
            Rules = @(
                @{ RuleID = 503; DisplayId = 'V-43'; Name = 'Other rule'; Enabled = $true; DetailsUrl = '@evil'; ConditionYAML = "!matches`nexpression: 'Enabled'" },
                @{ RuleID = 501; DisplayId = 'V-41'; Name = 'Registry rule'; Enabled = $true; DetailsUrl = '/Orion/SCM/Details?rule=501'; ConditionYAML = "!equals`nexpected: 1`nsource: !scm.registry" },
                @{ RuleID = 502; DisplayId = 'V-42'; Name = '=HYPERLINK("http://x")'; Enabled = 'False'; DetailsUrl = $null; ConditionYAML = "!matches`nexpression: 'V-42 reviewed: True'" },
                @{ RuleID = 504; DisplayId = '-V-44'; Name = 'Attest "two"'; Enabled = $true; DetailsUrl = '/Orion/SCM/Details?rule=504'; ConditionYAML = "!matches`nexpression: `"V-44 reviewed: True`"" })
            Status = @{ '501' = 'Passed'; '502' = 'Failed'; '503' = 'Unknown'; '504' = 'Failed' }
            NodeStatus = @{ '42' = 'Unknown' }
            Times = @{ '41' = [System.Collections.ArrayList]@('2026-12-07T04:10:59.2950000', '2026-12-07T04:10:59.2959679Z', '2026-12-07T04:14:02.5')
                       '42' = [System.Collections.ArrayList]@($null, '2026-12-07T04:13:00.1234567Z') }
            Errors = @{ '41' = @(@{ ErrorTypeTitle = 'Script failed'; N = 2 }, @{ ErrorTypeTitle = 'Timeout'; N = 1 }) }
            Polling = @{ '42' = @(@{ Type = 2; Message = $null }, @{ Type = 7; Message = 'inventory not collected' }) }
            Calls = New-Object System.Collections.ArrayList
            # The parameters of every one-node assignment read, as 'PolicyID/NodeID'.
            OneReads = New-Object System.Collections.ArrayList
            # How the assignment count answers: 'count', 'norow' or 'null'.
            CountAnswer = 'count'
        }
    }
    # Policy 12 assigned to agent nodes 1..Count, listed in NodeID order, with node Count+1
    # present and unassigned; the list query returns only the first 100 of them, as the
    # server does (the same shape as many_assigned in test_disa_stig_tool.py).
    function Set-ManyAssigned([int]$Count) {
        Reset-EvalFake
        foreach ($n in 1..($Count + 1)) { $script:E.Nodes[[string]$n] = @{ Caption = "N$n"; MachineType = 'Windows 2022 Server'; ObjectSubType = 'Agent' } }
        $script:E.Assigned['12'] = New-Object System.Collections.ArrayList
        foreach ($n in 1..$Count) { [void]$script:E.Assigned['12'].Add([string]$n) }
    }
    function Test-EvalAssigned($PolicyKey, [string]$NodeKey) {
        return ($script:E.Assigned.ContainsKey([string]$PolicyKey) -and $script:E.Assigned[[string]$PolicyKey] -contains $NodeKey)
    }
    function Invoke-SwisQuery($Conn, [string]$Swql, $Parameters) {
        [void]$script:E.Calls.Add("query: $Swql")
        if ($Parameters -and $Parameters.ContainsKey('n') -and $Swql -ne $script:EvaluatePolicyByNameSwql -and $Parameters.n -isnot [string]) { throw 'the NodeID parameter must be a string' }
        $rows = New-Object System.Collections.ArrayList
        if ($Swql -ceq $script:EvaluatePolicyByIdSwql) {
            foreach ($p in $script:E.Policies) { if ($p.PolicyID -eq $Parameters.id) { [void]$rows.Add([pscustomobject]$p) } }
        } elseif ($Swql -ceq $script:EvaluatePolicyByNameSwql) {
            foreach ($p in $script:E.Policies) { if ($p.Name -eq $Parameters.n) { [void]$rows.Add([pscustomobject]$p) } }
        } elseif ($Swql -ceq $script:EvaluatePolicyLikeSwql) {
            $prefix = $Parameters.p.Substring(0, $Parameters.p.Length - 1)
            foreach ($p in $script:E.Policies) { if ($p.Name.StartsWith($prefix, [System.StringComparison]::OrdinalIgnoreCase)) { [void]$rows.Add([pscustomobject]@{ PolicyID = $p.PolicyID; Name = $p.Name }) } }
        } elseif ($Swql -ceq $script:EvaluateAssignedSwql) {
            # SELECT TOP 100: the server lists no more than 100 rows.
            if ($script:E.Assigned.ContainsKey([string]$Parameters.p)) {
                foreach ($n in @($script:E.Assigned[[string]$Parameters.p] | Select-Object -First 100)) { [void]$rows.Add([pscustomobject]@{ EntityIDs = $n; UnknownRulesCount = 0; PassedRulesCount = 0; FailedRulesCount = 0; EvaluatedRulesCount = 0 }) }
            }
        } elseif ($Swql -ceq $script:EvaluateAssignedOneSwql) {
            [void]$script:E.OneReads.Add("$($Parameters.p)/$($Parameters.n)")
            if (Test-EvalAssigned $Parameters.p $Parameters.n) { [void]$rows.Add([pscustomobject]@{ EntityIDs = $Parameters.n }) }
        } elseif ($Swql -ceq $script:EvaluateAssignedCountSwql) {
            $n = 0; if ($script:E.Assigned.ContainsKey([string]$Parameters.p)) { $n = $script:E.Assigned[[string]$Parameters.p].Count }
            if ($script:E.CountAnswer -eq 'count') { [void]$rows.Add([pscustomobject]@{ N = $n }) }
            elseif ($script:E.CountAnswer -eq 'null') { [void]$rows.Add([pscustomobject]@{ N = $null }) }
        } elseif ($Swql -ceq $script:EvaluateNodeSwql) {
            $node = $script:E.Nodes[[string]$Parameters.id]
            if ($node) { [void]$rows.Add([pscustomobject]@{ NodeID = $Parameters.id; Caption = $node.Caption; MachineType = $node.MachineType; ObjectSubType = $node.ObjectSubType; Uri = "swis://orion.example.com/Orion/Orion.Nodes/NodeID=$($Parameters.id)" }) }
        } elseif ($Swql -ceq $script:EvaluateLastUpdateSwql) {
            if (Test-EvalAssigned $Parameters.p $Parameters.n) {
                $t = $null; $q = $script:E.Times[$Parameters.n]
                if ($null -ne $q -and $q.Count -gt 0) { $t = $q[0]; if ($q.Count -gt 1) { $q.RemoveAt(0) } }
                [void]$rows.Add([pscustomobject]@{ LastUpdate = $t })
            }
        } elseif ($Swql -ceq $script:EvaluateRulesSwql) {
            if (Test-EvalAssigned $Parameters.p $Parameters.n) {
                $t = $null; $q = $script:E.Times[$Parameters.n]; if ($null -ne $q -and $q.Count -gt 0) { $t = $q[0] }
                foreach ($r in $script:E.Rules) {
                    $s = $script:E.Status[[string]$r.RuleID]; if ($script:E.NodeStatus.ContainsKey($Parameters.n)) { $s = $script:E.NodeStatus[$Parameters.n] }
                    [void]$rows.Add([pscustomobject]@{ StatusName = $s; DetailsUrl = $r.DetailsUrl; LastUpdate = $t; RuleID = $r.RuleID; DisplayId = $r.DisplayId
                        Name = $r.Name; Enabled = $r.Enabled; ConditionYAML = $r.ConditionYAML })
                }
            }
        } elseif ($Swql -ceq $script:EvaluateErrorsSwql) {
            if ($script:E.Errors.ContainsKey($Parameters.n)) { foreach ($e in $script:E.Errors[$Parameters.n]) { [void]$rows.Add([pscustomobject]$e) } }
        } elseif ($Swql -ceq $script:EvaluatePollingSwql) {
            if ($script:E.Polling.ContainsKey([string]$Parameters.id)) { foreach ($e in $script:E.Polling[[string]$Parameters.id]) { [void]$rows.Add([pscustomobject]$e) } }
        } else { throw "fake has no answer for: $Swql" }
        return @($rows)
    }
    function Invoke-SwisVerbCall($Conn, [string]$Entity, [string]$SwisVerb, [array]$Arguments) {
        $shown = New-Object System.Collections.ArrayList
        foreach ($a in $Arguments) { if ($null -eq $a) { [void]$shown.Add('null') } else { [void]$shown.Add([string]$a) } }
        [void]$script:E.Calls.Add("verb: $Entity.$SwisVerb(" + ($shown -join ', ') + ')')
        if ($SwisVerb -eq 'AssignToEntity') {
            $key = [string]$Arguments[0]
            if (-not $script:E.Assigned.ContainsKey($key)) { $script:E.Assigned[$key] = New-Object System.Collections.ArrayList }
            [void]$script:E.Assigned[$key].Add((([string]$Arguments[1]) -replace '^.*NodeID=', ''))
        }
        return $null
    }
    $evalOut = New-Object System.Collections.ArrayList
    $evalLog = { param($m) [void]$evalOut.Add($m) }
    $script:Slept = New-Object System.Collections.ArrayList
    $script:FakeNow = [datetime]::new(2026, 12, 7, 4, 0, 0, [System.DateTimeKind]::Utc)
    $fakeClock = { $script:FakeNow }
    $fakeSleep = { param([double]$Seconds) [void]$script:Slept.Add($Seconds); $script:FakeNow = $script:FakeNow.AddSeconds($Seconds) }
    function Invoke-Eval([hashtable]$A) {
        $evalOut.Clear(); $script:Slept.Clear(); $script:E.Calls.Clear(); $script:E.OneReads.Clear()
        $p = @{ Conn = @{}; Log = $evalLog; Sleep = $fakeSleep; Clock = $fakeClock; Interval = 30 }
        foreach ($k in $A.Keys) { $p[$k] = $A[$k] }
        return Invoke-ScmEvaluate @p
    }
    function Get-EvalError([hashtable]$A) {
        try { [void](Invoke-Eval $A); return '(no exception)' } catch { return $_.Exception.Message }
    }
    function Get-EvalVerbs { return @($script:E.Calls | Where-Object { $_ -like 'verb: *' }) }
    $uri41 = 'swis://orion.example.com/Orion/Orion.Nodes/NodeID=41'
    $uri42 = 'swis://orion.example.com/Orion/Orion.Nodes/NodeID=42'
    $totals12 = 'SCM policy "Win 2022 STIG_v1": 1 node(s); 1 passed, 2 failed, 1 unknown; 1 rule(s) disabled in the policy'
    $attestNote = 'note: manual-review attestations fail until an engineer reviews each rule and disables or replaces it; see README "Why un-reviewed SCM rules show Failed"'
    $node41Lines = @(
        'node 41 win-01: 1 passed, 2 failed, 1 unknown of 4 rule(s), evaluated 2026-12-07 04:14:02.500 (server time)',
        '  registry checks: 1 passed, 0 failed, 0 unknown',
        '  manual-review attestations: 0 passed, 2 failed, 0 unknown',
        '  other rules: 0 passed, 0 failed, 1 unknown',
        '  rule evaluation errors: 3 (Script failed x2; Timeout x1)')

    # By PolicyID, the targets from the assignments; the baseline and the next read are the
    # same instant in two shapes, so the node finishes only on the second check.
    Reset-EvalFake
    $csvOut = Join-Path $scratch 'evaluate results.csv'
    $res = Invoke-Eval @{ Id = 12; CsvPath = $csvOut }
    $expected = @(
        'evaluating SCM policy "Win 2022 STIG_v1" (PolicyID 12) on 1 node(s)',
        '  node 41 win-01 (Windows 2022 Server, Agent): already assigned',
        'started the evaluation on node 41 win-01',
        'waiting up to 600 s for the evaluation (checked every 30 s)',
        '  0/1 node(s) evaluated (30 s)',
        '  1/1 node(s) evaluated (60 s)') + $node41Lines + @($totals12, $attestNote, "wrote ${csvOut}: 4 rule result(s)")
    Assert-Equal ($expected -join "`n") (@($evalOut) -join "`n") 'evaluate by PolicyID prints the plan, the wait and the results'
    Assert-Equal '30,30' (@($script:Slept) -join ',') 'the wait loop sleeps one interval per check'
    Assert-Equal "verb: Orion.PolicyEngine.Policy.PollNowAndEvaluate(12, $uri41)" ((Get-EvalVerbs) -join '|') 'an assigned node is only polled'
    Assert-True (@($res.Unfinished).Count -eq 0 -and @($res.Results).Count -eq 1 -and $res.Policy.PolicyId -eq 12) 'evaluate returns the finished results'
    $csvBytes = [System.IO.File]::ReadAllBytes($csvOut)
    $expectedCsv = ('"NodeID","Node","RuleID","DisplayId","Rule","Kind","Status","Enabled","DetailsUrl"' + "`r`n" +
        '"41","win-01","501","V-41","Registry rule","registry","Passed","True","/Orion/SCM/Details?rule=501"' + "`r`n" +
        '"41","win-01","502","V-42","''=HYPERLINK(""http://x"")","attestation","Failed","False",""' + "`r`n" +
        '"41","win-01","503","V-43","Other rule","other","Unknown","True","''@evil"' + "`r`n" +
        '"41","win-01","504","''-V-44","Attest ""two""","attestation","Failed","True","/Orion/SCM/Details?rule=504"' + "`r`n")
    Assert-Equal $expectedCsv ([System.Text.Encoding]::UTF8.GetString($csvBytes)) 'the CSV bytes: quoted fields, rules by RuleID, formula guard, CRLF'
    Assert-Equal 0x22 ([int]$csvBytes[0]) 'the CSV has no BOM'

    # By name, with -DryRun: the plan only.
    Reset-EvalFake
    $res = Invoke-Eval @{ PolicyName = 'Win 2022 STIG_v1'; Plan = $true }
    Assert-Equal ('evaluating SCM policy "Win 2022 STIG_v1" (PolicyID 12) on 1 node(s)|  node 41 win-01 (Windows 2022 Server, Agent): already assigned|' +
                  'dry run: nothing was assigned or evaluated') (@($evalOut) -join '|') 'evaluate by name with -DryRun prints the plan'
    Assert-Equal 0 @(Get-EvalVerbs).Count '-DryRun invokes nothing'
    Assert-Equal 0 @($script:E.Calls | Where-Object { $_ -eq "query: $($script:EvaluateLastUpdateSwql)" }).Count '-DryRun reads no rule times'

    Reset-EvalFake
    Assert-Equal 'no SCM policy named "Win 2022 STIG"; policies whose names start with it: "Win 2022 STIG_v1" (PolicyID 12), "Win 2022 STIG_v2" (PolicyID 13)' `
        (Get-EvalError @{ PolicyName = 'Win 2022 STIG' }) 'an unknown name lists the policies whose names start with it (exact case)'
    Assert-Equal 'no SCM policy named "Nothing here"' (Get-EvalError @{ PolicyName = 'Nothing here' }) 'an unknown name with no similar names'
    Assert-Equal 'no SCM policy with PolicyID 99' (Get-EvalError @{ Id = 99 }) 'an unknown PolicyID'
    Assert-Equal '2 SCM policies are named "Twin" (PolicyID 20, 21); pass -PolicyId' (Get-EvalError @{ PolicyName = 'Twin' }) 'a name shared by two policies is refused'
    Assert-Equal ("PolicyID 13 is assigned to no node; pass -NodeId <NodeID> (find agent nodes with: SELECT NodeID, Caption, " +
                  "MachineType, ObjectSubType FROM Orion.Nodes WHERE ObjectSubType = 'Agent')") (Get-EvalError @{ Id = 13 }) 'a policy with no node and no -NodeId'
    Assert-Equal 'no node with NodeID 999' (Get-EvalError @{ Id = 12; NodeIds = @(41, 999) }) 'an unknown NodeID is refused'
    Assert-Equal 0 @(Get-EvalVerbs).Count 'an unknown NodeID changes nothing'

    # -NodeId with an unassigned agentless node: warned, assigned, then polled.
    Reset-EvalFake
    $res = Invoke-Eval @{ Id = 12; NodeIds = @(42) }
    $expected = @(
        'warning: node 42 win-02 is polled over WMI, not by an agent; on the server this tool was checked against, SCM left such nodes Unknown with the polling error "Agent missing"',
        'evaluating SCM policy "Win 2022 STIG_v1" (PolicyID 12) on 1 node(s)',
        '  node 42 win-02 (Windows 2022 Server, WMI): will be assigned',
        'assigned PolicyID 12 to node 42 win-02',
        'started the evaluation on node 42 win-02',
        'waiting up to 600 s for the evaluation (checked every 30 s)',
        '  1/1 node(s) evaluated (30 s)',
        'node 42 win-02: 0 passed, 0 failed, 4 unknown of 4 rule(s), evaluated 2026-12-07 04:13:00.123 (server time)',
        '  registry checks: 0 passed, 0 failed, 1 unknown',
        '  manual-review attestations: 0 passed, 0 failed, 2 unknown',
        '  other rules: 0 passed, 0 failed, 1 unknown',
        '  SCM polling error on this node: type 2 (agent missing)',
        '  SCM polling error on this node: type 7: inventory not collected',
        'SCM policy "Win 2022 STIG_v1": 1 node(s); 0 passed, 0 failed, 4 unknown; 1 rule(s) disabled in the policy')
    Assert-Equal ($expected -join "`n") (@($evalOut) -join "`n") 'an unassigned node is assigned, then evaluated'
    Assert-Equal ("verb: Orion.PolicyEngine.Policy.AssignToEntity(12, $uri42, null)|verb: Orion.PolicyEngine.Policy.PollNowAndEvaluate(12, $uri42)") `
        ((Get-EvalVerbs) -join '|') 'AssignToEntity (data null) comes before PollNowAndEvaluate'
    $firstAssign = $script:E.Calls.IndexOf("verb: Orion.PolicyEngine.Policy.AssignToEntity(12, $uri42, null)")
    Assert-True ($firstAssign -ge 0 -and $firstAssign -lt $script:E.Calls.IndexOf("query: $($script:EvaluateLastUpdateSwql)")) 'the baseline is read after the assignment'

    # -NoPoll: an unassigned target is dropped, nothing is invoked, nothing waits.
    Reset-EvalFake
    $res = Invoke-Eval @{ Id = 12; NodeIds = @(41, 43); ReadOnly = $true }
    $expected = @('node 43 win-03: not assigned to this policy; nothing to read',
        'reading the current results of SCM policy "Win 2022 STIG_v1" (PolicyID 12) on 1 node(s)',
        '  node 41 win-01 (Windows 2022 Server, Agent)',
        'node 41 win-01: 1 passed, 2 failed, 1 unknown of 4 rule(s), evaluated 2026-12-07 04:10:59.295 (server time)') + $node41Lines[1..4] + @($totals12, $attestNote)
    Assert-Equal ($expected -join "`n") (@($evalOut) -join "`n") '-NoPoll reads the current results'
    Assert-True (@(Get-EvalVerbs).Count -eq 0 -and $script:Slept.Count -eq 0) '-NoPoll invokes nothing and does not wait'

    # -Wait 0: the evaluation starts and the previous results are shown; no rule disabled.
    Reset-EvalFake
    $script:E.Rules[2].Enabled = $true
    $res = Invoke-Eval @{ Id = 12; WaitSeconds = 0 }
    Assert-True ((@($evalOut) -contains 'not waiting (-Wait 0): the results below are from the previous evaluation, if any') -and $script:Slept.Count -eq 0) '-Wait 0 does not wait'
    Assert-Equal 1 @(Get-EvalVerbs).Count '-Wait 0 still starts the evaluation'
    Assert-True (@($evalOut) -contains 'SCM policy "Win 2022 STIG_v1": 1 node(s); 1 passed, 2 failed, 1 unknown') 'the disabled clause is left out when no rule is disabled'

    # Timeout: the rule time never moves; the results are printed, then the run fails.
    Reset-EvalFake
    $script:E.Times['41'] = [System.Collections.ArrayList]@('2026-12-07T04:10:59.2950000')
    $evalError = Get-EvalError @{ Id = 12; WaitSeconds = 70 }
    Assert-Equal ('the evaluation did not finish on 1 node(s) within 70 s (41); their results above are from the previous evaluation, ' +
                  'if any. Run -Evaluate again later with -NoPoll to read them.') $evalError 'a timeout names the unfinished nodes'
    Assert-Equal '30,30,10' (@($script:Slept) -join ',') 'the last sleep is no longer than the time left'
    Assert-Equal '  0/1 node(s) evaluated (30 s)|  0/1 node(s) evaluated (60 s)|  0/1 node(s) evaluated (70 s)' `
        (@($evalOut | Where-Object { $_ -like '  0/1 *' }) -join '|') 'one progress line per check'
    Assert-True ((@($evalOut) -contains $totals12) -and (@($evalOut | Where-Object { $_ -like 'node 41 win-01: *evaluated 2026-12-07 04:10:59.295 *' }).Count -eq 1)) 'the results are printed before the timeout error'

    # --- 15a. review fixes C1, C4, C5 and C6 (the same cases as test_disa_stig_tool.py)
    function Get-EvalQueryCount([string]$Swql) { return @($script:E.Calls | Where-Object { $_ -eq "query: $Swql" }).Count }
    $assignVerb = 'verb: Orion.PolicyEngine.Policy.AssignToEntity'
    $pollVerb = 'verb: Orion.PolicyEngine.Policy.PollNowAndEvaluate'
    $nodeUri = 'swis://orion.example.com/Orion/Orion.Nodes/NodeID='

    # C1: a -NodeId outside a full (TOP 100) assignment list is read on its own, so a node
    # assigned beyond the first 100 rows is never assigned a second time.
    Set-ManyAssigned 150
    $res = Invoke-Eval @{ Id = 12; NodeIds = @(41, 150, 151); WaitSeconds = 0 }
    Assert-True (@($evalOut) -contains '  node 150 N150 (Windows 2022 Server, Agent): already assigned') 'a -NodeId assigned beyond the first 100 rows is already assigned'
    Assert-True (@($evalOut) -contains '  node 151 N151 (Windows 2022 Server, Agent): will be assigned') 'a -NodeId outside the list and not assigned will be assigned'
    Assert-Equal ("$assignVerb(12, ${nodeUri}151, null)|$pollVerb(12, ${nodeUri}41)|$pollVerb(12, ${nodeUri}150)|$pollVerb(12, ${nodeUri}151)") `
        ((Get-EvalVerbs) -join '|') 'only the node that is not assigned gets AssignToEntity'
    Assert-Equal '12/150|12/151' (@($script:E.OneReads) -join '|') 'only the nodes outside the list are read on their own, NodeID as a string'
    Assert-Equal 0 (Get-EvalQueryCount $script:EvaluateAssignedCountSwql) 'explicit -NodeId values are not counted'
    Assert-Equal 0 @($evalOut | Where-Object { $_ -like 'warning:*' }).Count 'explicit -NodeId values print no warning'
    # -NoPoll reads node 150 instead of skipping it as unassigned.
    Set-ManyAssigned 150
    $res = Invoke-Eval @{ Id = 12; NodeIds = @(150); ReadOnly = $true }
    Assert-Equal '150' (@($res.Targets | ForEach-Object { $_.NodeId }) -join ',') '-NoPoll reads a node assigned beyond the first 100 rows'
    Assert-Equal ('reading the current results of SCM policy "Win 2022 STIG_v1" (PolicyID 12) on 1 node(s)|  node 150 N150 (Windows 2022 Server, Agent)') `
        (@($evalOut)[0..1] -join '|') '-NoPoll shows the node as a target'
    Assert-True (-not (@($evalOut) -join "`n").Contains('not assigned to this policy') -and @(Get-EvalVerbs).Count -eq 0) '-NoPoll does not skip it and invokes nothing'
    # A list that is not full is complete: an unassigned node costs no extra read.
    Reset-EvalFake
    [void](Invoke-Eval @{ Id = 12; NodeIds = @(43); Plan = $true })
    Assert-Equal 0 $script:E.OneReads.Count 'a list that is not full needs no one-node read'

    # C1: the default targets of a policy assigned to more than 100 nodes are the first 100
    # the server lists, with a warning (console and run log) before the first node lookup.
    $tooMany = 'warning: PolicyID 12 is assigned to {0} nodes; evaluate works on at most 100 per run, so it takes the first 100 the server lists. Pass -NodeId to choose them.'
    Set-ManyAssigned 150
    $c1Log = Join-Path $scratch 'evaluate-c1.log'
    [void](Initialize-ToolLog $c1Log 'info')
    $res = Invoke-Eval @{ Id = 12; Plan = $true }
    Assert-Equal (($tooMany -f 150) + '|evaluating SCM policy "Win 2022 STIG_v1" (PolicyID 12) on 100 node(s)') (@($evalOut)[0..1] -join '|') 'default targets beyond the first 100 warn with the count'
    Assert-True ([System.IO.File]::ReadAllText($c1Log).Contains(' WARN  scm    ' + ($tooMany -f 150) + "`n")) 'the warning reaches the run log at warn level'
    Assert-Equal ((1..100) -join ',') (@($res.Targets | ForEach-Object { $_.NodeId }) -join ',') 'the first 100 nodes the server lists are the targets'
    $sent = @($script:E.Calls | Where-Object { $_ -like 'query: *' })
    $countAt = [array]::IndexOf($sent, "query: $($script:EvaluateAssignedCountSwql)")
    Assert-True ((Get-EvalQueryCount $script:EvaluateAssignedCountSwql) -eq 1 -and $countAt -eq [array]::IndexOf($sent, "query: $($script:EvaluateAssignedSwql)") + 1 -and
                 $countAt -lt [array]::IndexOf($sent, "query: $($script:EvaluateNodeSwql)")) 'the count is read once, after the assignments and before the first node lookup'
    Assert-Equal 0 $script:E.OneReads.Count 'default targets need no one-node read'
    foreach ($answer in @('norow', 'null')) {
        Set-ManyAssigned 150
        $script:E.CountAnswer = $answer
        [void](Invoke-Eval @{ Id = 12; Plan = $true })
        Assert-Equal ($tooMany -f 'more than 100') @($evalOut)[0] "no count back ($answer) still warns"
    }
    # Exactly 100: the list is full, so the count is read, and it says nothing is left out.
    # Fewer than 100: the list is complete and nothing is counted.
    foreach ($case in @(@(100, 1), @(99, 0))) {
        Set-ManyAssigned $case[0]
        $res = Invoke-Eval @{ Id = 12; Plan = $true }
        Assert-Equal 0 @($evalOut | Where-Object { $_ -like 'warning:*' }).Count "$($case[0]) assignments: no warning"
        Assert-Equal $case[1] (Get-EvalQueryCount $script:EvaluateAssignedCountSwql) "$($case[0]) assignments: the count is read $($case[1]) time(s)"
        Assert-Equal $case[0] @($res.Targets).Count "$($case[0]) assignments: every one is a target"
    }

    # C4: -NoPoll with no assigned target is an error, and no CSV is written.
    Reset-EvalFake
    $noCsv = Join-Path $scratch 'no-target.csv'
    Assert-Equal 'none of the target nodes is assigned to PolicyID 12; nothing to read (without -NoPoll, -Evaluate assigns them)' `
        (Get-EvalError @{ Id = 12; NodeIds = @(43); ReadOnly = $true; CsvPath = $noCsv }) '-NoPoll with no assigned target is an error'
    Assert-True (-not (Test-Path -LiteralPath $noCsv)) 'no CSV is written when no target is left'
    Assert-Equal 'node 43 win-03: not assigned to this policy; nothing to read' (@($evalOut) -join '|') 'the skipped node is reported before the error'

    # C5: one target loop in the Python edition's order. An unassigned WMI node under
    # -NoPoll gets the warning, then the skip line.
    $warn42 = ('warning: node 42 win-02 is polled over WMI, not by an agent; on the server this tool was checked against, SCM left such ' +
               'nodes Unknown with the polling error "Agent missing"')
    Reset-EvalFake
    [void](Invoke-Eval @{ Id = 12; NodeIds = @(41, 42); ReadOnly = $true })
    Assert-Equal ($warn42 + '|node 42 win-02: not assigned to this policy; nothing to read|' +
                  'reading the current results of SCM policy "Win 2022 STIG_v1" (PolicyID 12) on 1 node(s)') (@($evalOut)[0..2] -join '|') 'an unassigned WMI node under -NoPoll is warned, then skipped'
    # -NodeId 42,999 warns for 42 before failing on 999, and changes nothing.
    Reset-EvalFake
    Assert-Equal 'no node with NodeID 999' (Get-EvalError @{ Id = 12; NodeIds = @(42, 999) }) 'an unknown NodeID after a WMI node is refused'
    Assert-Equal $warn42 (@($evalOut) -join '|') 'the warning for 42 comes before the failure on 999'
    Assert-Equal 0 @(Get-EvalVerbs).Count 'the failure on 999 assigns nothing'
    # Every lookup still happens before the first AssignToEntity.
    Reset-EvalFake
    [void](Invoke-Eval @{ Id = 12; NodeIds = @(42, 43); WaitSeconds = 0 })
    $lastLookup = $script:E.Calls.LastIndexOf("query: $($script:EvaluateNodeSwql)")
    $firstAssign = -1
    for ($i = 0; $i -lt $script:E.Calls.Count; $i++) { if ($script:E.Calls[$i] -like "$assignVerb*") { $firstAssign = $i; break } }
    Assert-True ($lastLookup -ge 0 -and $firstAssign -gt $lastLookup) 'every node is looked up before the first AssignToEntity'

    # C6: a node with no Caption, MachineType or ObjectSubType, and a polling error with no
    # Type, read the same way in both editions; the raw values are kept for the logic.
    Reset-EvalFake
    $script:E.Nodes['44'] = @{ Caption = $null; MachineType = $null; ObjectSubType = $null }
    $script:E.Rules = @(@{ RuleID = 1; DisplayId = 'V-1'; Name = 'Rule 1'; Enabled = $true; DetailsUrl = 'https://orion.example.com/details/1'
                           ConditionYAML = "!equals`nexpected: 1`nsource: !scm.registry`n" })
    $script:E.Status = @{ '1' = 'Passed' }
    $script:E.Times['44'] = [System.Collections.ArrayList]@('2026-12-07T04:13:59.1000000')
    $script:E.Polling['44'] = @(@{ Type = $null; Message = $null })
    $noneCsv = Join-Path $scratch 'none.csv'
    $res = Invoke-Eval @{ Id = 12; NodeIds = @(44); WaitSeconds = 0; CsvPath = $noneCsv }
    $expected = @(
        'warning: node 44 (no caption) is polled over (none), not by an agent; on the server this tool was checked against, SCM left such nodes Unknown with the polling error "Agent missing"',
        'evaluating SCM policy "Win 2022 STIG_v1" (PolicyID 12) on 1 node(s)',
        '  node 44 (no caption) ((none), (none)): will be assigned',
        'assigned PolicyID 12 to node 44 (no caption)',
        'started the evaluation on node 44 (no caption)',
        'not waiting (-Wait 0): the results below are from the previous evaluation, if any',
        'node 44 (no caption): 1 passed, 0 failed, 0 unknown of 1 rule(s), evaluated 2026-12-07 04:13:59.100 (server time)',
        '  registry checks: 1 passed, 0 failed, 0 unknown',
        '  SCM polling error on this node: type (none)',
        'SCM policy "Win 2022 STIG_v1": 1 node(s); 1 passed, 0 failed, 0 unknown',
        "wrote ${noneCsv}: 1 rule result(s)")
    Assert-Equal ($expected -join "`n") (@($evalOut) -join "`n") 'missing node fields read (no caption) and (none) in every line'
    Assert-Equal '"44","(no caption)","1","V-1","Rule 1","registry","Passed","True","https://orion.example.com/details/1"' `
        (([System.IO.File]::ReadAllText($noneCsv) -split "`r`n")[1]) 'the CSV Node column reads (no caption)'
    Assert-True ($null -eq $res.Targets[0].MachineType -and $null -eq $res.Targets[0].ObjectSubType) 'the raw MachineType and ObjectSubType are kept'
    # Empty text reads the same as null.
    Reset-EvalFake
    $script:E.Nodes['45'] = @{ Caption = ''; MachineType = ''; ObjectSubType = '' }
    [void](Invoke-Eval @{ Id = 12; NodeIds = @(45); Plan = $true })
    Assert-Equal ('warning: node 45 (no caption) is polled over (none), not by an agent; on the server this tool was checked against, SCM left such nodes Unknown with the polling error "Agent missing"|' +
                  'evaluating SCM policy "Win 2022 STIG_v1" (PolicyID 12) on 1 node(s)|  node 45 (no caption) ((none), (none)): will be assigned|' +
                  'dry run: nothing was assigned or evaluated') (@($evalOut) -join '|') 'empty node fields read like null ones'
}
finally {
    Remove-Item -LiteralPath $scratch -Recurse -Force -ErrorAction SilentlyContinue
}

Write-Output ("{0} passed, {1} failed" -f $script:Passes, $script:Failures.Count)
if ($script:Failures.Count -gt 0) { exit 1 }
exit 0
