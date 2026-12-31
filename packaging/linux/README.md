# Linux packages

`build.sh` makes a `.deb` and an `.rpm` that need no Python on the target computer. They install:

| Path | What |
|---|---|
| `/opt/imgstrip/python` | A private Python ([python-build-standalone](https://github.com/astral-sh/python-build-standalone)) with imgstrip and its libraries, signing support included |
| `/usr/bin/imgstrip`, `/usr/bin/imgstrip-web` | The two commands |
| `imgstrip-web.desktop`, `imgstrip.svg` | The application menu entry for the web app |

The libraries are bundled because distributions ship an older Pillow than imgstrip needs, and no `pillow-heif`.
A frozen executable (PyInstaller) is not an option: the decoder sandbox starts a second Python and refuses without one.

**Runs on** x86-64 and arm64 with glibc 2.34 or later: Debian 12, Ubuntu 22.04, RHEL 9, current Fedora, and newer.

## Build

On the architecture you are building for:

```console
go install github.com/goreleaser/nfpm/v2/cmd/nfpm@v2.49.2
NFPM="$(go env GOPATH)/bin/nfpm" packaging/linux/build.sh
```

The packages land in `dist/`, replacing earlier ones for the same architecture. Test one in a clean container (this
also uninstalls it and looks for leftovers):

```console
docker run --rm -v "$PWD/dist:/dist:ro" -v "$PWD/packaging/linux:/t:ro" debian:bookworm sh /t/test-install.sh /dist
```

The "Linux packages" workflow does both for each architecture, and attaches the packages to a GitHub release when one
is published.

## Keep it up to date

The packages do not get their distribution's security updates, so a fix in Python or a bundled library reaches people
only through a new imgstrip release. The weekly "Dependency audit" workflow checks `requirements.lock`.

* **Libraries:** run `packaging/linux/lock.sh --upgrade` and commit `requirements.lock`.
* **Python:** change the four `PY_` lines at the top of `build.sh`.
