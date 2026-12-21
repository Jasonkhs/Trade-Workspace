<#
.SYNOPSIS
离线开发、冻结并运行 Freqtrade 对照。默认使用本地已见的 BTC 现货样本。
.EXAMPLE
.\Compare-Study.ps1
.EXAMPLE
.\Compare-Study.ps1 -CompareOnly -RunDir .\reports\studies\示例目录
.EXAMPLE
.\Compare-Study.ps1 -Final -Csv .\后续数据.csv -RunDir .\reports\studies\示例目录
#>
[CmdletBinding()]
param(
    [ValidateNotNullOrEmpty()][string]$Csv,
    [ValidateNotNullOrEmpty()][string]$RunDir,
    [ValidateSet('ema', 'daily_regime')][string]$Strategy = 'ema',
    [double]$Fee = 0.0006,
    [ValidateNotNullOrEmpty()][string]$FreqtradePython,
    [switch]$Final,
    [switch]$CompareOnly
)

$ErrorActionPreference = 'Stop'

function Show-FrozenStudyResult {
    param([string]$Directory)

    $ReportPath = Join-Path $Directory 'report.json'
    $ComparisonPath = Join-Path $Directory 'comparison.json'
    $Frozen = Get-Content -LiteralPath (Join-Path $Directory 'frozen.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    $Report = Get-Content -LiteralPath $ReportPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $Comparison = Get-Content -LiteralPath $ComparisonPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($Comparison.verdict -ne 'matched' -or $Comparison.replay_sha256 -ne $Frozen.replay_sha256 -or
        $Report.phase -ne $Frozen.phase -or (Get-FileHash -LiteralPath $ReportPath -Algorithm SHA256).Hash -ne $Frozen.report_sha256) {
        throw '冻结记录、研究报告或对照结果不一致，请核对文件。'
    }

    $Phase = if ($Frozen.phase -eq 'final') { '独立终审' } else { '开发回放' }
    Write-Output ("{0} · {1} {2} · 单边费率 {3:0.####%}" -f $Phase, $Frozen.instrument, $Frozen.strategy, $Frozen.fee)
    Write-Output ("交易笔数  自研 {0}，Freqtrade {1}。同一扣费口径下最大净值差 {2:G6}。" -f
        $Comparison.reference_trades, $Comparison.freqtrade_trades, $Comparison.max_normalized_equity_error)
    Write-Output ("原始累计收益  自研 {0:0.00%}，Freqtrade {1:0.00%}。自研按期初净值扣费，Freqtrade 按实际成交金额扣费。" -f
        $Comparison.reference_return, $Comparison.freqtrade_return)
    if ($Frozen.phase -eq 'develop') {
        Write-Output ("滚动验证累计收益 {0:0.00%}。这段数据已用于选参。" -f $Report.validation.total_return)
    }
    Write-Output ("{0}压力测试  手续费翻倍后收益 {1:0.00%}，执行延迟一小时后收益 {2:0.00%}。" -f
        $Phase, $Report.cost_x2.total_return, $Report.delay_plus_one_hour.total_return)
    Write-Output '对照通过只说明两个引擎在统一口径下结果一致，不能证明策略会盈利。'
    Write-Output "研究报告  $ReportPath"
    Write-Output "对照明细  $ComparisonPath"
}

if ($Final -and $CompareOnly) {
    throw '终审和仅对照不能同时执行。'
}
if (($Final -or $CompareOnly) -and [string]::IsNullOrWhiteSpace($RunDir)) {
    throw '请选择原研究目录 -RunDir。仅重试终审对照时，指定其 final 子目录。'
}
if (($Final -or $CompareOnly) -and
    ($PSBoundParameters.ContainsKey('Fee') -or $PSBoundParameters.ContainsKey('Strategy'))) {
    throw '策略和费率已冻结，只能在开发阶段设置。'
}
if ($CompareOnly -and $PSBoundParameters.ContainsKey('Csv')) {
    throw '仅对照使用冻结记录，不接受新行情。'
}
if ($Final -and [string]::IsNullOrWhiteSpace($Csv)) {
    throw '终审必须用 -Csv 明确指定紧接开发期的后续行情。'
}

