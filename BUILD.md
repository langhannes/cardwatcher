# Building the CardWatcher executable

The standalone `.exe` is built with PyInstaller. To keep the binary small and
predictable we use a **whitelist** approach: build inside a clean virtualenv that
contains **only** the packages CardWatcher actually needs (listed in
[requirements.txt](requirements.txt)).

PyInstaller bundles whatever it can reach through imports. If you build from a
Python that also has unrelated packages installed (e.g. `torch`, `scipy`,
`pandas`, `transformers`), PyInstaller follows transitive/optional imports into
them and the exe balloons — a real build hit ~346 MB this way, exceeding
GitHub's 100 MB file limit. A clean build env physically cannot bundle what is
not installed, so it stays around ~30 MB without any `excludes` blacklist.

## One-time: create the build venv

```powershell
py -3.12 -m venv .venv-build
.\.venv-build\Scripts\python.exe -m pip install --upgrade pip
.\.venv-build\Scripts\python.exe -m pip install -r requirements.txt pyinstaller
```

`.venv-build/` is gitignored.

## Build

```powershell
.\.venv-build\Scripts\pyinstaller.exe cardwatcher.spec
```

The exe is written to `dist/CardWatcher.exe` (~30 MB). It expects the
`cardwatcher-data/` directory as a sibling, containing `pages/`, `archive/`,
`images/`, and `changes/`.

`templates/` and `static/` are bundled into the exe (see `datas` in
`cardwatcher.spec`), so it needs no web files beside it. PyInstaller's
incremental build does **not** notice when only those files changed and keeps
the old exe ("checking EXE" with no rebuild). After a template- or static-only
change, build with `--clean`:

```powershell
.\.venv-build\Scripts\pyinstaller.exe cardwatcher.spec --noconfirm --clean
```

## When you add a new dependency

Add it to `requirements.txt`, then reinstall it into the build venv before
rebuilding:

```powershell
.\.venv-build\Scripts\python.exe -m pip install -r requirements.txt
```

Do **not** add real dependencies only as PyInstaller `hiddenimports` — the
whitelist in `requirements.txt` is the single source of truth for what gets
bundled.

## Releases

`dist/` is not committed. [The Windows build workflow](.github/workflows/build-windows.yml)
runs the tests, builds the exe on a clean Windows machine and checks that it
starts, for every pull request and every push to `main`; the exe is attached to
the run as an artifact. To publish a version, push a tag:

```bash
git tag v1.0.0
git push origin v1.0.0
```

This creates a GitHub release with `CardWatcher.exe` and its SHA-256 checksum,
and the README's download link then points at it.
