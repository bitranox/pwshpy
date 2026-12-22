#Requires -Version 5.1
<#
.SYNOPSIS
    Packed with pwshpy: the Python script '@@PWSHPY_ENTRY_NAME@@' and its local modules, in one file.

.DESCRIPTION
    This file carries '@@PWSHPY_ENTRY_NAME@@' and every local module it imports as a base64 zip.
    Running it unpacks them into a per-user cache, installs `uv` if this machine has none,
    runs the script, and exits with the script's own exit code. Nothing needs to be
    installed first, not even Python. A file packed with a minimum uv version (-PwshPyInfo
    names it) runs `uv self update` on the uv it finds at every start, and installs a current
    one when that uv is still older than the minimum (elevated on Windows: see below).

    Look inside without running any of it:

        pwsh -File <this file> -PwshPyInfo

    Unpack the Python sources to read or edit them (uvx installs nothing permanently):

        uvx pwshpy unpack <this file> -o src

    Re-pack after editing, replacing this file:

        uvx pwshpy pack src/@@PWSHPY_ENTRY_NAME@@ -o <this file> --force

    Switches this wrapper understands. Every other argument is passed to the packed script
    exactly as you typed it, so a script taking -v or --path still works:

        -PwshPyHelp         show this help and exit
        -PwshPyInfo         show the payload manifest and exit
        -PwshPyClean        discard the cached extraction and unpack again
        -PwshPyNoInstallUv  fail with exit code 127 rather than installing uv; never runs
                            `uv self update`, so a uv older than the packed minimum fails
        -PwshPyElevate      relaunch elevated first (UAC on Windows, sudo on POSIX);
                            exit code 77 if the elevation is refused. A file packed
                            with `pwshpy pack --elevate` does this without the switch
                            (-PwshPyInfo shows "elevate : yes" then)
        -PwshPyUv PATH      run the uv at this absolute path instead of searching for one
        -PwshPyVerbose      name each PATH directory an elevated run leaves off uv's PATH,
                            with the reason, instead of only their number
        --                  end of these switches: every word after it goes to the script

    The switches are read anywhere on the line and in any case, up to the first `--`. A `--` that
    comes before every script argument is the wrapper's and is not passed on (call the file with
    `-- --` to hand the script a leading `--`); one after a script argument reaches the script, as
    `tool a -- b` always did. Forwarding words you did not write yourself (another user's command,
    a value from a file), put `--` in front of them, so none of them is read as a switch of this
    wrapper. From a PowerShell prompt or script quote it: `& .\tool.ps1 '--' @words`, because
    PowerShell drops a bare `--` before the script sees it (`pwsh -File` passes it on as typed).

    Run elevated (an administrator token, SYSTEM, or root), it only runs a uv that no other account
    can modify: neither the file nor the directory holding it may be owned by, or grant write access
    to, any account other than the running one, SYSTEM, Administrators, LOCAL SERVICE, NETWORK
    SERVICE or TrustedInstaller, and no directory above may let another account delete, rename or
    take it over (on POSIX: root must own all of them, and nobody else may write them; a directory
    above may be writable only with the sticky bit). Any other uv it finds is skipped with a line on
    stderr, and a -PwshPyUv path that fails the check is refused with exit code 127. As root on
    POSIX it runs its own helpers only from the fixed system directories. Elevated, the script runs
    only on a Python uv manages in a directory of its own (Windows: the machine folder below;
    POSIX: <home from the passwd database>/.local/share/uv/python; downloaded on first use unless
    UV_PYTHON_DOWNLOADS is never or manual), found with `uv python find --system`
    and handed to uv run as --python after the same check as uv itself, so no .venv anywhere is ever
    run; that directory, and every file and directory below it, passes the same check before uv
    searches it (uv runs every Python it finds there), or the run exits 127; uv starts in a
    directory only administrators can write (/ on POSIX, System32 on Windows), and the script itself
    still runs in your directory. uv's cache is in the machine folder too (Windows) or in the
    running account's own (<home from the passwd database>/.cache on POSIX), named on stderr, and
    it, every directory above it and every entry directly in it (uv's buckets) pass the same check
    as uv's directory, or the run exits 127 (nothing deeper is judged). Every uv call an elevated run makes reads no uv.toml (--no-config). UV_PYTHON, VIRTUAL_ENV,
    CONDA_PREFIX, UV_MANAGED_PYTHON, UV_NO_MANAGED_PYTHON, UV_PYTHON_INSTALL_DIR, UV_CONFIG_FILE,
    UV_PYTHON_INSTALL_MIRROR, UV_PYTHON_DOWNLOADS_JSON_URL, UV_ASTRAL_MIRROR_URL,
    UV_PYPY_INSTALL_MIRROR, UV_GRAALPY_INSTALL_MIRROR, UV_PYODIDE_INSTALL_MIRROR, PYTHONHOME,
    PYTHONPATH, PYTHONUSERBASE, UV_INDEX_URL, UV_DEFAULT_INDEX, UV_INDEX, UV_EXTRA_INDEX_URL,
    UV_FIND_LINKS, UV_INSECURE_HOST, UV_INSECURE_NO_ZIP_VALIDATION, UV_CACHE_DIR,
    UV_PYTHON_CACHE_DIR, UV_ENV_FILE, HTTPS_PROXY, HTTP_PROXY, ALL_PROXY (and their lower-case
    forms), SSL_CERT_FILE, SSL_CERT_DIR, SSL_CLIENT_CERT, UV_NATIVE_TLS, UV_SYSTEM_CERTS,
    UV_KEYRING_PROVIDER, UV_GIT_LFS, every variable whose name starts with GIT_ (git, which uv runs
    for a git source, reads them) or GCM_ (Git Credential Manager, the credential helper git runs, reads them;
    both on Windows in any case), SSH_ASKPASS and PASSWORD_STORE_DIR are ignored, each with a line on
    stderr; git reads no global config file (GIT_CONFIG_GLOBAL is /dev/null on POSIX and on Windows
    empty.gitconfig, an empty file in the machine folder, refused with exit 127 when another
    account could change it, so not the .gitconfig below the HOME, USERPROFILE or
    XDG_CONFIG_HOME it was given; git 2.32 or later, so for a script with a git source a git older
    than 2.32, which ignores that variable, is refused with exit code 127); the user site-packages is off
    (PYTHONNOUSERSITE=1) and uv run reads no .env file (--no-env-file). In a network that reaches
    the internet only through a proxy, an elevated run can download nothing: the managed Python and
    every package the script needs must already be in the directories named above.

    Windows: every elevated run on a machine keeps its files in one machine folder,
    <Program Files>\Common Files\pwshpy, which only SYSTEM and Administrators can change: the
    unpacked payload (pwshpy-pack), uv's cache (uv\cache), uv's managed Pythons (uv\python), the uv
    it installs when it finds none it trusts (uv\bin, with its install receipt beside it), temporary
    files (pwshpy-tmp, named to uv and git as TEMP; the script gets yours back) and empty.gitconfig.
    The payload, uv's cache and the temporary files only they can read, too (a directory of these
    another account can read is refused with exit 127); standard users can read the rest. With a
    packed minimum uv version, an elevated run never runs `uv self update`, which starts a PowerShell
    that loads the profile scripts and modules of the account's Documents folder. It reads the version
    uv's own installer script names (some 20 KB) at every start and, when that is later than the uv it
    has, runs that installer for uv\bin of the machine folder; a uv anywhere else is left as it is,
    and the newer one runs, with a line on stderr. When the check or the installation fails, a line
    says so and the uv it has runs, or the run exits 127 when that one is older than the packed
    minimum. The installer gets none of your variables that name a source, a proxy or a certificate:
    every one starting with UV_, INSTALLER_, AXOUPDATER_ or CARGO_DIST_ is left out for it with a line
    on stderr. It and this runner load only the modules Windows brought, but profile scripts of a
    PowerShell you started elevated yourself without -NoProfile have run before this file starts.
    The first elevated run creates the folder; the running account's profile is not used, since another
    account (an app's sandbox group, for example) may be allowed to change it. An administrator removes
    it to free the space; the next elevated run creates it again.

    Set PWSHPY_PACK_CACHE to choose where the payload unpacks (default: a per-user cache dir; elevated,
    the machine folder on Windows, the running account's own cache dir on POSIX). An
    elevated run unpacks and runs only from a cache directory that passes the same check as uv's
    managed-Python directory (itself, every directory above it and everything below it), or exits 127.

    The packed script finds the path of this file in PWSHPY_PACK_RUNNER: absolute, as it was started
    (the elevated child of -PwshPyElevate runs this same file and sets it again). The script's own
    sys.argv[0] is its copy in the cache, so a script that starts this file again, for
    example elevated, names this path.

    Home: https://github.com/bitranox/pwshpy
#>

# No param() block and no [CmdletBinding()] here, deliberately. An advanced script binds
# PowerShell's common parameters, so a packed script's own -v / -d / -ea would be captured
# by -Verbose / -Debug / -ErrorAction and never reach Python. Hand-parsing $args keeps
# every argument the caller typed.

$ErrorActionPreference = 'Stop'
# Every native call here is judged by its exit code, and several fail as a matter of course (the
# no-password probe, a script's own exit code). A caller's profile setting this to $true would turn each
# such exit into a terminating error under 'Stop'. Hosts without the feature ignore the variable.
$PSNativeCommandUseErrorActionPreference = $false
# Windows PowerShell 5.1 started below a pwsh 7 process (pwsh 7 -> any other program -> powershell.exe)
# inherits pwsh 7's PSModulePath, whose PowerShell 7 module directories come before its own: 5.1 finds
# pwsh 7's Microsoft.PowerShell.Security and Utility there first, cannot load them, and Get-Acl and
# Get-FileHash fail (the payload check read that as a hash mismatch, [310]). The runner uses only
# built-in modules, so under 5.1 its own process resolves them from 5.1's own module directory alone;
# the packed script gets the caller's value back (the end of the run preparation), and the caller's own
# process on every way out (the finally at the end of this file). pwsh 7 rewrites the
# variable itself at startup and is left alone, except elevated on Windows: it puts the account's
# Documents\PowerShell\Modules first, and a module there that another account can change would run elevated
# in place of a built-in one (measured: its Get-FileHash and Join-Path ran). .NET calls only: until the
# variable is set, a cmdlet (Join-Path, New-Object) may live in a module 5.1 cannot load or another
# account can change.
$PwshPyCallerModulePath = [Environment]::GetEnvironmentVariable('PSModulePath', 'Process')
$PwshPyOwnModulesOnly = $PSVersionTable.PSEdition -ne 'Core'
if (-not $PwshPyOwnModulesOnly -and $IsWindows) {
    $PwshPyOwnModulesOnly = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}
if ($PwshPyOwnModulesOnly) {
    [Environment]::SetEnvironmentVariable('PSModulePath', [IO.Path]::Combine($PSHOME, 'Modules'), 'Process')
}

$PwshPyEntry = @@PWSHPY_ENTRY@@
$PwshPyShim = '@@PWSHPY_SHIM@@'
$PwshPySha = '@@PWSHPY_PAYLOAD_SHA256@@'
$PwshPyArgvEnv = '@@PWSHPY_ARGV_ENV@@'
$PwshPyUvArgs = @(@@PWSHPY_UV_ARGS@@)
$PwshPyCwdEnv = '@@PWSHPY_CWD_ENV@@'
# An elevated run hands the shim the caller's whole PATH and the PATH uv was started on, so the script
# gets the first back behind the entries uv put in front of the second ([107]).
$PwshPyPathEnv = '@@PWSHPY_PATH_ENV@@'
$PwshPyUvPathEnv = '@@PWSHPY_UV_PATH_ENV@@'
# An elevated POSIX run names here the home variables it replaced for uv and git with the account's own,
# each caller value in <this>_<NAME>, so the shim gives the script the caller's back ([159]).
$PwshPyCallerEnv = '@@PWSHPY_CALLER_ENV@@'
# The variable the packed script finds this file's own path in (set by the run preparation).
$PwshPyRunnerEnv = '@@PWSHPY_RUNNER_ENV@@'
# Those names, the ones the shim gives back (CALLER_ENV_NAMES): the root run hands them over, and the
# POSIX -PwshPyElevate relaunch stub records the values sudo passed of them ([220]; its own copy of the
# list, held equal by a test).
$PwshPyCallerVariables = @('HOME', 'XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'XDG_DATA_HOME', 'XDG_STATE_HOME', 'NETRC', 'UV_CREDENTIALS_DIR', 'TMPDIR', 'TMP', 'TEMP')
# Per uv arg, the relative path an elevated run (which starts uv in another directory) puts the
# caller's directory in front of: '' for a value left as it is. Parallel to $PwshPyUvArgs.
$PwshPyUvArgsRelative = @(@@PWSHPY_UV_ARGS_RELATIVE@@)
# The packed script's requires-python ('' for none): the request an elevated run hands `uv python find`.
$PwshPyPythonRequest = @@PWSHPY_PYTHON_REQUEST@@
# The oldest uv this file runs the script with, X.Y.Z ('' for none; `pwshpy pack --min-uv`, by default the
# version of the uv that packed it). A uv that knows no download of the Python the script needs fails
# with "No download found for request", so the uv found is kept current at every start and replaced
# when still older (Resolve-PwshPyCurrentUv; elevated on Windows Resolve-PwshPyElevatedUv). With none recorded, uv's version is never asked.
$PwshPyMinUv = @@PWSHPY_MIN_UV@@
# $true when the packed script has a git source (pack-time detection, which errs towards $true): an
# elevated run then refuses a git older than 2.32 ([156]).
$PwshPyGitSource = @@PWSHPY_GIT_SOURCE@@
# $true when this file was packed with `pwshpy pack --elevate`: it then relaunches itself elevated first,
# as -PwshPyElevate asks, unless it already runs elevated or is that relaunch.
$PwshPyPackedElevate = @@PWSHPY_ELEVATE@@

$PwshPyFileHashes = @'
@@PWSHPY_FILE_HASHES@@
'@

$PwshPyPayload = @'
@@PWSHPY_PAYLOAD_B64@@
'@

# $IsWindows only exists in PowerShell 6+; on 5.1 the host is Windows by definition.
if ($null -eq $IsWindows) { $PwshPyOnWindows = $true } else { $PwshPyOnWindows = $IsWindows }

function Get-PwshPyCacheRoot {
    if ($env:PWSHPY_PACK_CACHE) { return $env:PWSHPY_PACK_CACHE }
    if ($PwshPyOnWindows -and $env:LOCALAPPDATA) { return (Join-Path $env:LOCALAPPDATA 'pwshpy-pack') }
    if ($env:XDG_CACHE_HOME) { return (Join-Path $env:XDG_CACHE_HOME 'pwshpy-pack') }
    return (Join-Path (Join-Path $HOME '.cache') 'pwshpy-pack')
}

function Get-PwshPyPayload {
    $bytes = [Convert]::FromBase64String(($PwshPyPayload -replace '\s', ''))
    # Verify the whole payload before it is ever written or extracted: a base64 blob damaged in
    # transit would otherwise reach ExtractToDirectory and fail with a cryptic zip error, or (if
    # it still unzips) be caught only by the slower per-file check afterwards.
    $sha256 = [Security.Cryptography.SHA256]::Create()
    try {
        # String comparison is case-insensitive, so the uppercase hex here matches the lowercase
        # digest the packer embedded.
        $actual = [BitConverter]::ToString($sha256.ComputeHash($bytes)).Replace('-', '')
    } finally {
        $sha256.Dispose()
    }
    if ($actual -ne $PwshPySha) {
        throw "the embedded payload is corrupt: sha256 $actual does not match the expected $PwshPySha"
    }
    return $bytes
}

function Invoke-PwshPyChmod {
    param([string[]] $Arguments)

    # POSIX root run: chmod from the fixed helper PATH, failing loudly (a mode left as the umask made
    # it would be refused by the trust check later, with a reason that hides this one). Callers put
    # '--' before the mode: BSD chmod (macOS) stops parsing options at the mode, so a '--' after it
    # is taken for a file name; GNU chmod permutes its arguments and would hide the mistake.
    & chmod @Arguments
    if ($LASTEXITCODE -ne 0) { throw "chmod $($Arguments -join ' ') exited $LASTEXITCODE" }
}

function Initialize-PwshPyDirectory {
    param([string] $Path, [bool] $Private = $false)

    # Creates the directory $Path and any missing parent. An elevated POSIX run decides the modes of
    # what it creates ([R6]): 0755 each, 0700 for $Path when $Private, whatever the caller's umask (002
    # on a host with per-user groups would make them group-writable, which the trust check then refuses,
    # on this run and every later one). Created with that mode where .NET can (7 and later), so no
    # moment exists in which another account could add an entry; otherwise set right after creation.
    if (-not $PwshPyRootPath) {
        New-Item -ItemType Directory -Force -Path $Path | Out-Null
        return
    }
    $missing = New-Object System.Collections.Generic.List[string]
    $probe = $Path
    while ($probe -and -not (Test-Path -LiteralPath $probe)) {
        $missing.Insert(0, $probe)
        $probe = Split-Path -Parent $probe
    }
    $modeType = 'System.IO.UnixFileMode' -as [type]
    foreach ($directory in $missing) {
        $octal = if ($Private -and $directory -eq $Path) { '700' } else { '755' }
        if ($modeType) {
            [void][IO.Directory]::CreateDirectory($directory, [Convert]::ToInt32($octal, 8) -as $modeType)
        } else {
            [void][IO.Directory]::CreateDirectory($directory)
        }
        Invoke-PwshPyChmod -Arguments @('--', $octal, $directory)
    }
}

function Expand-PwshPyPayload {
    param([string] $Destination)

    if (Test-Path -LiteralPath $Destination) { Remove-Item -LiteralPath $Destination -Recurse -Force }
    # Private while it is written: no other account can reach a file in it before its mode is set.
    Initialize-PwshPyDirectory -Path $Destination -Private $true

    $archive = Join-Path $Destination '.payload.zip'
    [IO.File]::WriteAllBytes($archive, (Get-PwshPyPayload))
    # System.IO.Compression.FileSystem is preloaded on PowerShell 7 but not on 5.1.
    try { $null = [System.IO.Compression.ZipFile] } catch { Add-Type -AssemblyName System.IO.Compression.FileSystem }
    [System.IO.Compression.ZipFile]::ExtractToDirectory($archive, $Destination)
    Remove-Item -LiteralPath $archive -Force
    if ($PwshPyRootPath) {
        # What the extraction created took the caller's umask ([R6]); no group or other write anywhere.
        Invoke-PwshPyChmod -Arguments @('-R', '--', 'go-w', $Destination)
        Invoke-PwshPyChmod -Arguments @('--', '755', $Destination)
    }
}

function Invoke-PwshPyUnpackLocked {
    param([string] $CacheDir)

    # Serialize extraction across processes with an exclusive lock file next to the cache dir, so
    # two cold-start runs of the same pack cannot stomp each other's extraction: without it, one
    # process's Remove-Item + re-extract can yank the directory another is already running from.
    # The warm path (a verified tree) never reaches here, so a normal run pays no lock cost.
    $parent = Split-Path -Parent $CacheDir
    Initialize-PwshPyDirectory -Path $parent
    # New-Item -Force does not complain when a FILE sits at that path, and opening the lock under
    # it then raises the same IOException as a held lock, so the loop below would wait out its
    # 60 s and blame another process. Say what is actually wrong instead.
    if (-not (Test-Path -LiteralPath $parent -PathType Container)) {
        throw "the cache root $parent is not a directory (check PWSHPY_PACK_CACHE)"
    }
    $lockPath = "$CacheDir.lock"
    for ($attempt = 0; $attempt -lt 600; $attempt++) {
        $lock = $null
        try {
            $lock = [IO.File]::Open($lockPath, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::Write, [IO.FileShare]::None)
        } catch [IO.IOException] {
            Start-Sleep -Milliseconds 100
            continue
        }
        try {
            # The lock file, too, took the caller's umask ([R6]).
            if ($PwshPyRootPath) { Invoke-PwshPyChmod -Arguments @('--', 'go-w', $lockPath) }
            # Double-checked: another process may have finished extracting while we waited.
            if (Test-PwshPyTree -Root $CacheDir) { return }
            Expand-PwshPyPayload -Destination $CacheDir
            if (-not (Test-PwshPyTree -Root $CacheDir)) {
                throw "the unpacked payload in $CacheDir does not match its recorded hashes"
            }
            return
        } finally {
            $lock.Close()
        }
    }
    throw "timed out after 60s waiting to unpack $CacheDir (another process holds $lockPath)"
}

function Test-PwshPyTree {
    param([string] $Root)

    # Re-verify on every run, not just after extraction: the cache is a user-writable
    # directory whose contents may later be executed elevated, so a tampered file has to
    # be caught before it runs, not merely when it is unpacked.
    #
    # The whole check is wrapped so ANY failure - a mismatch, a missing file, or a transient
    # IO error from reading a file another process is mid-extraction on (this runs before the
    # lock, so two cold starts DO overlap here) - resolves to "not verified" and re-extraction
    # under the lock, never a terminating Get-FileHash error that would kill the run under
    # $ErrorActionPreference = 'Stop'.
    try {
        foreach ($line in ($PwshPyFileHashes -split "`n")) {
            $entry = $line.Trim()
            if (-not $entry) { continue }
            $parts = $entry -split ' \*', 2
            if ($parts.Count -ne 2) { return $false }
            $target = Join-Path $Root $parts[1]
            if (-not (Test-Path -LiteralPath $target)) { return $false }
            # PowerShell string comparison is case-insensitive, so Get-FileHash's uppercase
            # digest compares equal to the lowercase hex the packer embedded.
            if ((Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash -ne $parts[0]) { return $false }
        }
    } catch {
        return $false
    }
    return $true
}

# The accounts whose write access to uv changes nothing, because an elevated run already acts with
# their rights: SYSTEM, LOCAL SERVICE, NETWORK SERVICE, BUILTIN\Administrators, TrustedInstaller,
# plus the running account itself (added in Get-PwshPyTrustedSid). By SID, never by name: the names
# are localised ('Administratoren' on a German Windows).
$PwshPyTrustedSids = @(
    'S-1-5-18',
    'S-1-5-19',
    'S-1-5-20',
    'S-1-5-32-544',
    'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'
)
# The rights that let their holder change what runs. On a file: rewrite it (WriteData, AppendData),
# delete it, or take it over (WriteDAC, WriteOwner); on a directory also add or remove an entry
# (AddFile = WriteData, AddSubdirectory = AppendData, DeleteSubdirectoriesAndFiles). GenericAll and
# GenericWrite are the unmapped forms an ACE may still carry. Read and execute rights are harmless.
$PwshPyFileWriteRights = 0x2 -bor 0x4 -bor 0x10000 -bor 0x40000 -bor 0x80000 -bor 0x10000000 -bor 0x40000000
$PwshPyDirectoryWriteRights = $PwshPyFileWriteRights -bor 0x40
# Above the directory holding uv, only the rights that let their holder rename an entry away and put
# another in its place: delete the directory itself or its children (Delete, DeleteSubdirectoriesAndFiles),
# or take it over (WriteDAC, WriteOwner, GenericAll). Adding entries is harmless there, which matters:
# C:\ grants Authenticated Users AppendData (create folders) on itself.
$PwshPyAncestorWriteRights = 0x40 -bor 0x10000 -bor 0x40000 -bor 0x80000 -bor 0x10000000
# POSIX: the accounts trusted to own what root runs, by uid: root alone.
$PwshPyTrustedUids = @('0')
# POSIX: the PATH a root run executes its own helpers (ls, id, the uv installer's curl and sh) from;
# the caller's PATH may hold a directory another account can write. System directories alone (user
# decision), identical to the .sh runner: not /usr/local, which local installs populate.
$PwshPyFixedPath = '/usr/bin:/bin:/usr/sbin:/sbin:/run/current-system/sw/bin:/run/current-system/profile/bin'
# POSIX: the id executables in those same directories, the only ones a root run ever asks.
$PwshPyFixedIds = @('/usr/bin/id', '/bin/id', '/usr/sbin/id', '/sbin/id', '/run/current-system/sw/bin/id', '/run/current-system/profile/bin/id')
# POSIX: the account `sudo -n <command>` runs the -PwshPyElevate relaunch as, whose home it starts root's
# pwsh with ([220]): root, unless sudoers sets runas_default otherwise, which is out of scope (the root
# rules here assume uid 0).
$PwshPySudoTargetUid = '0'
# POSIX: the shell sudo runs the relaunch stub with, by absolute path (no PATH lookup; Linux and macOS
# both have it).
$PwshPySudoShell = '/bin/sh'
# POSIX: the stub sudo runs before root's pwsh ([220], Get-PwshPySudoCommandPrefix), as
# `sh -c <stub> pwshpy-relaunch <home> <pwsh> <args...>`. Constant text: the home is $1, so no value is
# ever read as shell code. In sudo's environment it records each hand-over name in <hand-over>_<NAME>
# when sudo passed it and unsets that record when not (a preset one cannot survive), sets the
# <hand-over>_PRESET marker the root branch reads, drops PSModulePath (pwsh recomputes its default
# below the new HOME, so no module directory of the caller's stays in it), points HOME and the XDG
# directories pwsh reads at <home> (a home of / gives /.cache etc.), forgets its own variables and
# execs pwsh. POSIX sh only (dash, busybox ash, macOS sh). The names are $PwshPyCallerVariables'.
$PwshPySudoStub = '_pwshpy_home=$1; shift; for _pwshpy_name in HOME XDG_CONFIG_HOME XDG_CACHE_HOME XDG_DATA_HOME XDG_STATE_HOME NETRC UV_CREDENTIALS_DIR TMPDIR TMP TEMP; do if eval "[ -n \"\${$_pwshpy_name+set}\" ]"; then eval "@@PWSHPY_CALLER_ENV@@_$_pwshpy_name=\$$_pwshpy_name"; export "@@PWSHPY_CALLER_ENV@@_$_pwshpy_name"; else unset "@@PWSHPY_CALLER_ENV@@_$_pwshpy_name"; fi; done; @@PWSHPY_CALLER_ENV@@_PRESET=1; export @@PWSHPY_CALLER_ENV@@_PRESET; unset PSModulePath; case $_pwshpy_home in /) _pwshpy_base=;; *) _pwshpy_base=$_pwshpy_home;; esac; HOME=$_pwshpy_home; XDG_CACHE_HOME=$_pwshpy_base/.cache; XDG_CONFIG_HOME=$_pwshpy_base/.config; XDG_DATA_HOME=$_pwshpy_base/.local/share; export HOME XDG_CACHE_HOME XDG_CONFIG_HOME XDG_DATA_HOME; unset _pwshpy_home _pwshpy_base _pwshpy_name; exec "$@"'
# The variables through which a caller names the interpreter itself, past --python-preference
# only-managed (measured with uv 0.13: an explicit UV_PYTHON path and an active virtual or conda
# environment each run their own python), or that uv refuses beside that flag; then the ones that
# move where uv's managed Pythons live or come from (another install directory, config file, download
# mirror or download list; uv 0.13 also fetches CPython through UV_ASTRAL_MIRROR_URL and PyPy, GraalPy
# and Pyodide through their own mirror variables, measured), which would let the caller's environment
# supply the interpreter after all (user decision on [59]). An elevated run drops them all; identical
# to the .sh runner.
$PwshPyInterpreterVariables = @(
    'UV_PYTHON', 'VIRTUAL_ENV', 'CONDA_PREFIX', 'UV_MANAGED_PYTHON', 'UV_NO_MANAGED_PYTHON',
    'UV_PYTHON_INSTALL_DIR', 'UV_CONFIG_FILE', 'UV_PYTHON_INSTALL_MIRROR', 'UV_PYTHON_DOWNLOADS_JSON_URL',
    'UV_ASTRAL_MIRROR_URL', 'UV_PYPY_INSTALL_MIRROR', 'UV_GRAALPY_INSTALL_MIRROR', 'UV_PYODIDE_INSTALL_MIRROR'
)
# The variables the interpreter reads itself, whichever one runs: PYTHONHOME replaces its standard
# library, PYTHONPATH puts the caller's directories ahead of it and PYTHONUSERBASE names the user
# site-packages, so each would run code the caller chose with elevated rights. An elevated run drops
# them too, and turns the user site-packages off (PYTHONNOUSERSITE); identical to the .sh runner.
$PwshPyLibraryVariables = @('PYTHONHOME', 'PYTHONPATH', 'PYTHONUSERBASE')
# Where uv takes packages (an index, a find-links location, a host it skips TLS checks for), how it
# checks a wheel's archive (UV_INSECURE_NO_ZIP_VALIDATION turns that off), its caches and an env file
# from: each is the caller's to choose, and an env file can set PYTHONPATH again (uv run loads
# UV_ENV_FILE despite --no-config, measured with uv 0.13). An elevated run drops them and uses uv's
# defaults (user decision, X21); its uv run also passes --no-env-file, which no variable undoes.
# Identical to the .sh runner.
$PwshPyUvSourceVariables = @(
    'UV_INDEX_URL', 'UV_DEFAULT_INDEX', 'UV_INDEX', 'UV_EXTRA_INDEX_URL', 'UV_FIND_LINKS', 'UV_INSECURE_HOST',
    'UV_INSECURE_NO_ZIP_VALIDATION', 'UV_CACHE_DIR', 'UV_PYTHON_CACHE_DIR', 'UV_ENV_FILE'
)
# How uv connects: a proxy (uv 0.13 sends https through HTTPS_PROXY, http through HTTP_PROXY and both
# through ALL_PROXY, each also in lower case, measured; on Windows the two spellings are one variable),
# the certificate roots it trusts (SSL_CERT_FILE and SSL_CERT_DIR replace them, measured; UV_NATIVE_TLS
# and UV_SYSTEM_CERTS switch to the platform store), the client certificate it presents, and a keyring
# helper it runs for credentials (UV_KEYRING_PROVIDER=subprocess runs `keyring` from PATH), and
# UV_GIT_LFS, with which uv runs git-lfs for a git source, another tool the caller would have run
# elevated. Each lets the caller decide what the default index serves to an elevated run, or what runs
# elevated; NO_PROXY only exempts hosts from a proxy and changes nothing once these are gone. The
# packed script runs without them too. Identical to the .sh runner.
$PwshPyNetworkVariables = @(
    'HTTPS_PROXY', 'https_proxy', 'HTTP_PROXY', 'http_proxy', 'ALL_PROXY', 'all_proxy', 'SSL_CERT_FILE', 'SSL_CERT_DIR',
    'SSL_CLIENT_CERT', 'UV_NATIVE_TLS', 'UV_SYSTEM_CERTS', 'UV_KEYRING_PROVIDER', 'UV_GIT_LFS'
)
# Elevated on Windows: the caller's variables uv's installer still gets, those that say
# whose account and which machine this is. Every other one is left out (Get-PwshPyUvStepEnvironment), as a
# root run's `env -i` does on POSIX: a list of the ones to drop would miss the next one an installer reads.
$PwshPyUvStepDropped = @()
$PwshPyUvStepKept = @(
    'ALLUSERSPROFILE', 'APPDATA', 'CommonProgramFiles', 'CommonProgramFiles(x86)', 'CommonProgramW6432', 'COMPUTERNAME',
    'HOMEDRIVE', 'HOMEPATH', 'LOCALAPPDATA', 'LOGONSERVER', 'NUMBER_OF_PROCESSORS', 'OS', 'PROCESSOR_ARCHITECTURE',
    'PROCESSOR_ARCHITEW6432', 'PROCESSOR_IDENTIFIER', 'PROCESSOR_LEVEL', 'PROCESSOR_REVISION', 'ProgramData', 'ProgramFiles',
    'ProgramFiles(x86)', 'ProgramW6432', 'PUBLIC', 'SESSIONNAME', 'USERDOMAIN', 'USERDOMAIN_ROAMINGPROFILE', 'USERNAME', 'USERPROFILE'
)

function Get-PwshPyRunningUserSid {
    # The account this process runs as, from its token: USERNAME can be set by anyone, and under
    # SYSTEM it names the machine account rather than S-1-5-18.
    return [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
}

function Get-PwshPyTrustedSid {
    # The running account may write its own uv: whatever that uv could do elevated, this account
    # could already do by swapping it before elevating (the accepted residual risk, user decision on
    # [56]). Under SYSTEM it adds nothing, so a scheduled task keeps the strict rule; another user,
    # Users, Authenticated Users or Everyone holding write access still refuses the uv.
    return @($PwshPyTrustedSids) + @(Get-PwshPyRunningUserSid)
}

function Test-PwshPyAbsolutePath {
    param([string] $Path)

    # [IO.Path]::IsPathRooted calls 'C:uv.exe' and '\uv.exe' rooted, though both depend on the
    # current drive or directory; only a drive-qualified or UNC path names one file.
    if ($PwshPyOnWindows) { return ($Path -match '^[A-Za-z]:[\\/]' -or $Path -match '^[\\/]{2}[^\\/]') }
    return $Path.StartsWith('/')
}

function Get-PwshPyLinkTargetKind {
    param([string] $Target, [string] $LinkType)

    # What the link target $Target (as read off .Target, the \??\ prefix gone) names: 'absolute' (a
    # drive path or a UNC path, Test-PwshPyAbsolutePath), 'relative' (to the link's own directory) or
    # 'unplaceable'. POSIX: absolute or relative. Windows: relative only when plainly so - no leading \
    # or /, no ':', and not a device name .Target spells without its \??\ (Volume{GUID}\..., GLOBALROOT\...,
    # UNC\...). Anything else names a place relative to the current drive (\Users\...), or one the
    # object manager resolves (a volume GUID, a device), which no walk here can judge, so it is
    # refused rather than joined below the link as before ([R1], spellings measured with mklink on a
    # Windows 11 VM, identical under pwsh 7.6 and Windows PowerShell 5.1). A junction's target is always
    # absolute; a junction with any other is refused too.
    if (Test-PwshPyAbsolutePath -Path $Target) { return 'absolute' }
    if (-not $PwshPyOnWindows) { return 'relative' }
    if ($LinkType -eq 'Junction') { return 'unplaceable' }
    if ($Target.StartsWith('\') -or $Target.StartsWith('/') -or $Target.Contains(':')) { return 'unplaceable' }
    foreach ($device in @('Volume{', 'GLOBALROOT\', 'GLOBALROOT/', 'UNC\', 'UNC/')) {
        if ($Target.StartsWith($device, [StringComparison]::OrdinalIgnoreCase)) { return 'unplaceable' }
    }
    return 'relative'
}

function Get-PwshPyUnplaceableReason {
    param([string] $Link, [string] $Target)

    # The reason a link whose target Get-PwshPyLinkTargetKind calls unplaceable is refused for.
    return "the link $Link points to $Target, which names no drive or share path (an elevated run follows only a link whose target is a drive path, a UNC path or relative to the link)"
}

function Get-PwshPyNetworkDistrust {
    param([string] $Path)

    # Windows: why an elevated run must not trust $Path for where it lies, or ''. A UNC path
    # (\\server\share, \\?\UNC\ or \\.\UNC\, either separator) is judged by the ACL its server reports,
    # and whoever runs that server decides the content whatever the ACL claims ([146]). Of the device
    # namespace (\\?\, \\.\) only \\?\C:\..., the long spelling of a drive path, is left to the ACL
    # walk: any other name there (\\?\GLOBALROOT\Device\Mup\..., a volume GUID, a pipe) is resolved by
    # the object manager, can reach a network redirector, and is never where uv or a PATH directory
    # lives. A drive letter is judged by its drive type ([147]): one mapped to a share (net use, a
    # logon script) reads DRIVE_REMOTE, [IO.DriveInfo] 'Network', on pwsh 7.6 and Windows PowerShell
    # 5.1 alike (measured on a Windows 11 test VM), while its ACL is again whatever the server reports.
    if (-not $PwshPyOnWindows) { return '' }
    $spelled = $Path.Replace('/', '\')
    if ($spelled -match '^(\\\\\?\\)?([A-Za-z]):\\') { return (Get-PwshPyDriveDistrust -Letter $Matches[2]) }
    if (-not $spelled.StartsWith('\\')) { return '' }
    if ($spelled -match '^\\\\[?.]\\' -and $spelled -notmatch '^\\\\[?.]\\UNC(\\|$)') {
        return 'it is a device path, and an elevated run trusts only local drive paths'
    }
    return (Get-PwshPyNetworkReason)
}

function Get-PwshPyDriveDistrust {
    param([string] $Letter)

    # Windows: the network rule's reason when the drive $Letter is a network drive, else ''. A drive
    # whose type cannot be read is refused too: the check fails closed.
    try {
        $type = (New-Object IO.DriveInfo $Letter).DriveType
    } catch {
        return "the type of drive ${Letter}: cannot be read ($($_.Exception.Message))"
    }
    if ($type -eq [IO.DriveType]::Network) { return (Get-PwshPyNetworkReason) }
    return ''
}

function Get-PwshPyNetworkReason {
    # The reason Get-PwshPyNetworkDistrust gives for a network path, kept in one place because the
    # refusals below the account's data directory pick their remedy by it
    # (Test-PwshPyBareNetworkReason).
    return 'it is a network path, and an elevated run trusts only local paths'
}

function Test-PwshPyBareNetworkReason {
    param([string] $Why)

    # Whether the refusal $Why is the network rule's own reason and nothing else, which is what the walk
    # returns when the path itself (the redirected data directory) is on a share. A link met below a
    # local data directory is refused as "the link L points to T: <reason>" and is not matched: the
    # data directory is not redirected then, and removing the link (the usual remedy) works. Compared
    # ordinally with our own fixed text, never with a localised system message.
    return [string]::Equals($Why, (Get-PwshPyNetworkReason), [StringComparison]::Ordinal)
}

function Get-PwshPyNetworkRemedy {
    # What an elevated run says in place of a remedy when a path below its machine folder
    # (Get-PwshPyMachineHome) failed the network rule for being on a share itself, not through a link met
    # on the way: a Common Files folder on a share. Neither remedy the run names otherwise (take write
    # access off, remove the directory and run again) can work then: the next run meets the same share
    # ([146], when that folder was the profile's, which folder redirection puts on a share).
    return 'pwshpy''s machine folder (<Program Files>\Common Files\pwshpy) is on a network share; an elevated run cannot use it'
}

function Get-PwshPyAclDistrust {
    param([string] $Path, [int] $Rights, [object] $Security = $null, [string[]] $Trusted = $null)

    # Returns why another account could change $Path through any of $Rights, or '' when none can.
    # The owner counts as a writer whatever the ACL says, because an owner may always rewrite it.
    # $Security is the path's security descriptor and $Trusted the trusted SIDs when the caller already
    # has them (the tree walk, see Get-PwshPyWindowsTreeDistrust); otherwise both are asked for here.
    $trusted = if ($Trusted) { $Trusted } else { Get-PwshPyTrustedSid }
    $acl = $Security
    if ($null -eq $acl) {
        try {
            $acl = Get-Acl -LiteralPath $Path
        } catch {
            return "the ACL of $Path cannot be read ($($_.Exception.Message))"
        }
    }
    $sidType = [Security.Principal.SecurityIdentifier]
    $owner = $acl.GetOwner($sidType)
    $ownerSid = if ($owner) { $owner.Value } else { 'an unknown account' }
    if ($trusted -notcontains $ownerSid) { return "$Path is owned by $ownerSid, neither the running account nor an administrative one" }
    foreach ($rule in $acl.GetAccessRules($true, $true, $sidType)) {
        if ($rule.AccessControlType -ne [Security.AccessControl.AccessControlType]::Allow) { continue }
        # An inherit-only entry applies to children created later, not to this object.
        if ($rule.PropagationFlags -band [Security.AccessControl.PropagationFlags]::InheritOnly) { continue }
        $sid = $rule.IdentityReference.Value
        # CREATOR OWNER and OWNER RIGHTS stand for the owner, already judged above.
        if ($sid -eq 'S-1-3-0' -or $sid -eq 'S-1-3-4') { continue }
        if ($trusted -contains $sid) { continue }
        if (([int]$rule.FileSystemRights) -band $Rights) {
            return "$Path lets $sid change it ($($rule.FileSystemRights))"
        }
    }
    return ''
}

function Get-PwshPyListing {
    param([string] $Path)

    # POSIX: mode, uid and gid of $Path itself (a symlink is not followed) from ls -ldn, the one
    # listing every POSIX system has (stat's flags differ between GNU, BSD and busybox). A root run
    # resolves ls from its fixed PATH, so the listing cannot come from a planted ls.
    $ls = Get-Command ls -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $ls) { return $null }
    # Quoted, always: pwsh on POSIX globs an unquoted argument to a native command, a variable's
    # value included, so 'd?r' would list whichever d0r sorts first instead of d?r itself.
    try {
        $listing = & $ls.Source -ldn "$Path" 2>$null
    } catch {
        $listing = $null
    }
    if ($LASTEXITCODE -ne 0 -or -not $listing) { return $null }
    $fields = ([string](@($listing)[0])).Trim() -split '\s+'
    $acl = $false
    if ($fields[0].Length -gt 10 -and $fields[0][10] -eq [char]'+') { $acl = $true }
    if ($fields[0].Length -gt 10 -and $fields[0][10] -eq [char]'@') {
        # macOS puts '@' (extended attributes) where '+' would mark an ACL, hiding it, so ask for the
        # ACL itself: ls -e prints one line per entry below the file's own line.
        $acl = @(& $ls.Source -lde "$Path" 2>$null).Count -gt 1
    }
    return @{ Mode = $fields[0]; Uid = $fields[2]; Gid = $fields[3]; Acl = $acl }
}

function Get-PwshPyModeDistrust {
    param([string] $Path, [bool] $Ancestor)

    # POSIX: why $Path may not be on the way to what root runs, or ''. The file and the directory
    # holding it: root owns it, no ACL, no group or other write (busybox ls never shows '+', but on
    # Linux an ACL granting anyone write shows as group write through its mask). An ancestor: root
    # owns it and no ACL; group or other write only with the sticky bit (/tmp), which lets nobody
    # but an entry's owner rename or delete it.
    $entry = Get-PwshPyListing -Path $Path
    if (-not $entry) { return "$Path cannot be inspected" }
    $mode = $entry.Mode
    if ($entry.Acl) { return "$Path carries an ACL" }
    if ($Ancestor) {
        if ($PwshPyTrustedUids -notcontains $entry.Uid) { return "$Path is owned by uid $($entry.Uid), not root" }
        if ($mode[9] -eq [char]'t' -or $mode[9] -eq [char]'T') { return '' }
        if ($mode[8] -eq [char]'w') { return "$Path is writable by every account and not sticky" }
        if ($mode[5] -eq [char]'w') { return "$Path is writable by group $($entry.Gid) and not sticky" }
        return ''
    }
    if ($mode[8] -eq [char]'w') { return "$Path is writable by every account" }
    if ($mode[5] -eq [char]'w') { return "$Path is writable by group $($entry.Gid)" }
    if ($PwshPyTrustedUids -notcontains $entry.Uid) { return "$Path is owned by uid $($entry.Uid), not root" }
    return ''
}

function Get-PwshPyLeafDistrust {
    param([string] $Path, [bool] $Directory)

    if (-not $PwshPyOnWindows) { return (Get-PwshPyModeDistrust -Path $Path -Ancestor $false) }
    $rights = if ($Directory) { $PwshPyDirectoryWriteRights } else { $PwshPyFileWriteRights }
    return (Get-PwshPyAclDistrust -Path $Path -Rights $rights)
}

function Get-PwshPyAncestorDistrust {
    param([string] $Path)

    if (-not $PwshPyOnWindows) { return (Get-PwshPyModeDistrust -Path $Path -Ancestor $true) }
    return (Get-PwshPyAclDistrust -Path $Path -Rights $PwshPyAncestorWriteRights)
}

function Get-PwshPyLinkDistrust {
    param([string] $Path)

    # Who could repoint the link $Path. POSIX: its own mode means nothing, so only its owner (the
    # directory holding it is judged as an ancestor). Windows: the rights that delete or take over
    # the link object.
    if ($PwshPyOnWindows) { return (Get-PwshPyAclDistrust -Path $Path -Rights $PwshPyAncestorWriteRights) }
    $entry = Get-PwshPyListing -Path $Path
    if (-not $entry) { return "the symlink $Path cannot be inspected" }
    if ($PwshPyTrustedUids -notcontains $entry.Uid) { return "the symlink $Path is owned by uid $($entry.Uid), not root" }
    return ''
}

function Test-PwshPyExecutable {
    param([string] $Path)

    # POSIX: whether any execute bit is set on $Path (a symlink lists as executable; its target is
    # judged by the walk). From the same ls -ldn listing the trust rule reads.
    $entry = Get-PwshPyListing -Path $Path
    if (-not $entry -or $entry.Mode.Length -lt 10) { return $false }
    # Case-sensitive: an upper-case S or T marks the special bit WITHOUT execute.
    $mode = $entry.Mode
    return (([string]$mode[3] -cin @('x', 's')) -or ([string]$mode[6] -cin @('x', 's')) -or ([string]$mode[9] -cin @('x', 't')))
}

function ConvertFrom-PwshPyDriveLongPath {
    param([string] $Path)

    # Windows: $Path (backslashes) with the extended-length prefix of a drive path dropped, \\?\C:\x as
    # C:\x, the same file ([148]). Windows PowerShell 5.1 finds no drive in the long spelling, so its
    # Join-Path fails on every component and a trusted directory would be left off; pwsh 7 reads both.
    # Only the drive form: any other \\?\ or \\.\ name is refused by Get-PwshPyNetworkDistrust first.
    if ($Path -match '^\\\\\?\\[A-Za-z]:\\') { return $Path.Substring(4) }
    return $Path
}

function Split-PwshPyPath {
    param([string] $Path)

    # The components below the root, separators of either kind.
    return @(($Path.Substring([IO.Path]::GetPathRoot($Path).Length) -split '[\\/]') | Where-Object { $_ })
}

function Get-PwshPyUvDistrust {
    param([string] $Path, [bool] $Directory = $false)

    # Returns why an elevated run must not execute the uv at $Path, or '' when it may. Walks the
    # path one component at a time from its root, resolving each symlink or junction where it is
    # met, so every real directory the path passes through is judged, the ones holding a link
    # included: whoever can rename any of them, or repoint a link, decides what runs. Reported in
    # order: a link that fails (at once), the directory holding uv, the first ancestor that fails,
    # then the file. A directory link on the way (/bin -> usr/bin on a merged-/usr system) is
    # resolved like any other. -Directory judges the last component as a directory (on Windows the
    # rights that add or remove an entry count too), for a path that names one.
    if (-not (Test-PwshPyAbsolutePath -Path $Path)) { return "$Path is not an absolute path" }
    # Before any ACL is read: a share's ACL is whatever its server says. Every later root comes from
    # a link target, judged below.
    $network = Get-PwshPyNetworkDistrust -Path $Path
    if ($network) { return $network }
    if ($PwshPyOnWindows) { $Path = ConvertFrom-PwshPyDriveLongPath -Path $Path.Replace('/', '\') }
    $current = [IO.Path]::GetPathRoot($Path)
    $rest = New-Object System.Collections.Generic.List[string]
    $rest.AddRange([string[]](Split-PwshPyPath -Path $Path))
    $ancestor = Get-PwshPyAncestorDistrust -Path $current
    $next = $null
    $hops = 0
    while ($rest.Count -gt 0) {
        $component = $rest[0]
        $rest.RemoveAt(0)
        if ($component -eq '.') { continue }
        if ($component -eq '..') {
            $parent = [IO.Path]::GetDirectoryName($current)
            if ($parent) { $current = $parent }
            continue
        }
        $next = Join-Path $current $component
        $item = Get-Item -LiteralPath $next -Force -ErrorAction SilentlyContinue
        $linkType = if ($item) { [string]$item.LinkType } else { '' }
        if ($linkType -eq 'SymbolicLink' -or $linkType -eq 'Junction') {
            $hops++
            if ($hops -gt 40) { return "$Path passes more than 40 symlinks" }
            $why = Get-PwshPyLinkDistrust -Path $next
            if ($why) { return $why }
            # Target is a string on PowerShell 7 and a one-element array on 5.1; a junction's may
            # carry the NT prefix. A symlink to a share reads \\server\share on 7 but
            # UNC\server\share on 5.1 (measured), which would pass for a relative target there, so
            # 5.1 takes a target spelled UNC\... as the share it names; a relative link into a
            # directory named UNC is refused with it, which fails safe.
            $target = ([string](@($item.Target)[0])) -replace '^\\\?\?\\', ''
            if ($PSVersionTable.PSEdition -ne 'Core') { $target = $target -replace '^UNC\\', '\\' }
            if (-not $target) { return "the symlink $next cannot be read" }
            $kind = Get-PwshPyLinkTargetKind -Target $target -LinkType $linkType
            if ($kind -eq 'unplaceable') { return (Get-PwshPyUnplaceableReason -Link $next -Target $target) }
            if ($kind -eq 'absolute') {
                $network = Get-PwshPyNetworkDistrust -Path $target
                if ($network) { return "the link $next points to ${target}: $network" }
                if ($PwshPyOnWindows) { $target = ConvertFrom-PwshPyDriveLongPath -Path $target.Replace('/', '\') }
                $root = [IO.Path]::GetPathRoot($target)
                if ($root -ne [IO.Path]::GetPathRoot($current) -and -not $ancestor) { $ancestor = Get-PwshPyAncestorDistrust -Path $root }
                $current = $root
            }
            $rest.InsertRange(0, [string[]](Split-PwshPyPath -Path $target))
            continue
        }
        # The last component is the file itself; everything before it is a directory on the way.
        if ($rest.Count -eq 0) { break }
        $current = $next
        if (-not $ancestor) { $ancestor = Get-PwshPyAncestorDistrust -Path $current }
    }
    if (-not $next) { return "$Path names no file" }
    $why = Get-PwshPyLeafDistrust -Path $current -Directory $true
    if ($why) { return "its directory $why" }
    if ($ancestor) { return "its ancestor $ancestor" }
    return (Get-PwshPyLeafDistrust -Path $next -Directory $Directory)
}

function Write-PwshPyNotice {
    param([string] $Message)

    # A line that does not stop the run. An elevated child's console window is never seen, and the
    # run below rewrites the .err relay file with the script's own stderr, so the child keeps its
    # notices in a relay file of their own, which the parent replays first.
    if ($PwshPyRelay) {
        [IO.File]::AppendAllText("$PwshPyRelay.note", $Message + [Environment]::NewLine)
        return
    }
    [Console]::Error.WriteLine($Message)
}

# The lines Test-PwshPyUvAcceptable has printed.
$PwshPyNamedUv = New-Object 'System.Collections.Generic.HashSet[string]'

function Test-PwshPyUvAcceptable {
    param([string] $Candidate)

    # Only reached for an elevated run: a uv that fails the trust rule is named on stderr, so the
    # reason a different uv ran (or none) is visible.
    $why = Get-PwshPyUvDistrust -Path $Candidate
    if (-not $why) { return $true }
    # Once per uv and reason: the same uv is met again when PATH names its directory twice, when a fixed
    # install location is on PATH too, and in the search after an install.
    $line = "pwshpy: skipping uv at ${Candidate}: $why (an elevated run only runs a uv no other account can modify)"
    if ($PwshPyNamedUv.Add($line)) { Write-PwshPyNotice $line }
    return $false
}

function Get-PwshPyTrustedPath {
    param([string] $Path)

    # The directories of the PATH $Path an elevated run lets uv see, in order. Those left out get one
    # line together on stderr, or with -PwshPyVerbose a line each: an ordinary Windows PATH holds a dozen
    # of them, and a line each reads as a dozen errors to someone who only started a program. uv runs git for a git dependency (and a build backend may too) by searching PATH, so a
    # directory another account can write would decide what runs elevated ([107]); each is judged by the
    # same walk as a uv, with '.' appended so the walk judges the directory itself as the leaf. An
    # empty entry is dropped silently (a trailing separator is common on Windows); a relative one names
    # the working directory and is left out like any untrusted one.
    $kept = New-Object System.Collections.Generic.List[string]
    # A set, so a directory PATH names twice is named and counted once.
    $left = New-Object 'System.Collections.Generic.HashSet[string]'
    foreach ($directory in ($Path -split [IO.Path]::PathSeparator)) {
        if (-not $directory) { continue }
        try {
            $why = Get-PwshPyUvDistrust -Path ($directory + [IO.Path]::DirectorySeparatorChar + '.') -Directory $true
        } catch {
            # Windows PowerShell 5.1 refuses a path holding a character such as '"' outright.
            $why = "$directory cannot be judged ($($_.Exception.Message))"
        }
        if ($why) {
            # A directory that does not exist holds nothing uv could run, so it is left off without a
            # line (an uninstalled program's PATH entry is common). Asked only of a local absolute path
            # once the walk refused it: a share is refused before anything is read from it.
            if (-not (Test-PwshPyMissingDirectory -Path $directory) -and $left.Add($directory) -and $PwshPyVerbose) {
                Write-PwshPyNotice "pwshpy: leaving $directory off uv's PATH: $why (an elevated run lets uv run git and other tools only from directories no other account can modify)"
            }
            continue
        }
        $kept.Add($directory)
    }
    if ($left.Count -gt 0 -and -not $PwshPyVerbose) {
        $directories = if ($left.Count -eq 1) { 'directory' } else { 'directories' }
        Write-PwshPyNotice "pwshpy: note: $($left.Count) PATH $directories left off uv's PATH, because another account might be able to change what is in there. This is not an error, and the script still gets the whole PATH (-PwshPyVerbose shows the details)"
    }
    return ($kept -join [IO.Path]::PathSeparator)
}

function Test-PwshPyMissingDirectory {
    param([string] $Path)

    # Whether the PATH entry $Path is a local absolute path (a drive path on Windows, one starting with
    # / on POSIX) naming nothing that exists. A relative entry, a share and anything that cannot be
    # asked answer $false, so they keep their line.
    $local = if ($PwshPyOnWindows) { $Path -match '^[A-Za-z]:[\\/]' } else { $Path.StartsWith('/') }
    if (-not $local) { return $false }
    try {
        return -not ([IO.Directory]::Exists($Path) -or [IO.File]::Exists($Path))
    } catch {
        return $false
    }
}

function Get-PwshPyGitCandidate {
    param([string] $Path)

    # Every git file in the first directory on the PATH $Path that holds one, in the order uv tries
    # them, or none. Looked up by name and never run; Get-Command would also answer with an alias or
    # function of this session, and read '[', '*' and '?' in an entry as wildcards. POSIX: an
    # executable 'git', its mode read with the fixed-PATH ls. Windows: the names uv tries
    # (Get-PwshPyWindowsGitName). uv takes one of them, which one depends on what each file is (a bare
    # name only when it is a program), so an elevated run judges them all ([R2]).
    $names = if ($PwshPyOnWindows) { Get-PwshPyWindowsGitName } else { @('git') }
    foreach ($directory in ($Path -split [IO.Path]::PathSeparator)) {
        if (-not $directory) { continue }
        $found = New-Object System.Collections.Generic.List[string]
        foreach ($name in $names) {
            $candidate = $directory + [IO.Path]::DirectorySeparatorChar + $name
            try {
                if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) { continue }
            } catch {
                continue
            }
            if (-not $PwshPyOnWindows -and -not (Test-PwshPyExecutable -Path $candidate)) { continue }
            if ($PwshPyOnWindows) { $candidate = Get-PwshPyOnDiskSpelling -Path $candidate }
            # A PATHEXT entry written twice in different case names the same file once.
            $known = $false
            foreach ($seen in $found) {
                if ([string]::Equals($seen, $candidate, [StringComparison]::OrdinalIgnoreCase)) { $known = $true }
            }
            if (-not $known) { $found.Add($candidate) }
        }
        if ($found.Count -gt 0) { return $found.ToArray() }
    }
    return @()
}

function Get-PwshPyGitOn {
    param([string] $Path)

    # The first git file Get-PwshPyGitCandidate finds on the PATH $Path, or ''.
    $candidates = @(Get-PwshPyGitCandidate -Path $Path)
    if ($candidates.Count -gt 0) { return $candidates[0] }
    return ''
}

function Get-PwshPyOnDiskSpelling {
    param([string] $Path)

    # Windows: the existing file $Path with its name spelled as the directory holds it ('git.exe' for a
    # lookup of git.EXE, which PATHEXT spells upper-case), so a message names the file as a listing
    # shows it. A name with a wildcard character is no file name on Windows and never gets here.
    $directory = [IO.Path]::GetDirectoryName($Path)
    $name = [IO.Path]::GetFileName($Path)
    if ($name.IndexOfAny([char[]]'*?') -ge 0) { return $Path }
    try {
        foreach ($entry in [IO.Directory]::GetFiles($directory, $name)) {
            if ([string]::Equals([IO.Path]::GetFileName($entry), $name, [StringComparison]::OrdinalIgnoreCase)) {
                return (Join-Path $directory ([IO.Path]::GetFileName($entry)))
            }
        }
    } catch {
        return $Path
    }
    return $Path
}

function Get-PwshPyWindowsGitName {
    # The file names, in order, under which uv finds git in one PATH directory on Windows ([R2]; uv
    # finds it with the which crate, 8.0.0: PathsIter in src/finder.rs): the bare 'git' first, taken
    # only when it is a program (GetBinaryType), then 'git' with each PATHEXT entry appended as
    # written, in PATHEXT order (an entry without its dot names a file nobody has). With PATHEXT unset
    # or empty only the bare name. So a git.cmd ahead of git.exe in PATHEXT, or in an earlier
    # directory, is the git uv runs.
    $names = New-Object System.Collections.Generic.List[string]
    $names.Add('git')
    foreach ($extension in ([string]$env:PATHEXT).Split(';')) {
        if ($extension) { $names.Add('git' + $extension) }
    }
    return $names.ToArray()
}

function Get-PwshPyGitKindDistrust {
    param([string] $Git)

    # Why the git file $Git is not one an elevated run may ask for its version, or ''. Windows: only a
    # program or a batch file (.exe, .com, .cmd, .bat) is run for its version; anything else PATHEXT
    # makes uv find (a bare file, a .js or .vbs a script host would open) is refused, which fails closed
    # ([R2]): uv takes a bare file only when it is a program, which this does not tell apart. POSIX: any
    # executable file.
    if (-not $PwshPyOnWindows) { return '' }
    $extension = [IO.Path]::GetExtension($Git)
    foreach ($known in @('.exe', '.com', '.cmd', '.bat')) {
        if ([string]::Equals($extension, $known, [StringComparison]::OrdinalIgnoreCase)) { return '' }
    }
    return 'it is not a program an elevated run asks for its version (a .exe, .com, .cmd or .bat), and uv may run it for a git source: remove it, install git as a program, or run the script without elevation'
}

function Initialize-PwshPyPrivateTemp {
    # Elevated: the run's private temporary directory (<its cache home>/pwshpy-tmp), created and its
    # path returned, or the run stops with 127. POSIX: only root can enter it, judged like the pack
    # cache (Get-PwshPyCacheDistrust): before it is created (the nearest directory that exists), and
    # after. As the .sh's pwshpy_private_tmp. Windows: in the machine folder, only SYSTEM and
    # Administrators can enter it (Get-PwshPyAdminOnlyDistrust), so what is below it needs no judging:
    # another run's files come and go there.
    $temp = Join-Path (Get-PwshPyElevatedCacheHome) 'pwshpy-tmp'
    if ($PwshPyOnWindows) {
        $why = Get-PwshPyDirChainDistrust -Path $temp
        if ($why) {
            # The machine folder's first check in a run that names its pack cache, so a folder on a share is
            # met here, and is no less a share on the next run.
            $remedy = "take every other account's write access off the path named above"
            if (Test-PwshPyBareNetworkReason -Why $why) { $remedy = Get-PwshPyNetworkRemedy }
            Write-PwshPyFailure "pwshpy: refusing the temporary directory ${temp}: $why (an elevated run lets uv and git keep temporary files only in a directory no other account can modify): $remedy"
            exit 127
        }
        Assert-PwshPyAdminOnly -Path $temp -Name 'the temporary directory'
        return $temp
    }
    $why = Get-PwshPyCacheDistrust -Path $temp
    if (-not $why) {
        Initialize-PwshPyDirectory -Path $temp -Private $true
        Invoke-PwshPyChmod -Arguments @('--', '700', $temp)
        $why = Get-PwshPyCacheDistrust -Path $temp
    }
    if ($why) {
        Write-PwshPyFailure "pwshpy: refusing the temporary directory ${temp}: $why (an elevated run lets uv and git keep temporary files only in a directory no other account can modify): make the path named above root's alone (chown -R root, chmod -R go-w on it)"
        exit 127
    }
    return $temp
}

function Save-PwshPyCallerVariable {
    param([bool] $Preset)

    # Hands the caller's value of each of $PwshPyCallerVariables to the shim, which gives it back to the
    # script ([159]); one the caller had not set gets no hand-over, and the shim then unsets it. $Preset:
    # the relaunch recorded the values itself, so they are left as they are.
    foreach ($name in $PwshPyCallerVariables) {
        $handOver = "Env:${PwshPyCallerEnv}_$name"
        if ($Preset) {
            # Carried by the relaunch: left as it is.
        } elseif (Test-Path -LiteralPath "Env:$name") {
            Set-Item -LiteralPath $handOver -Value ([Environment]::GetEnvironmentVariable($name))
        } else {
            Remove-Item -LiteralPath $handOver -ErrorAction SilentlyContinue
        }
    }
    Set-Item -LiteralPath "Env:$PwshPyCallerEnv" -Value ($PwshPyCallerVariables -join ' ')
}

function Initialize-PwshPyStderrFile {
    # A new empty file for a native program's stderr, its path returned. [IO.Path]::GetTempFileName()
    # places it in TMPDIR, which an elevated POSIX run got from the caller (sudo -E, env_keep): in a
    # directory the caller can write, an entry the caller swaps in at that name (a link) would have root
    # truncate and write the file it names ([R5]). So an elevated POSIX run makes it in a directory only
    # root can enter, below the running account's own cache directory, and opens it CreateNew, which
    # refuses an entry already there. Elsewhere GetTempFileName: unelevated the directory is the caller's
    # own, and an elevated Windows run has set TEMP to its private one by now (Initialize-PwshPyPrivateTemp).
    if (-not $PwshPyRootPath) { return [IO.Path]::GetTempFileName() }
    $directory = Join-Path (Get-PwshPyElevatedCacheHome) 'pwshpy-tmp'
    Initialize-PwshPyDirectory -Path $directory -Private $true
    # An existing one too: whatever made it, from here only root can enter it.
    Invoke-PwshPyChmod -Arguments @('--', '700', $directory)
    $path = Join-Path $directory ([Guid]::NewGuid().ToString('N'))
    [IO.File]::Open($path, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None).Dispose()
    return $path
}

function Get-PwshPyGitVersionDistrust {
    param([string] $Git)

    # Why an elevated run of a script with a git source must not let uv run the git $Git, or '' when it
    # is 2.32 or later ([156], the .sh runner's pwshpy_require_git_config_global): git honours
    # GIT_CONFIG_GLOBAL from 2.32 on, and an older one reads the caller's global git configuration, whose
    # core.fsmonitor, core.sshCommand or credential.helper runs a command elevated. A version this cannot
    # read, or a git --version that fails, is refused too: the check fails closed. The first line only,
    # as the .sh: a git printing a warning before its "git version" line names no version here.
    # 'Continue' for the call: with 'Stop', Windows PowerShell 5.1 stops at the first line a native
    # program writes to a redirected stderr.
    $stderr = Initialize-PwshPyStderrFile
    $saved = $ErrorActionPreference
    $first = ''
    try {
        $ErrorActionPreference = 'Continue'
        $lines = @(. (ConvertTo-PwshPyNativeCall -FilePath $Git -ArgumentList @('--version') -StderrPath $stderr))
        if ($LASTEXITCODE -eq 0 -and $lines.Count -gt 0) { $first = [string]$lines[0] }
    } catch {
        $first = ''
    } finally {
        $ErrorActionPreference = $saved
        Remove-Item -LiteralPath $stderr -Force -ErrorAction SilentlyContinue
    }
    $why = 'elevated it would read the caller''s git configuration (a script with a git source needs git 2.32 or later elevated): upgrade git, or run the script without elevation'
    # Case-sensitive and ASCII digits only: a version spelled any other way is not one this can read.
    if (-not ($first -cmatch '^git version ([0-9]{1,6})\.([0-9]{1,6})')) {
        return "git --version names no version this runner can read, and a git older than 2.32 ignores GIT_CONFIG_GLOBAL, so $why"
    }
    $major = [int]$Matches[1]
    $minor = [int]$Matches[2]
    if ($major -gt 2 -or ($major -eq 2 -and $minor -ge 32)) { return '' }
    $version = ($first.Substring('git version '.Length) -split ' ', 2)[0]
    return "git $version ignores GIT_CONFIG_GLOBAL, so $why"
}

function Get-PwshPyUvHome {
    # POSIX: the home below which the installer puts uv and the uv search looks, no trailing slash ('' for
    # /): $HOME, or in a root run the running account's passwd home, the directory its cache directory is
    # in (Get-PwshPyElevatedCacheHome, as the [159] hand-over takes it), since sudo -E or env_keep hand the
    # caller's HOME over.
    if ($PwshPyRootPath) { return (Split-Path -Parent (Get-PwshPyElevatedCacheHome)).TrimEnd('/') }
    return ([string]$HOME).TrimEnd('/')
}

function Get-PwshPyMachineUvDirectory {
    # Windows: where an elevated run installs uv, <machine folder>\uv\bin beside uv's Pythons and cache.
    # Not the installer's default, <profile>\.local\bin: another account may be able to change that
    # folder too (an app's sandbox group was granted Modify on it, measured), and a uv installed there
    # would be refused at once and on every later run.
    return (Join-Path (Join-Path (Get-PwshPyElevatedDataHome) 'uv') 'bin')
}

function Get-PwshPyUvLocation {
    param([bool] $Elevated = $false)

    # The fixed places the installer puts uv, for a uv that is not on PATH. An unset variable
    # contributes nothing (Join-Path would fail on it). Elevated on Windows the machine folder's comes
    # last: a uv the account already has and that passes the trust rule stays the one that runs.
    $locations = @()
    if ($PwshPyOnWindows) {
        if ($env:USERPROFILE) { $locations += (Join-Path $env:USERPROFILE '.local\bin\uv.exe') }
        if ($env:LOCALAPPDATA) { $locations += (Join-Path $env:LOCALAPPDATA 'Programs\uv\uv.exe') }
        if ($env:USERPROFILE) { $locations += (Join-Path $env:USERPROFILE '.cargo\bin\uv.exe') }
        # The installer honours XDG_BIN_HOME on Windows too, and installs there when it is set.
        if ($env:XDG_BIN_HOME) { $locations += (Join-Path $env:XDG_BIN_HOME 'uv.exe') }
        if ($Elevated) { $locations += (Join-Path (Get-PwshPyMachineUvDirectory) 'uv.exe') }
        return $locations
    }
    $uvHome = Get-PwshPyUvHome
    $locations += "$uvHome/.local/bin/uv"
    $locations += "$uvHome/.cargo/bin/uv"
    $locations += '/usr/local/bin/uv'
    # As root neither variable below is asked: sudo -E or env_keep hand the caller's over, and the
    # installer runs without them (Install-PwshPyUv).
    if ($PwshPyRootPath) { return $locations }
    # The installer honours XDG_BIN_HOME / CARGO_HOME, so a machine that sets either installs
    # uv there rather than under ~/.local/bin - check them too before giving up.
    if ($env:XDG_BIN_HOME) { $locations += (Join-Path $env:XDG_BIN_HOME 'uv') }
    if ($env:CARGO_HOME) { $locations += (Join-Path $env:CARGO_HOME 'bin/uv') }
    return $locations
}

function Get-PwshPyUvPath {
    param([bool] $Elevated, [string] $Minimum = '')

    # Not elevated: the first uv on PATH, then the fixed install locations. Elevated: EVERY uv on
    # PATH in order, then the fixed locations, the first that passes the trust rule - a planted uv
    # early on PATH must not hide a trusted one later on it. With a $Minimum (X.Y.Z), after a fresh
    # install, the first such uv that is that version or later (Test-PwshPyUvChoice).
    if ($Elevated -and -not $PwshPyOnWindows) {
        # A root run executes its helpers from the fixed PATH, so the caller's PATH is walked by
        # hand: every directory it names is a candidate, judged like any other.
        foreach ($directory in ($PwshPyCallerPath -split [IO.Path]::PathSeparator)) {
            # An empty entry means the working directory; spelled 'uv' it is refused as relative.
            $candidate = if ($directory) { Join-Path $directory 'uv' } else { 'uv' }
            # Exact lookups only: Get-Command would read '[', '*' and '?' in a PATH entry as wildcards.
            if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) { continue }
            if (-not (Test-PwshPyExecutable -Path $candidate)) { continue }
            if (Test-PwshPyUvChoice -Candidate $candidate -Elevated $Elevated -Minimum $Minimum) { return $candidate }
        }
        $found = @()
    } else {
        $found = @(Get-Command uv -CommandType Application -ErrorAction SilentlyContinue)
    }
    foreach ($hit in $found) {
        if (Test-PwshPyUvChoice -Candidate $hit.Source -Elevated $Elevated -Minimum $Minimum) { return $hit.Source }
    }
    foreach ($candidate in (Get-PwshPyUvLocation -Elevated $Elevated)) {
        if (-not (Test-Path -LiteralPath $candidate)) { continue }
        if (Test-PwshPyUvChoice -Candidate $candidate -Elevated $Elevated -Minimum $Minimum) { return $candidate }
    }
    return $null
}

function Test-PwshPyUvChoice {
    param([string] $Candidate, [bool] $Elevated, [string] $Minimum)

    # Whether Get-PwshPyUvPath takes the uv at $Candidate: elevated only one that passes the trust rule
    # (judged before it is ever run), and with a $Minimum only one whose version is that or later.
    if ($Elevated -and -not (Test-PwshPyUvAcceptable -Candidate $Candidate)) { return $false }
    if (-not $Minimum) { return $true }
    return (Test-PwshPyVersionAtLeast -Version (Get-PwshPyUvVersion -Uv $Candidate) -Minimum $Minimum)
}

function Get-PwshPyUvVersion {
    param([string] $Uv)

    # The X.Y.Z the first line of `$Uv --version` starts with ("uv 0.13.15 (abc123 2026-12-10)",
    # "uv 0.13.15+3", "uv 0.14.0-rc.1": only the three numbers count, as pack records them), or '' when
    # the call fails or names none. Its stderr is discarded rather than kept in a file: a file would need
    # a writable TMPDIR, which every run without elevation would then depend on. Under 'Continue': with
    # 'Stop', Windows PowerShell 5.1 stops at the first line a native program writes to a redirected
    # stderr.
    $call = [scriptblock]::Create((ConvertTo-PwshPyNativeCall -FilePath $Uv -ArgumentList @('--version')).ToString() + ' 2>$null')
    $saved = $ErrorActionPreference
    $first = ''
    try {
        $ErrorActionPreference = 'Continue'
        $lines = @(. $call)
        if ($LASTEXITCODE -eq 0 -and $lines.Count -gt 0) { $first = ([string]$lines[0]).Trim() }
    } catch {
        $first = ''
    } finally {
        $ErrorActionPreference = $saved
    }
    if (-not ($first -cmatch '^uv ([0-9]{1,9})\.([0-9]{1,9})\.([0-9]{1,9})(?![0-9])')) { return '' }
    return ('{0}.{1}.{2}' -f [long]$Matches[1], [long]$Matches[2], [long]$Matches[3])
}

function Test-PwshPyVersionAtLeast {
    param([string] $Version, [string] $Minimum)

    # Whether the X.Y.Z $Version is the X.Y.Z $Minimum or later, number by number (each at most nine
    # digits: pack and Get-PwshPyUvVersion write no other), so 0.13.15 is later than 0.9.30. '' never is.
    if (-not $Version) { return $false }
    $have = $Version.Split('.')
    $need = $Minimum.Split('.')
    for ($index = 0; $index -lt 3; $index++) {
        if ([long]$have[$index] -gt [long]$need[$index]) { return $true }
        if ([long]$have[$index] -lt [long]$need[$index]) { return $false }
    }
    return $true
}

function Get-PwshPyUvStepEnvironment {
    # Elevated on Windows: what uv's installer gets for each variable this process has ($null: left out), so
    # that none of the caller's decides where uv comes from or how it is fetched. It reads UV_DOWNLOAD_URL,
    # INSTALLER_DOWNLOAD_URL and UV_INSTALLER_GITHUB_BASE_URL, among others. The variables that name such a
    # source go into $PwshPyUvStepDropped by their prefix, and are named when the installer is started
    # (Invoke-PwshPyUvInstaller): a start that only reads its version runs nothing they could steer.
    $during = @{}
    $script:PwshPyUvStepDropped = @()
    foreach ($variable in @(Get-ChildItem -LiteralPath 'Env:')) {
        $name = $variable.Name
        if ($PwshPyUvStepKept -contains $name) { continue }
        $during[$name] = $null
        if ($name -match '^(UV|INSTALLER|AXOUPDATER|CARGO_DIST)_') { $script:PwshPyUvStepDropped += $name }
    }
    # Windows' own, named outright: the caller could have set these as well.
    $system = [Environment]::SystemDirectory
    $windows = [IO.Path]::GetDirectoryName($system)
    $during['SystemRoot'] = $windows
    $during['windir'] = $windows
    $during['SystemDrive'] = [IO.Path]::GetPathRoot($windows).TrimEnd('\')
    $during['ComSpec'] = Join-Path $system 'cmd.exe'
    $during['PATHEXT'] = '.COM;.EXE;.BAT;.CMD'
    # PATH is Windows' own directories: a program the installer names without its path, planted in a
    # caller's PATH directory, would run elevated.
    $during['PATH'] = @($system, (Join-Path $system 'WindowsPowerShell\v1.0'), $windows) -join ';'
    # The modules of the runner's own process, which downloads the installer with one of them; the
    # installer's process gets its own (Invoke-PwshPyUvInstaller).
    $during['PSModulePath'] = Join-Path $PSHOME 'Modules'
    # uv's installer runs no uv (read in 0.14's); one that did would read the uv.toml below APPDATA, which can
    # name a proxy.
    $during['UV_NO_CONFIG'] = '1'
    return $during
}

function Invoke-PwshPyElevatedUvStep {
    param([scriptblock] $Step)

    # Elevated on Windows: runs $Step, which downloads and runs uv's installer, with the environment
    # Get-PwshPyUvStepEnvironment gives it, and puts the run's own back after it. The installer is told to
    # put uv into the machine folder (UV_INSTALL_DIR), to leave the account's PATH alone
    # (UV_NO_MODIFY_PATH) and, by XDG_CONFIG_HOME, to write its receipt beside it: in the profile it would
    # replace the one of the account's own uv, which could then no longer update itself.
    # It unpacks the new uv.exe below TEMP before it copies it, and leaves the archive there, so TEMP is a
    # directory of this step's own in the run's private one, deleted afterwards. The step starts in
    # System32, never in the caller's directory.
    $directory = Join-Path $env:TEMP ('uv-install-' + [Guid]::NewGuid().ToString('N'))
    $null = [IO.Directory]::CreateDirectory($directory)
    $during = Get-PwshPyUvStepEnvironment
    foreach ($name in @('TEMP', 'TMP', 'TMPDIR')) { $during[$name] = $directory }
    $during['UV_INSTALL_DIR'] = Get-PwshPyMachineUvDirectory
    $during['UV_NO_MODIFY_PATH'] = '1'
    $during['XDG_CONFIG_HOME'] = Get-PwshPyElevatedDataHome
    $before = @{}
    foreach ($name in $during.Keys) { $before[$name] = [Environment]::GetEnvironmentVariable($name) }
    # Through the Env: drive: SetEnvironmentVariable gets $null as '', which newer .NET keeps as an empty
    # variable, and uv, run after this step, would take an empty XDG_CONFIG_HOME for a set one.
    $apply = {
        param([hashtable] $To)
        foreach ($name in $To.Keys) {
            if ($null -eq $To[$name]) {
                Remove-Item -LiteralPath "Env:$name" -ErrorAction SilentlyContinue
            } else {
                Set-Item -LiteralPath "Env:$name" -Value $To[$name]
            }
        }
    }
    Push-Location -LiteralPath ([Environment]::SystemDirectory)
    try {
        & $apply $during
        & $Step
    } finally {
        & $apply $before
        Pop-Location
        # A program that looks at every new file (a virus scanner) can hold the unpacked uv.exe for a moment;
        # what cannot be deleted after 5 s stays, where only administrators reach.
        for ($attempt = 0; $attempt -lt 50 -and [IO.Directory]::Exists($directory); $attempt++) {
            try {
                [IO.Directory]::Delete($directory, $true)
            } catch {
                Write-Verbose "left $directory behind: $_"
                Start-Sleep -Milliseconds 100
            }
        }
    }
}

function Invoke-PwshPyUvSelfUpdate {
    param([string] $Uv)

    # Runs `$Uv self update` and returns its exit code and the last line it printed (uv reports on
    # stderr), its output kept from the console. Stderr is merged into the captured output rather than
    # kept in a file, as in Get-PwshPyUvVersion. As root on POSIX with only the account's own home and
    # the fixed PATH in its environment, under umask 022, as uv's installer (Install-PwshPyUv): sudo -E or
    # env_keep hand the caller's variables over, and uv's updater reads its download-URL, proxy and
    # certificate variables, so the caller would choose what replaces a uv root then runs. On Windows it
    # runs in this process's environment, as the installer does, and never elevated on Windows
    # (Resolve-PwshPyElevatedUv).
    if ($PwshPyRootPath) {
        $homeValue = Get-PwshPyUvHome
        if (-not $homeValue) { $homeValue = '/' }
        $words = @('-i', "HOME=$homeValue", "PATH=$env:PATH", '/bin/sh', '-c', 'umask 022 && exec "$@"', 'sh', $Uv, 'self', 'update')
        $native = ConvertTo-PwshPyNativeCall -FilePath 'env' -ArgumentList $words
    } else {
        $native = ConvertTo-PwshPyNativeCall -FilePath $Uv -ArgumentList @('self', 'update')
    }
    $call = [scriptblock]::Create($native.ToString() + ' 2>&1')
    $saved = $ErrorActionPreference
    $code = 1
    $lines = @()
    try {
        $ErrorActionPreference = 'Continue'
        $lines = @(. $call)
        $code = $LASTEXITCODE
    } catch {
        $lines = @($_.Exception.Message)
    } finally {
        $ErrorActionPreference = $saved
    }
    $said = @($lines | ForEach-Object { ([string]$_).Trim() } | Where-Object { $_ })
    $last = if ($said.Count -gt 0) { [string]$said[-1] } else { '' }
    return @{ Code = $code; Line = $last }
}

function Resolve-PwshPyCurrentUv {
    param([string] $Uv, [bool] $Elevated, [bool] $NoInstall)

    # The uv to run the script with, for the uv $Uv the search found in a file packed with a minimum
    # ($PwshPyMinUv). `uv self update` runs once on every start, before the version is read, so a uv
    # that already meets the minimum still gets uv's fixes, and a normal run stays quiet: one notice line
    # only when the update changed the version (old -> new) or failed. $Uv when it then is that version
    # or later (elevated: still passing the trust rule), whatever the update's outcome (a uv a package
    # manager installed refuses it, a machine without internet fails it); else uv's installer
    # (Install-PwshPyUv) and the first uv of that version or later the search then finds, or the run
    # stops with 127. -PwshPyNoInstallUv changes nothing about uv: no update, $Uv when it meets the
    # minimum, else 127. Elevated on Windows the update is Resolve-PwshPyElevatedUv's.
    $before = Get-PwshPyUvVersion -Uv $Uv
    if (-not (Test-PwshPyVersionAtLeast -Version $before -Minimum $PwshPyMinUv)) {
        # An old uv found first (one copied by hand into a folder on the machine PATH, which cannot
        # update itself) gives way to a uv later on PATH or in an install folder that already meets the
        # minimum, such as the one an earlier run installed: judged only by the first, every start
        # downloaded uv again. Taken without a line: the old uv is not this script's to report.
        $current = Get-PwshPyUvPath -Elevated $Elevated -Minimum $PwshPyMinUv
        if ($current) {
            $Uv = $current
            $before = Get-PwshPyUvVersion -Uv $Uv
        }
    }
    $remedy = 'update it (uv self update) or install a current uv from https://astral.sh/uv'
    if ($NoInstall) {
        if (Test-PwshPyVersionAtLeast -Version $before -Minimum $PwshPyMinUv) { return $Uv }
        $why = Get-PwshPyOldUvReason -Version $before -Uv $Uv
        Write-PwshPyFailure "pwshpy: $why, and -PwshPyNoInstallUv was given: $remedy"
        exit 127
    }
    if ($PwshPyOnWindows -and $Elevated) { return (Resolve-PwshPyElevatedUv -Uv $Uv -Version $before -Remedy $remedy) }
    $update = Invoke-PwshPyUvSelfUpdate -Uv $Uv
    $after = Get-PwshPyUvVersion -Uv $Uv
    $failed = "uv self update failed (exit code $($update.Code)$(if ($update.Line) { ': ' + $update.Line }))"
    $meets = Test-PwshPyVersionAtLeast -Version $after -Minimum $PwshPyMinUv
    $trusted = (-not $Elevated) -or (Test-PwshPyUvAcceptable -Candidate $Uv)
    if ($meets -and $trusted) {
        if ($update.Code -ne 0) {
            Write-PwshPyNotice "pwshpy: $failed for the uv at $Uv; running it as uv $after"
        } elseif ($after -ne $before) {
            $from = if ($before) { "from $before " } else { '' }
            Write-PwshPyNotice "pwshpy: uv self update brought the uv at $Uv ${from}to $after"
        }
        return $Uv
    }
    # Named after the version found before the update, unless that one met the minimum and the update
    # left it below it or unreadable: then after the version the update left.
    $named = if (Test-PwshPyVersionAtLeast -Version $before -Minimum $PwshPyMinUv) { $after } else { $before }
    $why = Get-PwshPyOldUvReason -Version $named -Uv $Uv
    if ($meets) {
        $outcome = "after uv self update it is uv $after but no longer passes the elevated trust rule"
    } elseif ($update.Code -ne 0) {
        $outcome = $failed
    } elseif ($after) {
        $outcome = "uv self update left it at $after"
    } else {
        $outcome = 'uv self update left it naming no version this runner can read'
    }
    Write-PwshPyNotice "pwshpy: $why; $outcome; installing a current uv"
    Install-PwshPyUv -Announcement "installing a current uv for the current user from https://astral.sh/uv (this script runs with uv $PwshPyMinUv or later) ..."
    $fresh = Get-PwshPyUvPath -Elevated $Elevated -Minimum $PwshPyMinUv
    if (-not $fresh) {
        Write-PwshPyFailure "pwshpy: $why, and no uv $PwshPyMinUv or later was found after installing one: $remedy"
        exit 127
    }
    return $fresh
}

function Get-PwshPyOldUvReason {
    param([string] $Version, [string] $Uv)

    # Why the uv at $Uv cannot run a file packed with the minimum $PwshPyMinUv, for its version $Version
    # (empty: none this runner can read).
    if ($Version) {
        return "uv $Version at $Uv is older than $PwshPyMinUv, the oldest uv this script runs with"
    }
    return "the uv at $Uv names no version this runner can read, and this script runs with uv $PwshPyMinUv or later"
}

function Get-PwshPyPosixUvInstaller {
    param([string] $Url, [string] $UvHome)

    # POSIX: uv's installer downloaded from $Url to a file in a private directory, its path returned, or
    # the run stops with 127 naming the download failure. Downloaded first rather than piped into sh:
    # "curl | sh" ends with sh's status, 0 for the empty input a failed download leaves, and the run then
    # failed later with the trust remedy, never trying wget. As root the download runs with nothing of
    # the caller's environment, which sudo -E or env_keep hand over: under the caller's HOME the
    # installer put a root-owned uv in the caller's ~/.local/bin and edited the caller's shell files,
    # and it honours UV_INSTALL_DIR, XDG_BIN_HOME, CARGO_HOME and its own download-URL variables, curl
    # and wget their proxy and certificate variables and their rc files below HOME, so the caller would
    # choose what lands in a directory root then runs uv from. Only the account's own HOME and the fixed
    # helper PATH go in (a proxy is root's own ~/.curlrc, /etc/wgetrc or ~/.wgetrc), into the account's
    # private temporary directory, not the caller's TMPDIR. As the .sh's pwshpy_install_uv.
    if ($PwshPyRootPath) {
        $directory = Initialize-PwshPyPrivateTemp
    } else {
        # Made as the .sh's mktemp -d makes it, by mkdir without -p: a TMPDIR that does not exist is
        # refused, never created with every missing parent and left behind, as New-Item -Force would.
        # Looked up as an Application, so a mkdir function or alias a profile or module defines
        # is never what runs.
        $parent = [IO.Path]::GetTempPath().TrimEnd('/')
        if (-not $parent) { $parent = '/' }
        $directory = Join-Path $parent ('pwshpy-uv-' + [Guid]::NewGuid().ToString('N'))
        $made = $false
        try {
            $mkdir = Get-Command -Name mkdir -CommandType Application -TotalCount 1 -ErrorAction Stop
            & $mkdir.Source -m 700 -- $directory
            $made = $LASTEXITCODE -eq 0
        } catch {
            Write-Verbose "mkdir $directory failed: $_"
        }
        if (-not $made) {
            Write-PwshPyFailure "pwshpy: cannot create a temporary directory for uv's installer in ${parent} (an existing directory this account can write is needed)"
            exit 70
        }
    }
    $file = Join-Path $directory 'uv-installer.sh'
    Remove-Item -LiteralPath $file -Force -ErrorAction SilentlyContinue
    $homeValue = if ($UvHome) { $UvHome } else { '/' }
    $tried = New-Object System.Collections.Generic.List[string]
    foreach ($downloader in @('curl -LsSf -o', 'wget -q -O')) {
        $words = @($downloader -split ' ')
        $tool = $words[0]
        $present = if ([IO.Path]::IsPathRooted($tool)) {
            Test-Path -LiteralPath $tool -PathType Leaf
        } else {
            [bool](Get-Command -Name $tool -CommandType Application -ErrorAction SilentlyContinue)
        }
        if (-not $present) { continue }
        # Assigned away: anything a downloader prints must not become part of the path returned. As root
        # under umask 022, as the installer after it and the .sh's download.
        if ($PwshPyRootPath) {
            $null = & env -i "HOME=$homeValue" "PATH=$env:PATH" /bin/sh -c 'umask 022 && exec "$@"' sh @words $file $Url
        } else {
            $null = & $tool @($words | Select-Object -Skip 1) $file $Url
        }
        $code = $LASTEXITCODE
        $size = if (Test-Path -LiteralPath $file -PathType Leaf) { (Get-Item -LiteralPath $file).Length } else { 0 }
        if ($code -eq 0 -and $size -gt 0) { return $file }
        $tried.Add($(if ($code -eq 0) { "$tool exited 0 with nothing downloaded" } else { "$tool exited $code" }))
        Remove-Item -LiteralPath $file -Force -ErrorAction SilentlyContinue
    }
    Clear-PwshPyUvInstaller -Path $file -Directory $directory
    if ($tried.Count -eq 0) {
        Write-PwshPyFailure 'pwshpy: need curl or wget to install uv'
        exit 127
    }
    $why = "pwshpy: could not download uv's installer from $Url ($($tried -join ', ')): check the network connection"
    if ($PwshPyRootPath) {
        $why += '; an elevated run does not apply a proxy or certificate setting of the caller''s environment: install uv for root beforehand, or set the proxy in root''s own ~/.curlrc (curl) or /etc/wgetrc or ~/.wgetrc (wget)'
    } else {
        $why += ' and any proxy setting (https_proxy), or install uv yourself'
    }
    Write-PwshPyFailure $why
    exit 127
}

function Clear-PwshPyUvInstaller {
    param([string] $Path, [string] $Directory)

    # Removes the downloaded installer, and the directory it was put in unless that is root's private
    # temporary directory, which the run goes on using.
    Remove-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    if ($PwshPyRootPath) { return }
    try { [IO.Directory]::Delete($Directory) } catch { Write-Verbose "left $Directory behind: $_" }
}

function Save-PwshPyUvInstaller {
    param([int] $TimeoutSec = 0)

    # Windows: downloads uv's installer into TEMP (an elevated run's own by now, where only
    # administrators can change it: Invoke-PwshPyElevatedUvStep) and returns its path. Windows PowerShell
    # 5.1 still defaults to TLS 1.0/1.1, which astral.sh refuses.
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    $installer = Join-Path ([IO.Path]::GetTempPath()) ('uv-install-' + [Guid]::NewGuid().ToString('N') + '.ps1')
    # 0 is Invoke-RestMethod's own default, no limit.
    $null = Invoke-RestMethod -Uri 'https://astral.sh/uv/install.ps1' -UseBasicParsing -OutFile $installer -TimeoutSec $TimeoutSec
    return $installer
}

function Invoke-PwshPyUvInstaller {
    param([string] $Installer)

    # Windows: runs the installer Save-PwshPyUvInstaller downloaded and deletes it; its lines are the output,
    # its exit code is in $LASTEXITCODE. A child process with an explicit ExecutionPolicy Bypass, rather than
    # Invoke-Expression: iex on a fetched string is exactly the pattern PSScriptAnalyzer warns about, and a
    # plain `& $file` on a freshly downloaded script would trip the machine's execution policy. Elevated it is
    # Windows PowerShell 5.1 with 5.1's own modules, whichever PowerShell runs this file: pwsh 7 puts the
    # account's Documents\PowerShell\Modules back in front of the ones it is given (measured).
    try {
        $powershell = Get-PwshPyHostPath
        if ($PwshPyElevatedRun) {
            # The script's own run still gets them, so the line says who does not.
            foreach ($name in $PwshPyUvStepDropped) {
                Write-PwshPyNotice "pwshpy: not passing ${name} to uv's installer: an elevated run takes uv only from where uv is published"
            }
            $powershellHome = Join-Path ([Environment]::SystemDirectory) 'WindowsPowerShell\v1.0'
            $powershell = Join-Path $powershellHome 'powershell.exe'
            # 5.1's own directory first, so every built-in command comes from there. 5.1 puts the one below
            # Program Files in front when it is not named, and a module in it can have looser rights than
            # Program Files; the ones the registry names are not added (measured). Put back with the rest
            # of the environment (Invoke-PwshPyElevatedUvStep).
            $programFiles = [Environment]::GetFolderPath([Environment+SpecialFolder]::ProgramFiles)
            $env:PSModulePath = @((Join-Path $powershellHome 'Modules'), (Join-Path $programFiles 'WindowsPowerShell\Modules')) -join ';'
        }
        & $powershell -NoProfile -ExecutionPolicy Bypass -File $Installer
    } finally {
        Remove-Item -LiteralPath $Installer -Force -ErrorAction SilentlyContinue
    }
}

function Get-PwshPyInstallerVersion {
    param([string] $Installer)

    # The X.Y.Z of the uv the installer at $Installer installs, or '' when it names none in the one form this
    # reads: every one of uv's Windows installers from 0.4 to 0.14 sets it in this line.
    if (-not ([IO.File]::ReadAllText($Installer) -cmatch "(?m)^\`$app_version = '([0-9]{1,9})\.([0-9]{1,9})\.([0-9]{1,9})'\s*?$")) { return '' }
    return ('{0}.{1}.{2}' -f [long]$Matches[1], [long]$Matches[2], [long]$Matches[3])
}

function Install-PwshPyMachineUv {
    # Windows, elevated: uv's installer, run for the machine folder (Invoke-PwshPyElevatedUvStep). The
    # directory is judged before anything is written there.
    $directory = Get-PwshPyMachineUvDirectory
    $why = Get-PwshPyDirChainDistrust -Path $directory
    if ($why) {
        Write-PwshPyFailure "pwshpy: refusing to install uv in ${directory}: $why (an elevated run installs uv only in a directory no other account can modify): take every other account's write access off the path named above"
        exit 127
    }
    Invoke-PwshPyElevatedUvStep -Step { Invoke-PwshPyUvInstaller -Installer (Save-PwshPyUvInstaller) } | Out-Host
    # Not the end of the run: another elevated run may have installed uv there at the same time, whose
    # running uv.exe this installer cannot replace; the search that follows finds that one. The line
    # says why when it finds none: the installer's own go to the elevated window, which nobody sees.
    if ($LASTEXITCODE -ne 0) { Write-PwshPyNotice "pwshpy: uv's installer (from https://astral.sh/uv/install.ps1) failed with exit code $LASTEXITCODE" }
}

function Sync-PwshPyMachineUv {
    param([string] $Newest)

    # Windows, elevated: brings the uv in the machine folder to the version uv's installer installs when that
    # is later than $Newest, the latest one this run already has. Returns that version as Latest ('': not
    # known) and why nothing could be checked or installed, or '', as Why. The installer is a script of some
    # 20 KB that names its version, so a start with nothing newer downloads no uv. `uv self update --dry-run`
    # cannot be asked instead: it needs an install receipt, which a uv from a package manager has not, and
    # tells "newer" from "current" only in a sentence.
    # Not called $directory: the step below would see the variable of that name of the function it runs in.
    $machineUv = Join-Path (Get-PwshPyMachineUvDirectory) 'uv.exe'
    $why = Get-PwshPyDirChainDistrust -Path (Get-PwshPyMachineUvDirectory)
    if ($why) { return @{ Latest = ''; Why = "refusing to install uv in $(Get-PwshPyMachineUvDirectory): $why" } }
    # The step block below reads $have from this function's scope.
    $have = @{ Version = $Newest }
    $update = @{ Latest = ''; Why = '' }
    $saved = $ErrorActionPreference
    $global:LASTEXITCODE = 0
    try {
        $lines = @(Invoke-PwshPyElevatedUvStep -Step {
            # Asked at every start, so a network that swallows the request costs no more than this.
            $installer = Save-PwshPyUvInstaller -TimeoutSec 30
            $update.Latest = Get-PwshPyInstallerVersion -Installer $installer
            if ($update.Latest) {
                if (Test-PwshPyVersionAtLeast -Version $have.Version -Minimum $update.Latest) { return }
            } elseif (Test-PwshPyVersionAtLeast -Version $have.Version -Minimum $PwshPyMinUv) {
                throw "uv's installer names no version this runner can read"
            }
            # The installer cannot replace a running uv.exe, and would download it at every start until then.
            if ([IO.File]::Exists($machineUv)) {
                try {
                    [IO.File]::Open($machineUv, [IO.FileMode]::Open, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None).Dispose()
                } catch {
                    throw "$machineUv is in use by another run"
                }
            }
            $ErrorActionPreference = 'Continue'
            Invoke-PwshPyUvInstaller -Installer $installer 2>&1
        })
        if ($LASTEXITCODE -ne 0) {
            $said = @($lines | ForEach-Object { ([string]$_).Trim() } | Where-Object { $_ })
            $last = if ($said.Count -gt 0) { ": $($said[-1])" } else { '' }
            $update.Why = "uv's installer failed with exit code $LASTEXITCODE$last"
        }
    } catch {
        $update.Why = ([string]$_.Exception.Message -replace '\s+', ' ').Trim()
    } finally {
        $ErrorActionPreference = $saved
    }
    return $update
}

function Get-PwshPyMachineUvVersion {
    # The version of the uv in the machine folder, or '' for none, or none this elevated run can trust.
    $uv = Join-Path (Get-PwshPyMachineUvDirectory) 'uv.exe'
    if (-not (Test-Path -LiteralPath $uv -PathType Leaf)) { return '' }
    if (-not (Test-PwshPyUvAcceptable -Candidate $uv)) { return '' }
    return (Get-PwshPyUvVersion -Uv $uv)
}

function Resolve-PwshPyElevatedUv {
    param([string] $Uv, [string] $Version, [string] $Remedy)

    # Elevated on Windows: the uv to run the script with, for the trusted uv $Uv of version $Version the
    # search found. `uv self update` is never run here: it starts a Windows PowerShell without -NoProfile and
    # without the PSModulePath it is given, so the profile scripts and modules of the account's Documents
    # folder would run elevated, and nothing from outside uv stops it (measured, uv 0.13 and 0.14). The
    # runner starts uv's installer itself and keeps the newest uv in the machine folder; the one
    # found elsewhere is left as it is, and runs only while it is not older. A check or an install that
    # fails is one line and the run goes on with the newest uv it has, or stops with 127 when that is older
    # than the packed minimum.
    $machineUv = Join-Path (Get-PwshPyMachineUvDirectory) 'uv.exe'
    $isMachineUv = $Uv -eq $machineUv
    $before = if ($isMachineUv) { $Version } else { Get-PwshPyMachineUvVersion }
    $newest = if ($before -and -not (Test-PwshPyVersionAtLeast -Version $Version -Minimum $before)) { $before } else { $Version }
    $update = Sync-PwshPyMachineUv -Newest $newest
    $why = $update.Why
    $now = $before
    if ($why -or -not $update.Latest -or -not (Test-PwshPyVersionAtLeast -Version $newest -Minimum $update.Latest)) {
        # Asked again after a failure too: another elevated run may have put it there meanwhile.
        $now = Get-PwshPyMachineUvVersion
        if ($update.Latest) {
            $current = Test-PwshPyVersionAtLeast -Version $now -Minimum $update.Latest
            if ($current) { $why = '' } elseif (-not $why) { $why = "uv's installer left no uv $($update.Latest) at $machineUv" }
        }
    }
    $useMachineUv = $isMachineUv -or ($now -and -not (Test-PwshPyVersionAtLeast -Version $Version -Minimum $now))
    $chosen = if ($useMachineUv) { $machineUv } else { $Uv }
    $running = if ($useMachineUv) { $now } else { $Version }
    if (-not (Test-PwshPyVersionAtLeast -Version $running -Minimum $PwshPyMinUv)) {
        $outcome = if ($why) { "no current uv could be installed ($why)" } else { "uv's installer installs no later one" }
        Write-PwshPyFailure "pwshpy: $(Get-PwshPyOldUvReason -Version $running -Uv $chosen), and ${outcome}: $Remedy"
        exit 127
    }
    if ($why) {
        Write-PwshPyNotice "pwshpy: could not check for or install a newer uv ($why); running the uv at $chosen as uv $running"
    } elseif ($useMachineUv -and -not $isMachineUv) {
        $named = if ($Version) { "uv $Version" } else { 'of no version this runner can read' }
        Write-PwshPyNotice "pwshpy: the uv at $Uv is $named and is left as it is; running uv $now at $machineUv"
    } elseif ($now -ne $before) {
        $from = if ($before) { "from $before " } else { '' }
        Write-PwshPyNotice "pwshpy: updated the uv at $machineUv ${from}to $now"
    }
    return $chosen
}

function Install-PwshPyUv {
    param([string] $Announcement = 'uv was not found; installing it', [string] $Reason = '')

    $where = 'for the current user'
    if ($PwshPyOnWindows -and $PwshPyElevatedRun) { $where = "in $(Get-PwshPyMachineUvDirectory)" }
    Write-Host "$Announcement $where from https://astral.sh/uv$Reason ..."
    if ($PwshPyOnWindows -and $PwshPyElevatedRun) {
        Install-PwshPyMachineUv
    } elseif ($PwshPyOnWindows) {
        # The installer's lines go to the console, never into this function's output: a caller that takes a
        # value from its own pipeline (Resolve-PwshPyCurrentUv returns the uv path) would otherwise get
        # "downloading uv ... everything's installed!" in front of the path.
        Invoke-PwshPyUvInstaller -Installer (Save-PwshPyUvInstaller) | Out-Host
        # The installer's own change to the account's PATH reaches only programs started later.
        $script:PwshPyCallerPath = (Join-Path $env:USERPROFILE '.local\bin') + [IO.Path]::PathSeparator + $script:PwshPyCallerPath
        $env:PATH = $script:PwshPyCallerPath
    } else {
        $url = 'https://astral.sh/uv/install.sh'
        $uvHome = Get-PwshPyUvHome
        $installerFile = Get-PwshPyPosixUvInstaller -Url $url -UvHome $uvHome
        $directory = Split-Path -Parent $installerFile
        # As the download: as root with nothing of the caller's environment, under umask 022. The
        # installer's lines go to the console, as on Windows above. $LASTEXITCODE below is still the
        # installer's: Out-Host is no native command.
        if ($PwshPyRootPath) {
            $homeValue = if ($uvHome) { $uvHome } else { '/' }
            & env -i "HOME=$homeValue" "PATH=$env:PATH" /bin/sh -c 'umask 022 && exec /bin/sh "$1"' sh $installerFile | Out-Host
        } else {
            & /bin/sh $installerFile | Out-Host
        }
        $installed = $LASTEXITCODE
        Clear-PwshPyUvInstaller -Path $installerFile -Directory $directory
        if ($installed -ne 0) {
            Write-PwshPyFailure "pwshpy: uv's installer (from $url) failed with exit code $installed"
            exit 127
        }
        # A root run keeps its fixed PATH for helpers; the new uv's directory joins the caller's PATH,
        # which the uv search walks and the packed script gets back.
        $script:PwshPyCallerPath = "$uvHome/.local/bin" + [IO.Path]::PathSeparator + $script:PwshPyCallerPath
        if (-not $PwshPyRootPath) { $env:PATH = $script:PwshPyCallerPath }
    }
}

function Test-PwshPyElevated {
    if ($PwshPyOnWindows) {
        $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
        $principal = New-Object Security.Principal.WindowsPrincipal($identity)
        return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    }
    return ((Get-PwshPyEuid) -eq '0')
}

function Get-PwshPyEuid {
    # POSIX: the effective uid from an id in the fixed helper directories ($PwshPyFixedPath), never
    # through PATH: a planted id first on it could answer "not root" for a root run
    # and switch the uv trust rule and the fixed helper PATH off. When none of them answers with a
    # decimal uid the run is treated as root - it fails closed. That costs a non-root caller on such
    # a system the per-user uv lookup (the root rule refuses a uv its own account owns), never
    # safety; dying instead would cost the same caller the whole run. Identical to the .sh runner.
    foreach ($id in $PwshPyFixedIds) {
        if (-not (Test-Path -LiteralPath $id -PathType Leaf)) { continue }
        try {
            $uid = ([string](& $id -u 2>$null)).Trim()
        } catch {
            continue
        }
        if ($uid -match '^[0-9]+$') { return $uid }
    }
    return '0'
}

function Get-PwshPyHostPath {
    # The running PowerShell executable: powershell.exe on 5.1, pwsh elsewhere.
    return (Get-Process -Id $PID).Path
}

function Test-PwshPyUacDeclined {
    param([Exception] $Failure)

    # A refused UAC prompt is Win32Exception 1223 (ERROR_CANCELLED); from PowerShell it arrives
    # wrapped in a MethodInvocationException, so walk the inner exceptions. Matched by the code
    # because the message text is localised.
    $win32 = $Failure
    while ($win32 -and -not ($win32 -is [System.ComponentModel.Win32Exception])) { $win32 = $win32.InnerException }
    return [bool]($win32 -and $win32.NativeErrorCode -eq 1223)
}

function ConvertTo-PwshPyCommandLineArgument {
    param([string] $Value)

    # Quotes one argument so the child's parser (CommandLineToArgvW, the C runtime, .NET) reads
    # it back unchanged: backslashes are literal except in front of a quote, where 2n+1 of them
    # make n plus a literal quote, so the ones in front of an embedded quote or the closing quote
    # are doubled. An empty argument needs its quotes, or it vanishes.
    if ($Value.Length -gt 0 -and $Value -notmatch '[\s"]') { return $Value }
    $quoted = New-Object System.Text.StringBuilder
    [void]$quoted.Append('"')
    $backslashes = 0
    foreach ($character in $Value.ToCharArray()) {
        if ($character -eq [char]'\') { $backslashes++; continue }
        if ($character -eq [char]'"') { $backslashes = 2 * $backslashes + 1 }
        [void]$quoted.Append([char]'\', $backslashes)
        [void]$quoted.Append($character)
        $backslashes = 0
    }
    [void]$quoted.Append([char]'\', 2 * $backslashes)
    [void]$quoted.Append('"')
    return $quoted.ToString()
}

function Join-PwshPyCommandLine {
    param([string[]] $Arguments)

    # A flat command line, because ProcessStartInfo.ArgumentList (which quotes for us) does not
    # exist on the .NET Framework that Windows PowerShell 5.1 runs on.
    $quoted = foreach ($argument in $Arguments) { ConvertTo-PwshPyCommandLineArgument -Value $argument }
    return (@($quoted) -join ' ')
}

function ConvertTo-PwshPyNativeCall {
    param([string] $FilePath, [string[]] $ArgumentList, [string] $StdoutPath, [string] $StderrPath)

    # The call `& FilePath ArgumentList...` as a script block in which every word is a single-quoted
    # literal. pwsh on Linux and macOS globs and tilde-expands each argument to a native program that
    # is not a quoted literal in the source - a variable, a splat and a subexpression alike - so
    # '*.log' would arrive as the matching file names; a quoted "$x" stays literal but cannot carry a
    # list. Written out as literals, nothing is expanded, on every host and version: the same
    # quoting a variable gets on Windows, where nothing is globbed. EscapeSingleQuotedStringContent
    # also doubles the typographic quotes PowerShell reads as single quotes, so no value can end its
    # literal early. The redirections go inside, so the program itself writes the files as before.
    $escape = { param([string] $Word) "'" + [Management.Automation.Language.CodeGeneration]::EscapeSingleQuotedStringContent($Word) + "'" }
    $words = New-Object System.Collections.Generic.List[string]
    $words.Add((& $escape $FilePath))
    foreach ($argument in $ArgumentList) { $words.Add((& $escape $argument)) }
    $text = '& ' + ($words -join ' ')
    if ($StdoutPath) { $text += ' > ' + (& $escape $StdoutPath) }
    if ($StderrPath) { $text += ' 2> ' + (& $escape $StderrPath) }
    return [scriptblock]::Create($text)
}

function Get-PwshPyAnchorDirectory {
    # A directory only administrators can write: / on POSIX, System32 on Windows, asked of the
    # system rather than of the environment.
    if ($PwshPyOnWindows) { return [Environment]::SystemDirectory }
    return '/'
}

function Get-PwshPyManagedPythonOption {
    param([string] $Python)

    # The uv options an elevated run adds: no uv.toml at all (--no-config: a system-wide one under
    # %ProgramData% or /etc, or the user's own, can name a cache directory, a package index or a Python
    # download mirror, each a way to choose what runs elevated, and its location is the caller's to set;
    # with the variables that name the same dropped (Clear-PwshPyInterpreterVariable), an elevated run
    # takes uv's defaults plus these flags, user decision); no .env file (--no-env-file, whatever
    # UV_NO_ENV_FILE says); only a uv-managed Python,
    # named outright (--python, see Resolve-PwshPyManagedPython); project discovery (the .python-version and uv.toml uv would
    # otherwise read from the packed script's directory and every directory above it, the cache,
    # which a non-administrator may be able to write) moved to the anchor; and uv itself started
    # there (--directory), so nothing in the caller's directory is read either. The generated shim
    # changes back to the caller's directory before the script runs.
    $anchor = Get-PwshPyAnchorDirectory
    return @('--no-config', '--python-preference', 'only-managed', '--no-env-file', '--python', $Python, '--project', $anchor, '--directory', $anchor)
}

function Invoke-PwshPyUvPython {
    param([string] $Uv, [string[]] $Arguments)

    # Runs `uv python <Arguments>` started in the anchor and reading no uv.toml (--no-config, see
    # Get-PwshPyManagedPythonOption), with the packed script's requires-python as the request when it
    # has one. Returns its exit code, its stdout (trimmed) and its stderr, which
    # is kept in a file rather than shown: an elevated child's console window is never seen, so the
    # caller hands it to Write-PwshPyNotice or Write-PwshPyFailure. With $ErrorActionPreference at
    # 'Stop', Windows PowerShell 5.1 would stop at the first line a native program writes to a
    # redirected stderr, so the call runs under 'Continue'.
    $words = @('python') + $Arguments + @('--no-config', '--directory', (Get-PwshPyAnchorDirectory))
    if ($PwshPyPythonRequest) { $words += $PwshPyPythonRequest }
    $stderr = Initialize-PwshPyStderrFile
    $saved = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $stdout = @(. (ConvertTo-PwshPyNativeCall -FilePath $Uv -ArgumentList $words -StderrPath $stderr))
        $code = $LASTEXITCODE
        $text = [IO.File]::ReadAllText($stderr)
    } finally {
        $ErrorActionPreference = $saved
        Remove-Item -LiteralPath $stderr -Force -ErrorAction SilentlyContinue
    }
    return @{ Code = $code; Out = ((@($stdout) | ForEach-Object { [string]$_ }) -join "`n").Trim(); Err = $text.TrimEnd() }
}

function Get-PwshPyPythonRemedy {
    param([string] $Why)

    # What an elevated run that refused a managed-Python path for $Why tells the caller to do about it.
    if (Test-PwshPyBareNetworkReason -Why $Why) { return (Get-PwshPyNetworkRemedy) }
    if ($PwshPyOnWindows) {
        return 'take every other account''s write access off the path named above (only SYSTEM and Administrators may change it), or remove uv''s managed-Python directory in pwshpy''s machine folder and run again elevated, which installs the Python there again (with UV_PYTHON_DOWNLOADS set to never or manual, install it yourself: uv python install with UV_PYTHON_INSTALL_DIR set to that directory)'
    }
    return 'make the path named above root''s alone (chown root, then chmod go-w on it, with -R for a directory), or remove uv''s managed-Python directory and install the Python again as root (uv python install)'
}

function Get-PwshPyPosixTreeDistrust {
    param([string] $Path, [bool] $ChildrenOnly = $false)

    # POSIX half of Get-PwshPyPythonTreeDistrust, identical to the .sh runner's
    # pwshpy_python_tree_distrust: one find for the modes and owners, one batched ls for the ACLs (with
    # ACL lines where ls -e prints them, macOS and BSD), both from the fixed helper PATH. A regular
    # file named .lock is exempt from the write check: uv creates its lock file mode 0666 (measured with
    # uv 0.13) and only ever locks it, and no interpreter imports or runs a file of that name.
    $find = Get-Command find -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    $ls = Get-Command ls -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $find -or -not $ls) { return "the entries below $Path cannot be listed (no find or ls)" }
    # The trailing slash makes find enter the directory when $Path is a symlink to it.
    $top = $Path.TrimEnd('/') + '/'
    # Only the entries directly in $Path when asked for (Get-PwshPyUvCacheDistrust); $Path itself is
    # judged by the caller.
    $depth = if ($ChildrenOnly) { @('-mindepth', '1', '-maxdepth', '1') } else { @() }
    $owners = New-Object System.Collections.Generic.List[string]
    foreach ($uid in $PwshPyTrustedUids) { $owners.AddRange([string[]]@('!', '-user', [string]$uid)) }
    # The two arms are grouped before -print: find binds the implicit -a tighter than -o, so an ungrouped
    # -print would end the second arm only, and a symlink matching the first would be printed by nothing.
    $words = @($top) + $depth + @('(', '(', '-type', 'l') + $owners.ToArray() + @(')', '-o', '(', '!', '-type', 'l', '(') + $owners.ToArray()
    $words += @('-o', '(', '(', '-perm', '-0002', '-o', '-perm', '-0020', ')', '!', '(', '-type', 'f', '-name', '.lock', ')', ')', ')', ')', ')', '-print')
    $hits = @(. (ConvertTo-PwshPyNativeCall -FilePath $find.Source -ArgumentList $words -StderrPath '/dev/null'))
    if ($LASTEXITCODE -ne 0) { return "the entries below $Path cannot be listed" }
    if ($hits.Count -gt 0) {
        $hit = [string]$hits[0]
        $item = Get-Item -LiteralPath $hit -Force -ErrorAction SilentlyContinue
        $why = if ($item -and $item.LinkType) { Get-PwshPyLinkDistrust -Path $hit } else { Get-PwshPyLeafDistrust -Path $hit -Directory $true }
        if ($why) { return $why }
        return "$hit can be modified by another account"
    }
    # ls -e lists a file's ACL entries below it on macOS and BSD; GNU ls has no -e and marks an ACL with
    # '+' instead.
    $listOption = '-ldn'
    $null = @(. (ConvertTo-PwshPyNativeCall -FilePath $ls.Source -ArgumentList @('-lde', '/') -StdoutPath '/dev/null' -StderrPath '/dev/null'))
    if ($LASTEXITCODE -eq 0) { $listOption = '-lden' }
    $listing = @(. (ConvertTo-PwshPyNativeCall -FilePath $find.Source -ArgumentList (@($top) + $depth + @('!', '-type', 'l', '-exec', $ls.Source, $listOption, '{}', '+')) -StderrPath '/dev/null'))
    if ($LASTEXITCODE -ne 0) { return "the entries below $Path cannot be listed" }
    # The line names the entry: never ask entry by entry, each ls is a fork of pwsh (2864 of them took 43 s
    # of system time on a uv-managed Python). macOS prints an entry's ACL lines below the entry's own line.
    $acl = $false
    $entry = ''
    foreach ($line in $listing) {
        $text = [string]$line
        $at = $text.IndexOf($top)
        if ($at -ge 0) { $entry = $text.Substring($at) }
        if ($text -match '^\s*[0-9]+: ' -or ($text.Length -gt 10 -and $text[10] -eq [char]'+')) { $acl = $true; break }
    }
    if (-not $acl) { return '' }
    if ($entry) {
        $listed = Get-PwshPyListing -Path $entry
        if ($listed -and $listed.Acl) { return "$entry carries an ACL" }
    }
    return "an entry below $Path carries an ACL"
}

function Read-PwshPySecurity {
    param([IO.FileSystemInfo] $Item)

    # The owner and the DACL of $Item, read through .NET rather than Get-Acl: measured on a Windows 11 test VM,
    # about 0.7 ms an entry against Get-Acl's 1.6 ms, which over a tree of thousands is the difference.
    # On PowerShell 7 (.NET Core) the method is an extension, called as the static it is.
    $sections = [Security.AccessControl.AccessControlSections]'Access, Owner'
    if ($PSVersionTable.PSEdition -ne 'Core') { return $Item.GetAccessControl($sections) }
    if ($Item -is [IO.DirectoryInfo]) { return [IO.FileSystemAclExtensions]::GetAccessControl([IO.DirectoryInfo]$Item, $sections) }
    return [IO.FileSystemAclExtensions]::GetAccessControl([IO.FileInfo]$Item, $sections)
}

function ConvertTo-PwshPyLongPath {
    param([string] $Path)

    # Windows: $Path in the extended-length form (\\?\C:\..., \\?\UNC\server\share\...). Windows
    # PowerShell 5.1 (.NET Framework) refuses a longer path than MAX_PATH (260) with "Illegal name" in
    # GetAccessControl and "does not exist" in Get-Acl, measured on a Windows 11 test VM at 377 characters,
    # while both read the extended form; an install's deepest .pyc already comes close in a profile.
    $Path = $Path.Replace('/', '\')
    if ($Path.StartsWith('\\?\')) { return $Path }
    if ($Path -match '^[A-Za-z]:\\') { return '\\?\' + $Path }
    if ($Path.StartsWith('\\')) { return '\\?\UNC\' + $Path.Substring(2) }
    return $Path
}

function ConvertFrom-PwshPyLongPath {
    param([string] $Path)

    # The usual spelling of an extended-length path (ConvertTo-PwshPyLongPath), for a message.
    if ($Path.StartsWith('\\?\UNC\')) { return '\\' + $Path.Substring(8) }
    if ($Path.StartsWith('\\?\')) { return $Path.Substring(4) }
    return $Path
}

function Resolve-PwshPyLinkedPath {
    param([string] $Path)

    # Windows: the path the absolute $Path names once every symlink and junction on the way is
    # followed (up to 40), component by component as Get-PwshPyUvDistrust follows them, or '' when a
    # link cannot be read. A managed-Python directory reached through a link (a redirected profile, or
    # the directory itself a link) holds uv's links spelled against where it really lies.
    $Path = ConvertFrom-PwshPyDriveLongPath -Path $Path.Replace('/', '\')
    $current = [IO.Path]::GetPathRoot($Path)
    $rest = New-Object System.Collections.Generic.List[string]
    $rest.AddRange([string[]](Split-PwshPyPath -Path $Path))
    $hops = 0
    while ($rest.Count -gt 0) {
        $component = $rest[0]
        $rest.RemoveAt(0)
        if ($component -eq '.') { continue }
        if ($component -eq '..') {
            $parent = [IO.Path]::GetDirectoryName($current)
            if ($parent) { $current = $parent }
            continue
        }
        $next = Join-Path $current $component
        $item = Get-Item -LiteralPath $next -Force -ErrorAction SilentlyContinue
        $linkType = if ($item) { [string]$item.LinkType } else { '' }
        if ($linkType -ne 'SymbolicLink' -and $linkType -ne 'Junction') {
            $current = $next
            continue
        }
        $hops++
        if ($hops -gt 40) { return '' }
        $target = ([string](@($item.Target)[0])) -replace '^\\\?\?\\', ''
        if ($PSVersionTable.PSEdition -ne 'Core') { $target = $target -replace '^UNC\\', '\\' }
        if (-not $target) { return '' }
        $kind = Get-PwshPyLinkTargetKind -Target $target -LinkType $linkType
        # A target no walk can place leaves the path unresolved, as an unreadable link does.
        if ($kind -eq 'unplaceable') { return '' }
        if ($kind -eq 'absolute') {
            $target = ConvertFrom-PwshPyDriveLongPath -Path $target.Replace('/', '\')
            $current = [IO.Path]::GetPathRoot($target)
        }
        $rest.InsertRange(0, [string[]](Split-PwshPyPath -Path $target))
    }
    return $current
}

function Get-PwshPyTreeLinkDistrust {
    param([IO.FileSystemInfo] $Link, [string] $Shown, [string] $Tree, [string[]] $Roots)

    # Windows: why the link $Link (a reparse point below the directory $Tree, $Shown in the usual
    # spelling) must not be passed, or '' ([149]). The tree walk judges a link as the object it is and
    # never follows it, which is sound only while its target lies inside the tree and is judged there:
    # a .pth linking out of the tree, to a file nobody judged or to a share, ran elevated (measured on a
    # Windows 11 test VM). So a link whose target leaves the tree, or is a network path, is refused
    # whatever the target's ACL. $Roots are the tree's spellings: $Tree itself and the path it names
    # with every link on the way followed (Resolve-PwshPyLinkedPath). uv's own links stay inside: its
    # minor-version junctions (cpython-3.12-... to cpython-3.12.13-... beside it) carry an absolute
    # target in the directory itself (measured on the same VM). Only symlinks and junctions redirect;
    # any other reparse point (a deduplicated or cloud file) is the file itself and keeps the walk's
    # ACL verdict.
    $linkType = [string]$Link.LinkType
    if ($linkType -ne 'SymbolicLink' -and $linkType -ne 'Junction') { return '' }
    # As Get-PwshPyUvDistrust reads a target: 5.1 spells one on a share UNC\server\share.
    $target = ([string](@($Link.Target)[0])) -replace '^\\\?\?\\', ''
    if ($PSVersionTable.PSEdition -ne 'Core') { $target = $target -replace '^UNC\\', '\\' }
    if (-not $target) { return "the link $Shown cannot be read" }
    $kind = Get-PwshPyLinkTargetKind -Target $target -LinkType $linkType
    if ($kind -eq 'unplaceable') { return (Get-PwshPyUnplaceableReason -Link $Shown -Target $target) }
    if ($kind -eq 'absolute') {
        $network = Get-PwshPyNetworkDistrust -Path $target
        if ($network) { return "the link $Shown points to ${target}: $network" }
        $resolved = $target
    } else {
        $resolved = Join-Path ([IO.Path]::GetDirectoryName($Shown)) $target
    }
    $outside = "the link $Shown points to $target, outside $Tree (an elevated run follows no link out of the directory it judged)"
    try {
        $full = [IO.Path]::GetFullPath((ConvertFrom-PwshPyDriveLongPath -Path $resolved.Replace('/', '\'))).TrimEnd('\')
    } catch {
        return $outside
    }
    foreach ($root in $Roots) {
        if (-not $root) { continue }
        $root = $root.TrimEnd('\')
        if ($full -eq $root -or $full.StartsWith($root + '\', [StringComparison]::OrdinalIgnoreCase)) { return '' }
    }
    return $outside
}

function Get-PwshPyWindowsTreeDistrust {
    param([string] $Path, [bool] $ChildrenOnly = $false)

    # Windows half of Get-PwshPyPythonTreeDistrust: every entry below $Path judged with the rights of
    # its kind, as Get-PwshPyLeafDistrust judges one, a link (symlink or junction) as the link object it
    # is (Get-PwshPyLinkDistrust) and never followed: its target inside the directory is judged where
    # it lies, and one outside it, or on a share, is refused (Get-PwshPyTreeLinkDistrust). Any other
    # reparse point (a OneDrive file or folder, a deduplicated file) is judged and entered as what it is.
    # uv's lock file inherits the directory's ACL here (measured with uv 0.13), so unlike POSIX no entry
    # is exempt. The trusted SIDs are asked for once, and a verdict is kept per distinct owner
    # and DACL (their SDDL) and kind: the entries of an install share a few, so most are judged by a
    # lookup (measured on a Windows 11 test VM, five installs: see Get-PwshPyPythonTreeDistrust).
    $trusted = Get-PwshPyTrustedSid
    $sections = [Security.AccessControl.AccessControlSections]'Access, Owner'
    $verdicts = @{}
    # Where a link below may point: inside the tree, as spelled or as it really lies.
    $roots = @([IO.Path]::GetFullPath($Path), (Resolve-PwshPyLinkedPath -Path ([IO.Path]::GetFullPath($Path))))
    # Walked in the extended-length form, so a path past MAX_PATH reads on 5.1 too.
    $stack = New-Object System.Collections.Generic.Stack[IO.DirectoryInfo]
    $stack.Push((New-Object IO.DirectoryInfo (ConvertTo-PwshPyLongPath -Path $Path)))
    while ($stack.Count -gt 0) {
        $directory = $stack.Pop()
        try {
            $children = @($directory.GetFileSystemInfos())
        } catch {
            return "the entries below $Path cannot be listed ($($_.Exception.Message))"
        }
        foreach ($child in $children) {
            $shown = ConvertFrom-PwshPyLongPath -Path $child.FullName
            if (($child.Attributes -band [IO.FileAttributes]::ReparsePoint) -and [string]$child.LinkType -in @('SymbolicLink', 'Junction')) {
                # As Get-PwshPyLinkDistrust judges a link, read through the extended form.
                try {
                    $security = Get-Acl -LiteralPath $child.FullName
                } catch {
                    return "the ACL of $shown cannot be read ($($_.Exception.Message))"
                }
                $why = Get-PwshPyAclDistrust -Path $shown -Rights $PwshPyAncestorWriteRights -Security $security -Trusted $trusted
                if (-not $why) { $why = Get-PwshPyTreeLinkDistrust -Link $child -Shown $shown -Tree $Path -Roots $roots }
            } else {
                $isDirectory = $child -is [IO.DirectoryInfo]
                try {
                    $security = Read-PwshPySecurity -Item $child
                } catch {
                    return "the ACL of $shown cannot be read ($($_.Exception.Message))"
                }
                $key = [string]$isDirectory + '|' + $security.GetSecurityDescriptorSddlForm($sections)
                $why = $verdicts[$key]
                if ($null -eq $why) {
                    $rights = if ($isDirectory) { $PwshPyDirectoryWriteRights } else { $PwshPyFileWriteRights }
                    $why = Get-PwshPyAclDistrust -Path $shown -Rights $rights -Security $security -Trusted $trusted
                    # A refusal names its path, so only an acceptance is kept for the others.
                    if (-not $why) { $verdicts[$key] = '' }
                }
                # Children only (Get-PwshPyUvCacheDistrust): the directories in $Path are judged, not entered.
                if ($isDirectory -and -not $ChildrenOnly) { $stack.Push([IO.DirectoryInfo]$child) }
            }
            if ($why) { return $why }
        }
    }
    return ''
}

function Get-PwshPyPythonTreeDistrust {
    param([string] $Path)

    # Why an entry below uv's managed-Python directory $Path (which exists) may not be run or read
    # elevated, or ''. `uv python find` runs every install it considers there, and each interpreter
    # reads its own standard library and site-packages as it starts (a .pth there runs code), so a file
    # or directory another account can modify anywhere below is as bad as the directory itself
    # (measured with uv 0.13: a .pth in a writable install's site-packages ran before any later check).
    # Each entry is judged like the directory holding uv; identical to the .sh runner on POSIX.
    if ($PwshPyOnWindows) { return (Get-PwshPyWindowsTreeDistrust -Path $Path) }
    return (Get-PwshPyPosixTreeDistrust -Path $Path)
}

function Get-PwshPyPythonDirDistrust {
    param([string] $Path)

    # Why uv's managed-Python directory $Path may not be searched elevated, or ''. `uv python find`
    # EXECUTES every interpreter it considers there to ask its version, so a .pth planted in one's
    # site-packages would run elevated before any check of the path uv answers (measured with uv
    # 0.13): the directory is judged before uv starts, as a uv is, itself and every directory above
    # it (Get-PwshPyDirChainDistrust), and then everything below it (Get-PwshPyPythonTreeDistrust). One
    # that does not exist yet holds no install yet.
    $why = Get-PwshPyDirChainDistrust -Path $Path
    if ($why -or -not (Test-Path -LiteralPath $Path)) { return $why }
    return (Get-PwshPyPythonTreeDistrust -Path $Path)
}

function Get-PwshPyDirChainDistrust {
    param([string] $Path)

    # Why the directory $Path, or a directory above it, lets an account other than the trusted ones add,
    # remove, rename or redirect an entry, or ''. Nothing below $Path is judged. One that does not exist
    # yet is judged by the nearest one that does, where the program that needs it will create it.
    $directory = $Path
    while (-not (Test-Path -LiteralPath $directory)) {
        $parent = [IO.Path]::GetDirectoryName($directory)
        if (-not $parent) { break }
        $directory = $parent
    }
    if ($directory -eq [IO.Path]::GetPathRoot($directory)) {
        # A root is judged here without the walk, so the walk's network rule is asked for too.
        $why = Get-PwshPyNetworkDistrust -Path $directory
        if (-not $why) { $why = Get-PwshPyLeafDistrust -Path $directory -Directory $true }
        return $why
    }
    return (Get-PwshPyUvDistrust -Path $directory -Directory $true)
}

function Get-PwshPyUvCacheDistrust {
    param([string] $Path)

    # Why an elevated run must not hand uv the cache directory $Path, or '' ([430]). uv keeps built
    # wheels and the script's environments there and runs them elevated, so whoever can add, swap or
    # rename an entry of the directory, or of one above it, decides what runs. The directory and every
    # one above it are judged (Get-PwshPyDirChainDistrust), then the entries directly in it, uv's buckets
    # (archive-v0, wheels-v5, environments-v2, a few dozen), as the entries below uv's managed-Python
    # directory are: a bucket with an entry of its own for another account is refused too. Nothing
    # deeper is judged: an account's uv cache holds hundreds of thousands of entries (listing 492,528
    # took 58 s on Windows PowerShell 5.1), and with the cache, the directories above it and its buckets
    # clean, only an account that may change their DACLs (the owner, an administrator) can give another
    # account rights deeper.
    $why = Get-PwshPyDirChainDistrust -Path $Path
    if ($why -or -not (Test-Path -LiteralPath $Path)) { return $why }
    if ($PwshPyOnWindows) { return (Get-PwshPyWindowsTreeDistrust -Path $Path -ChildrenOnly $true) }
    return (Get-PwshPyPosixTreeDistrust -Path $Path -ChildrenOnly $true)
}

function Get-PwshPyCacheDistrust {
    param([string] $Path)

    # Why an elevated run must not unpack into, or run the script from, the cache directory $Path (an
    # absolute path), or '' ([98]). The tree is verified against its hashes and executed later, so an
    # account that can write the directory, or rename one above it, could swap a file between the check
    # and uv reading it; and an unpack removes and rewrites the directory with elevated rights. Its root
    # is whatever PWSHPY_PACK_CACHE, LOCALAPPDATA or XDG_CACHE_HOME the caller set, so it is judged like
    # uv's managed-Python directory: itself, every directory above it and every entry below it, or,
    # before the first unpack, the nearest directory that exists.
    return (Get-PwshPyPythonDirDistrust -Path $Path)
}

function Initialize-PwshPyAdminOnlyDirectory {
    param([string] $Path)

    # Windows: creates $Path so that only SYSTEM and Administrators can reach it, owned by Administrators,
    # its DACL protected (nothing is inherited from above, not even a grant made there later) and
    # inherited by everything made in it. The permissions are part of the create, so no moment exists in
    # which another account can read it; one that is there already is left as it is, for the caller to
    # judge. SDDL's SY and BA are SIDs whatever the language of Windows. A missing directory above it is
    # made first and plainly: .NET Framework would give those the same permissions.
    $security = New-Object Security.AccessControl.DirectorySecurity
    $security.SetSecurityDescriptorSddlForm('O:BAD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)')
    $null = [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($Path))
    if ($PSVersionTable.PSEdition -ne 'Core') {
        $null = [IO.Directory]::CreateDirectory($Path, $security)
    } else {
        [IO.FileSystemAclExtensions]::Create((New-Object IO.DirectoryInfo $Path), $security)
    }
}

function Get-PwshPyAdminOnlyDistrust {
    param([string] $Path)

    # Windows: why an elevated run must not cache in its own directory $Path, or ''. Makes the directory
    # when it is missing (the caller judged the ones above it). What is cached there, an unpacked script,
    # a private wheel, a git checkout, was out of every other account's reach in the running account's
    # profile, and Program Files lets Users read, so the directory must name SYSTEM and Administrators
    # alone. One another account can read is refused, not tightened: what is in it may have been read
    # already, an entry below it may carry a grant of its own that new permissions above do not take
    # away, and rewriting a tree means passing every link in it. A link is refused whatever it points
    # to, so nothing here follows one. No released runner made it readable, so only an administrator's
    # own mkdir gets here.
    if (-not (Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue)) {
        try {
            Initialize-PwshPyAdminOnlyDirectory -Path $Path
        } catch {
            return "it cannot be created ($($_.Exception.Message))"
        }
    }
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    if ($item -isnot [IO.DirectoryInfo]) { return 'it is not a directory' }
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { return 'it is a link' }
    try {
        $security = Read-PwshPySecurity -Item $item
    } catch {
        return "its ACL cannot be read ($($_.Exception.Message))"
    }
    $sidType = [Security.Principal.SecurityIdentifier]
    $readers = @('S-1-5-18', 'S-1-5-32-544')
    # An owner may always rewrite the ACL. An inherit-only entry counts too: it opens what is made below.
    $owner = [string]$security.GetOwner($sidType)
    if ($readers -notcontains $owner) { return "it is owned by $owner" }
    # Every one is named: the first entry below Program Files is TrustedInstaller's, not the Users' one.
    $others = New-Object System.Collections.Generic.List[string]
    foreach ($rule in $security.GetAccessRules($true, $true, $sidType)) {
        if ($rule.AccessControlType -ne [Security.AccessControl.AccessControlType]::Allow) { continue }
        $sid = $rule.IdentityReference.Value
        if ($readers -notcontains $sid -and -not $others.Contains($sid)) { $others.Add($sid) }
    }
    if ($others.Count) { return "it lets $($others -join ', ') read it" }
    return ''
}

function Assert-PwshPyAdminOnly {
    param([string] $Path, [string] $Name)

    # Exits 127 when an elevated Windows run may not cache in $Path, $Name in the message.
    $why = Get-PwshPyAdminOnlyDistrust -Path $Path
    if (-not $why) { return }
    Write-PwshPyFailure "pwshpy: refusing $Name ${Path}: $why (an elevated run keeps scripts, wheels and git checkouts there, so only SYSTEM and Administrators may read it): remove it and run again elevated, which creates it that way"
    exit 127
}

function Assert-PwshPyCacheTrusted {
    param([string] $Path)

    # Exits 127 when an elevated run may not use the cache directory $Path (Get-PwshPyCacheDistrust).
    $why = Get-PwshPyCacheDistrust -Path $Path
    if (-not $why) { return }
    if ($PwshPyOnWindows) {
        $remedy = 'set PWSHPY_PACK_CACHE to a directory only this account, SYSTEM and Administrators can modify, or take every other account''s write access off the path named above'
    } else {
        $remedy = 'set PWSHPY_PACK_CACHE to a directory only root can modify, or make the path named above root''s alone (chown -R root, chmod -R go-w on it)'
    }
    Write-PwshPyFailure "pwshpy: refusing the cache directory ${Path}: $why (an elevated run unpacks and runs the script only from a directory no other account can modify, nor anything below it): $remedy"
    exit 127
}

function Resolve-PwshPyManagedPython {
    param([string] $Uv)

    # The uv-managed Python an elevated run hands `uv run --python`; exits when there is none it may
    # run. uv run probes a .venv in its working directory and EVERY directory above it, and under
    # only-managed even runs the script on that venv's python (measured with uv 0.13.0), so neither
    # the caller's directory nor any ancestor of the anchor may decide: C:\ lets any authenticated
    # user create C:\.venv above System32. `uv python find --system` probes no .venv at all, and
    # `--python <path>` stops uv run probing. None found: installed the way uv run would download one
    # (not when UV_PYTHON_DOWNLOADS is never or manual, where uv run would not either), then found
    # again. The path must pass the same check as uv itself.
    $find = @('find', '--system', '--python-preference', 'only-managed')
    $found = Invoke-PwshPyUvPython -Uv $Uv -Arguments $find
    if ($found.Code -ne 0) {
        if (@('never', 'manual') -contains [string]$env:UV_PYTHON_DOWNLOADS) {
            Write-PwshPyFailure $found.Err
            exit $found.Code
        }
        # --no-bin and --no-registry: uv run's own download neither links a pythonX.Y into
        # ~/.local/bin nor registers the install in the Windows registry, so neither does this.
        $install = @('install', '--no-bin')
        if ($PwshPyOnWindows) { $install += '--no-registry' }
        $installed = Invoke-PwshPyUvPython -Uv $Uv -Arguments $install
        if ($installed.Err) { Write-PwshPyNotice $installed.Err }
        if ($installed.Code -ne 0) { exit $installed.Code }
        $found = Invoke-PwshPyUvPython -Uv $Uv -Arguments $find
        if ($found.Code -ne 0) {
            Write-PwshPyFailure $found.Err
            exit $found.Code
        }
    }
    $python = $found.Out
    if (-not (Test-PwshPyAbsolutePath -Path $python)) {
        Write-PwshPyFailure "pwshpy: uv named no absolute path for its Python: $python"
        exit 70
    }
    $why = Get-PwshPyUvDistrust -Path $python
    if ($why) {
        Write-PwshPyFailure "pwshpy: refusing the Python uv found at ${python}: $why (an elevated run only runs a Python no other account can modify): $(Get-PwshPyPythonRemedy -Why $why)"
        exit 127
    }
    return $python
}

function Get-PwshPyAnchoredUvArg {
    param([string] $CallerDirectory)

    # The uv args with each relative --with path made absolute against the caller's directory: the
    # value's head (a 'name @ ', or nothing) stays, the directory goes in front of the relative tail.
    $prefix = $CallerDirectory.TrimEnd('\', '/') + [IO.Path]::DirectorySeparatorChar
    $anchored = New-Object System.Collections.Generic.List[string]
    for ($index = 0; $index -lt $PwshPyUvArgs.Count; $index++) {
        $value = [string]$PwshPyUvArgs[$index]
        $relative = [string]$PwshPyUvArgsRelative[$index]
        if (-not $relative) { $anchored.Add($value); continue }
        $anchored.Add($value.Substring(0, $value.Length - $relative.Length) + $prefix + $relative)
    }
    return $anchored.ToArray()
}

function Get-PwshPyCallerDirectory {
    # The directory the packed script must run in: PowerShell's current FileSystem location, which a
    # relaunched elevated child has set from the -PwshPyRelayCwd its parent handed over ([290]).
    return (Get-Location -PSProvider FileSystem).ProviderPath
}

function Clear-PwshPyInterpreterVariable {
    # Drops each interpreter variable that is set, naming it on stderr, so a run that ignored it says why.
    # Removed through the Env: drive, not [Environment]::SetEnvironmentVariable($name, $null): on pwsh
    # 7.6 for Linux that leaves the variable in a child's environment as an empty string (measured),
    # which uv does not read as unset for every variable.
    foreach ($name in $PwshPyInterpreterVariables) {
        if ($null -eq [Environment]::GetEnvironmentVariable($name)) { continue }
        # $pythonHome, not $home, which PowerShell keeps for itself and refuses to assign.
        $pythonHome = 'the running account''s own data directory'
        if ($PwshPyOnWindows) { $pythonHome = 'pwshpy''s machine folder' }
        Write-PwshPyNotice "pwshpy: ignoring ${name}: an elevated run only runs a uv-managed Python from $pythonHome"
        Remove-Item -LiteralPath "Env:$name"
    }
    foreach ($name in $PwshPyLibraryVariables) {
        if ($null -eq [Environment]::GetEnvironmentVariable($name)) { continue }
        Write-PwshPyNotice "pwshpy: ignoring ${name}: an elevated run runs the Python with its own library paths and no user site-packages"
        Remove-Item -LiteralPath "Env:$name"
    }
    # Without PYTHONUSERBASE the user site-packages comes from APPDATA (Windows) or HOME (POSIX, which
    # some sudo setups keep), so a .pth the caller put there would run elevated (measured): off.
    Set-Item -LiteralPath 'Env:PYTHONNOUSERSITE' -Value '1'
    foreach ($name in $PwshPyUvSourceVariables) {
        if ($null -eq [Environment]::GetEnvironmentVariable($name)) { continue }
        Write-PwshPyNotice "pwshpy: ignoring ${name}: an elevated run lets uv use its defaults for package sources, archive checks, caches and env files"
        Remove-Item -LiteralPath "Env:$name"
    }
    foreach ($name in $PwshPyNetworkVariables) {
        if ($null -eq [Environment]::GetEnvironmentVariable($name)) { continue }
        Write-PwshPyNotice "pwshpy: ignoring ${name}: an elevated run lets uv connect with its own defaults: no proxy, its built-in certificate roots, no keyring, no git-lfs"
        Remove-Item -LiteralPath "Env:$name"
    }
    # git, which uv runs for a git source (a PEP 723 dependency or a --with value), reads every GIT_
    # variable: GIT_CONFIG_COUNT with GIT_CONFIG_KEY_n/GIT_CONFIG_VALUE_n sets any config key (a
    # core.fsmonitor command ran from uv's git fetch, measured with uv 0.13 and git 2.53), and
    # GIT_SSH_COMMAND, GIT_PROXY_COMMAND, GIT_EXEC_PATH, GIT_ASKPASS or GIT_SSL_CAINFO name a command to
    # run or a CA to trust. Dropped by prefix, so a variable a later git adds is gone too, with
    # SSH_ASKPASS: git runs it for a password when GIT_ASKPASS and core.askPass are unset (it ran on an
    # HTTP 401 from uv's git fetch, measured). The credential helper git runs on an authentication
    # challenge reads its own: Git Credential Manager (Git for Windows' default helper) every GCM_
    # variable (its docs/environment.md; GCM_GPG_PATH names the gpg it runs, GCM_PLAINTEXT_STORE_PATH
    # and GCM_DPAPI_STORE_PATH the directory it reads credentials from, GCM_CREDENTIAL_STORE which
    # store), dropped by prefix too, and PASSWORD_STORE_DIR, the directory its gpg store reads (its
    # docs/credstores.md). Windows matches the prefixes in any case, as its environment does
    # (Git_Ssh_Command is GIT_SSH_COMMAND there); POSIX only in upper case, as the .sh runner.
    $gitNames = @(foreach ($variable in @(Get-ChildItem -LiteralPath 'Env:')) {
        $name = $variable.Name
        $isGit = if ($PwshPyOnWindows) {
            $name -like 'GIT_*' -or $name -like 'GCM_*'
        } else {
            $name -clike 'GIT_*' -or $name -clike 'GCM_*'
        }
        if ($isGit) { $name }
    })
    foreach ($name in $gitNames + @('SSH_ASKPASS', 'PASSWORD_STORE_DIR')) {
        if ($null -eq [Environment]::GetEnvironmentVariable($name)) { continue }
        Write-PwshPyNotice "pwshpy: ignoring ${name}: an elevated run lets uv run git with none of the caller's git or credential-helper settings"
        Remove-Item -LiteralPath "Env:$name"
    }
}

function Get-PwshPyPasswdHome {
    param([string] $Entry, [string] $Uid)

    # The home in one passwd entry, or '' when the entry is not this uid's or names no absolute home.
    # It is the second-to-last field both in the 7-field passwd form and in the 10-field
    # master.passwd form BSD's id -P prints.
    $fields = ([string]$Entry).Trim() -split ':'
    if ($fields.Count -lt 7 -or $fields[2] -ne $Uid) { return '' }
    $accountHome = $fields[$fields.Count - 2]
    if (-not $accountHome.StartsWith('/')) { return '' }
    return $accountHome
}

function Get-PwshPyPasswdAnswer {
    param([string] $FilePath, [string[]] $ArgumentList)

    # The lines one passwd source prints (getent, id -P), or none when it cannot run: GNU id has no
    # -P, and a source that fails is simply not an answer - the next source is asked, and no answer
    # at all makes Get-PwshPyAccountHome throw.
    try {
        return @(. (ConvertTo-PwshPyNativeCall -FilePath $FilePath -ArgumentList $ArgumentList -StderrPath '/dev/null'))
    } catch {
        return @()
    }
}

function Get-PwshPyMachineHome {
    # Windows: the folder every elevated run on this machine keeps what it runs from,
    # <Program Files>\Common Files\pwshpy (the pack cache, uv's cache, uv's managed Pythons and the empty
    # git configuration file), as a root run on POSIX keeps them below root's own home. Not the running
    # account's profile: another account can be given write access there (an app's sandbox group was
    # granted Modify on AppData, Local and Roaming, and granted it again when it was taken away, measured
    # on Windows 11), and the trust rule then refuses every elevated run (user decision: an admin-only
    # folder, the rule unchanged). Below Program Files, because a standard user can create nothing there
    # (Users may read and execute, measured): a folder there was made by an administrator, SYSTEM or
    # TrustedInstaller, never planted first by another account, and what an elevated run creates in it
    # inherits those permissions and is owned by Administrators (measured with an elevated token), so it
    # passes the trust rule as it is and serves every administrator. Not %ProgramData%: Users may create
    # folders there and its subfolders inherit that right (measured), so a folder made first by a user
    # would be the user's, and one made by an administrator is refused for Users' create right. In Common
    # Files, not in Program Files itself: until the first run made the folder, the rule judges the nearest
    # directory that exists and, as strictly, the one holding it, which for Program Files is the drive's
    # root, where every signed-in account may create folders (measured: refused with 127); for Common Files
    # it is Program Files. Asked of the system (Environment.GetFolderPath), never the CommonProgramFiles
    # variable, which is the caller's to set; a 32-bit host is answered with the folder below Program Files
    # (x86), admin-only too. No answer throws: a guessed directory would be one the caller could create.
    # Nothing is created here (-PwshPyInfo asks for it too): the caches' checks, the empty file's check
    # and uv create what they need, each where the trust rule passed first. Users can read what inherits
    # the folder's permissions (uv's Pythons, the empty file: nothing private, and a program the script
    # starts without the administrator rights can still run that Python); the two caches are closed to
    # them (Get-PwshPyAdminOnlyDistrust).
    $known = [Environment]::GetFolderPath([Environment+SpecialFolder]::CommonProgramFiles)
    if (-not $known -or -not (Test-PwshPyAbsolutePath -Path $known)) {
        throw 'cannot read the CommonProgramFiles known folder'
    }
    return (Join-Path $known 'pwshpy')
}

function Get-PwshPyElevatedDataHome {
    # The directory an elevated run keeps uv's managed Pythons below (<it>/uv/python) and, on Windows,
    # its empty git configuration file, asked of the system rather than of the environment: APPDATA,
    # HOME and XDG_DATA_HOME are whatever the caller or the service that started it set. Windows: the
    # machine folder (Get-PwshPyMachineHome). POSIX: the running account's <home>/.local/share, the
    # home from the passwd database (Get-PwshPyAccountHome).
    if ($PwshPyOnWindows) { return (Get-PwshPyMachineHome) }
    return ((Get-PwshPyAccountHome) + '/.local/share')
}

function Get-PwshPyElevatedCacheHome {
    # The directory an elevated run keeps uv's cache (Windows <it>\uv\cache, POSIX <it>/uv) and its pack
    # cache (<it>/pwshpy-pack) below, asked of the system for the reason the data directory is: Windows
    # the machine folder (Get-PwshPyMachineHome), POSIX the running account's <home>/.cache from the
    # passwd database. LOCALAPPDATA, XDG_CACHE_HOME and HOME are the caller's to set.
    if ($PwshPyOnWindows) { return (Get-PwshPyMachineHome) }
    return ((Get-PwshPyAccountHome) + '/.cache')
}

function Get-PwshPyEmptyFileDistrust {
    param([string] $Path)

    # Why $Path cannot serve an elevated run as an empty file no other account can change, or ''. Makes
    # the directory (the machine folder, which an unpack below PWSHPY_PACK_CACHE has not made) and the
    # file when they are missing. Each directory is judged before anything is
    # created in it: the one above (Common Files), so the directory is only ever created
    # where no other account can add, swap or redirect an entry ([131]: a link on the way would have it
    # created at the link's target first), then the directory itself before the file. An existing entry
    # is never truncated or deleted (a link there could point at any file the elevated account may
    # write). A link, a directory or a file with content in its place is refused: only an account
    # trusted with the directory can have put it there, and removing it is left to that account. A
    # create that fails (a file where the directory belongs, an entry Get-Item does not see) is a
    # reason too, so the caller refuses with its remedy rather than stopping on the exception.
    $directory = [IO.Path]::GetDirectoryName($Path)
    $why = Get-PwshPyUvDistrust -Path ([IO.Path]::GetDirectoryName($directory)) -Directory $true
    if ($why) { return $why }
    try {
        $null = [IO.Directory]::CreateDirectory($directory)
    } catch {
        return "$directory cannot be created ($($_.Exception.Message))"
    }
    $why = Get-PwshPyUvDistrust -Path $directory -Directory $true
    if ($why) { return $why }
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    if (-not $item) {
        $failure = 'it is not there after its creation'
        try {
            # CreateNew: fails rather than open whatever appeared at the path since it was looked at.
            [IO.File]::Open($Path, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write).Dispose()
        } catch {
            $failure = $_.Exception.Message
        }
        # Looked at again whether the create worked or not: on Windows the folder is the machine's, and
        # another elevated run may have created the file between the look above and the create, which
        # then fails; that file is judged like one found here.
        $item = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
        if (-not $item) { return "$Path cannot be created ($failure)" }
    }
    if ($item.LinkType -or $item.PSIsContainer) { return "$Path is not a plain file" }
    if ($item.Length -ne 0) { return "$Path is not empty" }
    return (Get-PwshPyUvDistrust -Path $Path)
}

function Get-PwshPyAccountHome {
    param([string] $Uid = (Get-PwshPyEuid))

    # POSIX: the home of the account $Uid (default: the one this run is; no trailing slash, '' for /),
    # from the passwd database: getent asks every name service (Linux), id -P is the BSD and macOS form
    # (it prints the running account's entry, so it answers only for that uid), and /etc/passwd itself
    # lists root everywhere; the tools come from the fixed helper directories, never from PATH. No
    # answer throws: a guessed directory would be one the caller could create.
    $answers = New-Object System.Collections.Generic.List[string]
    foreach ($directory in ($PwshPyFixedPath -split ':')) {
        $getent = "$directory/getent"
        if (-not (Test-Path -LiteralPath $getent -PathType Leaf)) { continue }
        $answers.AddRange([string[]]@(Get-PwshPyPasswdAnswer -FilePath $getent -ArgumentList @('passwd', $uid)))
        break
    }
    foreach ($id in $PwshPyFixedIds) {
        if (-not (Test-Path -LiteralPath $id -PathType Leaf)) { continue }
        $answers.AddRange([string[]]@(Get-PwshPyPasswdAnswer -FilePath $id -ArgumentList @('-P')))
        break
    }
    if (Test-Path -LiteralPath '/etc/passwd' -PathType Leaf) { $answers.AddRange([IO.File]::ReadAllLines('/etc/passwd')) }
    foreach ($answer in $answers) {
        $accountHome = Get-PwshPyPasswdHome -Entry $answer -Uid $uid
        if ($accountHome) { return $accountHome.TrimEnd('/') }
    }
    throw "cannot read the home directory of uid $uid from the passwd database"
}

function Get-PwshPySudoCommandPrefix {
    # POSIX: the words between `sudo -n` and pwsh's own path in the -PwshPyElevate relaunch, and in the
    # no-password probe before it, which runs the same command ([280] option A, user decision): one
    # list, so the two cannot drift apart. pwsh creates its cache below HOME and puts the module
    # directory below it first in its module path before any line of this file runs, and sudo -E or
    # env_keep hand root the caller's HOME (and PSModulePath), so root's pwsh made root-owned files in
    # the caller's ~/.cache/powershell and loaded modules from a directory the caller writes ([220],
    # measured). So sudo runs the fixed stub ($PwshPySudoStub) with $PwshPySudoShell: inside sudo's own
    # environment it records each hand-over name sudo passed, and unsets the record of each it did not,
    # so the script sees what sudo gave it, as before (user decision: match sudo's own view); then it
    # points HOME and the XDG directories pwsh reads at the home of the account sudo runs it as, from
    # the passwd database, drops PSModulePath (pwsh recomputes its default) and execs pwsh. HOME is
    # never unset: pwsh then takes a fixed directory below /tmp for its home, which any account can
    # create first (measured). The home travels as an argument, never inside the stub's text, so no
    # value is ever read as shell code. Throws when it cannot name the home or find the shell.
    $targetHome = Get-PwshPyAccountHome -Uid $PwshPySudoTargetUid
    if (-not (Test-Path -LiteralPath $PwshPySudoShell -PathType Leaf)) { throw "no $PwshPySudoShell" }
    # A home of / is '' here, as for the account cache home; the stub makes the directories /.cache etc.
    $homeValue = if ($targetHome) { $targetHome } else { '/' }
    return @($PwshPySudoShell, '-c', $PwshPySudoStub, 'pwshpy-relaunch', $homeValue)
}

function Get-PwshPyMappedUncPath {
    param([string] $Path)

    # Windows: the UNC spelling of a $Path on a drive letter mapped to a share (net use, a logon
    # script), or ''. Only ever NAMED to the user, never switched to ([330], user decision): from a UNC
    # directory an elevated cmd.exe silently works in C:\Windows and a bare program name finds an
    # executable on the share (both measured), so an elevated run goes there only by the caller's own
    # choice. A letter stays the child's first try: under EnableLinkedConnections it is visible there.
    if ($Path -notmatch '^([A-Za-z]):(\\.*)?$') { return '' }
    $letter = $Matches[1]
    $rest = $Matches[2]
    $drive = Get-PSDrive -Name $letter -PSProvider FileSystem -ErrorAction SilentlyContinue
    if ($null -eq $drive -or -not ([string]$drive.DisplayRoot).StartsWith('\\')) { return '' }
    return ([string]$drive.DisplayRoot).TrimEnd('\') + $rest
}

function Invoke-PwshPyRelayedProgram {
    param([string] $FilePath, [string[]] $ArgumentList, [string] $StdoutPath, [string] $StderrPath)

    # Runs the program with its stdout and stderr copied byte for byte into the relay files, every
    # read written through at once, and returns its exit code. Not PowerShell's own redirection: under
    # pwsh 7 a native command's redirected output reached the files only when it exited, and Windows
    # PowerShell 5.1 decoded it with the console code page (a UTF-8 'ae' umlaut arrived as two OEM
    # characters) and, under 'Stop', ended the run at the first stderr line (all measured). Its stdin
    # is not redirected, so it stays this child's console. The relay files are created once the
    # program started, so a start that fails leaves no .out, as a refused runner does.
    $startInfo = New-Object System.Diagnostics.ProcessStartInfo
    $startInfo.FileName = $FilePath
    # ArgumentList passes each word as it is where it exists (.NET Core, pwsh 7); the .NET Framework
    # under Windows PowerShell 5.1 has only the flat command line.
    if ($null -ne $startInfo.PSObject.Properties['ArgumentList']) {
        foreach ($argument in $ArgumentList) { $startInfo.ArgumentList.Add($argument) }
    } else {
        $startInfo.Arguments = Join-PwshPyCommandLine -Arguments $ArgumentList
    }
    $startInfo.WorkingDirectory = (Get-Location -PSProvider FileSystem).ProviderPath
    $startInfo.UseShellExecute = $false
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = $true
    try {
        $process = [System.Diagnostics.Process]::Start($startInfo)
    } catch {
        Write-PwshPyFailure "pwshpy: the elevated child failed before running the script: cannot start ${FilePath}: $($_.Exception.Message)"
        exit 70
    }
    # A buffer of one byte writes every read through to the file, so the parent sees it at once.
    $share = [IO.FileShare]'ReadWrite, Delete'
    $out = New-Object IO.FileStream($StdoutPath, [IO.FileMode]::Create, [IO.FileAccess]::Write, $share, 1)
    $err = New-Object IO.FileStream($StderrPath, [IO.FileMode]::Create, [IO.FileAccess]::Write, $share, 1)
    try {
        $copies = [Threading.Tasks.Task[]]@(
            $process.StandardOutput.BaseStream.CopyToAsync($out),
            $process.StandardError.BaseStream.CopyToAsync($err)
        )
        $process.WaitForExit()
        [Threading.Tasks.Task]::WaitAll($copies)
    } finally {
        $out.Dispose()
        $err.Dispose()
    }
    return $process.ExitCode
}

function Get-PwshPyRelayReader {
    param([string] $Path, [bool] $ToError)

    # One relay file the elevated child writes while the parent reads it: where it is, how far it has
    # been read, the decoder holding a character cut across two reads, and what was seen of it (the
    # post-exit diagnosis tells a missing file from an empty one).
    return @{ Path = $Path; ToError = $ToError; Position = [long]0; Decoder = $null; Seen = $false; HasText = $false }
}

function Get-PwshPyRelayEncoding {
    param([byte[]] $Bytes, [int] $Count, [bool] $Final)

    # The encoding of a relay file from its first bytes, and the length of its byte order mark:
    # Windows PowerShell 5.1's redirection writes UTF-16LE with a BOM, pwsh 7 and the child's own
    # failure text UTF-8 without one. $null while the bytes so far could still be the start of a BOM
    # (a read can end inside one); the last read decides with what there is.
    if ($Count -ge 2 -and $Bytes[0] -eq 0xFF -and $Bytes[1] -eq 0xFE) { return @([Text.Encoding]::Unicode, 2) }
    if ($Count -ge 2 -and $Bytes[0] -eq 0xFE -and $Bytes[1] -eq 0xFF) { return @([Text.Encoding]::BigEndianUnicode, 2) }
    if ($Count -ge 3 -and $Bytes[0] -eq 0xEF -and $Bytes[1] -eq 0xBB -and $Bytes[2] -eq 0xBF) { return @((New-Object Text.UTF8Encoding $false), 3) }
    if (-not $Final) {
        if ($Count -eq 0) { return $null }
        if ($Count -eq 1 -and ($Bytes[0] -eq 0xFF -or $Bytes[0] -eq 0xFE -or $Bytes[0] -eq 0xEF)) { return $null }
        if ($Count -eq 2 -and $Bytes[0] -eq 0xEF -and $Bytes[1] -eq 0xBB) { return $null }
    }
    return @((New-Object Text.UTF8Encoding $false), 0)
}

function Read-PwshPyRelayText {
    param([hashtable] $Reader, [bool] $Final)

    # The text the child added to its relay file since the last call, '' when there is none yet. The
    # file is opened for each read and closed again, sharing read, write and delete, so the child can
    # create, append to and truncate it at any time; a file not there yet is simply nothing yet. The
    # decoder is kept between reads, so a character split across two reads (two of UTF-16LE's bytes,
    # three of a UTF-8 sequence) arrives whole; the last read ($Final, after the child exited) flushes it.
    try {
        $stream = [IO.File]::Open($Reader.Path, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]'ReadWrite, Delete')
    } catch [IO.FileNotFoundException] {
        return ''
    } catch [IO.DirectoryNotFoundException] {
        return ''
    } catch [IO.IOException] {
        # Held by the writer in a way that keeps readers out for the moment: try again next time.
        if ($Final) { throw }
        return ''
    }
    try {
        $Reader.Seen = $true
        $length = $stream.Length
        # Shorter than what was read already: the child rewrote the file, so it starts over, BOM included.
        if ($length -lt $Reader.Position) {
            $Reader.Position = [long]0
            $Reader.Decoder = $null
        }
        $count = [int]($length - $Reader.Position)
        $bytes = New-Object byte[] $count
        $read = 0
        if ($count -gt 0) {
            [void]$stream.Seek($Reader.Position, [IO.SeekOrigin]::Begin)
            while ($read -lt $count) {
                $chunk = $stream.Read($bytes, $read, $count - $read)
                if ($chunk -le 0) { break }
                $read += $chunk
            }
        }
    } finally {
        $stream.Dispose()
    }
    $offset = 0
    if ($null -eq $Reader.Decoder) {
        $detected = Get-PwshPyRelayEncoding -Bytes $bytes -Count $read -Final $Final
        # Too few bytes to tell the encoding: leave them in the file for the next read.
        if ($null -eq $detected) { return '' }
        $Reader.Decoder = $detected[0].GetDecoder()
        $offset = $detected[1]
    }
    $Reader.Position += $read
    $chars = New-Object char[] ($Reader.Decoder.GetCharCount($bytes, $offset, $read - $offset, $Final))
    $decoded = $Reader.Decoder.GetChars($bytes, $offset, $read - $offset, $chars, 0, $Final)
    if ($decoded -eq 0) { return '' }
    $Reader.HasText = $true
    return (New-Object string ($chars, 0, $decoded))
}

function Get-PwshPyRelaySpinner {
    # What the parent shows while the elevated child writes nothing new: a spinner frame at the start
    # of an empty console line, so a long silent step (uv installing a dependency) does not look hung.
    # Only on a console: redirected stdout is someone's data, and a frame there would corrupt it.
    # Text the parent prints moves the cursor, so it tracks whether the last character it wrote to the
    # console ended a line; a line the script left open is never drawn over.
    return @{
        Enabled = -not [Console]::IsOutputRedirected
        ErrorOnConsole = -not [Console]::IsErrorRedirected
        AtLineStart = $true
        Shown = $false
        Frame = -1
        Quiet = [Diagnostics.Stopwatch]::StartNew()
    }
}

function Show-PwshPyRelaySpinner {
    param([hashtable] $Spinner)

    # After about a second without new text, one ASCII frame (| / - \) every 200 ms, written over the
    # previous one with a carriage return.
    if (-not $Spinner.Enabled -or -not $Spinner.AtLineStart) { return }
    $elapsed = $Spinner.Quiet.ElapsedMilliseconds
    if ($elapsed -lt 1000) { return }
    $frame = [int][Math]::Floor(($elapsed - 1000) / 200) % 4
    if ($Spinner.Shown -and $frame -eq $Spinner.Frame) { return }
    [Console]::Out.Write("`r" + '|/-\'[$frame])
    [Console]::Out.Flush()
    $Spinner.Shown = $true
    $Spinner.Frame = $frame
}

function Hide-PwshPyRelaySpinner {
    param([hashtable] $Spinner)

    # Erases the frame and leaves the cursor at the start of the line, where the next text goes.
    if (-not $Spinner.Shown) { return }
    [Console]::Out.Write("`r `r")
    [Console]::Out.Flush()
    $Spinner.Shown = $false
    $Spinner.Frame = -1
}

function Get-PwshPyRelaySink {
    # Where the parent writes the text it relays ([440]). On a console, through PowerShell as ever. To
    # a redirected stream (a pipe, a file), as UTF-8 bytes on the raw stream: the console's own writers
    # encode with the console's output code page, so an 'ae' umlaut the script printed reached a caller
    # reading the pipe as one OEM byte (0x84 in code page 850, measured with pwsh 7 and 5.1). A run that
    # is not elevated hands the caller the script's own bytes, UTF-8 from Python 3.15 on (and in the
    # relay child, PYTHONUTF8), so the relay writes those. Not by setting [Console]::OutputEncoding: that
    # changes the console's code page, which stays changed in the caller's window after the run.
    $sink = @{ Out = $null; Err = $null; Encoding = (New-Object Text.UTF8Encoding $false) }
    if ([Console]::IsOutputRedirected) { $sink.Out = [Console]::OpenStandardOutput() }
    if ([Console]::IsErrorRedirected) { $sink.Err = [Console]::OpenStandardError() }
    return $sink
}

function Write-PwshPyRelayStep {
    param([hashtable[]] $Readers, [hashtable] $Spinner, [hashtable] $Sink, [bool] $Final)

    # Prints what the child added to each relay file since the last step, each where it went before
    # the relay was live: the script's stdout to stdout, the notices and its stderr to stderr. Notices
    # first within a step: they were written before the script started.
    $wrote = $false
    foreach ($reader in $Readers) {
        $text = Read-PwshPyRelayText -Reader $reader -Final $Final
        if (-not $text) { continue }
        Hide-PwshPyRelaySpinner -Spinner $Spinner
        if ($reader.ToError) { $raw = $Sink.Err } else { $raw = $Sink.Out }
        if ($null -ne $raw) {
            $bytes = $Sink.Encoding.GetBytes($text)
            $raw.Write($bytes, 0, $bytes.Length)
            $raw.Flush()
        } elseif ($reader.ToError) {
            [Console]::Error.Write($text)
        } else {
            Write-Host $text -NoNewline
        }
        if (-not $reader.ToError -or $Spinner.ErrorOnConsole) {
            $last = $text[$text.Length - 1]
            $Spinner.AtLineStart = ($last -eq "`n")
        }
        $wrote = $true
    }
    if ($wrote) {
        $Spinner.Quiet.Restart()
        return
    }
    if (-not $Final) { Show-PwshPyRelaySpinner -Spinner $Spinner }
}

function Invoke-PwshPyElevated {
    param([string[]] $ForwardArgs)

    # This function EXITS rather than returning a code, deliberately. A PowerShell function
    # returns everything written to the output stream, so returning a code from a function
    # that also runs a child would swallow the child's stdout into the return value and
    # print nothing. Exiting here keeps the child's output flowing straight to the console.
    #
    # A refused elevation exits 77 (EX_NOPERM), so a caller can tell it from the script's own
    # exit codes; the fixed stderr line covers a script that itself exits 77.
    $self = $PSCommandPath
    if (-not $PwshPyOnWindows) {
        # No sudo is a missing tool (127), not a refused elevation (77).
        if (-not (Get-Command sudo -CommandType Application -ErrorAction SilentlyContinue)) {
            [Console]::Error.WriteLine('pwshpy: sudo not found; cannot elevate')
            exit 127
        }
        # The relaunch starts pwsh with root's own home ([220], Get-PwshPySudoCommandPrefix);
        # without one it stops (70, as an elevated child that fails before the script), before sudo is
        # asked anything.
        try {
            $sudoPrefix = @(Get-PwshPySudoCommandPrefix)
        } catch {
            [Console]::Error.WriteLine("pwshpy: cannot elevate: $($_.Exception.Message)")
            exit 70
        }
        # A user sudo lets run the relaunch's own command without a password (a NOPASSWD rule) is asked
        # nothing ([280]): under sudo's default verifypw=all, -v wants a password unless EVERY rule of
        # the user is NOPASSWD, so beside Ubuntu's %sudo rule it asked for one the command does not
        # need, and without a terminal (or any password) the run was declined. The probe runs the same
        # command as the relaunch, the shell and its stub included (user decision, [280] option A),
        # word for word (ConvertTo-PwshPyNativeCall, as the relaunch below: a host path holding [ ] * ?
        # is never globbed into a sibling's), so a rule for some other program only, or for pwsh alone,
        # cannot pass it, and a probe that passes guarantees the relaunch is not refused; it prints
        # nothing, and its refusal is not an error of this run.
        $probeArgs = @('-n') + $sudoPrefix + @((Get-PwshPyHostPath), '-NoProfile', '-NonInteractive', '-Command', 'exit 0')
        . (ConvertTo-PwshPyNativeCall -FilePath 'sudo' -ArgumentList $probeArgs -StdoutPath '/dev/null' -StderrPath '/dev/null')
        if ($LASTEXITCODE -ne 0) {
            # Ask for the password with `sudo -v` first: sudo exits 1 when it refuses, which is also
            # an ordinary exit code of the script, so only asking separately tells the two apart.
            & sudo -v
            if ($LASTEXITCODE -ne 0) {
                [Console]::Error.WriteLine('pwshpy: elevation declined (sudo did not grant root)')
                exit 77
            }
            # Only the -v prompts ([136-sh]): the relaunch runs as sudo -n, which never asks, so a
            # sudo that keeps no credential after -v (timestamp_timeout=0) would prompt a second time
            # without -n. Such a setup is told by sudo -n -v failing, and declined like a refused prompt.
            & sudo -n -v
            if ($LASTEXITCODE -ne 0) {
                [Console]::Error.WriteLine('pwshpy: elevation declined (sudo keeps no credential after the password prompt, so it would ask again (timestamp_timeout=0))')
                exit 77
            }
        }
        # sudo keeps the console, so output and exit code flow back without a relay. A sudo that
        # grants -v but then refuses the command itself (sudoers allowing only -v) exits with that
        # sudo's own code, which no wrapper can tell from the script's.
        # Every word literal (ConvertTo-PwshPyNativeCall): the caller's '*' or '~' reaches the
        # script as typed, and a runner path holding '?' names this file, not a sibling it matches.
        # -PwshPyRelaunched marks the child as the relaunch, so it never relaunches again: a sudo that runs
        # it as an account other than root (sudoers runas_default) would otherwise ask sudo once more,
        # without end, in a file packed to elevate by default.
        $sudoArgs = @('-n') + $sudoPrefix + @((Get-PwshPyHostPath), '-NoProfile', '-File', $self, '-PwshPyRelaunched')
        if ($null -ne $ForwardArgs) { $sudoArgs += $ForwardArgs }
        . (ConvertTo-PwshPyNativeCall -FilePath 'sudo' -ArgumentList $sudoArgs)
        exit $LASTEXITCODE
    }

    $callerDirectory = (Get-Location -PSProvider FileSystem).ProviderPath
    # A UAC child cannot inherit this console and a shell-executed start cannot redirect its
    # streams, so the child writes them to files we replay here.
    $relay = Join-Path ([IO.Path]::GetTempPath()) ('pwshpy-pack-' + [Guid]::NewGuid().ToString('N'))
    # The caller's own -ExecutionPolicy Bypass lives only in its PSExecutionPolicyPreference
    # variable, and a UAC start builds the elevated environment fresh from the profile, so it
    # never reaches the child: on a default client (5.1 policy Restricted) the child would
    # refuse to load this file. The caller already chose to run it; Group Policy still wins.
    # The caller's directory goes on the command line too ([290]): Windows starts an elevated
    # powershell.exe (5.1, in System32) in System32 whatever the working directory set below says
    # (measured with a same-user UAC consent; pwsh.exe keeps it), so the child changes there itself
    # before anything else.
    $childArgs = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $self, '-PwshPyRelay', $relay, '-PwshPyRelayCwd', $callerDirectory)
    # What the child's refusal names if it cannot enter a mapped drive: it cannot read the mapping itself.
    $callerDirectoryUnc = Get-PwshPyMappedUncPath -Path $callerDirectory
    if ($callerDirectoryUnc) { $childArgs += @('-PwshPyRelayCwdUnc', $callerDirectoryUnc) }
    # Only a missing list is skipped: an empty-string argument is real and must reach the child.
    if ($null -ne $ForwardArgs) { $childArgs += $ForwardArgs }
    # Process.Start rather than Start-Process -Verb RunAs: Start-Process rethrows a refused prompt
    # as a message-only InvalidOperationException, which drops the Win32Exception 1223 that is
    # the only locale-independent sign of a refusal. Every argument is quoted (a temp or script
    # path under C:\Users\John Doe would otherwise split in two). The working directory has to
    # be set by hand: Start-Process fills in the current FileSystem location, while a bare
    # ProcessStartInfo starts the child in the process's own directory, which Set-Location never
    # moves.
    $startInfo = New-Object System.Diagnostics.ProcessStartInfo
    $startInfo.FileName = Get-PwshPyHostPath
    $startInfo.Arguments = Join-PwshPyCommandLine -Arguments $childArgs
    $startInfo.WorkingDirectory = $callerDirectory
    $startInfo.UseShellExecute = $true
    $startInfo.Verb = 'runas'
    # Its window shows nothing worth watching (everything goes to the relay files printed here), so it
    # starts minimized rather than as a black window over the caller's.
    $startInfo.WindowStyle = [System.Diagnostics.ProcessWindowStyle]::Minimized
    try {
        $process = [System.Diagnostics.Process]::Start($startInfo)
    } catch {
        if (Test-PwshPyUacDeclined -Failure $_.Exception) {
            [Console]::Error.WriteLine('pwshpy: elevation declined (the Administrator prompt was refused)')
            exit 77
        }
        throw
    }
    if ($null -eq $process) { throw 'the elevated PowerShell did not start' }
    # Printed while the child runs, not after it exits: an install that takes a minute would otherwise
    # leave this window blank and the elevated one black until the end. Polled every 100 ms; what is
    # left is read after the child exits. Read as bytes and decoded here, not with Get-Content: the
    # child's own failure text is UTF-8 without a BOM, which Get-Content on 5.1 decodes as the ANSI
    # code page (a German error message would arrive mangled), while the script's redirected streams
    # carry a BOM, which decides the encoding (Read-PwshPyRelayText).
    $readers = @(
        (Get-PwshPyRelayReader -Path "$relay.note" -ToError $true),
        (Get-PwshPyRelayReader -Path "$relay.out" -ToError $false),
        (Get-PwshPyRelayReader -Path "$relay.err" -ToError $true)
    )
    $spinner = Get-PwshPyRelaySpinner
    $sink = Get-PwshPyRelaySink
    try {
        while (-not $process.WaitForExit(100)) { Write-PwshPyRelayStep -Readers $readers -Spinner $spinner -Sink $sink -Final $false }
        Write-PwshPyRelayStep -Readers $readers -Spinner $spinner -Sink $sink -Final $true
    } finally {
        Hide-PwshPyRelaySpinner -Spinner $spinner
        # Stopped here (Ctrl+C) while the child still runs: it carries on in its own window, so say so.
        if (-not $process.HasExited) {
            [Console]::Error.WriteLine('pwshpy: stopped waiting; the elevated child keeps running in its own window')
        }
    }
    foreach ($reader in $readers) {
        if ($reader.Seen) { Remove-Item -LiteralPath $reader.Path -Force -ErrorAction SilentlyContinue }
    }
    # The child empties .err as its first act, writes text there only to say why it stopped, and .out
    # only when it starts the script, so a failure with no text means nothing could tell us (refused
    # by the execution policy, a window closed early). Its own window is gone by now, so say so
    # rather than exit with a bare code and nothing on screen. The exit code is left unchanged.
    if ($process.ExitCode -ne 0 -and -not $readers[1].Seen -and -not $readers[2].HasText -and -not $readers[0].HasText) {
        # A runner on a mapped drive is the case with a known cause: the child's -File cannot read it (measured).
        # An empty .err exists only if the child read the runner, so then the drive was no cause.
        $selfUnc = if (-not $readers[2].Seen) { Get-PwshPyMappedUncPath -Path $self } else { '' }
        if ($selfUnc) {
            [Console]::Error.WriteLine("pwshpy: the elevated child produced no output and exited $($process.ExitCode): an elevated process does not see the mapped drive of $self; run it as $selfUnc or from a local path")
        } else {
            [Console]::Error.WriteLine("pwshpy: the elevated child produced no output and exited $($process.ExitCode) (it stopped before running the script, e.g. refused by the execution policy or its window was closed)")
        }
    }
    exit $process.ExitCode
}

function Write-PwshPyFailure {
    param([string] $Message)

    # An elevated child's console is a window of its own that closes the moment it exits, so a
    # line printed there is never seen: it goes to the relay file the parent replays instead.
    if ($PwshPyRelay) {
        [IO.File]::AppendAllText("$PwshPyRelay.err", $Message + [Environment]::NewLine)
        return
    }
    [Console]::Error.WriteLine($Message)
}

function Write-PwshPyHelp {
    # Printed from the file's own header rather than through Get-Help: comment-based help
    # resolution varies with host and file layout, and an artefact handed to someone else
    # must explain itself the same way everywhere.
    foreach ($line in (Get-Content -LiteralPath $PSCommandPath)) {
        $trimmed = $line.Trim()
        if ($trimmed -eq '#>') { break }
        # Skip the delimiters and the comment-based-help keywords, which are there so that
        # Get-Help and editors understand the block; the prose below them stands on its own.
        if ($trimmed -eq '<#' -or $trimmed -like '#Requires*') { continue }
        if ($trimmed -eq '.SYNOPSIS' -or $trimmed -eq '.DESCRIPTION') { continue }
        Write-Host $line
    }
}

function Write-PwshPyManifest {
    param([string] $CacheDir)

    Write-Host "entry      : $PwshPyEntry"
    Write-Host "payload    : sha256 $PwshPySha"
    Write-Host "uv args    : $($PwshPyUvArgs -join ' ')"
    if ($PwshPyGitSource) {
        Write-Host 'git source : yes (an elevated run needs git 2.32 or later)'
    } else {
        Write-Host 'git source : no'
    }
    if ($PwshPyPackedElevate) {
        Write-Host 'elevate    : yes (relaunches itself elevated first)'
    } else {
        Write-Host 'elevate    : no (only with -PwshPyElevate)'
    }
    if ($PwshPyMinUv) {
        Write-Host "min uv     : $PwshPyMinUv (the uv found is kept current at every start; one still older is replaced)"
    } else {
        Write-Host 'min uv     : none (any uv found runs)'
    }
    Write-Host "cache dir  : $CacheDir"
    Write-Host 'files      :'
    foreach ($line in ($PwshPyFileHashes -split "`n")) {
        $entry = $line.Trim()
        if ($entry) { Write-Host ('  ' + ($entry -split ' \*', 2)[1]) }
    }
}

# The main flow, in one try: under Windows PowerShell 5.1 its finally gives the caller's PSModulePath back
# on every way out ([310], the top of this file). Only assignments and function definitions lie between
# that reset and here, so nothing before the try can leave the script.
try {
    # --- argument split ---------------------------------------------------------------------
    # Wrapper switches are consumed here; everything else is forwarded untouched.

    $PwshPyClean = $false
    $PwshPyNoInstallUv = $false
    $PwshPyWantElevate = $PwshPyPackedElevate
    $PwshPyRelaunched = $false
    $PwshPyInfo = $false
    $PwshPyHelp = $false
    $PwshPyVerbose = $false
    $PwshPyRelay = $null
    $PwshPyRelayCwd = $null
    $PwshPyRelayCwdUnc = $null
    $PwshPyUvPin = $null
    $PwshPyRest = New-Object System.Collections.ArrayList
    # The consumed switches an elevated relaunch must pass on again; every other one is either
    # handled before the relaunch (-PwshPyHelp, -PwshPyInfo) or set by it (-PwshPyRelay, -PwshPyRelayCwd, -PwshPyRelayCwdUnc,
    # -PwshPyRelaunched).
    $PwshPyRelaunchSwitches = New-Object System.Collections.ArrayList
    $PwshPyExpectRelay = $false
    $PwshPyExpectRelayCwd = $false
    $PwshPyExpectRelayCwdUnc = $false
    $PwshPyExpectUv = $false
    # The first '--' ends the runner's switches ([420]): every word after it is the script's, whatever it
    # looks like, so a caller forwarding words it did not write (an updater rerunning a user's command)
    # puts '--' in front of them and none of them can pick the uv, clean the cache or fake the relaunch.
    # Like the .sh runner it is consumed only when no script argument came before it, so a script that
    # takes '--' itself (tool a -- b) still gets it; a script that needs a leading '--' is called with two.
    $PwshPySwitchesEnded = $false

    foreach ($argument in $args) {
        $text = [string]$argument
        if ($PwshPyExpectRelay) { $PwshPyRelay = $text; $PwshPyExpectRelay = $false; continue }
        if ($PwshPyExpectRelayCwd) { $PwshPyRelayCwd = $text; $PwshPyExpectRelayCwd = $false; continue }
        if ($PwshPyExpectRelayCwdUnc) { $PwshPyRelayCwdUnc = $text; $PwshPyExpectRelayCwdUnc = $false; continue }
        if ($PwshPyExpectUv) {
            $PwshPyUvPin = $text
            $PwshPyExpectUv = $false
            [void]$PwshPyRelaunchSwitches.Add('-PwshPyUv')
            [void]$PwshPyRelaunchSwitches.Add($text)
            continue
        }
        if ($PwshPySwitchesEnded) { [void]$PwshPyRest.Add($text); continue }
        if ($text -ceq '--') {
            $PwshPySwitchesEnded = $true
            if ($PwshPyRest.Count -gt 0) { [void]$PwshPyRest.Add($text) }
            continue
        }
        switch -Exact ($text) {
            '-PwshPyClean' { $PwshPyClean = $true; [void]$PwshPyRelaunchSwitches.Add($text); continue }
            '-PwshPyNoInstallUv' { $PwshPyNoInstallUv = $true; [void]$PwshPyRelaunchSwitches.Add($text); continue }
            '-PwshPyVerbose' { $PwshPyVerbose = $true; [void]$PwshPyRelaunchSwitches.Add($text); continue }
            '-PwshPyElevate' { $PwshPyWantElevate = $true; continue }
            '-PwshPyRelaunched' { $PwshPyRelaunched = $true; continue }
            '-PwshPyInfo' { $PwshPyInfo = $true; continue }
            '-PwshPyHelp' { $PwshPyHelp = $true; continue }
            '-PwshPyRelay' { $PwshPyExpectRelay = $true; continue }
            '-PwshPyRelayCwd' { $PwshPyExpectRelayCwd = $true; continue }
            '-PwshPyRelayCwdUnc' { $PwshPyExpectRelayCwdUnc = $true; continue }
            '-PwshPyUv' { $PwshPyExpectUv = $true; continue }
            default { [void]$PwshPyRest.Add($text) }
        }
    }
    # 64 (EX_USAGE): a malformed switch is neither a missing uv (127) nor the script's own exit code.
    if ($PwshPyExpectUv) {
        [Console]::Error.WriteLine('pwshpy: -PwshPyUv needs the absolute path of a uv executable')
        exit 64
    }
    if ($null -ne $PwshPyUvPin -and -not (Test-PwshPyAbsolutePath -Path $PwshPyUvPin)) {
        [Console]::Error.WriteLine("pwshpy: -PwshPyUv needs an absolute path, got: $PwshPyUvPin")
        exit 64
    }
    # An empty value would read as the switch left out, so a caller's empty variable would drop it silently.
    if ($PwshPyExpectRelay -or ($null -ne $PwshPyRelay -and -not $PwshPyRelay)) {
        [Console]::Error.WriteLine('pwshpy: -PwshPyRelay is set only by the elevated relaunch, with a path')
        exit 64
    }
    # Only the relaunch writes -PwshPyRelayCwd, beside -PwshPyRelay and with a value; anywhere else it is a
    # usage error rather than a directory change of an ordinary run or an argument the script never asked for.
    if ($PwshPyExpectRelayCwd -or $PwshPyExpectRelayCwdUnc -or ($null -ne $PwshPyRelayCwdUnc -and $null -eq $PwshPyRelayCwd) -or ($null -ne $PwshPyRelayCwd -and (-not $PwshPyRelay -or -not $PwshPyRelayCwd))) {
        [Console]::Error.WriteLine('pwshpy: -PwshPyRelayCwd and -PwshPyRelayCwdUnc are set only by the elevated relaunch, next to -PwshPyRelay and with a directory')
        exit 64
    }
    $PwshPyForward = @($PwshPyRest.ToArray())

    # Everything up to the script run, as one block. Run in place (dot-sourced) it behaves exactly as
    # if written inline; an elevated child runs it under a guard, because any error it raises there -
    # a corrupt payload, an unwritable cache, a failed uv install - would otherwise be printed only in
    # the child's own console window, which closes at once.
    $PwshPyPrepare = {
        if ($PwshPyHelp) { Write-PwshPyHelp; exit 0 }

        $PwshPyCacheDir = Join-Path (Get-PwshPyCacheRoot) $PwshPySha.Substring(0, 16)
        # Elevated, the pack cache's default is below the run's own cache directory (Get-PwshPyElevatedCacheHome,
        # as uv's cache below): as root the running account's (from the passwd database), never
        # XDG_CACHE_HOME or HOME, which sudo -E or env_keep hand over from the caller, whose directory the
        # cache check would then refuse ([R3]), and the caller would choose where root unpacks; on Windows the
        # machine folder, never LOCALAPPDATA, whose profile folder another account may be able to change.
        # PWSHPY_PACK_CACHE stays the caller's to set, and is judged like any other. Before -PwshPyInfo,
        # which names the directory this run uses; a run that relaunches itself elevated gets here again.
        if (-not $env:PWSHPY_PACK_CACHE -and (Test-PwshPyElevated)) {
            $PwshPyCacheDir = Join-Path (Join-Path (Get-PwshPyElevatedCacheHome) 'pwshpy-pack') $PwshPySha.Substring(0, 16)
        }

        if ($PwshPyInfo) { Write-PwshPyManifest -CacheDir $PwshPyCacheDir; exit 0 }

        # Never from the relaunch itself (-PwshPyRelay on Windows, -PwshPyRelaunched on POSIX): it runs as
        # what the elevation gave it, so one that did not end up elevated (sudo's runas_default naming
        # another account) cannot ask again and again in a file packed to elevate by default.
        if ($PwshPyWantElevate -and -not $PwshPyRelay -and -not $PwshPyRelaunched -and -not (Test-PwshPyElevated)) {
            # '--' before the script's words, so the relaunched runner reads none of them as its own switch.
            exit (Invoke-PwshPyElevated -ForwardArgs (@($PwshPyRelaunchSwitches.ToArray()) + @('--') + $PwshPyForward))
        }

        # Asked after any relaunch: the trust rule applies to whatever runs elevated, UAC, SYSTEM
        # (a scheduled task) or root alike. As root on POSIX every helper the runner calls (ls, the uv
        # installer's curl and sh) runs with full rights, so from here on they come from fixed system
        # directories, not from the PATH the caller handed over; that PATH is kept for the uv search
        # and handed back to the packed script. Windows needs no such reset: the runner calls no
        # external program there except uv and its own PowerShell, both by full path. On both, uv itself
        # sees only the caller's PATH directories no other account can modify (see the run below).
        $PwshPyElevatedRun = Test-PwshPyElevated
        # Script scope by name: Get-PwshPyUvPath, Install-PwshPyUv and the run below read it.
        $script:PwshPyCallerPath = $env:PATH
        $PwshPyRootPath = $PwshPyElevatedRun -and -not $PwshPyOnWindows
        if ($PwshPyRootPath) { $env:PATH = $PwshPyFixedPath }

        # --- unpack -----------------------------------------------------------------------------

        # Elevated: the cache is judged before anything is removed or written in it, and the tree an unpack
        # wrote is judged again, since a new directory inherits whatever the one above passes down ([98]).
        # Absolute first: the walk refuses a relative path, and a relative PWSHPY_PACK_CACHE names the
        # caller's directory.
        if ($PwshPyElevatedRun) {
            $PwshPyCacheDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($PwshPyCacheDir)
            Assert-PwshPyCacheTrusted -Path $PwshPyCacheDir
            # The run's own directory; one PWSHPY_PACK_CACHE names is the caller's, readers included.
            if ($PwshPyOnWindows -and -not $env:PWSHPY_PACK_CACHE) {
                Assert-PwshPyAdminOnly -Path (Split-Path -Parent $PwshPyCacheDir) -Name 'the cache directory'
            }
        }
        if ($PwshPyClean -and (Test-Path -LiteralPath $PwshPyCacheDir)) {
            Remove-Item -LiteralPath $PwshPyCacheDir -Recurse -Force
        }
        if (-not (Test-PwshPyTree -Root $PwshPyCacheDir)) {
            Invoke-PwshPyUnpackLocked -CacheDir $PwshPyCacheDir
            if ($PwshPyElevatedRun) { Assert-PwshPyCacheTrusted -Path $PwshPyCacheDir }
        }

        # --- uv ---------------------------------------------------------------------------------

        if ($PwshPyOnWindows) {
            $PwshPyUvHint = 'An elevated run only runs a uv no account but this one, SYSTEM, Administrators, LOCAL SERVICE, NETWORK SERVICE and TrustedInstaller can modify, in its own directory or any directory above: install uv where only administrators can write (without -PwshPyNoInstallUv and -PwshPyUv the run installs one in <Program Files>\Common Files\pwshpy\uv\bin itself), or remove the other account''s access from the directory named above; a -PwshPyUv pin must pass the same check.'
        } else {
            $PwshPyUvHint = 'As root only a uv no other account can modify is run: install uv where only root can write (root''s own ~/.local/bin, the installer''s default), or take group and other write off the directory named above (chmod go-w); a -PwshPyUv pin must pass the same check.'
        }

        # Elevated on Windows, before any uv is run or installed: the temporary directory of the run is a
        # private one in the machine folder, as a POSIX root run's is (below, with the home variables). uv
        # unpacks and runs programs in TEMP (a new uv, a build backend's), and the profile's own is a folder
        # another account may be able to change. The script gets the caller's back from the shim.
        if ($PwshPyElevatedRun -and $PwshPyOnWindows) {
            $PwshPyTemp = Initialize-PwshPyPrivateTemp
            Save-PwshPyCallerVariable -Preset $false
            foreach ($name in @('TMPDIR', 'TMP', 'TEMP')) { Set-Item -LiteralPath "Env:$name" -Value $PwshPyTemp }
            Write-PwshPyNotice "pwshpy: setting TEMP=${PwshPyTemp}: an elevated run lets uv and git keep temporary files only where administrators alone can read or change them"
            # Before uv is installed or updated, so that a run whose download fails without the caller's proxy
            # has already said that it ignored it. A POSIX root run drops them below: its installer and
            # update get none of the environment.
            Clear-PwshPyInterpreterVariable
        }

        if ($PwshPyUvPin) {
            # A pin is the whole answer: no search and no install behind it, so a refused pin fails here.
            if (-not (Test-Path -LiteralPath $PwshPyUvPin -PathType Leaf)) {
                Write-PwshPyFailure "pwshpy: no uv at the path given with -PwshPyUv: $PwshPyUvPin"
                exit 127
            }
            if ($PwshPyElevatedRun) {
                $PwshPyPinWhy = Get-PwshPyUvDistrust -Path $PwshPyUvPin
                if ($PwshPyPinWhy) {
                    Write-PwshPyFailure "pwshpy: refusing the uv given with -PwshPyUv: ${PwshPyUvPin}: $PwshPyPinWhy. $PwshPyUvHint"
                    exit 127
                }
            }
            $PwshPyUv = $PwshPyUvPin
        } else {
            $PwshPyUv = Get-PwshPyUvPath -Elevated $PwshPyElevatedRun
            # A pin above is used as given; with a packed minimum a found uv is kept current, and
            # replaced when still older.
            if ($PwshPyUv -and $PwshPyMinUv) {
                $PwshPyUv = Resolve-PwshPyCurrentUv -Uv $PwshPyUv -Elevated $PwshPyElevatedRun -NoInstall $PwshPyNoInstallUv
            }
        }
        if (-not $PwshPyUv) {
            if ($PwshPyNoInstallUv) {
                # Written by Write-PwshPyFailure rather than through Write-Error: with
                # $ErrorActionPreference = 'Stop' the error stream terminates the script on the spot,
                # and the caller would get PowerShell's exit 1 (or an elevated child's 70) instead of
                # the 127 meant here.
                if ($PwshPyElevatedRun) {
                    Write-PwshPyFailure "pwshpy: no uv this elevated run can trust was found and -PwshPyNoInstallUv was given. $PwshPyUvHint"
                } else {
                    Write-PwshPyFailure 'uv is not installed and -PwshPyNoInstallUv was given. Install it from https://astral.sh/uv'
                }
                exit 127
            }
            # Elevated on Windows, into the machine folder (Get-PwshPyMachineUvDirectory), so a fresh install
            # passes the trust rule whoever may change the account's profile.
            Install-PwshPyUv
            $PwshPyUv = Get-PwshPyUvPath -Elevated $PwshPyElevatedRun -Minimum $PwshPyMinUv
        }
        if (-not $PwshPyUv) {
            $PwshPyUvNeeded = if ($PwshPyMinUv) { " (this script runs with uv $PwshPyMinUv or later)" } else { '' }
            if ($PwshPyElevatedRun) {
                Write-PwshPyFailure "pwshpy: no uv this elevated run can trust was found after installation$PwshPyUvNeeded. $PwshPyUvHint"
            } else {
                Write-PwshPyFailure "uv is still not on PATH after installation$PwshPyUvNeeded. Install it manually from https://astral.sh/uv"
            }
            exit 127
        }

        # The uv an elevated run installed is on no PATH (UV_NO_MODIFY_PATH), so a script that runs `uv` by
        # name would find none, or one in the profile this run just refused. Its directory goes in front of
        # the caller's PATH, which uv's PATH is rebuilt from and the shim hands to the script ([107]).
        if ($PwshPyElevatedRun -and $PwshPyOnWindows -and [IO.Path]::GetDirectoryName($PwshPyUv) -eq (Get-PwshPyMachineUvDirectory)) {
            $script:PwshPyCallerPath = (Get-PwshPyMachineUvDirectory) + [IO.Path]::PathSeparator + $script:PwshPyCallerPath
        }

        # Elevated: the interpreter, decided here, while a root run on POSIX still runs its helpers (the
        # passwd lookup, the ls the path check reads) from the fixed PATH, and inside the elevated child's
        # guard, so a failure is relayed. UV_PYTHON_INSTALL_DIR is named outright after the caller's own
        # choice was dropped: left to itself uv would look in the data home APPDATA (Windows) or
        # XDG_DATA_HOME (POSIX) names, which is the caller's to set too.
        if ($PwshPyElevatedRun) {
            if (-not $PwshPyOnWindows) { Clear-PwshPyInterpreterVariable }
            # With every GIT_ variable gone git still reads its global files, .gitconfig and
            # XDG_CONFIG_HOME's git\config, below the HOME, USERPROFILE (Windows: a UAC relaunch keeps the
            # caller's profile) and XDG_CONFIG_HOME this run got, and a core.fsmonitor, core.sshCommand or
            # credential.helper there runs a command elevated when uv fetches a git source. A set
            # GIT_CONFIG_GLOBAL replaces both (git 2.32 and later; an older git ignores it and still reads
            # them, so for a script with a git source one is refused below, [156]). POSIX: /dev/null, which only root can change. Windows: an empty file directly in
            # the machine folder (Get-PwshPyMachineHome), judged as an elevated run judges a uv, which Git for Windows
            # reads as an empty configuration (measured with 2.55). Not the NUL device, which an MSYS2 or
            # Cygwin git may read as a file named NUL in its working directory, nor a path such as
            # \dev\null, which a git not mapping it resolves on the current drive, where any user may
            # create the folder. Set after the drop, which would remove it. The system file
            # (Program Files' etc\gitconfig, /etc/gitconfig) is the administrators' and still applies.
            $PwshPyGitGlobal = '/dev/null'
            if ($PwshPyOnWindows) {
                $PwshPyGitGlobal = Join-Path (Get-PwshPyElevatedDataHome) 'empty.gitconfig'
                $PwshPyGitGlobalWhy = Get-PwshPyEmptyFileDistrust -Path $PwshPyGitGlobal
                if ($PwshPyGitGlobalWhy) {
                    $PwshPyGitGlobalRemedy = "take every other account's write access off the path named above (only SYSTEM and Administrators may change it) and leave the file empty, or remove the file and run again elevated, which creates it"
                    Write-PwshPyFailure "pwshpy: refusing the git configuration file ${PwshPyGitGlobal}: $PwshPyGitGlobalWhy (an elevated run points GIT_CONFIG_GLOBAL only at an empty file no other account can modify): $PwshPyGitGlobalRemedy"
                    exit 127
                }
            }
            Set-Item -LiteralPath 'Env:GIT_CONFIG_GLOBAL' -Value $PwshPyGitGlobal
            Write-PwshPyNotice "pwshpy: setting GIT_CONFIG_GLOBAL=${PwshPyGitGlobal}: an elevated run lets git read no caller's global config"
            $PwshPyDataHome = Get-PwshPyElevatedDataHome
            Set-Item -LiteralPath 'Env:UV_PYTHON_INSTALL_DIR' -Value (Join-Path (Join-Path $PwshPyDataHome 'uv') 'python')
            # The cache too, for the same reason: uv's default follows LOCALAPPDATA (Windows) or XDG_CACHE_HOME
            # and HOME (POSIX, which sudo -E or env_keep can hand over), and cached script environments and
            # wheels run elevated. uv's own layout below the folder: uv\cache on Windows, uv on POSIX.
            $PwshPyUvCache = Join-Path (Get-PwshPyElevatedCacheHome) 'uv'
            if ($PwshPyOnWindows) { $PwshPyUvCache = Join-Path $PwshPyUvCache 'cache' }
            $PwshPyUvCacheWhy = Get-PwshPyUvCacheDistrust -Path $PwshPyUvCache
            if ($PwshPyUvCacheWhy) {
                if ($PwshPyOnWindows) {
                    $PwshPyUvCacheRemedy = "take every other account's write access off the path named above"
                } else {
                    $PwshPyUvCacheRemedy = 'make the path named above root''s alone (chown root, chmod go-w on it)'
                }
                Write-PwshPyFailure "pwshpy: refusing uv's cache directory ${PwshPyUvCache}: $PwshPyUvCacheWhy (an elevated run lets uv cache only in a directory no other account can modify, nor any directory above it or entry directly in it): $PwshPyUvCacheRemedy"
                exit 127
            }
            # Made here, before uv would make it with the permissions of the folder above.
            if ($PwshPyOnWindows) { Assert-PwshPyAdminOnly -Path $PwshPyUvCache -Name 'uv''s cache directory' }
            Set-Item -LiteralPath 'Env:UV_CACHE_DIR' -Value $PwshPyUvCache
            $PwshPyUvCacheHome = 'the running account''s own cache directory'
            if ($PwshPyOnWindows) { $PwshPyUvCacheHome = 'pwshpy''s machine folder, where only administrators can read or change it' }
            Write-PwshPyNotice "pwshpy: uv caches in ${PwshPyUvCache}: an elevated run uses $PwshPyUvCacheHome"
            # POSIX: the home too ([159], user decision: own HOME for uv), as the .sh root run. uv and the git
            # it runs read and write below HOME and the XDG directories (uv's credentials and its netrc, git's
            # ~/.git-credentials, caches, state), which sudo -E or env_keep hand over from the caller, so as
            # root they would read the caller's secrets and create files the caller cannot remove. uv and git
            # get the running account's own: its passwd home (the directory its cache directory is in), its
            # cache and data directories, <home>/.config, and the defaults below that home for the state
            # directory, the netrc and uv's credentials; the shim gives the script the caller's back. Windows
            # is not covered: an elevated token keeps the caller's own profile there. Only the temporary
            # directory is moved there (above).
            if (-not $PwshPyOnWindows) {
                # A -PwshPyElevate relaunch started this pwsh with root's own home ([220]), so the live values
                # are not the ones sudo passed: its stub recorded those in the hand-over itself (a name sudo
                # did not pass with none, which the shim then unsets), marked by <hand-over>_PRESET. They are
                # kept as recorded, and the marker goes, so it reaches neither uv nor the script.
                $PwshPyPresetMarker = "Env:${PwshPyCallerEnv}_PRESET"
                $PwshPyPreset = Test-Path -LiteralPath $PwshPyPresetMarker
                Remove-Item -LiteralPath $PwshPyPresetMarker -ErrorAction SilentlyContinue
                Save-PwshPyCallerVariable -Preset $PwshPyPreset
                foreach ($name in @('XDG_STATE_HOME', 'NETRC', 'UV_CREDENTIALS_DIR')) {
                    Remove-Item -LiteralPath "Env:$name" -ErrorAction SilentlyContinue
                }
                $PwshPyAccountCache = Get-PwshPyElevatedCacheHome
                $PwshPyAccountHome = Split-Path -Parent $PwshPyAccountCache
                if (-not $PwshPyAccountHome) { $PwshPyAccountHome = '/' }
                Set-Item -LiteralPath 'Env:HOME' -Value $PwshPyAccountHome
                Set-Item -LiteralPath 'Env:XDG_CONFIG_HOME' -Value ($PwshPyAccountHome.TrimEnd('/') + '/.config')
                Set-Item -LiteralPath 'Env:XDG_CACHE_HOME' -Value $PwshPyAccountCache
                Set-Item -LiteralPath 'Env:XDG_DATA_HOME' -Value $PwshPyDataHome
                Write-PwshPyNotice "pwshpy: setting HOME=${PwshPyAccountHome}: an elevated run lets uv and git use the running account's own home"
                # The temporary directory too (handed over above), as the .sh root run: uv, git and the build
                # backends uv runs create files and directories below TMPDIR (Python's tempfile also reads
                # TEMP and TMP), the caller's under sudo -E or env_keep, where the caller could swap a
                # directory root made for a link to anywhere. All three name the account's private temporary
                # directory (Initialize-PwshPyPrivateTemp).
                $PwshPyTemp = Initialize-PwshPyPrivateTemp
                foreach ($name in @('TMPDIR', 'TMP', 'TEMP')) { Set-Item -LiteralPath "Env:$name" -Value $PwshPyTemp }
                Write-PwshPyNotice "pwshpy: setting TMPDIR=${PwshPyTemp}: an elevated run lets uv and git keep temporary files in the account's own directory"
            }
            # The directory before uv searches it: uv runs every Python it finds there.
            $PwshPyPythonDirWhy = Get-PwshPyPythonDirDistrust -Path $env:UV_PYTHON_INSTALL_DIR
            if ($PwshPyPythonDirWhy) {
                Write-PwshPyFailure "pwshpy: refusing uv's managed-Python directory $($env:UV_PYTHON_INSTALL_DIR): $PwshPyPythonDirWhy (an elevated run lets uv search only a directory no other account can modify, nor anything below it): $(Get-PwshPyPythonRemedy -Why $PwshPyPythonDirWhy)"
                exit 127
            }
            # The PATH uv will see: the caller's directories no other account can modify ([107]), judged
            # while a POSIX root run's helpers still come from the fixed PATH. Script scope by name: the run
            # preparation, a block of its own, reads it.
            $script:PwshPyTrustedUvPath = Get-PwshPyTrustedPath -Path $PwshPyCallerPath
            # The git uv will run, asked only for a script that needs one; with none, uv fails on its own.
            # Before uv is asked for a managed Python, which it may download: a run refused here calls no uv
            # ([156], as the .sh root run).
            if ($PwshPyGitSource) {
                # The directories on uv's PATH were judged, the git files found there were not: one another
                # account can modify, or a link to one, runs elevated when uv fetches a git source ([157],
                # user decision: judge the git file). Judged like uv, and before it is run for its version.
                # Every git file in the directory uv takes git from, since which one uv runs depends on what
                # each file is ([R2]); one that fails stops the run.
                foreach ($PwshPyUvGit in @(Get-PwshPyGitCandidate -Path $script:PwshPyTrustedUvPath)) {
                    $PwshPyGitWhy = Get-PwshPyUvDistrust -Path $PwshPyUvGit
                    if ($PwshPyGitWhy) {
                        $PwshPyGitRemedy = if ($PwshPyOnWindows) { 'take every other account''s write access off the path named above (only the running account, SYSTEM and Administrators may change it), or run the script without elevation' } else { 'make the path named above root''s alone (chown root, then chmod go-w on it), or run the script without elevation' }
                        Write-PwshPyFailure "pwshpy: refusing git at ${PwshPyUvGit}: $PwshPyGitWhy (an elevated run lets uv run only a git no other account can modify): $PwshPyGitRemedy"
                        exit 127
                    }
                    $PwshPyGitWhy = Get-PwshPyGitKindDistrust -Git $PwshPyUvGit
                    if ($PwshPyGitWhy) {
                        Write-PwshPyFailure "pwshpy: refusing git at ${PwshPyUvGit}: $PwshPyGitWhy"
                        exit 127
                    }
                    $PwshPyGitWhy = Get-PwshPyGitVersionDistrust -Git $PwshPyUvGit
                    if ($PwshPyGitWhy) {
                        Write-PwshPyFailure "pwshpy: refusing git at ${PwshPyUvGit}: $PwshPyGitWhy"
                        exit 127
                    }
                }
            }
            # Script scope by name: the run preparation, a block of its own, reads it.
            $script:PwshPyPython = Resolve-PwshPyManagedPython -Uv $PwshPyUv
        }
    }

    # --- run --------------------------------------------------------------------------------
    # The argument vector goes out of band: PowerShell 5.1 re-quotes arguments on their way to
    # a native executable (empty strings vanish, embedded quotes are mangled) and only 7.3 fixed
    # it. Base64 per argument sidesteps the quoting layer entirely, so the packed script sees
    # exactly what the caller typed on every host.

    # The argument vector, the target and the uv arguments, built inside the same guard as the preparation
    # above: a failure here (resolving the target, reading the working directory, setting the variables
    # the shim reads) in an elevated child would otherwise print only in its own window, which closes at
    # once.
    $PwshPyPrepareRun = {
        $PwshPyEncoded = @('v1')
        foreach ($argument in $PwshPyForward) {
            $PwshPyEncoded += [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes([string]$argument))
        }
        $env:PwshPyArgvPlaceholder = $null
        Set-Item -Path ('Env:' + $PwshPyArgvEnv) -Value ($PwshPyEncoded -join '|')
        # The packed script's way back to this file: its sys.argv[0] is its copy in the pack cache. Set on
        # every run (an elevated relaunch's child runs this same file and sets it itself), so a value that
        # came with the caller's environment (a packed script started by another) never names the wrong
        # file; removed when there is no file (the text piped to Invoke-Expression). As a filesystem path,
        # never provider-qualified (Microsoft.PowerShell.Core\FileSystem::...), which no other program opens.
        if ($PSCommandPath) {
            $PwshPyRunnerPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($PSCommandPath)
            Set-Item -LiteralPath ('Env:' + $PwshPyRunnerEnv) -Value $PwshPyRunnerPath
        } else {
            Remove-Item -LiteralPath ('Env:' + $PwshPyRunnerEnv) -ErrorAction SilentlyContinue
        }
        # Only an elevated run hands the caller's home and temporary directory variables over to the shim
        # ([159]); in any other run a hand-over marker came with the caller's environment, and the shim would
        # act on it. The relaunch's PRESET marker ([220]) goes too: only a root run reads it, before this.
        if (-not $PwshPyElevatedRun) { Remove-Item -LiteralPath "Env:$PwshPyCallerEnv" -ErrorAction SilentlyContinue }
        Remove-Item -LiteralPath "Env:${PwshPyCallerEnv}_PRESET" -ErrorAction SilentlyContinue

        $PwshPyTarget = Join-Path $PwshPyCacheDir $PwshPyShim
        # Elevated (Windows or POSIX root), uv sees only the caller's PATH directories no other account can
        # modify, judged while a POSIX root run's helpers still come from the fixed PATH; the packed script
        # gets the caller's whole PATH back from the shim, behind the entries uv puts in front of the PATH
        # it was given, which the shim is handed too ([107]).
        if ($PwshPyElevatedRun) {
            $PwshPyTrustedUvPath = $script:PwshPyTrustedUvPath
            Set-Item -LiteralPath ('Env:' + $PwshPyPathEnv) -Value $PwshPyCallerPath
            # When no caller directory is trusted this is ''. Windows PowerShell 5.1 deletes a variable set
            # to '', so under 5.1 the shim finds no uv PATH, cannot tell what uv put in front, and gives
            # the script the caller's PATH without uv's entry. pwsh 7 keeps the variable set to '', so the
            # shim keeps uv's entry there, as the .sh does (uv 0.13 hands a script run on an empty PATH
            # '<interpreter bin>:'). Either way it fails safe: nothing untrusted is added.
            Set-Item -LiteralPath ('Env:' + $PwshPyUvPathEnv) -Value $PwshPyTrustedUvPath
            # A git dependency would fail with uv's bare "git not found" when the only gits are in
            # directories left off; name the cause.
            $PwshPyCallerGit = Get-PwshPyGitOn -Path $PwshPyCallerPath
            if ($PwshPyCallerGit -and -not (Get-PwshPyGitOn -Path $PwshPyTrustedUvPath)) {
                $PwshPyGitWhere = if ($PwshPyOnWindows) { 'fails elevated until git is installed in a directory no other account can modify (e.g. a system-wide install)' } else { 'fails as root until git is installed in a directory only root can modify' }
                Write-PwshPyNotice "pwshpy: no git on uv's PATH: $PwshPyCallerGit and any other git on the caller's PATH are in directories another account can modify; a git dependency $PwshPyGitWhere"
            }
            $env:PATH = $PwshPyTrustedUvPath
        }

        # uv picks the interpreter, and runs every one it considers to ask its version, so a python planted
        # in a PATH directory another account can write would run elevated. Elevated, uv runs the Python
        # Resolve-PwshPyManagedPython chose (a Python uv manages, user decision) and starts in the anchor
        # directory; the shim is told where to change back to. Everything uv is handed that the caller gave
        # relative to its own directory (a --with path, a relative PWSHPY_PACK_CACHE) is made absolute
        # first, or it would resolve against the anchor.
        $PwshPyRunArgs = @('run', '--no-project')
        if ($PwshPyElevatedRun) {
            $PwshPyRunArgs += Get-PwshPyManagedPythonOption -Python $script:PwshPyPython
            $PwshPyCallerCwd = Get-PwshPyCallerDirectory
            $PwshPyRunArgs += Get-PwshPyAnchoredUvArg -CallerDirectory $PwshPyCallerCwd
            $PwshPyTarget = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($PwshPyTarget)
            Set-Item -LiteralPath ('Env:' + $PwshPyCwdEnv) -Value $PwshPyCallerCwd
        } else {
            $PwshPyRunArgs += $PwshPyUvArgs
            # Only an elevated run changes directory or hands over a PATH; one inherited from the caller's
            # environment must not move an unelevated script or replace its PATH.
            foreach ($PwshPyHandOver in @($PwshPyCwdEnv, $PwshPyPathEnv, $PwshPyUvPathEnv)) {
                if (Test-Path -LiteralPath ('Env:' + $PwshPyHandOver)) { Remove-Item -LiteralPath ('Env:' + $PwshPyHandOver) }
            }
        }
        $PwshPyRunArgs += $PwshPyTarget
        # The caller's PSModulePath back for the packed script and what it starts, set or absent as
        # it came ([310], the top of this file): the runner's own built-in modules are loaded by now.
        if ($PwshPyOwnModulesOnly) {
            [Environment]::SetEnvironmentVariable('PSModulePath', $PwshPyCallerModulePath, 'Process')
        }
    }

    if ($PwshPyRelay) {
        try {
            # Created first, so a child that fails from here on has a file to say why in; the run
            # below truncates it again for the script's own stderr.
            [IO.File]::WriteAllText("$PwshPyRelay.err", '')
            # Into the caller's directory before anything reads the location ([290], Invoke-PwshPyElevated):
            # the run in place starts uv there, and an elevated run hands it to the shim. Provider-qualified,
            # so the value can only name a FileSystem directory.
            if ($null -ne $PwshPyRelayCwd) {
                try {
                    Set-Location -LiteralPath ('Microsoft.PowerShell.Core\FileSystem::' + $PwshPyRelayCwd)
                } catch {
                    $hint = ''
                    if ($PwshPyRelayCwdUnc) {
                        $hint = " (an elevated process does not see a drive you mapped: change to $PwshPyRelayCwdUnc or a local path first)"
                    } elseif ($PwshPyRelayCwd.StartsWith('\\')) {
                        # A share is reached with this process's own credentials: a mapping's /user does not carry over.
                        $hint = " (an elevated process reaches a share with the account's own credentials, not those of a drive mapping)"
                    }
                    throw "cannot change to the caller's directory ${PwshPyRelayCwd}: $($_.Exception.Message)$hint"
                }
            }
            . $PwshPyPrepare
            . $PwshPyPrepareRun
        } catch {
            # 70 (EX_SOFTWARE), so a caller can tell "the runner never started the script" from
            # PowerShell's generic 1; the stderr line covers a script that itself exits 70.
            Write-PwshPyFailure "pwshpy: the elevated child failed before running the script: $($_.Exception.Message) [$($_.CategoryInfo.Category)]"
            exit 70
        }
    } else {
        . $PwshPyPrepare
        . $PwshPyPrepareRun
    }

    if ($PwshPyRelay) {
        # Elevated child: stream to the relay files the parent prints while this runs, then hand back
        # the code. Python writes its stdout to a file or pipe in blocks, so without this a script's
        # print() output reached the parent only when the script ended (measured); one the caller set
        # either way is left as it is.
        if ($null -eq [Environment]::GetEnvironmentVariable('PYTHONUNBUFFERED')) {
            Set-Item -LiteralPath 'Env:PYTHONUNBUFFERED' -Value '1'
        }
        # The parent reads the relay files as UTF-8 ([440]). A Python before 3.15 writes a file or pipe
        # in the ANSI code page unless UTF-8 mode is on, so an 'ae' umlaut arrived as the replacement
        # character (measured with 3.11); 3.15 has UTF-8 mode on by default. UTF-8 mode, not just
        # PYTHONIOENCODING: a Python the script starts inherits the variable, and in UTF-8 mode the
        # script also decodes that child's output as UTF-8. One the caller set is left as it is.
        if ($null -eq [Environment]::GetEnvironmentVariable('PYTHONUTF8')) {
            Set-Item -LiteralPath 'Env:PYTHONUTF8' -Value '1'
        }
        exit (Invoke-PwshPyRelayedProgram -FilePath $PwshPyUv -ArgumentList $PwshPyRunArgs -StdoutPath "$PwshPyRelay.out" -StderrPath "$PwshPyRelay.err")
    }

    . (ConvertTo-PwshPyNativeCall -FilePath $PwshPyUv -ArgumentList $PwshPyRunArgs)
    exit $LASTEXITCODE
} finally {
    # Run from an interactive console (.\tool.ps1) the runner runs in the console's own process, so
    # every exit - -PwshPyHelp, -PwshPyInfo, a usage error, a failure, a terminating error, the unelevated
    # parent of -PwshPyElevate - must hand the caller's value back, or the console keeps the narrowed
    # one and stops autoloading its modules. A finally runs on exit too (measured under 5.1 and pwsh 7:
    # exit in the try itself, in a function and in a dot-sourced block called from it).
    if ($PwshPyOwnModulesOnly) {
        [Environment]::SetEnvironmentVariable('PSModulePath', $PwshPyCallerModulePath, 'Process')
    }
}
