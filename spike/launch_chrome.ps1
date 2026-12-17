# Day-one spike: start a normal, visible Chrome with its own Windrush profile and a
# debugging port bound to this machine only. No --enable-automation, no masking flags.
param(
    [int]$Port = 9222,
    [string]$Profile = (Join-Path $PSScriptRoot '..\.spike\chrome-profile')
)
$chrome = 'C:\Program Files\Google\Chrome\Application\chrome.exe'
$Profile = [System.IO.Path]::GetFullPath($Profile)
New-Item -ItemType Directory -Force $Profile | Out-Null
$args = @(
    "--user-data-dir=$Profile",
    "--remote-debugging-port=$Port",
    '--no-first-run',
    '--no-default-browser-check',
    'about:blank'
)
$p = Start-Process -FilePath $chrome -ArgumentList $args -PassThru
"Started Chrome pid $($p.Id) with profile $Profile on 127.0.0.1:$Port"
