param(
    [ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9./:_-]*$')]
    [string]$Image = "moviemuse-unraid:latest",
    [string]$ArchivePath = "",
    [switch]$RequireClean
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$projectRoot = Resolve-Path (Join-Path $scriptDir "..\..")
$dockerfile = Join-Path $scriptDir "Dockerfile"
$tarPath = if ($ArchivePath) { $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($ArchivePath) } else { Join-Path $scriptDir "moviemuse-unraid.tar" }
if ([IO.Path]::GetExtension($tarPath) -ine ".tar") { throw "Please specify a .tar file." }
if (Test-Path -LiteralPath $tarPath -PathType Container) { throw "Archive path is a directory." }
if ($RequireClean -and (Test-Path -LiteralPath $tarPath)) { throw "Choose a new release archive path." }
$buildOptions = @("--platform", "linux/amd64", "--tag", $Image, "--file", $dockerfile)
if ($RequireClean) {
    $revision = git -C $projectRoot rev-parse --verify HEAD
    if ($LASTEXITCODE -ne 0 -or $revision -notmatch '^[0-9a-f]{40}$') { throw "Cannot identify release commit." }
    $changes = @(git -C $projectRoot status --porcelain)
    if ($LASTEXITCODE -ne 0 -or $changes.Count) { throw "Release builds require a clean working tree." }
    $buildOptions += @("--build-arg", "MOVIEMUSE_REVISION=$revision",
                       "--label", "org.opencontainers.image.revision=$revision",
                       "--label", "org.opencontainers.image.source=https://github.com/jeron-lgy/Moviemuse")
}

$docker = "docker"
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
  $dockerPath = "C:\Program Files\Docker\Docker\resources\bin\docker.exe"
  if (-not (Test-Path $dockerPath)) {
    throw "Docker CLI was not found. Start Docker Desktop or install Docker Desktop first."
  }
  $docker = $dockerPath
}

Write-Host "Checking Docker Engine..."
& $docker info --format '{{.ServerVersion}}'
if ($LASTEXITCODE -ne 0) { throw "Docker Engine is unavailable." }

Write-Host "Building $Image..."
& $docker build @buildOptions $projectRoot
if ($LASTEXITCODE -ne 0) { throw "Image build failed. No image was exported." }
if ($RequireClean) {
    $endRevision = git -C $projectRoot rev-parse --verify HEAD
    if ($LASTEXITCODE -ne 0 -or $endRevision -ne $revision) { throw "Release commit changed during build." }
    $changes = @(git -C $projectRoot status --porcelain)
    if ($LASTEXITCODE -ne 0 -or $changes.Count) { throw "Release sources changed during build." }
}

# Publish only a complete export. A failed save must not truncate an existing backup.
$parent = Split-Path -Parent $tarPath
New-Item -ItemType Directory -Force -Path $parent | Out-Null
$partial = Join-Path $parent (".tmp-image-" + [guid]::NewGuid().ToString("N") + ".tar")
try {
    Write-Host "Saving $Image to $tarPath..."
    & $docker save --output $partial $Image
    if ($LASTEXITCODE -ne 0 -or (Get-Item -LiteralPath $partial).Length -eq 0) {
        throw "Image export failed."
    }
    if (-not $RequireClean -and (Test-Path -LiteralPath $tarPath)) {
        # PowerShell converts $null to an empty path for a .NET string argument.
        [IO.File]::Replace($partial, $tarPath, [System.Management.Automation.Language.NullString]::Value)
    } else {
        [IO.File]::Move($partial, $tarPath)
    }
} finally {
    if (Test-Path -LiteralPath $partial) { Remove-Item -LiteralPath $partial -Force }
}
Get-FileHash -Algorithm SHA256 -LiteralPath $tarPath
