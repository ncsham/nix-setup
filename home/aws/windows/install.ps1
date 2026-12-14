# awsx for Windows: one AWS CLI profile per account behind Okta SAML tiles (awslogin / awsp / awsx).
# Install or update, in PowerShell:
#   irm https://raw.githubusercontent.com/ncsham/nix-setup/main/home/aws/windows/install.ps1 | iex
# Installs into ~\.awsx, adds awsx/awsp/awslogin/awswho to your PowerShell profiles, writes
# ~\.aws\awsx\config and stores your Okta password in Windows Credential Manager.
# $env:AWSX_SOURCE overrides where awsx.py and awsx_okta.py come from (URL or folder).
# Runs inside a script block (no `exit`) because `iex` executes it in the caller's session.

& {
    $ErrorActionPreference = 'Stop'
    $ProgressPreference = 'SilentlyContinue'
    $source = 'https://raw.githubusercontent.com/ncsham/nix-setup/main/home/aws'
    if ($env:AWSX_SOURCE) { $source = $env:AWSX_SOURCE.TrimEnd('/', '\') }
    $onWindows = $env:OS -eq 'Windows_NT'
    $installDir = Join-Path $HOME '.awsx'
    $binDir = Join-Path $installDir 'bin'
    $awsxScript = Join-Path $installDir 'awsx.py'
    $configFile = Join-Path (Join-Path (Join-Path $HOME '.aws') 'awsx') 'config'
    $utf8 = New-Object System.Text.UTF8Encoding $false
    $utf8Bom = New-Object System.Text.UTF8Encoding $true
    $blockStart = '# >>> awsx >>>'
    $blockEnd = '# <<< awsx <<<'

    function Write-Step([string]$Message) { Write-Host "==> $Message" -ForegroundColor Cyan }
    function Write-Note([string]$Message) { Write-Host "    $Message" -ForegroundColor Yellow }

    function Read-YesNo([string]$Prompt, [bool]$Default) {
        $answer = "$(Read-Host $Prompt)".Trim()
        if (-not $answer) { return $Default }
        return $answer -match '^[yY]'
    }

    # Full path of a Python 3.11+ python.exe, skipping the Microsoft Store "install Python" stub.
    function Find-Python {
        $ErrorActionPreference = 'Continue'
        $storePython = $onWindows -and (Test-Path (Join-Path $env:LOCALAPPDATA 'Microsoft\WindowsApps\PythonSoftwareFoundation.Python.*'))
        foreach ($candidate in @(@('py', '-3'), @('python'), @('python3'))) {
            $command = Get-Command $candidate[0] -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
            if (-not $command) { continue }
            if ($command.Source -like '*\Microsoft\WindowsApps\*' -and -not $storePython) { continue }
            $arguments = @($candidate | Select-Object -Skip 1) + @('-c', 'import sys; print(sys.version_info >= (3, 11)); print(sys.executable)')
            $output = @(& $command.Source @arguments 2>$null)
            if ($LASTEXITCODE -eq 0 -and $output.Count -ge 2 -and $output[0] -eq 'True' -and $output[1]) { return $output[1] }
        }
        return $null
    }

    function Get-AwsxFile([string]$Name) {
        $destination = Join-Path $installDir $Name
        $temporary = "$destination.download"
        if ($source -match '^https?://') {
            Invoke-WebRequest -UseBasicParsing -Uri "$source/$Name" -OutFile $temporary
        } else {
            Copy-Item -LiteralPath (Join-Path $source $Name) -Destination $temporary -Force
        }
        Move-Item -LiteralPath $temporary -Destination $destination -Force
        if ($onWindows) { Unblock-File -LiteralPath $destination }
    }

    function Write-TextFile([string]$Path, [string]$Text, [System.Text.Encoding]$Encoding) {
        $directory = Split-Path -Parent $Path
        if (-not (Test-Path -LiteralPath $directory)) { New-Item -ItemType Directory -Force -Path $directory | Out-Null }
        [System.IO.File]::WriteAllText($Path, $Text, $Encoding)
    }

    # Replace (or add) the awsx block in a profile, keeping the file's encoding.
    function Set-ProfileBlock([string]$Path) {
        $text = ''
        $encoding = $utf8Bom
        if (Test-Path -LiteralPath $Path) {
            $reader = New-Object System.IO.StreamReader -ArgumentList $Path, $utf8, $true
            try { $text = $reader.ReadToEnd(); $encoding = $reader.CurrentEncoding } finally { $reader.Close() }
        }
        $pattern = '(?s)' + [regex]::Escape($blockStart) + '.*?' + [regex]::Escape($blockEnd) + '\r?\n?'
        $text = [regex]::Replace($text, $pattern, '')
        if ($text -and -not $text.EndsWith("`n")) { $text += "`r`n" }
        $text += $blockStart + "`r`n" + 'if (Test-Path "$HOME\.awsx\awsx.ps1") { . "$HOME\.awsx\awsx.ps1" }' + "`r`n" + $blockEnd + "`r`n"
        Write-TextFile $Path $text $encoding
    }

    function Read-Config {
        $user = ''
        while (-not $user) { $user = "$(Read-Host 'Okta username (your work email)')".Trim() }
        Write-Host 'Okta AWS tiles: give each tile a short name (shown in awsx ls) and paste its link,'
        Write-Host 'like https://<okta domain>/home/amazon_aws/<app id>/<number>. Leave the name empty when done.'
        $tiles = [ordered]@{}
        while ($true) {
            $name = "$(Read-Host '  tile name')".Trim()
            if (-not $name) {
                if ($tiles.Count) { break }
                Write-Note 'at least one tile is needed'
                continue
            }
            if ($name -notmatch '^[A-Za-z0-9._-]+$') { Write-Note 'use letters, digits, dot, dash or underscore'; continue }
            $url = "$(Read-Host "  link for $name")".Trim()
            if ($url -notmatch '^https://\S+$') { Write-Note 'the link must start with https://'; continue }
            $tiles[$name] = $url
        }
        $lines = @('[okta]', "user = $user", '', '[tiles]')
        foreach ($name in $tiles.Keys) { $lines += "$name = $($tiles[$name])" }
        Write-TextFile $configFile (($lines -join "`n") + "`n") $utf8
    }

    function Test-StoredPassword([string]$Python) {
        $ErrorActionPreference = 'Continue'
        $code = 'import sys; sys.path.insert(0, sys.argv[1]); import awsx; user = awsx.load_config(sys.argv[2])[0]; sys.exit(0 if awsx.wincred_read(awsx.wincred_target(user)) else 1)'
        & $Python -c $code $installDir $configFile 2>$null | Out-Null
        return $LASTEXITCODE -eq 0
    }

    # Like setx: makes new windows see the user PATH change without signing out.
    function Publish-UserEnvironment {
        [Environment]::SetEnvironmentVariable('AWSX_INSTALL', '1', 'User')
        [Environment]::SetEnvironmentVariable('AWSX_INSTALL', $null, 'User')
    }

    function Add-UserPath([string]$Directory) {
        if (-not $onWindows) { return }
        $key = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey('Environment', $true)
        try {
            $current = [string]$key.GetValue('Path', '', 'DoNotExpandEnvironmentNames')
            if (($current -split ';') -notcontains $Directory) {
                $parts = @($current -split ';' | Where-Object { $_ }) + $Directory
                $key.SetValue('Path', ($parts -join ';'), [Microsoft.Win32.RegistryValueKind]::ExpandString)
                Publish-UserEnvironment
            }
        } finally { $key.Close() }
        if (($env:Path -split ';') -notcontains $Directory) { $env:Path = "$env:Path;$Directory" }
    }

    try {
        Write-Step 'Checking Python'
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
        $python = Find-Python
        if (-not $python) {
            throw ('Python 3.11 or newer was not found. Install it with:  winget install Python.Python.3.12' +
                   '  then open a new PowerShell window and run the install command again.')
        }
        Write-Note $python

        Write-Step "Downloading awsx into $installDir"
        New-Item -ItemType Directory -Force -Path $binDir | Out-Null
        Get-AwsxFile 'awsx.py'
        Get-AwsxFile 'awsx_okta.py'

        Write-Step 'Creating the awsx, awsp, awslogin and awswho commands'
        $pythonLiteral = $python.Replace("'", "''")
        $scriptLiteral = $awsxScript.Replace("'", "''")
        $functions = @'
# Generated by the awsx installer; re-run the installer to update. Loaded from your PowerShell profile.
function awsx { & '__PYTHON__' '__SCRIPT__' @args }

# awsp must be a function so it can set AWS_PROFILE in this window.
function awsp {
    param([Parameter(Position = 0)][string]$Name)
    $pickArgs = @('pick')
    if ($Name) { $pickArgs += $Name }
    $picked = @(awsx @pickArgs)
    if ($LASTEXITCODE -ne 0 -or $picked.Count -eq 0) { return }
    $chosen = "$($picked[-1])".Trim()
    if (-not $chosen) { return }
    $env:AWS_PROFILE = $chosen
    Set-Content -LiteralPath (Join-Path $HOME '.awsp') -Value $chosen
    "AWS_PROFILE=$chosen"
}

function awslogin { awsx login @args }

function awswho {
    param([Parameter(Position = 0)][string]$Name)
    if ($Name) { aws sts get-caller-identity --profile $Name } else { aws sts get-caller-identity }
}

Register-ArgumentCompleter -CommandName awsp, awswho -ParameterName Name -ScriptBlock {
    param($commandName, $parameterName, $wordToComplete)
    $index = Join-Path $HOME '.aws\awsx\accounts.tsv'
    if (Test-Path -LiteralPath $index) {
        Get-Content -LiteralPath $index | ForEach-Object { ($_ -split "`t")[0] } |
            Where-Object { $_ -like "$wordToComplete*" } | Sort-Object -Unique |
            ForEach-Object { New-Object System.Management.Automation.CompletionResult $_, $_, 'ParameterValue', $_ }
    }
}

# New windows start with the profile last chosen with awsp.
& {
    $saved = Join-Path $HOME '.awsp'
    if (Test-Path -LiteralPath $saved) {
        $name = Get-Content -LiteralPath $saved -TotalCount 1
        if ($name) { $env:AWS_PROFILE = "$name".Trim() }
    }
}
'@
        $functions = $functions.Replace('__PYTHON__', $pythonLiteral).Replace('__SCRIPT__', $scriptLiteral)
        Write-TextFile (Join-Path $installDir 'awsx.ps1') ($functions -replace "`r?`n", "`r`n") $utf8Bom

        # awsx.cmd works in any shell and when profile scripts are blocked; cmd.exe reads it in the OEM code page.
        try { $oem = [System.Text.Encoding]::GetEncoding([Globalization.CultureInfo]::CurrentCulture.TextInfo.OEMCodePage) } catch { $oem = [System.Text.Encoding]::ASCII }
        $cmd = "@echo off`r`n`"$python`" `"%~dp0..\awsx.py`" %*`r`nexit /b %ERRORLEVEL%`r`n"
        Write-TextFile (Join-Path $binDir 'awsx.cmd') $cmd $oem
        Add-UserPath $binDir

        Write-Step 'Adding awsx to your PowerShell profiles'
        $documents = [Environment]::GetFolderPath('MyDocuments')
        if (-not $documents) { $documents = Join-Path $HOME 'Documents' }
        foreach ($folder in 'WindowsPowerShell', 'PowerShell') {
            $path = Join-Path (Join-Path $documents $folder) 'profile.ps1'
            try {
                Set-ProfileBlock $path
                Write-Note $path
            } catch {
                Write-Note "could not update ${path}: $($_.Exception.Message)"
            }
        }

        Write-Step "Settings ($configFile)"
        if (Test-Path -LiteralPath $configFile) {
            Write-Host ''
            Get-Content -LiteralPath $configFile | ForEach-Object { Write-Host "    $_" }
            Write-Host ''
            if (-not (Read-YesNo 'Keep these settings? [Y/n]' $true)) { Read-Config }
        } else {
            Read-Config
        }

        $policy = "$(Get-ExecutionPolicy)"
        $policyBlocks = $onWindows -and ($policy -in 'Restricted', 'AllSigned', 'Undefined')
        if ($policyBlocks) {
            Write-Step 'PowerShell execution policy'
            Write-Note "The execution policy ($policy) stops your profile from loading, so awsp will be missing. Fix:"
            Write-Note '    Set-ExecutionPolicy -Scope CurrentUser RemoteSigned'
        }

        Write-Step 'Okta password (stored in Windows Credential Manager)'
        if ($onWindows -and (Test-StoredPassword $python) -and -not (Read-YesNo 'A password is already stored. Replace it? [y/N]' $false)) {
            Write-Note 'kept the stored password'
        } else {
            & $python $awsxScript password
            if ($LASTEXITCODE -ne 0) { Write-Note 'no password stored; run "awsx password" later' }
        }

        Write-Host ''
        Write-Host 'awsx is installed. Open a NEW PowerShell window, then run:' -ForegroundColor Green
        Write-Host '    awslogin     sign in (approve the Okta Verify push on your phone)'
        Write-Host '    awsp         pick an AWS profile for this window'
        if ($policyBlocks) { Write-Note 'First run:  Set-ExecutionPolicy -Scope CurrentUser RemoteSigned' }
        if (-not (Get-Command fzf -ErrorAction SilentlyContinue)) { Write-Note 'Optional, for a searchable picker:  winget install junegunn.fzf' }
        if (-not (Get-Command aws -ErrorAction SilentlyContinue)) { Write-Note 'AWS CLI not found:  winget install Amazon.AWSCLI' }
    } catch {
        Write-Host "awsx install failed: $($_.Exception.Message)" -ForegroundColor Red
    }
}