# 调用者提供的相对路径以当前目录为准，默认路径以脚本目录为准。
if (-not $RunDir) {
    $RunDir = Join-Path $PSScriptRoot ('reports/studies/' + (Get-Date -Format 'yyyyMMdd-HHmmss-fffffff'))
}
$RunDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($RunDir)
if ($CompareOnly -or $Final) {
    if (-not (Test-Path -LiteralPath (Join-Path $RunDir 'frozen.json') -PathType Leaf)) {
        throw "找不到冻结记录，请核对目录 $RunDir"
    }
} elseif (Test-Path -LiteralPath $RunDir) {
    throw "研究目录已存在，请指定一个新目录。保留原件 $RunDir"
}
if (-not $CompareOnly) {
    if (-not $Csv) {
        $Csv = Join-Path $PSScriptRoot 'data/2026-11-17/spot_1200d_1H/BTC-USDT_1H.csv'
    }
    $Csv = (Resolve-Path -LiteralPath $Csv).ProviderPath
    $StudyPython = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../okx_V4/.venv/Scripts/python.exe')).ProviderPath
}
if (-not $FreqtradePython) {
    $Executable = Get-Command freqtrade.exe -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if (-not $Executable) {
        throw '找不到 freqtrade.exe，请用 -FreqtradePython 指定安装 Freqtrade 2026.4 的 python.exe。'
    }
    $FreqtradePython = Join-Path (Split-Path -Parent (Split-Path -Parent $Executable.Source)) 'python.exe'
}
if (-not (Test-Path -LiteralPath $FreqtradePython -PathType Leaf)) {
    throw '无法定位对照环境，请用 -FreqtradePython 指定安装 Freqtrade 2026.4 的 python.exe。'
}
$FreqtradePython = (Resolve-Path -LiteralPath $FreqtradePython).ProviderPath

Push-Location -LiteralPath $PSScriptRoot
try {
    # 先检查对照环境，避免因缺少依赖浪费一次性终审。
    & $FreqtradePython -B -c "import freqtrade,sys; sys.exit(int(freqtrade.__version__ != '2026.4'))"
    if ($LASTEXITCODE -ne 0) {
        throw '请检查 -FreqtradePython 指定的环境，当前对照适配器需要 Freqtrade 2026.4。'
    }
    $CompareDir = $RunDir
    if (-not $CompareOnly) {
        if ($Final) {
            $CompareDir = Join-Path $RunDir 'final'
            & $StudyPython -B -m backtest.study final --csv $Csv --run-dir $RunDir
        } else {
            $FeeText = $Fee.ToString('R', [System.Globalization.CultureInfo]::InvariantCulture)
            & $StudyPython -B -m backtest.study develop --csv $Csv --run-dir $RunDir --strategy $Strategy.ToLowerInvariant() --fee $FeeText
        }
        if ($LASTEXITCODE -ne 0) {
            throw '研究阶段失败，已停止后续对照。'
        }
    }
    Write-Output "对照目录 $CompareDir"
    if (Test-Path -LiteralPath (Join-Path $CompareDir 'comparison.json')) {
        throw '该目录已有对照报告，保留原件。'
    }
    $ComparisonLog = & $FreqtradePython -B -m backtest.ft_compare --run-dir $CompareDir
    if ($LASTEXITCODE -ne 0) {
        Write-Output $ComparisonLog
        throw '对照失败或结果不一致。请先核对输出，未生成报告时可用 -CompareOnly -RunDir 指定上述目录重试。'
    }
    Show-FrozenStudyResult -Directory $CompareDir
} finally {
    Pop-Location
}
