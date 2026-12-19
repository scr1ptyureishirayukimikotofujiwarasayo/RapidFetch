# RapidFetch

A fast, dark-themed download manager for Linux desktops, built with Python,
Tkinter, and the standard library only. RapidFetch downloads files over HTTP
and HTTPS, verifies their length before publishing them, and uses parallel
byte-range requests for large files when the server supports them.

## Screenshot

> **Screenshot placeholder:** No screenshot has been committed yet. Before
> publishing, add a real capture of the RapidFetch window here (for example
> `docs/screenshot.png`) together with a short caption. Do not describe an
> image that is not in the repository.

## Features

- **Clean dark UI** with three tabs: **Downloads**, **Find Files**, and
  **History**.
- **HTTP and HTTPS only**: non-HTTP(S) schemes such as `file:`, `ftp:`,
  `javascript:`, and `data:` are rejected, including on redirects. Bare hosts
  like `example.com/file.zip` are normalized to `https://`.
- **Parallel byte ranges**: files of 2 MiB or more on range-capable servers are
  split into up to 8 contiguous byte ranges, fetched concurrently, and checked
  against the server's `Content-Range`. Range requests use `If-Range` plus
  ETag and Last-Modified checks; if range mode fails, the job falls back to a
  single full stream.
- **Queued jobs with live progress**: up to 3 downloads run at once while
  additional jobs wait in the queue. Each row shows size, percent, speed, ETA,
  and status.
- **Per-job controls**: pause and resume (within the running session), cancel
  and remove partial data, retry failed or canceled jobs, open the destination
  folder, and clear finished rows from the queue.
- **Find Files**: scans an HTML page for links, resolves relative and
  protocol-relative URLs against the page (and any `<base href>`), keeps only
  HTTP(S) links, removes duplicates and fragments, and lets you filter the
  results, then download selected links or all of them.
- **Download history**: completed downloads are recorded newest-first
  (up to 500 entries) in `history.json`, with actions to open the saved
  file's folder, download the URL again, or clear the history.
- **Safe file placement**: every download is written to a private
  `.rapidfetch-<uuid>.part` temporary file in the destination folder, its
  length is verified, the data is flushed to disk, and it is published under a
  unique name that never overwrites an existing file.
- **Filename sanitization**: URL and `Content-Disposition` names are reduced
  to a single safe path component, stripped of control and illegal characters,
  trimmed of dot/space tricks, and limited to 200 bytes.
- **Retries with backoff**: transient network failures and retryable HTTP
  status codes are retried up to 3 times with exponential backoff.
- **No third-party dependencies**: only Python's standard library and
  Tkinter are used.

## Requirements

- **Linux** with a graphical desktop session. RapidFetch is built and
  packaged for Linux/KDE, uses Tkinter for its window, and calls `xdg-open`
  (when available) for its browser and folder actions.
- **Python 3.9 or newer**.
- **Tkinter** (`python3-tk`, `python3-tkinter`, or your distribution's
  equivalent).
- Optional: `update-desktop-database` to refresh the desktop entry cache, and
  `xdg-open` (usually from `xdg-utils`) for opening folders and browser
  links.

There is **no Windows or macOS support**. The installer and launcher are
Linux shell/Python scripts, and the desktop integration uses freedesktop
`.desktop` entries.

## Quick start

Replace `YOUR_USERNAME` in the clone URL with the GitHub account or
organization that hosts the repository:

```bash
git clone https://github.com/YOUR_USERNAME/RapidFetch.git
cd RapidFetch
./install.sh
```

`YOUR_USERNAME` is a placeholder that **must be replaced**; the URL above
will not resolve until you do. To publish your own copy, create a GitHub
repository named `RapidFetch` under your account and push this project to it.

### What `./install.sh` does

The installer is user-local and never calls `sudo`:

1. Checks that the system is Linux, that `python3` is 3.9 or newer, and that
   `tkinter` can be imported.
2. If Tkinter is missing, prints package hints for Debian/Ubuntu, Fedora/RHEL,
   Arch, openSUSE, Alpine, and Gentoo, then exits without changing anything.
3. Installs `app.py` to
   `${XDG_DATA_HOME:-$HOME/.local/share}/rapidfetch/app.py`.
4. Installs an executable `rapidfetch` launcher to `~/.local/bin/rapidfetch`
   that runs `python3` on the installed `app.py`.
