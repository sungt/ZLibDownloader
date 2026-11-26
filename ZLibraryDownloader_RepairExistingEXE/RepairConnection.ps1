# Windows PowerShell 5.1 / PowerShell 7
# ZLibraryDownloader connectivity repair: anonymous EAPI checks; backup and change only settings.json.
# Never disables TLS verification and never sends user credentials to probed domains.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

function Say([string]$Message) { Write-Host $Message }
function Fail([string]$Message) { Write-Host ('错误：' + $Message) -ForegroundColor Red; exit 1 }

Say 'ZLibraryDownloader 连接修复（仅修改现有用户设置，不修改 EXE）'
Say '搜索检测使用匿名请求，不读取会话文件，不发送账号令牌。'
Say '更换域名后，程序登录请求可能使用你选择的新域名，请先确认域名可信。'
Say ''

if (Get-Process -Name 'ZLibraryDownloader' -ErrorAction SilentlyContinue) {
    Fail '检测到 ZLibraryDownloader 正在运行。请先退出程序（包括系统托盘），然后重新运行。'
}

$portText = Read-Host 'v2rayN 本地 HTTP 代理端口（回车使用 10815）'
if ([string]::IsNullOrWhiteSpace($portText)) { $portText = '10815' }
$port = 0
if (-not [int]::TryParse($portText, [ref]$port) -or $port -lt 1 -or $port -gt 65535) {
    Fail '代理端口必须为 1～65535 之间的数字。'
}
$proxyUrl = 'http://127.0.0.1:' + $port

# Allowlisted domains from the packaged project; availability/ownership is not guaranteed by this list.
$candidates = @('https://z-lib.gd', 'https://zlib.bz', 'https://z-lib.gl',
                'https://z-library.ec', 'https://z-library.sk')
$good = New-Object System.Collections.ArrayList
$results = New-Object System.Collections.ArrayList

foreach ($domain in $candidates) {
    Say ('检测 ' + $domain + ' ...')
    $endpoint = $domain + '/eapi/book/search'
    try {
        $resp = Invoke-WebRequest -Uri $endpoint -Method Post -Proxy $proxyUrl `
            -Body 'message=test&page=1&limit=1' -ContentType 'application/x-www-form-urlencoded' `
            -Headers @{Accept='application/json'} -TimeoutSec 12 -UseBasicParsing -MaximumRedirection 0
        $json = $resp.Content | ConvertFrom-Json
        $hasBooks = $null -ne $json -and ($json.PSObject.Properties.Name -contains 'books')
        if ([int]$resp.StatusCode -eq 200 -and [string]$json.success -eq '1' -and $hasBooks) {
            [void]$good.Add($domain)
            [void]$results.Add(('可用    ' + $domain + '（POST 200，JSON success=1）'))
            Say ('  搜索 API 响应正常。')
        } else {
            [void]$results.Add(('未验证  ' + $domain + '（响应结构/状态不符合搜索 API）'))
            Say ('  服务器响应，但未确认搜索 API 可用。')
        }
    } catch {
        $errorText = $_.Exception.Message -replace '\r?\n', ' '
        if ($errorText.Length -gt 120) { $errorText = $errorText.Substring(0, 120) }
        [void]$results.Add(('失败    ' + $domain + '：' + $errorText))
        Say ('  ' + $errorText)
    }
}

Say ''
Say '检测结果：'
$results | ForEach-Object { Say $_ }
if ($good.Count -eq 0) {
    Say '没有检测到已验证可用的匿名搜索 API，任何设置均未更改。'
    Say '可尝试切换 v2rayN 节点，检查端口，或者稍后重试。'
    exit 2
}
Say ''
Say '可选域名（只有真实 POST 搜索验证通过的域名才会出现在下面）：'
for ($i = 0; $i -lt $good.Count; $i++) { Say ('[' + ($i+1) + '] ' + $good[$i]) }
$choiceText = Read-Host '输入要使用的域名编号（回车取消）'
if ([string]::IsNullOrWhiteSpace($choiceText)) { Say '已取消，设置未更改。'; exit 0 }
$choice = 0
if (-not [int]::TryParse($choiceText, [ref]$choice) -or $choice -lt 1 -or $choice -gt $good.Count) {
    Fail '编号不正确。设置未更改。'
}
$selectedDomain = [string]$good[$choice-1]
Say ('即将把该应用的默认域名设为：' + $selectedDomain)
Say ('注意：以后运行应用时，已有登录会话也可能访问这个域名。请自行确认域名可信。')
$confirm = Read-Host '确认写入设置请输入 YES（其他输入取消）'
if ($confirm -cne 'YES') { Say '已取消，设置未更改。'; exit 0 }

$root = Join-Path $env:APPDATA 'ZLibraryDownloader'
$configFolder = Join-Path $root 'config'
$settingsPath = Join-Path $configFolder 'settings.json'
if (-not (Test-Path -LiteralPath $settingsPath -PathType Leaf)) {
    Fail ('找不到原设置文件：' + $settingsPath + '。为避免重置其他配置，已停止写入。')
}
try {
    $raw = [System.IO.File]::ReadAllText($settingsPath, [System.Text.Encoding]::UTF8)
    $settings = $raw | ConvertFrom-Json
    if ($null -eq $settings -or $settings -isnot [pscustomobject]) { Fail '设置文件不是有效 JSON 对象。' }
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    $backupPath = $settingsPath + '.backup-' + $stamp
    Copy-Item -LiteralPath $settingsPath -Destination $backupPath -ErrorAction Stop
    foreach ($entry in @(@('domain',$selectedDomain), @('proxy',$proxyUrl))) {
        $key = [string]$entry[0]
        $value = [string]$entry[1]
        if ($settings.PSObject.Properties.Name -contains $key) { $settings.$key = $value }
        else { $settings | Add-Member -NotePropertyName $key -NotePropertyValue $value }
    }
    # Old proxy secret must not override the new local proxy.
    if ($settings.PSObject.Properties.Name -contains 'proxy_protected') {
        $settings.PSObject.Properties.Remove('proxy_protected')
    }
    $newJson = $settings | ConvertTo-Json -Depth 60
    $tempPath = $settingsPath + '.repair-tmp'
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($tempPath, $newJson, $utf8NoBom)
    Move-Item -LiteralPath $tempPath -Destination $settingsPath -Force
    Say ''
    Write-Host '修复已写入设置文件。' -ForegroundColor Green
    Say ('代理：' + $proxyUrl)
    Say ('域名：' + $selectedDomain)
    Say ('原设置已备份：' + $backupPath)
    Say '现在可以重新启动原来的 ZLibraryDownloader.exe 测试搜索。'
} catch {
    Fail ('写入失败：' + $_.Exception.Message)
}
