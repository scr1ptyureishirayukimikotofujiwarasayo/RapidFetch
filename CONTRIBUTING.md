# Contributing to RapidFetch

Thanks for your interest in improving RapidFetch. This document covers local
setup, tests, coding style, commit conventions, and pull requests.

## Setup

RapidFetch targets **Linux**, **Python 3.9+**, and **Tkinter**, with no
third-party Python dependencies. Both `app.py` and the tests use only the
standard library.

1. Fork the repository on GitHub, then clone your fork (replace
   `YOUR_USERNAME` with your GitHub account):
   ```bash
   git clone https://github.com/YOUR_USERNAME/RapidFetch.git
   cd RapidFetch
   ```
2. Check your Python and Tkinter installation:
   ```bash
   python3 --version
   python3 -c 'import tkinter; print(tkinter.TkVersion)'
   ```
   If Tkinter is missing, install your distribution's `python3-tk` or
   `python3-tkinter` package (the installer prints hints if you run
   `./install.sh`).
3. Create a topic branch for your change:
   ```bash
   git switch -c fix/short-description
   ```
4. Run the app from the checkout while developing:
   ```bash
   python3 app.py
   ```

You do not need `sudo`, and you do not need to install RapidFetch system-wide
to test changes. If you want to test the installer, run `./install.sh` and
later `./uninstall.sh` as your normal user.

## Tests

Run all checks before opening a pull request:

```bash
python3 -m py_compile app.py
python3 -m unittest discover -s tests -v
bash -n install.sh uninstall.sh
git diff --check
```

- Tests must run without opening a GUI window; `tests/test_core.py` imports
  `app.py` directly and must not call `tk.Tk()`.
- Use `unittest` and the standard library only. Do not add pytest or other
  test dependencies.
- New behavior in URL validation, filename handling, range splitting, link
  extraction, formatting, or history persistence should come with focused
  tests.
- When changing history behavior, use `tempfile.TemporaryDirectory` so tests
  never touch a real `history.json`.

## Style

- Follow PEP 8 conventions: 4-space indentation, two blank lines around
  top-level definitions, and reasonably short lines.
- Keep `app.py` runnable with **Python 3.9**. Do not use syntax or standard
  library APIs newer than 3.9, and keep `from __future__ import annotations`
  at the top of `app.py`.
- Keep the runtime dependency-free: standard library and Tkinter only.
- Keep networking and file I/O off the Tk UI thread. Worker threads should
  communicate with the UI through the existing queue/event mechanisms.
- Preserve the security invariants: HTTP/HTTPS-only validation for inputs and
  redirects, `Content-Encoding: identity` enforcement, length verification
  before publishing, private temporary files, and no overwriting of existing
  files. Never introduce `shell=True` or execute downloaded content.
- Keep changes focused. Update `README.md`, `CONTRIBUTING.md`, and tests when
  behavior, installation steps, or data locations change.
- Do not commit `history.json`, `.rapidfetch-*.part` files, virtual
  environments, build output, or screenshots that have not been captured from
  the real application.

## Commits

- Make one logical change per commit and keep commits reviewable.
- Use an imperative subject line, for example:
  `Add retry handling for HTTP 429 responses`, not `Fixed stuff`.
- Keep the subject under about 72 characters and leave a blank line before the
  body. Explain the "why" in the body when it is not obvious.
- Mention user-visible effects and the tests you ran.
- Avoid committing generated files, secrets, or unrelated formatting churn.
- Run `git diff --check` before committing to catch whitespace errors.

## Pull requests

1. Rebase or merge the latest `main` into your topic branch and resolve
   conflicts.
2. Make sure the full test command list above passes and paste the relevant
   output in the pull request description.
3. Describe what changed and why, reference related issues (for example
   `Fixes #12`), and note any user-visible behavior changes.
4. For UI changes, include a real screenshot of the running app in the pull
   request (do not fabricate screenshots or add placeholder images to the
   repository without a real capture).
5. Confirm that the change works on Linux with Python 3.9+ and Tkinter, and
   that you have not introduced non-standard-library dependencies.
6. Keep the pull request focused; split unrelated refactors into separate
   pull requests.

By contributing, you agree that your contributions are licensed under the
project's [MIT License](LICENSE).