5. Installs `packaging/rapidfetch.desktop` to
   `${XDG_DATA_HOME:-$HOME/.local/share}/applications/rapidfetch.desktop`
   and runs `update-desktop-database` only if that command is available.
6. Prints a PATH hint if `~/.local/bin` is not currently on your `PATH`.

You can run the installer from any directory; it locates its source files
relative to the script itself.

## Launching

- From your application menu, search for **RapidFetch**.
- Or from a terminal:

  ```bash
  rapidfetch
  ```

  If the installer reported that `~/.local/bin` is not in your `PATH`, add it
  to your shell configuration (for example `~/.bashrc`) and open a new
  terminal:

  ```bash
  export PATH="$HOME/.local/bin:$PATH"
  ```

- To run directly from a checkout without installing:

  ```bash
  python3 app.py
  ```

## Uninstall

Run the uninstaller from the repository checkout:

```bash
./uninstall.sh
```

By default, `uninstall.sh` removes exactly:

- `${XDG_DATA_HOME:-$HOME/.local/share}/rapidfetch/app.py`
- `~/.local/bin/rapidfetch`
- `${XDG_DATA_HOME:-$HOME/.local/share}/applications/rapidfetch.desktop`

It removes the containing application data, bin, and applications directories
only when they are empty, and it **preserves `history.json`**. If the data
directory still contains history, it is left in place.

To remove the entire application data directory, including `history.json`:

```bash
./uninstall.sh --purge
```

`--purge` asks you to type `yes` before deleting anything. For scripted
uninstalls, you can skip that prompt by setting
`RAPIDFETCH_UNINSTALL_PURGE=YES` in the environment:

```bash
RAPIDFETCH_UNINSTALL_PURGE=YES ./uninstall.sh --purge
```

The uninstaller also never uses `sudo`.

## Usage

