<#
开发入口：首次 start 前台交互，之后 start/restart 可加 -Background 在当前用户会话常驻。
restart 默认以前台方式重新启动；status 展示实时状态，doctor 只读诊断，stop 不删除数据，
prepare 仅准备独立库。Locale 选择提示语言。返回监督器退出码；口令不可通过参数传入。
#>
param(
    [ValidateSet('start','status','stop','prepare','doctor','restart')][string]$Action = 'start',
    [ValidateSet('zh-CN','en')][string]$Locale = 'zh-CN',
    [switch]$Background
)
$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '..\.workbuddy\local\devtools\Scripts\python.exe'
if (!(Test-Path -LiteralPath $python -PathType Leaf)) {
    $messages = @{'zh-CN'='请先创建项目虚拟环境 devtools 并安装 windows-dev-requirements.txt。'; 'en'='Create the project devtools environment and install windows-dev-requirements.txt first.'}
    throw $messages[$Locale]
}
$parameters = @(($Action.ToLowerInvariant()), $Locale)
if ($Background) { $parameters += '--background' }
& $python -B (Join-Path $PSScriptRoot 'windows_dev.py') @parameters
exit $LASTEXITCODE
