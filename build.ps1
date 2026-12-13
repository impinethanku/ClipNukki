param(
    [string]$Python = 'python',
    [string]$OutputDirectory = (Join-Path $PSScriptRoot 'dist')
)

$ErrorActionPreference = 'Stop'
$source = Join-Path $PSScriptRoot 'clipnukki.py'
$icon = Join-Path $PSScriptRoot 'clipnukki.ico'
$output = [IO.Path]::GetFullPath($OutputDirectory)
$scratch = Join-Path ([IO.Path]::GetTempPath()) ("clipnukki-build-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $scratch | Out-Null

New-Item -ItemType Directory -Force -Path $output | Out-Null
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'LICENSE') -Destination $output

# 묶이는 구성 요소의 라이선스 원문: exe 안에 넣고, 배포할 때 옆에 함께 올린다
$notices = Join-Path $output 'THIRD-PARTY-NOTICES.txt'
& $Python (Join-Path $PSScriptRoot 'third_party_notices.py') $notices
if ($LASTEXITCODE -ne 0) {
    throw "Collecting license notices failed with exit code $LASTEXITCODE."
}

& $Python -m PyInstaller --noconfirm --onefile --windowed --name ClipNukki `
    --icon $icon --add-data "$icon;." --add-data "$notices;." --add-data "$(Join-Path $PSScriptRoot 'LICENSE');." --exclude-module tkinter `
    --specpath $scratch --workpath (Join-Path $scratch 'work') --distpath $output $source
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed with exit code $LASTEXITCODE."
}
Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $output 'ClipNukki.exe')