1. **Queue a download.** Paste or type a URL into the bar at the top and click
   **Download** or press **Enter**. The URL must be HTTP or HTTPS. You can
   also click **Paste** to extract the first URL from clipboard text, or
   **Browse in Firefox** to open the entered URL in your default browser
   (via `xdg-open`, falling back to Python's `webbrowser`).
2. **Choose a destination.** The destination defaults to `~/Downloads`. Use
   **Choose Folder** to pick another folder and **Open Folder** to open it in
   your file manager. The destination folder is created if it does not exist
   when a download starts.
3. **Watch progress.** The **Downloads** tab lists every job with file name,
   size, progress, speed, ETA, and status. Select a row to see details and the
   job progress bar.
4. **Control jobs.** With a row selected, use **Pause**/**Resume**, **Cancel**,
   **Retry** (for failed or canceled jobs), **Open Folder**, or
   **Clear Finished** to remove completed, failed, and canceled rows from the
   queue. Pausing and resuming apply to the current session; canceling removes
   the temporary partial file.
5. **Find files on a page.** Enter a page URL in the top bar and click
   **Find Files**. RapidFetch fetches up to 2 MiB of the page, lists the
   resolved HTTP(S) links it finds in the **Find Files** tab, and lets you
   filter them with the search box. Select one or more links and click
   **Download Selected**, or click **Download All**. Double-clicking a link
   downloads that single link. The links are queued into the chosen
   destination folder.
6. **Revisit downloads.** The **History** tab lists completed downloads,
   newest first. Select an entry to see its path and size, click
   **Open Folder** to reveal the saved file, **Download Again** to queue the
   original URL again, or **Clear History** to erase the saved list. Clearing
   history does not delete downloaded files.

## Security notes

- **Scheme restrictions.** Only `http` and `https` URLs are accepted.
  `validate_http_url` rejects missing hostnames, invalid ports, and embedded
  whitespace or control characters, and every redirect target is validated
  before it is followed.
- **No shell execution.** Opening folders and browser URLs uses argument lists
  with `xdg-open` (or `webbrowser`), never a shell.
- **No overwriting.** Downloads are written to a randomly named temporary file
  created with `O_CREAT | O_EXCL` in the destination folder. After the length
  is verified and the file is flushed, it is hard-linked to a unique final
  name; if the filesystem does not support hard links, RapidFetch reserves the
  new name with `O_EXCL` and atomically replaces only that reservation.
  Existing files are never overwritten; collisions get names like
  `file (1).pdf`.
- **No executable content.** Downloaded data is never executed, extracted, or
  marked executable. Files get the default regular-file permissions from the
  open mode and your umask (normally non-executable).
- **Length and identity checks.** Responses must use `Content-Encoding:
  identity`; encoding other than identity is rejected rather than saved as
  compressed bytes. Full downloads check the received byte count against
  `Content-Length` when present, and range downloads validate every
  `Content-Range`, response length, ETag, and Last-Modified value before
  trusting the data, falling back to a single stream if the server behaves
  inconsistently.
- **History privacy.** `history.json` is written atomically from a temporary
  file created with mode `0600` and then renamed into place. It stores the
  source URL, final URL, file path, file name, size, and completion time.
- **Transport caveat.** HTTPS uses Python's standard certificate verification.
  Plain HTTP is unencrypted, and RapidFetch does not verify checksums or
  digital signatures. Only download files from sources you trust, and treat
  URLs, file contents, and history entries with the same care as any other
  download.
- **Least privilege.** Neither `install.sh` nor `uninstall.sh` uses `sudo`;
  everything is installed under your home directory.

## Data locations

| Item | Location |
| --- | --- |
| Installed application | `${XDG_DATA_HOME:-$HOME/.local/share}/rapidfetch/app.py` |
| Launcher | `~/.local/bin/rapidfetch` |
| Desktop entry | `${XDG_DATA_HOME:-$HOME/.local/share}/applications/rapidfetch.desktop` |
| History | `~/.local/share/rapidfetch/history.json` by default, or `$RAPIDFETCH_DATA_DIR/history.json` if set |
| Default downloads | `~/Downloads` (change it in the UI before starting a download) |
| Partial downloads | `.rapidfetch-<uuid>.part` inside the chosen destination folder, removed on completion, failure, or cancellation |

Notes:

- The installer honors `XDG_DATA_HOME` for placing `app.py` and the desktop
  entry. The application's built-in data directory defaults to
  `~/.local/share/rapidfetch`; if you use a custom `XDG_DATA_HOME` and want
  history stored alongside the installed app, launch with
  `RAPIDFETCH_DATA_DIR="$XDG_DATA_HOME/rapidfetch" rapidfetch`.
- If the process is killed hard (for example `SIGKILL` or a power loss),
  an unreferenced `.rapidfetch-*.part` file can remain in the destination
  folder. It is safe to delete.
- No settings file is written; window state and the chosen folder reset when
  the app exits.

## Limitations

- Linux only (KDE/freedesktop integration); Windows and macOS are not
  supported.
- HTTP and HTTPS only. There is no FTP, SFTP, BitTorrent, or video-site
  support.
- No cross-session resume: pause/resume works while RapidFetch is running,
  and canceling or quitting removes partial data rather than resuming it later.
- No checksum, signature, or malware verification, and no authentication or
  proxy configuration UI (standard environment proxy variables may still be
  honored by Python's `urllib`).
- HTML scanning covers links in `<a>`, `<area>`, and `<base>` tags in the
  first 2 MiB of a page; it does not run JavaScript or parse dynamically
  generated links.

## Project structure

```text
RapidFetch/
├── app.py                       # Tkinter application and download engine
├── install.sh                   # User-local installer (Linux, no sudo)
├── uninstall.sh                 # User-local uninstaller (supports --purge)
├── packaging/
│   └── rapidfetch.desktop       # Freedesktop launcher entry
├── tests/
│   └── test_core.py             # Standard-library unittest suite
├── .gitignore
├── CONTRIBUTING.md
├── LICENSE                      # MIT License
└── README.md
```

## Contributing

Contributions are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for setup,
testing, style, commit, and pull-request guidance.

## Testing

The test suite needs no display server and uses only the standard library:

```bash
python3 -m py_compile app.py
python3 -m unittest discover -s tests -v
bash -n install.sh uninstall.sh
```

`tests/test_core.py` imports `app.py` without creating a Tk window and covers
URL normalization and scheme rejection, filename sanitization, unique
collision naming, byte-range splitting, `Content-Range` parsing, size
formatting, HTML link extraction, and history save/load/clear behavior.

## License

Released under the [MIT License](LICENSE). Copyright (c) 2026 scr1pt.
