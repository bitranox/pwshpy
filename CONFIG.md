# Configuration System

This project uses [`lib_layered_config`](https://github.com/bitranox/lib_layered_config) to manage configuration through a layered merging system. Configuration values are loaded from multiple sources and merged in a defined order, allowing flexible overrides from system-wide defaults down to individual command-line arguments.

## Key Concepts

- **Layered merging**: Configuration is assembled from multiple files and sources, with later layers overriding earlier ones
- **Cross-platform paths**: Follows XDG conventions on Linux, standard locations on macOS and Windows
- **Profile support**: Named profiles allow environment-specific configurations (e.g., `production`, `staging`, `test`)
- **File formats**: `config.toml` and the host files (`hosts/{hostname}.toml`) are TOML. A file in a
  `config.d/` directory may be TOML (`.toml`), JSON (`.json`) or YAML (`.yaml`, `.yml`); YAML needs
  PyYAML installed beside pwshpy, which pwshpy does not install; without it a YAML file is refused
  with an error that says so
- **Runtime overrides**: Values can be overridden via environment variables or CLI flags without modifying files

---

## Configuration Layers

Configuration is loaded and merged in the following order (lowest to highest precedence):

| Priority | Layer        | Description                                                  |
|:--------:|--------------|--------------------------------------------------------------|
| 1        | **defaults** | Bundled with the package (`defaultconfig.toml`)              |
| 2        | **app**      | System-wide settings for all machines                        |
| 3        | **host**     | Machine-specific overrides                                   |
| 4        | **user**     | User's personal settings                                     |
| 5        | **.env**     | One dotenv file (see [.env File Support](#env-file-support)) |
| 6        | **env vars** | Environment variables                                        |
| 7        | **CLI**      | Command-line `--set` flags (highest priority)                |

**Merge behavior**: Each layer only needs to specify values it wants to override. Unspecified values inherit from lower layers.

**Logging has one more source**: lib_log_rich's own `LOG_*` variables override every layer above,
`--set` included, even when they come from a `.env` file. See
[Method 1](#method-1-native-lib_log_rich-variables).

---

## File Locations

### Platform-Specific Paths

| Layer    | Linux                                   | macOS                                                               | Windows                                               |
|----------|-----------------------------------------|---------------------------------------------------------------------|-------------------------------------------------------|
| defaults | (bundled with package)                  | (bundled with package)                                              | (bundled with package)                                |
| app      | `/etc/xdg/{slug}/config.toml`           | `/Library/Application Support/{vendor}/{app}/config.toml`           | `C:\ProgramData\{vendor}\{app}\config.toml`           |
| host     | `/etc/xdg/{slug}/hosts/{hostname}.toml` | `/Library/Application Support/{vendor}/{app}/hosts/{hostname}.toml` | `C:\ProgramData\{vendor}\{app}\hosts\{hostname}.toml` |
| user     | `~/.config/{slug}/config.toml`          | `~/Library/Application Support/{vendor}/{app}/config.toml`          | `%APPDATA%\{vendor}\{app}\config.toml`                |

On Linux the app layer reads two directories, `/etc/xdg/{slug}/` and then `/etc/{slug}/`; a key set
in both takes the `/etc/{slug}/` value. The host layer reads `hosts/{hostname}.toml` under each of
the two, in the same order. `config-deploy --target app` and `--target host` write to the first,
`/etc/xdg/{slug}/`. The Linux user layer reads `$XDG_CONFIG_HOME/{slug}/` when `XDG_CONFIG_HOME`
holds an absolute path, and `~/.config/{slug}/` when it is unset, empty or relative.

### Path Placeholders

| Placeholder  | Linux           | macOS / Windows |
|--------------|-----------------|-----------------|
| `{slug}`     | `pwshpy`        | -               |
| `{vendor}`   | -               | `bitranox`      |
| `{app}`      | -               | `pwshpy`        |
| `{hostname}` | System hostname | System hostname |

### Concrete Examples

**Linux:**
- User config: `~/.config/pwshpy/config.toml`
- App config: `/etc/xdg/pwshpy/config.toml`
- Host config: `/etc/xdg/pwshpy/hosts/myserver.toml`

**macOS:**
- User config: `~/Library/Application Support/bitranox/pwshpy/config.toml`

**Windows:**
- User config: `%APPDATA%\bitranox\pwshpy\config.toml`

---

## CLI Commands

### Global Options

These options apply to all commands and must be specified **before** the command name:

| Option                    | Description                                                                                                          |
|---------------------------|----------------------------------------------------------------------------------------------------------------------|
| `--version`               | Show version and exit.                                                                                               |
| `--profile NAME`          | Load configuration from a named profile (e.g., `production`, `test`).                                                |
| `--set SECTION.KEY=VALUE` | Override a configuration setting. Can be repeated for multiple overrides.                                            |
| `--env-file PATH`         | Explicit `.env` file path. Skips the default upward directory search.                                                |
| `--traceback`             | Show full Python traceback on errors (useful for debugging).                                                         |
| `--no-traceback`          | Hide traceback, show only error message (default).                                                                   |
| `--elevate`               | Relaunch the command elevated (UAC on Windows, sudo on POSIX) unless it already is; exit 77 if elevation is refused. |

**Example usage:**

```bash
# Use a specific profile
pwshpy --profile production config

# Override settings at runtime (repeatable)
pwshpy --set lib_log_rich.console_level=DEBUG config
pwshpy --set lib_log_rich.console_level=DEBUG get_process --jsonl

# Load configuration from an explicit .env file
pwshpy --env-file /etc/myapp/.env config
pwshpy --env-file ./environments/production.env config

# Show full traceback for debugging
pwshpy --traceback config-deploy --target user
```

---

### View Configuration

Display the merged configuration from all sources (defaults -> app -> host -> user -> .env -> env vars
-> `--set`). `LOG_*` variables are not part of it: `config` shows the layered value even while a
`LOG_*` variable overrides it. A value whose key looks like a secret (`password`, `token`, `secret`)
is shown as `***REDACTED***`, in both formats.

#### Options Reference

| Option           | Required | Description                                          |
|------------------|:--------:|------------------------------------------------------|
| `--format`       | No       | Output format: `human` (default) or `json`.          |
| `--section NAME` | No       | Show only a specific section (e.g., `lib_log_rich`). |
| `--profile NAME` | No       | Load configuration for a specific profile.           |

#### Examples

```bash
# Show merged configuration from all sources
pwshpy config

# Output as JSON (useful for scripting)
pwshpy config --format json

# Show specific section only
pwshpy config --section lib_log_rich

# Load configuration for a specific profile
pwshpy config --profile production

# Combine options
pwshpy config --profile staging --format json --section lib_log_rich
```

### Deploy Configuration Files

Deploy bundled default configuration to platform-specific directories.

The deployed files set every default as an active value, so they also override the layers below: a
`--target user` deploy hides what an administrator set in the app or host layer. To change only a few
values, write a small file of your own instead (see
[Customization Best Practices](#customization-best-practices)).

#### Options Reference

| Option             | Required | Description                                                                                                                   |
|--------------------|:--------:|-------------------------------------------------------------------------------------------------------------------------------|
| `--target`         | Yes      | Target layer: `app`, `host`, or `user`. Can be specified multiple times.                                                      |
| `--force`          | No       | Replace existing files whose content differs; the old file is kept as `<name>.bak`. Without this, existing files are skipped. |
| `--profile NAME`   | No       | Deploy to a profile-specific subdirectory (e.g., `profile/production/`).                                                      |
| `--permissions`    | No       | Set Unix permissions even when the configured `enabled` is false.                                                             |
| `--no-permissions` | No       | Disable permission setting; use system umask instead. Not combinable with a mode option.                                      |
| `--dir-mode MODE`  | No       | Override directory permissions (octal: `750` or `0o750`).                                                                     |
| `--file-mode MODE` | No       | Override file permissions (octal: `640` or `0o640`).                                                                          |

#### Basic Examples

```bash
# Create user configuration file
pwshpy config-deploy --target user

# Deploy to system-wide location (requires privileges)
sudo pwshpy config-deploy --target app

# Deploy host-specific configuration
sudo pwshpy config-deploy --target host

# Deploy to multiple locations at once
sudo pwshpy config-deploy --target app --target host

# Overwrite existing configuration
pwshpy config-deploy --target user --force

# Deploy to a specific profile directory
pwshpy config-deploy --target user --profile production

# Deploy production profile and overwrite if exists
pwshpy config-deploy --target user --profile production --force
```

Every target receives `config.toml` plus `config.d/40-layered-config.toml` and
`config.d/90-logging.toml` (the host target writes `hosts/{hostname}.toml` and
`hosts/{hostname}.d/`). With `--force`, a file whose content differs from the bundled one is
replaced and the old file is kept as `<name>.bak` (numbered, `<name>.bak.1` and so on, when a
backup already exists); a file whose content is already identical is left as it is, mode
included. When nothing differs, `config-deploy --force` writes nothing and says so.

#### Deploying for Other Users

To deploy user-level configuration for a different user account, use `sudo -u`:

```bash
# Deploy user config for 'serviceaccount' user
sudo -u serviceaccount pwshpy config-deploy --target user

# Deploy with a specific profile
sudo -u serviceaccount pwshpy config-deploy --target user --profile production

# The config will be created at that user's home directory:
# /home/serviceaccount/.config/pwshpy/config.toml
```

**Important notes:**

- Using `sudo` alone (without `-u`) deploys to root's home directory, not the target user's
- Always use `sudo -u <username>` when deploying for service accounts or other users
- Files are created with ownership of the target user (correct behavior)
- File permissions are set according to the `user` layer defaults (`0o700`/`0o600` = private)

**Common deployment scenarios:**

```bash
# System admin deploying app-wide config (all users)
sudo pwshpy config-deploy --target app

# System admin deploying for a service account
sudo -u myservice pwshpy config-deploy --target user

# System admin deploying host-specific config
sudo pwshpy config-deploy --target host

# Regular user deploying their own config (no sudo needed)
pwshpy config-deploy --target user
```

#### File Permissions (POSIX Only)

On Linux and macOS, `config-deploy` sets Unix file permissions based on the target layer. Windows uses ACLs and ignores these settings.

| Target | Directory Mode      | File Mode           | Description                             |
|--------|:-------------------:|:-------------------:|-----------------------------------------|
| `app`  | `0o755` (rwxr-xr-x) | `0o644` (rw-r--r--) | World-readable for system-wide config   |
| `host` | `0o755` (rwxr-xr-x) | `0o644` (rw-r--r--) | World-readable for host-specific config |
| `user` | `0o700` (rwx------) | `0o600` (rw-------) | Private to user only                    |

**Permission options:**

```bash
# Skip permission setting entirely (use system umask)
pwshpy config-deploy --target user --no-permissions

# Override directory mode (octal)
pwshpy config-deploy --target user --dir-mode 750

# Override file mode (octal)
pwshpy config-deploy --target user --file-mode 640

# Both overrides together
pwshpy config-deploy --target user --dir-mode 750 --file-mode 640

# Octal formats: both "750" and "0o750" are accepted
pwshpy config-deploy --target user --dir-mode 0o750
```

A mode must be a plain octal literal (`750` or `0o750`; no sign, whitespace, `_` or other base)
within `0`..`0o7777`. Because the deployed files can hold credentials, a mode is also refused when
it sets the setuid, setgid or sticky bit, grants group or world write, puts an execute bit on a
file, or takes the owner's access away (a directory needs owner `rwx`, a file owner `rw`). Group
write is refused like world write because a group can hold every local account (on macOS all of
them share `staff`), and a configuration file never needs `x`. A refused mode is a usage error
(exit 2) that names the offending bits, and nothing is written.

**Configurable defaults:**

Permission defaults can be customized in `[lib_layered_config.default_permissions]`:

```toml
[lib_layered_config.default_permissions]
# Values: octal strings ("0o755", "755"); a bare integer is refused (see below)
app_directory = "0o755"
app_file = "0o644"
host_directory = "0o755"
host_file = "0o644"
user_directory = "0o700"
user_file = "0o600"

# Set to false to disable permission setting by default
enabled = true
```

`config-deploy` decides none of this itself: it passes its options and any `--set` of this
section to lib_layered_config, which applies each target's own layer modes. The library reads the
section from the bundled defaults, the configuration files this deploy does not overwrite and the
environment, with the `--set` values laid over them. It never reads `.env` for it (neither one
found from the working directory nor an explicit `--env-file`), so a `.env` can neither change a
deployed mode nor block a deploy. `--dir-mode`/`--file-mode` override the configured modes for
every target, and a key left out falls back to the layer default in the table above. Without
`--permissions`/`--no-permissions`, `enabled` decides; `enabled = false` behaves like
`--no-permissions`, and `--permissions` sets the modes anyway.

A configured mode follows the same rules as `--dir-mode`/`--file-mode`: a plain octal STRING
(`"0o750"`, `"750"`), never setuid/setgid/sticky, group or world write, an execute bit on a file,
or a directory without owner `rwx` / a file without owner `rw`. A bare integer is refused rather
than reinterpreted: TOML `user_file = 400`, `--set ...user_file=400` and an environment value `400`
all arrive as the DECIMAL integer 400, which is `0o620`, not the owner-read-only mode the digits
suggest. Quote it in TOML (`user_file = "640"`); in an environment variable or `--set`, use the
`0o` prefix (`0o640`), which is never read as a number. `enabled` must be a real boolean
(`true`/`false` in TOML, an environment variable or `--set`); `"no"`, `"off"`, `0` or `1` are
refused rather than read as one. An unknown key in the section is refused rather than ignored.
Any violation stops `config-deploy` before it writes anything, with exit 78, one line per problem
naming the key and where it was set, and a hint, for example:

```text
Error: lib_layered_config.default_permissions.user_file: a bare integer is read as decimal (400 = 0o620); write the mode as an octal string: "0o640" (quoted) in a file, 0o640 in the environment or a runtime override (such as an application's --set) (source: env)
Hint: to deploy anyway, pass both --dir-mode and --file-mode (the built-in modes are 700 and 600 for user, 755 and 644 for app and host); --no-permissions also deploys, but leaves every mode to the umask, which can make a user file that holds secrets readable by other accounts.
```

The same refusal applies when a file the library reads cannot be loaded: `config-deploy` never
falls back to the layer defaults, which may be wider than what was configured. A refused `--set`
of the section names `(source: override)` and has no hint, since no option gets past it: fix or
drop the `--set`. The files a deploy writes are never read for it, so `config-deploy --force`
replaces a destination that carries a bad value, or does not parse at all, without further options.

### Generate Example Configuration Files

Write a small skeleton of example files that shows where each layer's files go and how a later
layer overrides an earlier one. The files hold a generic `[service]` section with placeholder keys
(`endpoint`, `timeout`, `retry`) and a `.env` example; they do not list pwshpy's own settings and
pwshpy reads none of them. For pwshpy's real options and their defaults, read the bundled
`defaultconfig.toml` and `defaultconfig.d/*.toml` (see
[Default Configuration](#default-configuration)) or run `pwshpy config`.

#### Options Reference

| Option              | Required | Description                                                         |
|---------------------|:--------:|---------------------------------------------------------------------|
| `--destination DIR` | Yes      | Directory to write example files.                                   |
| `--force`           | No       | Overwrite existing files. Without this, existing files are skipped. |

#### Examples

```bash
# Generate examples in a specific directory
pwshpy config-generate-examples --destination ./examples

# Overwrite existing example files
pwshpy config-generate-examples --destination ./examples --force

# Generate examples in current directory
pwshpy config-generate-examples --destination .
```

#### Generated Files

On Linux and macOS:

| File                                    | Shows                                                        |
|-----------------------------------------|--------------------------------------------------------------|
| `xdg/pwshpy/config.toml`                | An app-layer file (`[service]` `endpoint` and `timeout`)     |
| `xdg/pwshpy/hosts/your-hostname.toml`   | A host-layer file; rename it to the machine's hostname       |
| `home/pwshpy/config.toml`               | A user-layer file (`[service]` `retry`)                      |
| `home/pwshpy/config.d/10-override.toml` | A `config.d/` file overriding the user file's `retry`        |
| `.env.example`                          | A `.env` key (`SERVICE__PASSWORD`), written without a prefix |

On Windows the app and host files go under `ProgramData\bitranox\pwshpy\` and the user files under
`AppData\Roaming\bitranox\pwshpy\`, with the same names and content; `.env.example` is written at
the top of the destination on every platform.

### Runtime Overrides

Use `--set` to override configuration values without modifying files. This option:
- Has the **highest precedence** of the layers (overrides files, `.env` and `PWSHPY___` environment
  variables); only the `LOG_*` variables of the logging library override it
- Can be **repeated** to set multiple values
- Must appear **before** the command name

#### Syntax

```
--set SECTION.KEY=VALUE
--set SECTION.SUBSECTION.KEY=VALUE
```

#### Examples

```bash
# Override a single value
pwshpy --set lib_log_rich.console_level=DEBUG config

# Override multiple values
pwshpy --set lib_log_rich.console_level=DEBUG --set lib_log_rich.console_format_preset=short config

# Override nested values
pwshpy --set lib_log_rich.payload_limits.message_max_chars=2048 config

# Override with JSON values (use single quotes around the value)
pwshpy --set lib_log_rich.console_level='"DEBUG"' config

# Combine with profile
pwshpy --profile production --set lib_log_rich.console_level=DEBUG config
```

#### Supported Value Types

| Type        | Example                                                       |
|-------------|---------------------------------------------------------------|
| String      | `--set section.key=value`                                     |
| Integer     | `--set section.timeout=30`                                    |
| Float       | `--set section.ratio=0.5`                                     |
| Boolean     | `--set section.enabled=true` or `--set section.enabled=false` |
| JSON Array  | `--set section.hosts='["a.com", "b.com"]'`                    |
| JSON Object | `--set section.metadata='{"key": "value"}'`                   |

---

## Profiles

Profiles provide isolated configuration namespaces for different environments (e.g., `production`, `staging`, `test`).

### Profile Name Requirements

Profile names are validated for security and cross-platform compatibility:

| Rule                   | Description                                                                                                                                   |
|------------------------|-----------------------------------------------------------------------------------------------------------------------------------------------|
| **Maximum length**     | 64 characters                                                                                                                                 |
| **Allowed characters** | ASCII letters (`a-z`, `A-Z`), digits (`0-9`), dots (`.`), hyphens (`-`), underscores (`_`)                                                    |
| **Start character**    | Must start with a letter or digit (not `.`, `-` or `_`), so `.` and `..` are refused                                                          |
| **End character**      | Must not end with a dot                                                                                                                       |
| **Reserved names**     | Windows reserved names rejected, in any case and also with an extension (`con.txt`): `CON`, `PRN`, `AUX`, `NUL`, `COM1`-`COM9`, `LPT1`-`LPT9` |
| **Path safety**        | No path separators (`/`, `\`)                                                                                                                 |

**Valid examples:** `production`, `staging-v2`, `test_env`, `dev01`, `release.2`

**Invalid examples:** `../etc` (starts with a dot, holds a separator), `-invalid` (starts with hyphen), `CON` and `con.txt` (Windows reserved), `prod.` (ends with a dot)

### Which Layers Are Affected?

| Layer                        | Affected by Profile? | Notes                                                 |
|------------------------------|:--------------------:|-------------------------------------------------------|
| defaults                     | No                   | Always loaded from package                            |
| app                          | Yes                  | Uses `profile/<name>/` subdirectory                   |
| host                         | Yes                  | Uses `profile/<name>/` subdirectory                   |
| user                         | Yes                  | Uses `profile/<name>/` subdirectory                   |
| .env (project)               | No                   | Found by the upward search from the working directory |
| .env (user config directory) | Yes                  | The fallback `.env` is read from `profile/<name>/`    |
| env vars                     | No                   | Environment                                           |
| CLI                          | No                   | Command line                                          |

### Profile Path Examples

**Without profile:**
- `~/.config/pwshpy/config.toml`

**With profile `production`:**
- `~/.config/pwshpy/profile/production/config.toml`

### Reading Behavior

Profile directories are **separate namespaces**. Configuration deployed with a profile is only visible when reading with that same profile.

| Command                       | Sees `app` layer?                  | Sees `user` layer?                 |
|-------------------------------|------------------------------------|------------------------------------|
| `config` (no profile)         | Only if deployed without profile   | Only if deployed without profile   |
| `config --profile production` | Only if deployed with `production` | Only if deployed with `production` |

**Example**: If you deploy `app` with `--profile production` but `user` without a profile:

| Command                       | app layer | user layer |
|-------------------------------|:---------:|:----------:|
| `config`                      | No        | Yes        |
| `config --profile production` | Yes       | No         |

---

## Environment Variables

Configuration can be overridden via environment variables using two methods:

### Method 1: Native lib_log_rich Variables

For logging configuration, use the native `LOG_*` variables (highest precedence):

```bash
LOG_CONSOLE_LEVEL=DEBUG pwshpy get_process
LOG_ENABLE_GRAYLOG=true LOG_GRAYLOG_ENDPOINT="logs.example.com:12201" pwshpy get_process
```

The name is `LOG_` plus the `[lib_log_rich]` key in upper case (`console_theme` is
`LOG_CONSOLE_THEME`), with these exceptions:

| Key                  | Variable                                             |
|----------------------|------------------------------------------------------|
| `enable_ring_buffer` | `LOG_RING_BUFFER_ENABLED`                            |
| `payload_limits`     | none; use `PWSHPY___LIB_LOG_RICH__PAYLOAD_LIMITS__*` |

Tables and pairs are written as plain text here, not as JSON:

| Variable               | Format                                    |
|------------------------|-------------------------------------------|
| `LOG_CONSOLE_STYLES`   | `LEVEL=style,LEVEL=style`                 |
| `LOG_SCRUB_PATTERNS`   | `field=regex,field=regex`                 |
| `LOG_GRAYLOG_ENDPOINT` | `host:port`                               |
| `LOG_RATE_LIMIT`       | `max:seconds` (events allowed per window) |

A `LOG_*` line in a `.env` file counts too: the `--env-file` when one is given, otherwise the
nearest `.env` from the working directory up to the project root (the first directory holding a
`pyproject.toml` or `.git`). This search is separate from the one for configuration keys (see
[.env File Support](#env-file-support)): it takes a `.env` whatever its owner or number of hard
links, and it does not fall back to the user configuration directory. Logging copies only the `LOG_*`
lines of that file into the environment, and never over a variable that is already set, so no
other line of a `.env` can pass itself off as an environment variable.

### Method 2: Application-Prefixed Variables

For any configuration section, use the format: `<PREFIX>___<SECTION>__<KEY>=value`

```bash
PWSHPY___LIB_LOG_RICH__CONSOLE_LEVEL=DEBUG pwshpy get_process
PWSHPY___LIB_LOG_RICH__CONSOLE_STREAM=stderr pwshpy info
```

**Separator reference:**
- `___` (triple underscore) - separates prefix from section
- `__` (double underscore) - separates section from key

---

## .env File Support

Create a `.env` file in your project directory for local development overrides:

```bash
# .env
LOG_CONSOLE_LEVEL=DEBUG
LOG_CONSOLE_FORMAT_PRESET=short
LOG_ENABLE_GRAYLOG=false
```

Besides the `LOG_*` variables, a `.env` line can set any configuration key as `SECTION__KEY=value`,
with no `PWSHPY___` prefix (the prefix belongs to environment variables only):

```bash
# .env
LIB_LOG_RICH__CONSOLE_STREAM=stdout
```

An unquoted value is converted like an environment variable (`5432` becomes a number, `true` a
boolean, `[1, 2]` a list); quote it (`"5432"`) to keep it as text.

For configuration keys only one `.env` file is read; the rules below do not apply to `LOG_*` lines
(see [Method 1](#method-1-native-lib_log_rich-variables)). Without `--env-file`, pwshpy looks for
`.env` in the current directory and then in each parent directory up to the filesystem root, and
uses the first one it finds. When none of them holds one, it falls back to a `.env` in the user
configuration directory:

| Platform | Fallback `.env`                                                                       |
|----------|---------------------------------------------------------------------------------------|
| Linux    | `$XDG_CONFIG_HOME/pwshpy/.env` (`~/.config/pwshpy/.env` when it is unset or relative) |
| macOS    | `~/Library/Application Support/bitranox/pwshpy/.env`                                  |
| Windows  | `%APPDATA%\bitranox\pwshpy\.env`                                                      |

With `--profile NAME` the fallback file is read from `profile/NAME/` in that directory; the upward
search does not change. The search passes over a `.env` that has more than one hard link, and on
Linux and macOS also one owned by a user other than you or root (for a symlink, the owner of the
link or of its target), and then goes on looking. The warning for a skipped file reaches the log
only when a command loads the configuration again after logging has started (`config --profile NAME`),
so an ignored `.env` usually shows no message. Name such a file with `--env-file` to read it anyway.

To load a specific `.env` file instead, use `--env-file`:

```bash
# Load from an explicit path (skips upward directory search)
pwshpy --env-file /opt/myapp/config/.env config
pwshpy --env-file ./environments/staging.env config
```

The file must exist and be readable; Click validates this before the command runs.

---

## Default Configuration

The `defaultconfig.toml` and files in `defaultconfig.d/` (bundled with the package) provide baseline values. These serve as the fallback when no external configuration files are deployed.

### Logging settings

The settings of pwshpy itself are the logging ones, in `[lib_log_rich]`. (`[lib_layered_config]`
only sets the [file permissions](#file-permissions-posix-only) of `config-deploy`.) The comments in
[`90-logging.toml`](https://github.com/bitranox/pwshpy/blob/master/src/pwshpy/adapters/config/defaultconfig.d/90-logging.toml)
explain each key at length.

| Key                       | Default                                 | Meaning                                                        |
|---------------------------|-----------------------------------------|----------------------------------------------------------------|
| `service`                 | `"pwshpy"`                              | Service name written into every record                         |
| `environment`             | `"prod"`                                | Environment label in every record                              |
| `console_level`           | `"INFO"`                                | Lowest level shown on the console                              |
| `console_stream`          | `"stderr"`                              | Console target: `stdout`, `stderr`, `both` or `none`           |
| `console_format_preset`   | `"short_loc"`                           | Line layout: `full`, `short`, `full_loc` or `short_loc`        |
| `console_format_template` | `""`                                    | Own line layout; when set it replaces the preset               |
| `console_theme`           | `"dark"`                                | Colours: `classic`, `dark`, `neon` or `pastel`                 |
| `console_styles`          | `{}`                                    | Own Rich style per level                                       |
| `force_color`             | `false`                                 | Colour even when the output is not a terminal                  |
| `no_color`                | `false`                                 | No colour; wins over `force_color`                             |
| `backend_level`           | `"WARNING"`                             | Lowest level sent to journald or the Windows Event Log         |
| `enable_journald`         | `false`                                 | Send to systemd journald (Linux, needs the `[journald]` extra) |
| `enable_eventlog`         | `false`                                 | Send to the Windows Event Log                                  |
| `enable_graylog`          | `false`                                 | Send to Graylog                                                |
| `graylog_endpoint`        | `[]`                                    | Graylog address as `["host", port]`                            |
| `graylog_protocol`        | `"tcp"`                                 | `tcp` or `udp`                                                 |
| `graylog_tls`             | `false`                                 | Encrypt the connection (`tcp` only)                            |
| `graylog_level`           | `"WARNING"`                             | Lowest level sent to Graylog                                   |
| `queue_enabled`           | `true`                                  | Hand records to a background thread                            |
| `queue_maxsize`           | `2048`                                  | Records the queue holds                                        |
| `queue_full_policy`       | `"block"`                               | On a full queue: `block` or `drop`                             |
| `queue_put_timeout`       | `1.0`                                   | Seconds to wait for room in a full queue                       |
| `queue_stop_timeout`      | `5.0`                                   | Seconds to wait for the queue to empty at exit                 |
| `enable_ring_buffer`      | `true`                                  | Keep recent records in memory for a dump                       |
| `ring_buffer_size`        | `25000`                                 | Records kept in memory                                         |
| `ring_buffer_checkpoint`  | not set                                 | File the ring buffer is saved to                               |
| `dump_format_preset`      | `"full"`                                | Line layout of a dump                                          |
| `dump_format_template`    | `""`                                    | Own line layout of a dump                                      |
| `scrub_patterns`          | values of `password`, `secret`, `token` | Fields whose values are masked                                 |
| `rate_limit`              | `[]`                                    | `[events, seconds]`; empty means no limit                      |

Limits on the size of one record, in `[lib_log_rich.payload_limits]`:

| Key                       | Default | Meaning                                       |
|---------------------------|---------|-----------------------------------------------|
| `truncate_message`        | `true`  | Shorten a long message instead of refusing it |
| `message_max_chars`       | `4096`  | Longest message                               |
| `extra_max_keys`          | `25`    | Extra fields per record                       |
| `extra_max_value_chars`   | `512`   | Longest extra value                           |
| `extra_max_depth`         | `3`     | Nesting of extra values                       |
| `extra_max_total_bytes`   | `8192`  | Size of all extra fields together             |
| `context_max_keys`        | `20`    | Context fields per record                     |
| `context_max_value_chars` | `256`   | Longest context value                         |
| `stacktrace_max_frames`   | `10`    | Frames kept per stack trace                   |

---

## Customization Best Practices

**Do NOT modify deployed configuration files directly.** `config-deploy --force` replaces them
(keeping the old file as `<name>.bak`).

Instead, create your own override file in the layer's `config.d/` directory, with a name that sorts
after `90-logging.toml` as text (a file beside `config.toml` is never read):

```bash
# User-level customization (Linux)
~/.config/pwshpy/config.d/999-myconfig.toml

# User-level customization (macOS)
~/Library/Application Support/bitranox/pwshpy/config.d/999-myconfig.toml

# User-level customization (Windows)
%APPDATA%\bitranox\pwshpy\config.d\999-myconfig.toml

# System-wide customization (Linux)
/etc/xdg/pwshpy/config.d/999-myconfig.toml
```

**Why this works:**
- Each layer reads `config.toml`, then the files in its `config.d/` directory in alphabetical order
- The order is by text, not by number: `999-` loads after `90-` and overrides it, `100-` loads before it
- Your custom file won't be touched by updates that regenerate `config.toml`

**Example `999-myconfig.toml`:**

```toml
# My custom overrides - survives package updates

[lib_log_rich]
console_level = "DEBUG"
console_stream = "stderr"
```

This approach keeps your customizations separate and safe from updates while still benefiting from new default values added in future versions.

---

## Library Use

You can import the configuration system directly in Python:

```python
import pwshpy as btcli

# Get the merged configuration object
config = btcli.get_config()
print(config.as_dict())

# Access specific sections
log_config = config.get("lib_log_rich", default={})
```
