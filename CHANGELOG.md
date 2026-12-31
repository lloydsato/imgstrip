# Changelog

All notable changes to imgstrip. Versions follow [semantic versioning](https://semver.org/); each released version is
tagged `vX.Y.Z` in the repository and archived on Zenodo with its own DOI (see `CITATION.cff`).

## Unreleased

### Documentation

- The README says how to install, update and remove the Linux packages.

## [2.3.0]

imgstrip can now be installed on Linux without Python, from a `.deb` or an `.rpm`. The fixes are for TIFFs with an
orientation tag, converted animations, 16-bit grey pictures and lossless WebP output.

### Added

- **Linux packages.** `packaging/linux/build.sh` makes a `.deb` and an `.rpm` for x86-64 and arm64 that carry their own
  Python and libraries, so imgstrip installs on Debian 12, Ubuntu 22.04, RHEL 9, Fedora and newer without `pip`, with
  a menu entry for the web app. A workflow tests them in clean containers and attaches them to each GitHub release.

### Fixed

- **A TIFF with an orientation tag is turned once, not twice.** Pillow 13 turns a TIFF page as its Orientation tag says
  while it loads it, and imgstrip then turned the turned pixels again: a mirrored or upside-down picture came out as
  stored, and one turned a quarter came out upside down, while the report said the orientation was applied. It
  happened to every TIFF with an orientation other than 1 (8-bit, 16-bit, every page of a multi-page file), and the
  checks passed, because they compare the output with what imgstrip meant to write. imgstrip now undoes the decoder's
  turn as soon as a page is loaded and applies the orientation itself, as for every other format, so
  `--no-auto-orient` keeps a TIFF's pixels as stored again, and the comparison behind Content Credentials (which
  applies no orientation) sees the stored pixels of a TIFF too.
- **Converting an animation keeps how often it plays.** The formats count differently: a GIF's loop count is the
  number of repeats after the first play, and a GIF without one plays once, while an APNG and a WebP count every play.
  The number was copied across unchanged, so a GIF that plays once became an APNG or WebP that repeats forever, and a
  GIF with a loop count of 3 (four plays) an APNG or WebP that played three times; a WebP or APNG that plays once
  became a GIF that played twice. The number of plays is now kept, and written in the output format's own terms.
  Pillow's AVIF encoder cannot store a count, and its sequences repeat forever, so an AVIF output of an animation that
  plays a set number of times now says so in a warning; an AVIF input counts as repeating forever.
- **16-bit grey is scaled to 8 bits, not clipped.** Writing a 16-bit grey picture (PNG, TIFF, PGM) as JPEG, WebP,
  AVIF, HEIF, BMP or GIF used Pillow's own conversion, which clips every sample above 255 to white: a full-range
  picture came out almost all white, and the checks passed, because they compared the output with the clipped copy.
  Each sample is now scaled to the nearest 8-bit level. GIF output now also warns that the precision was reduced.
- **A 16-bit PGM converts to every format.** Pillow opens one as a 32-bit integer image, so imgstrip refused any
  output but PNG and TIFF ("I-mode (32-bit) images can only be written as TIFF") and wrote TIFF with 32-bit samples.
  It is now treated as the 16-bit grey it is.
- **WebP output of a lossless input is lossless.** Only PNG, GIF, BMP and TIFF counted as lossless, so a TGA, ICO,
  QOI, PPM, PCX, SGI, PSD or JPEG 2000 picture became lossy WebP, and a palette graphic from one of them was refused
  (its dither is what a lossy codec reproduces worst). Now only a picture from a lossy codec (JPEG, AVIF, HEIF, lossy
  WebP) is written as lossy WebP.
- **`kept` says what the output stores.** Its loop count is the output's own (`null` for a GIF that plays once, `0`
  for any AVIF), not the input's, and a GIF's frame durations are the rounded tens of milliseconds the file holds
  (an APNG's 15, 33 and 7 ms are 20, 30 and 10 ms in a GIF), not the input's.

- **A batch with `--scrub-prnu` now sizes its workers for the memory the scrub needs.** The regrain 2.2.0 added holds
  100 to 200 MB for each strip it works on, whatever the size of the picture, and a 16-bit RGBA picture peaked at 66 to
  78 bytes per pixel where plain cleaning needs 33 to 42. The automatic worker count of a batch (`-j` not given) still
  assumed plain cleaning, so on a computer short of memory it could start more workers than fit: at 6 megapixels an
  8-bit picture needed about 230 MB where 70 MB was assumed. With `--scrub-prnu` it now allows 256 MiB more per worker,
  and 68 bytes per pixel instead of 44 for 16-bit PNG and for TIFF. The figures, measured with the new
  `scripts/memory_table.py --scrub-prnu`, are in the reference's Memory section.
- **The web app no longer runs more threads than the computer has cores.** It cleans up to four files at once (half
  the cores), and each could regrain `--scrub-prnu` strips or try `--optimize` strategies on up to four threads, so
  eight cores could get sixteen threads, each regrain thread with its own strip in memory. The threads are now shared
  out among the files: two each on eight cores, four each from sixteen. Results are byte for byte the same.

### Documentation

- The Memory section of the reference is measured again on Pillow 13.0 (it named Pillow 12.3, which imgstrip no longer
  supports) and has a table for `--scrub-prnu`, and the regrain's description says how much memory each strip it
  works on holds. The test count reads about 3,100 (was about 2,000).

## [2.2.0]

Two of the optional scrubs do more for less: `--scrub-prnu` now takes the camera's sensor fingerprint out of the
picture instead of only shifting it, and `--scrub-lsb` writes low bits that look like the picture's own. Files
cleaned without either option are byte-identical to 2.1.1's (`--scrub-dct` and `--scrub-alpha` are random, as
before), apart from an animation that 2.1.1 refused, which now goes through (see Fixed).

### Changed

- **`--scrub-prnu` takes the camera's sensor fingerprint out of the picture before it warps it.** The warp alone
  only desynchronised the pattern: an attacker who could undo the warp (for example by registering the photo to
  another shot of the same scene) got it all back. Now the finest grain, where the pattern lives, is replaced with
  fresh random grain of the same strength first. Each pixel is predicted from its neighbours alone (non-local means
  that never looks at the pixel itself or the eight pixels touching it, into which a phone's demosaicing spreads the
  pattern); detail the neighbours cannot predict, such as an edge, is kept but taken from the two neighbours along
  it. The camera's noise level is measured in every photo per brightness and colour channel, and brightness bands
  made only of texture are recognised, so foliage is not mistaken for noise. The warp is now half as large (about
  1.9 px typical at 1 MP, 3.5 px at 12 MP). On 24 photos from six phones of the VISION dataset, with the phones'
  fingerprints known, the median PCE was 28 (unscrubbed: about 6,300; other phones: 29); an attacker who undid the
  warp exactly got a median of 32, worst 85, where the warp alone gave 3,526, worst 16,930. PSNR against the original
  rose from 21.4 to 24.0 dB. Dense fine texture comes out slightly softer and grainier at 100 % zoom, and a 12 MP
  photo takes about 15 s on one core (about 5 s on four).
- **`--scrub-lsb` writes bits that look like the picture's own, not random ones.** Each new least-significant bit is
  worked out from the rest of the value (`x >> 1`, which the scrub keeps) and from the samples around it, never from
  the old bit, so two pictures that differ only in their low bits come out byte for byte the same: a message kept in
  them is gone, as before. A sample leans towards the side most of its eight neighbours are on, ignoring neighbours
  across an edge; in a flat area it goes to the value nearer the end of the range, so pure white and pure black stay
  exact and a flat area stays flat. Random bits destroyed a message just as well but cost about twice the error in
  smooth areas, made flat areas incompressible (a screenshot grew about fourteen times), and made every cleaned file
  read to steganalysis, `--deep` included, as one carrying a full payload. On 500 images of the public Stego Images
  Dataset (real JavaScript, HTML, PowerShell, URL and Ethereum payloads embedded with an LSB tool), every one of the
  499 that differ from their clean original only in the low bits came out identical to the cleaned clean original;
  `--deep` flagged none of the cleaned files (random bits: all of them); files were 0.98 times the size of the clean
  original (random bits: 6.45 times), and PSNR against it rose from 51.1 to 53.7 dB. The output no longer depends on
  chance, so the same input always gives the same file.
- **`--scrub-lsb` on its own now evens out a 255-versus-254 message in the alpha channel of solid areas.** 254 and 255
  differ only in the low bit, and a 254 among solid pixels now becomes 255 (with random bits half of them stayed 254,
  so about three quarters of such a message could still be read). Alpha 0 and 255 are still kept exactly, so 0-versus-1
  over clear areas, or a wider difference such as 255-versus-253, still needs `--scrub-alpha`.

### Fixed

- **An animation whose frames become identical once cleaned is no longer refused.** Pillow's animation writers fold a
  frame that repeats the one before it, so an animated PNG whose frames differed only in colour hidden under fully
  transparent pixels was written with fewer frames than it was checked against, and the run failed with "output has 1
  frame(s), expected 2". With the new `--scrub-lsb` the same happens to frames that differed only in their low bits.
  Such frames are now folded into the frame before them first (durations added, so the animation plays as long), and
  the report says how many.

## [2.1.1]

Fixes from a security audit of 2.1.0: seventeen issues, none of which lets hidden data reach a cleaned file or
escape the decoder sandbox. Three are of medium severity; each fix has a regression test that fails on 2.1.0.

### Security

- **`-r` no longer follows a name that was swapped after the folder was searched.** A file or a folder that the walk
  found, replaced by a symbolic link (or a pipe, or another file) before imgstrip read or wrote it, made imgstrip read
  a file outside the tree and write its cleaned copy where the folder's owner could read it, or, with `-i`, replace a
  picture outside the tree. Walked files are now opened one name at a time from the folder you named, never through a
  link, and only while each is still the file or folder that the walk saw; the cleaned copy (and with `-i` the
  replacement and `--backup-suffix` link) is written through the same pinned folder. A name that changed is skipped
  with "changed since the folder was searched". A link you name yourself is still followed, as documented.
- **The memory estimate of a batch no longer waits on a named pipe** swapped in after the walk, and reads the heads of
  the files in the decoder sandbox like every other parse of a file somebody else made, not in the main process.
- **The inspector's work is bounded by the size of the file in four more places**, each of which a small crafted file
  could make take minutes to hours of CPU or gigabytes of memory, past the parse deadline: a TIFF Compression tag
  with a huge count was unpacked again for every strip; TIFF sub-directories that overlap were each parsed in full
  (a new budget refuses directories that together hold far more entries than the file has room for); HEIF/AVIF item
  references and property associations trusted the counts they declare and read past their own box; and a reversed
  chain of derived-image references took one pass over all references per link. Every loop over such counts now also
  checks the deadline.
- **`--jpeg-lossless` no longer copies restart-interval (DRI) segments that a later one overrides before any scan.**
  Each carried two free bytes through the lossless rebuild. Like the quantisation and Huffman tables, the interval is
  now written just before a scan that uses it, and only when it changes.
- **Data after a JPEG's end-of-image marker can no longer make the count of embedded images quadratic** (a chain of
  comments that each hold a start-of-image pattern was walked again from each one).
- **Limits**: an animation has at most 10,000 frames (the pixel budget allowed millions of 1×1 frames), and a
  progressive JPEG read by the coefficient reader at most 100 scans (as libjpeg-turbo recommends).
- **The 16-bit PGM/PPM reader refuses a header it reads differently from Pillow** (a comment ended by a carriage
  return), so the decoded picture can never be larger than the size that `--max-pixels` checked.
- **The independent readers are never found through a relative `PATH` entry** such as `bin`; only `.` was excluded.
- **The web app shows a processing record's date with invisible characters replaced**, like its other text fields, and
  **the hash list quotes cells with a semicolon** (the list separator of many locales) and neutralises a formula after
  leading spaces or control characters.

## [2.1.0]

Faster, with nothing about what is checked changed: the picture is still rebuilt from its pixels, decoded in the
sandbox, and every output must pass both stages of verification. Cleaned files are byte-identical to 2.0.9 in every
mode (`--scrub-dct` is random, as before).

### Changed

- **imgstrip's JPEG coefficient reader is about twice as fast** on large pictures (12 MP: 1.8 s instead of 3.6–4.1 s).
  One 16-bit table lookup now resolves a Huffman code together with the value bits that follow it, and the scan is read
  32 bits at a time. It is what `--jpeg-lossless`, `--jpeg-canonical`, `--scrub-dct` and `--independent-jpeg-check`
  read the input and the output with: cleaning a 12 MP JPEG takes 3.8 s instead of 7.3 s with `--jpeg-lossless`,
  6.2 s instead of 9.4 s with `--jpeg-canonical`, 4.0 s instead of 6.2 s with `--scrub-dct` and 4.6 s instead of 7.7 s
  with `--independent-jpeg-check` (whose decoder now takes the "about 0.3 s per megapixel" the reference gives; it
  took 0.45 s). A differential run against the previous reader on 2,747 inputs (the fixtures and 40 corruptions of
  each) read the same coefficients and stopped with the same error on every one.
- **The structural walk of a PNG, TIFF or GIF output runs beside Pillow's decode of it**, for pictures of a megapixel
  or more. Both must still pass; the error and the decoder warnings reported are the ones the two give one after the
  other. Verifying a 12 MP picture takes 0.76 s instead of 0.97 s as PNG, 0.23 s instead of 0.45 s as TIFF and 3.9 s
  instead of 4.8 s as GIF. The independent readers (refdecode, the coefficient reader) still run on their own, after
  Pillow's decode is released, so the peak memory of `docs/REFERENCE.md` is unchanged.
- **`--optimize` is about twice as fast.** Each filter strategy is computed once and compressed with both zlib
  strategies, and when files are cleaned one at a time the four strategies are tried side by side (a batch's workers,
  which already keep every core busy, try them one after another). A 12 MP photo takes 5.4 s instead of 12.4 s; a
  smooth, generated 12 MP picture, much slower to compress, 29 s instead of 66 s (16-bit: 37 s instead of 84 s), with a peak
  memory of 387 MB instead of 429 MB (16-bit: 499 MB instead of 450 MB).
- **The decoder sandbox starts before the first file needs it**: the web app starts two at launch, and the command
  line one while it sets up (loading a signing or record key, asking for its passphrase) when it cleans files in its
  own process. A sandbox takes 0.2–0.3 s to start; the first files now wait less for it, or not at all.

## [2.0.9]

Fixes the CI failure that remained after 2.0.8. The runner's ImageMagick (7.1) cannot decode any HEIC file, because its
libheif has no HEVC decoder plugin installed, and `imgstrip --self-test` and the differential tests took that for a defect
in the cleaned file. Nothing about how pictures are cleaned or verified changed.

### Fixed

- **An independent reader that has no decoder for a format was counted as rejecting the output.** ImageMagick on a
  libheif whose HEVC or AV1 decoder is a separate package that is not installed answers every HEIC or AVIF file with "No
  decoding plugin installed for this compression format". imgstrip now takes that, like the other "no decoder" messages
  it already knew, to mean that the reader has no opinion on the format; a reader that rejects a file for any other reason
  is still a problem. On such a system `imgstrip --self-test` exited with 1 and 22 differential tests failed.

## [2.0.8]

Fixes the failing CI of 2.0.7. The test jobs install the newest c2pa-python, 0.39, which lays out a credential's actions
differently from 0.38, the version the code was written and tested against, and every credential was refused. The engine
that rebuilds and verifies pictures is untouched; only the signing of Content Credentials was affected.

### Fixed

- **Credentials could not be written with c2pa-python 0.39.** 0.38 kept all of a credential's actions in one
  `c2pa.actions.v2` assertion. 0.39 keeps the automatic "opened" action in that one and the actions imgstrip adds in a
  second assertion of the same kind, `c2pa.actions.v2__1`. The check that refuses any credential that is not exactly what
  imgstrip wrote took the second for an unexpected assertion, so every signing failed closed ("The credential holds
  unexpected assertions: c2pa.actions.v2__1"), and so did `--self-test`. The check now accepts both layouts and nothing
  else: with two assertions, the first holds the "opened" action alone and the second exactly the actions imgstrip adds;
  a third assertion of the kind, an extra action or an extra key is refused as before.
- **The lint job failed on two unused imports** in the tests of 2.0.7.

### Changed

- `c2pa-python` is limited to the versions that were tested, `>=0.38,<0.40` (it was `>=0.38,<1`). A library below 1.0 may
  change what it writes in any release, and imgstrip checks that item by item; a newer release is added to the range
  once the tests pass with it.
- The `minimum-versions` CI job also installs the lowest supported c2pa-python (0.38.0), so both layouts are tested on
  every push (the other jobs install the newest).

## [2.0.7]

Fixes for the issues a review of the code of 2.0.6 found: six that it reproduced on synthetic inputs and one that it saw
in the code. The review found no way for hidden data to reach a cleaned file, none out of the decoder sandbox from a
hostile image and none past the web interface's launch key and token; these are gaps around the sandbox, one missing
startup check, one availability problem, one misleading verdict and one access check that failed open. The engine that
rebuilds and verifies pictures is untouched, and cleaned files are byte-identical to 2.0.6 in every mode.

### Fixed

- **A decoder could read the folder imgstrip was started from.** `python -m imgstrip` and a script put that folder on
  the import path, and the worker could read every file in it. The worker may now read the Python installation, the
  folders its imported modules came from and the libraries it has mapped, and no other entry of the import path.
- **A confined decoder could signal other processes of the user through `fcntl`.** `F_SETOWN`, `F_SETOWN_EX` and
  `F_SETSIG` name a process that is signalled when a file is ready; the system-call filter now refuses them. (On
  Linux 6.12 and later Landlock's signal scope stopped the signal anyway; the filter does not rely on it.)
- **A confined decoder could change the priority of its whole process group or of every process of the user.** The
  filter checked the id given to `setpriority` and `ioprio_set` but not the kind; it now allows only the kind that
  means one process, and only the caller itself.
- **The Pillow floor was declared but not checked.** `pyproject.toml` asks for Pillow 13.0.0 or newer, which has the
  fix for returning uninitialised memory as the pixels of some damaged TIFFs (GHSA-q45j-58j2-45rg), but an older Pillow
  already in the environment was used without a word. Importing imgstrip on one now fails with a message that says why
  and how to upgrade.
- **A crafted TIFF of 512 KiB made the camera-RAW check hold about 2 GiB.** The check ran in the main process and copied
  the values of all 4,096 tags of a directory, each of which could point at nearly the whole file. It now reads the tag
  numbers only, and the TIFF reader refuses a directory whose tag values together exceed eight times the file (and
  1 MiB), which no well-made file does. This also applies with `--no-sandbox`.
- **`--verify-record` said "ok" and exited 0 for a record signed again with any key.** Anyone can make a record and sign it
  with a key of their own, so a signature that was not compared with a key you trust is no longer a pass: it is reported
  as UNCHECKED and exits 3, like an unsigned record. Pin the signer with `--record-pubkey` to get "ok" and exit 0.
  `Verdict.ok` in the library means the same (a valid signature by the key the reader trusts).

- **The web interface's same-user check let a connection through when it could not tell whose it was.** On Linux the
  app asks the kernel's table of TCP connections who owns the other end. When the table works but does not list the
  connection, the owner is unknown and the connection is now refused. Where the table cannot be read or lists nothing
  (another system, a restricted container) the check is skipped as before, and the launch key and token remain the gate.

### Changed

- `--self-test` and `probe_limits` also try, from inside a worker, to renice the worker's group and to name the main
  process as the owner of a pipe.

## [2.0.6]

Fixes for the twelve issues a security test of 2.0.5 found. The test found no way for hidden data to reach a cleaned
file and no way out of the decoder sandbox; these are integrity, privacy, hardening and availability gaps around them.
The engine that rebuilds and verifies pictures is untouched, and cleaned files are byte-identical to 2.0.5 in every
mode.

### Fixed

- **A hostile HEIF or AVIF could hold the inspector for minutes.** The item-location table is now read within its box:
  a count or an extent that cannot fit is a malformed file, the loop reports to the inspector's time budget, and an
  item's extents may not add up to more than the file. A 1.7 KB file that kept a core busy for six minutes is refused
  at once. Both files that showed it are regression tests.
- **A signed record with a repeated JSON key verified as trusted.** Different readers (and people) take the first or
  the last value, so a forged operator, case or hash could sit above the signed one. A record that repeats a key at any
  level is now invalid.
- **A record accepted fields outside the signed part.** Only `record` and `signature` may be in the file, and only the
  four signature fields in the signature block; anything else makes it invalid.
- **Case and operator accepted text that reads differently from its bytes.** Text-direction marks and zero-width
  characters are refused (the joiners some scripts need stay). Text shown from a record made elsewhere has controls and
  such characters replaced, so they cannot reach a terminal or the page.
- **The record kept the values of what it removed**: a location, a camera, the text of a comment. It now keeps the
  category and label of each item only, and leaves the names of ICC profiles out of the actions and warnings.
- **A passphrase-protected record key was stretched with 2,048 PBKDF2 rounds**, which the library does not let a caller
  raise. New protected keys use scrypt (128 MiB) and ChaCha20-Poly1305, with the settings authenticated and capped when
  a key is opened. Keys made by earlier versions still open.
- **A confined decoder could change other processes' limits, priority and CPUs.** `prlimit64`, `setpriority`,
  `ioprio_set` and the `sched_set*` calls (and `migrate_pages`, `move_pages`) now work only on the caller itself.
- **A worker could lift its own CPU and memory caps.** The hard limits now equal the soft ones.
- **A decoder outlived the program that started it.** If the program was killed during a job, the zygote and its worker
  ran on until the CPU limit. The zygote now stops its worker and ends when its parent goes, and the time a job may take
  is based on what the file can hold, not on the limit on pixels, so a small file no longer gets six minutes.
- **The save-to-folder guard protected hidden folders only inside `$HOME`.** It now covers every home folder in the
  account database, and refuses `.ssh`, `.gnupg`, `.aws`, `.azure`, `.kube` and `.docker` wherever they are.
- **A link swapped in while saving could send a file into a guarded folder.** The folder is opened once without
  following a link, its real location is checked, and the files are written through that handle.
- **The launch key was in the browser opener's command line**, where other users can read it. On Linux the app also
  checks who connects, so a key read that way is of no use; elsewhere the opener now gets a private page (mode 0600,
  deleted when the key is used) that sends the browser on.

### Changed

- The web app rejects a request with two `Host` headers or an absolute-form request target.
- The record window shows a green tick only for a signature made with a key you trust; a signed record whose key was
  not compared says only that the signature matches.
- The hash list (CSV) leaves out text-direction marks and zero-width characters from file names.
- A public key of small order, which verifies a signature chosen without any secret, makes a record invalid.
- `--self-test` also checks that a worker cannot change other processes' limits, priority or CPUs.

## [2.0.5]

The web app's options are reorganised so they stop crowding the screen. The engine, the sandbox, the checks and the
command line are untouched, and the cleaned files are byte-identical to 2.0.4 in every mode.

### Changed

- **Options opens on three presets instead of a wall of switches.** *Sharing* is the standard cleaning, *Evidence* is
  the standard cleaning plus a signed processing record (with the case, operator and signing key right under it), and
  *Custom* shows the full list, as before. Sharing and Evidence put every option back to its standard value; Custom
  keeps what is set. The *Deep scan* switch and the case and operator text are not part of a preset. The choice is
  remembered between launches, except Evidence, which signs and so is never carried over (it comes back as Sharing); a
  save made by an older version with changed options opens as Custom. The Options button names the preset when it is not
  Sharing.
- **Check a record has its own window**, opened from the header, instead of sitting at the bottom of the tray. The
  verdict is a headline (Trusted, Signed with the key not checked, Not signed, Cannot be trusted) with one line for each
  thing checked, each with its own icon, then the case, operator, time, key and both fingerprints.
- **The records have their own button** (*Record*, or *Records (n)*) in the bar at the bottom, beside *Save to folder*,
  so they no longer need the tray to be open. They are still never in the images' ZIP or *Save to folder*.
- The record panel is shorter: one paragraph, no repeated warning, no checker.
- On a phone the header buttons shorten (*Check*, *Options*) and the local-only note keeps only its dot.

### Added

- **Check a record against the image.** The new window also takes the image, and says whether it is the original or the
  cleaned file the record describes, or reports a problem when it is neither. Only the image's SHA-256 is computed, in the
  browser, and sent: the picture never leaves the page. `/api/record/verify` accepts `image_sha256` and answers `image`.
- `tests/test_preset_ui.py`, a real browser driving the presets, their persistence, the migration of an older save and
  the rule that Evidence is never believed from storage; new cases in `tests/test_record_web.py` and
  `tests/test_record_ui.py`.

## [2.0.4]

A signed **processing record**, for people who must be able to show later what was done to a file: the new, optional
`--record` (and *Keep a processing record* in the web app). Nothing changes unless you ask for it: the cleaned files are
byte-identical to 2.0.3 in every mode, with or without a record, and the engine, the sandbox and the checks are untouched.

### Added

- **A record of each cleaning, kept beside the evidence and never inside the image.** After a file is cleaned, imgstrip
  writes a small JSON file with the SHA-256 of the original and of the cleaned file (and their sizes and formats), the
  versions of imgstrip, Python, Pillow and numpy, the options used, what was removed, the actions taken, the warnings,
  the checks that passed, the time (UTC, to the second) and an optional case reference and operator name. It holds no host
  or user name. It is named after the cleaned file and a stretch of its hash (`photo.jpg.<12 hex>.imgstrip-record.json`),
  written private to its owner (mode 0600, in a folder made 0700) and never replaces an earlier record unless `--force`
  is given. `--record DIR` turns it on; `--case TEXT` and `--operator TEXT` fill the two optional fields.
- **Signed with your own key, so an edit shows.** The record is signed with an Ed25519 key you make with
  `--new-record-key FILE` (private key mode 0600, optionally protected by a passphrase, and `FILE.pub` to hand to
  whoever checks your records) and name with `--record-key FILE`. The signature covers the *canonical form* of the record
  (sorted keys, no spaces, ASCII escapes; the record holds no floating-point numbers) so any JSON library can check it;
  the format is written down in `docs/REFERENCE.md`. Passphrases are taken from `IMGSTRIP_RECORD_PASSPHRASE`, from
  `--record-passphrase-file` or typed, and never from the command line. Signing needs the new optional extra
  `pip install 'imgstrip[record]'` (the `cryptography` library; it is the only thing the extra adds, and it is unrelated to
  the C2PA extra). Without a key the record is still written, is labelled **unsigned** everywhere and says that nothing
  shows it was left unedited.
- **`--verify-record`** checks records and changes nothing: is the signature intact, is it made by the key you trust
  (`--record-pubkey FILE`), and, with `--record-original` and `--record-cleaned`, are these the very files the record
  names. Exit 0 only for a signed record that passes, 3 for an edited, unsigned or non-matching one, 1 for one it could not
  read. A signature that is intact but was not compared with a key you trust is reported as exactly that: anyone can sign
  a record of their own.
- **In the web app**: *Options → Keep a processing record* opens a panel with case and operator fields, the signing key
  (load a PEM file, or create one: the private key is downloaded once and kept in memory only, like the Content Credentials
  identity), a download of the public key, and *Check a record*, which tells you whether a record is intact and made by
  the key loaded here (or one you choose). Each cleaned image's detail shows its record with a download button, and
  *Download records* gives them all, as one file or a ZIP that holds only records. They are never in the images' ZIP and
  never saved into the images' folder. `imgstrip-web --record-key FILE` loads the key at start-up so it never travels
  through the browser. The switch, the case and the operator are never kept in browser storage.
- The record is as sensitive as the original it names. imgstrip refuses to put it in the folder the cleaned files go to,
  the web app keeps it apart, and `SECURITY.md` and the reference say so.

### Fixed

- Nothing in the existing features; the one defect found while writing this (a passphrase set in the environment made an
  unprotected key look "protected") was in the new code and never released.

### Not claimed

- A record is the tool's own account of its work. It shows that the account was not edited since it was signed; it does
  not show that the original was untouched before imgstrip saw it, that the clock was right (the time is the computer's,
  not a trusted timestamp), or that the key belongs to who they say: that is for whoever holds the public key to settle.

## [2.0.3]

A review of the attack surface of 2.0.2, and the fixes for what it found. The engine's output is unchanged (the
fixtures are byte-identical to 2.0.2 in every deterministic mode); what changed is how much a hostile file or a hostile
local process can do while imgstrip works. Every item has a test (`tests/test_confinement.py`,
`tests/test_hardening_203.py`).

### Security

- **The decoder sandbox now confines reads, not only writes.** The worker could read any file the user can read (and,
  without Landlock's network rules, use the network). On Linux 5.13 or later it now gets a Landlock rule set that lets it
  read only the Python installation, the libraries it has mapped and a few device and information files, and write
  nothing, plus a seccomp filter (`imgstrip/_seccomp.py`, a small BPF assembler; x86-64 and arm64) that refuses sockets
  of every kind, new processes, `ptrace`, `io_uring`, `bpf`, `memfd_create`, signals to other processes and every call
  that opens a file for writing, creates, removes, renames or truncates one. The filter and the Landlock rules cannot be
  lifted by code in the worker. Landlock is asked only for the rights the kernel's ABI knows (1 to 7).
- **The sandbox says what it did, and can refuse to run with less.** The worker reports its *tier* (Landlock ABI, reads
  limited, filter installed) before it looks at the input. `imgstrip --self-test` and the web app's `/api/info` show it;
  imgstrip warns once on standard error when the tier is not full; and the new `--require-sandbox` (also
  `IMGSTRIP_REQUIRE_SANDBOX=1`, also on `imgstrip-web`) makes the worker refuse before it touches a byte.
- **The parsers of the input moved into the sandbox.** The structural inspector (`--check` and the web app's scan) and the reader of an input's own Content Credentials (the c2pa library) used to run in
  the main process, next to the signing key. They now run in the worker and their answers are checked field by field
  like the decoders'. Before, the main process parsed the hostile bytes with nothing between them and the key.
- **The inspector has a budget.** A file made of millions of tiny chunks or boxes, or of many small compression bombs in
  text chunks, could keep the pure-Python parser busy for hours or fill memory. A parse now has a time budget (60 s plus
  2 s per MB) and a limit on inflated text and profile data (256 MB); running out is a malformed file, which is refused.
- **Nothing of one file stays in the process that reads the next.** The zygote wipes the buffers that held an input
  and an answer when a job ends, and is replaced after any job whose worker did not exit cleanly and after 64 jobs.
  (Memory the wipe does not reach, such as the allocator's free lists, is not claimed to be clean.)
- **Time and memory limits follow the size of the file.** A fixed 15-minute and fixed-memory limit was both too loose
  for a small file and too tight for a huge TIFF. The wall-clock limit is 60 s + 2 s per megapixel + 5 s per MB of
  input (never more than 15 minutes) and the address-space limit is the zygote's own size plus 64 bytes per allowed
  pixel plus 512 MiB plus four times the input.
- **The web app checks who is connecting.** Every user of the computer can reach `127.0.0.1`. On Linux the app now asks
  the kernel who owns the other end of each connection and drops connections from other users (`--any-user` turns that
  off; elsewhere the launch key and the token remain the gate). `Content-Length` must be plain digits, once (`+5`,
  ` 5`, `5_0`, repeated headers and absurd lengths are a 400), every response closes the connection, and
  `/api/inspect` says 422 when the sandbox cannot read a file instead of falling back to the main process.
- **The web app will not save into places that start programs.** It refuses system folders, hidden folders in the home
  folder (`~/.ssh`, `~/.config/autostart`), `LaunchAgents`, `LaunchDaemons`, `Startup` and similar, judging both the name
  given and where a link really points. A key and certificate can be given on the command line
  (`--c2pa-cert`, `--c2pa-key`, `--c2pa-passphrase-file`, `--c2pa-trust-anchors`) so they never travel through the
  browser. The process refuses core dumps and `ptrace` (`PR_SET_DUMPABLE 0`) in the web app and whenever a key is loaded.
- **`--in-place` is safer.** The new file is read back and compared before it replaces the original (a failed
  read-back leaves the original and no temporary file), takes over the original's owner, group and access-control
  attributes, and `--backup-suffix SUFFIX` keeps the original as a hard link that is never overwritten.
- **Input limits on the command line.** `--max-bytes` (default 1 GiB) bounds a file or standard input; only regular
  files are read (a named pipe no longer blocks, a device is refused); `--accept jpeg,png` refuses every other format
  before a decoder sees it, in the main process and in the zygote. An empty `--accept ""` is a usage error, not "no restriction".
- **The independent readers get a clean environment.** `exiftool`, `ffmpeg` and the other checking programs run with no
  stdin and with only the variables a program needs to start, not the passphrase or the token in the environment, and a
  program found only in the current directory is never used.
- **The release workflow is pinned.** The publishing action is pinned to a commit, `build` to a version, and the upload
  carries build attestations. A weekly `pip-audit` run (`audit.yml`) only reports; it changes nothing and proposes
  nothing.

### Fixed

- `--no-sandbox` together with `--require-sandbox` (or `IMGSTRIP_REQUIRE_SANDBOX`) is a usage error, in the command
  line and in the web app; the first used to win silently.
- A browser that closed a connection in the middle of a request printed a stack trace in the web app's terminal; it
  is now ignored. Other errors still print one.
- A test of the web app patched `read_credential` in the test process, which cannot reach the reader once it runs in the
  sandbox; it patches the right function, and a second test covers a sandbox that fails.
- `imgstrip --self-test` now probes each confinement from inside a worker and prints the tier, instead of a single
  yes or no.

### Corrected statements

The README, the reference and the source said or implied that nothing survives between files, that the worker "cannot
write data to files" and that it cannot read other processes' memory. The first is true of input bytes (wiped) but not of
every byte of memory; the second holds only with Landlock and seccomp, and `RLIMIT_FSIZE` alone stops data but not
the creation of empty files; the third needs Landlock or Yama. The documents now say what each tier gives.

### Known limits (not changed in this release)

- macOS has no confinement beyond the process and its limits (Seatbelt is not used, and `--require-sandbox` refuses to
  run there). Windows has none beyond a fresh process.
- The arm64 filter was checked against the system-call tables and the kernel's BPF rules, not on an Arm computer.
  A Python on an unknown architecture or a 32-bit Python runs in the degraded tier (and says so).
- The verification re-decode of the file imgstrip has just written still runs in the main process.
- Settings only GitHub can enforce (reviewers on the release environment, tag protection, two-factor authentication)
  are not set by code. Apply them in the repository settings.
- `pillow-heif` is still installed by default; an extra for HEIC users is planned for 2.1.0 because moving it now would
  break existing installs.
- The peer check is Linux-only. `--accept` filters in the zygote only when the sandbox is on.

## [2.0.2]

Fixes and hardening found in a line-by-line review of 2.0.1. No change to what the engine writes, to the verifier or to
the sandbox; every fix has a test.

### Security

- **Text from a file could reach the terminal unfiltered.** File names, and metadata shown by `--check`, `-v` and
  `--check --deep`, were printed as they were, so a name or a tag holding terminal escape sequences (cursor moves, a
  changed window title) could rewrite what the person sees. The command line now writes every control character
  (including the C1 range and the characters that reorder text, such as U+202E) as an escape (`\x1b`, `\u202e`).
  `--json` output already escaped them and is unchanged. The web app's file-name cleaner had the same gap for the C1
  range and the reordering characters; it now strips them.
- **The web app read an upload before it took a place in the queue.** Requests that were waiting for a free slot
  already held their whole upload in memory, so a few slow or large requests could use far more memory than the slot
  count suggests. The body is now read only once the request has a slot, and an upload that arrives slower than about
  1 MiB/s (after a minute's grace) is cut off with a 408.

### Fixed

- **Option errors read as crashes or did odd things.** `--suffix` with a path separator (`-s "../x"`, `-s /`) ended in
  "internal error: ValueError"; it is now a usage error. `--max-pixels -5` reported "-0 MP"; it must now be a positive
  whole number. `-o all.jpg a.png b.png` made a directory called `all.jpg`; with several files, an `-o` that does not
  exist yet and looks like a file name is refused (create the directory first, or give a name without an image
  extension). A symbolic link loop, or a link to nothing, now says so instead of "no such file".
- **Making a file's permissions raced with other threads.** The default mode of a new file was found by setting the
  process umask to zero and putting it back, which another thread could observe. On Linux the umask is now read from
  `/proc/self/status`; elsewhere it is read once when the module loads.
- **The refusal of a very noisy picture did not say why or what to do.** A picture of static or dense grain (a lossy
  codec reproduces it worst) can fail the pixel check of a lossy output ("re-encoded image deviates too much", or the
  8x8 block message). Both messages now say so and point to `--format png`. We tested the way out before writing it:
  PNG always gets such a picture through, and a higher `-q` does not (the allowed error shrinks as the quality rises),
  so the message does not suggest that. Behaviour is unchanged: the picture is still refused and nothing is written.
- **A test that could not fail.** `test_new_files_respect_umask` referred to a name that no longer existed and accepted
  two different modes; it now checks the exact mode.

### Documentation

- The README said that on macOS the decoder "cannot write to files". Only Linux with Landlock stops it creating,
  changing and deleting files; on macOS and older kernels the limit is that it cannot write data (`RLIMIT_FSIZE`), as
  `docs/REFERENCE.md` already said. The README now says the same.
- The sandbox cost is given as it was measured on a two-core test machine, not as "about 15 ms per file": about 5 to
  10 ms for a small picture, about 0.2 s for a 12-megapixel photo, and about 0.2 s once per run to start it.
- `SECURITY.md` says how to report a vulnerability privately, and what counts as one.

### Project

- **`.github/workflows/fuzz.yml` is in the repository.** 1.2.5 and later changelogs and `fuzz/run.py` name it, but it
  was not in the 2.0.1 tree. Every Atheris target runs for a minute on each push and pull request and for half an hour
  each night; a second job (night and on request) fuzzes the decoders through a Pillow built with AddressSanitizer and
  UndefinedBehaviorSanitizer. A crashing input is kept as an artifact.
- Package metadata: author, keywords, classifiers, project URLs (documentation, changelog, source, security policy).
  The numpy floor is now `numpy>=1.26` (1.24 has no build for Python 3.12 and later, so it could not be met there).
  Python 3.14 is in the test matrix, and a new CI job installs the lowest versions pyproject allows
  (numpy 1.26.4, Pillow 13.0.0, pillow-heif 0.18.0) on Python 3.11.
- Workflows get read-only tokens by default. A `.gitignore` is added.
- About sixty `# noqa` comments for rules this project does not enable are plain comments now.

## [2.0.1]

A dependency floor, no code change in the engine, the command line or the web app. imgstrip now requires **Pillow 13.0.0
or later** (it asked for 11.2 or later before). Pillow 13 needs Python 3.11, so imgstrip now requires **Python 3.11 or
newer**; Python 3.10 reached end of life on 1 October 2026 and gets no further security fixes.

### Security

- **Pillow up to 12.3.0 can hand back uninitialised memory as pixels when it decodes a damaged TIFF** (JPEG-compressed or
  Group 4 fax, with strips or tiles that end early). Pillow published this as GHSA-q45j-58j2-45rg and fixed it in 13.0.0.
  imgstrip's verifier cannot see it: stage 2 compares the output with what the decoder returned, and the output holds
  exactly that, so both checks pass. With the decoder sandbox on (the default) we found no pixels of an earlier image in
  the output; with `--no-sandbox` or `sandbox=False`, pixels of the image processed just before did reach the output.
  Requiring Pillow 13.0.0 closes it. If you must stay on an older Pillow, keep the sandbox on, and do not use
  `--no-sandbox`.

### Tests

- The credentials UI test failed intermittently, on Pillow 13 and, much less often, on Pillow 12.3. It clicked the
  Content Credentials switch, and later the Remove button, while the page was still starting or moving, so the click
  sometimes did not land. The test now waits until the page has finished starting and flips the switch and presses
  Remove through events. This is a fix to the test; the app is unchanged.
- `test_the_strip_size_never_changes_the_lsb_statistics` passed `None` to `pytest.approx` for the four image shapes that are too
  small for the weighted estimate, which pytest 9.2.0 refuses with a `TypeError`. The test now checks for `None` first.
- `tests/test_pillow_floor.py` checks that the installed Pillow meets the floor the package declares, and that
  `requires-python` is no lower than the Python that Pillow's floor needs, so a test run can never quietly use a Pillow
  below it and the package can never declare a Python it cannot install on.

## [2.0.0]

A new look for the web app, an explanation beside every switch, and file fingerprints. This is a major version because
the web app's whole interface is new (layout, where Deep scan and Remove live, colours). The engine, the command line,
the library and the web API's existing fields are unchanged: with the same options, 2.0.0 writes the same bytes as
1.2.8.

### Added

- **An (i) button beside every switch** in the web app (all twelve of them, the one in the bottom bar and the one in
  the signing panel included). It opens a short explanation in plain words and closes with Escape, a click elsewhere or
  by moving on. It is a button, so it works from the keyboard, it is read out when it opens, it never flips the switch
  beside it, and the bubble is kept on the screen at any width.
- **SHA-256 and MD5 of every file, before and after cleaning.** Each row shows the shortened hashes of the file as
  received, and once it is cleaned a *Before* and an *After* line, each with a copy button. The detail pane shows them in
  full, in groups of eight characters, and copying gives the plain hex. SHA-256 is the proof; MD5 is there only to match
  older records, and the page says so. The server hashes the exact bytes: `/api/inspect` returns `fingerprints`, and
  `/api/clean` returns `before` and `after` (each with `sha256`, `md5` and `bytes`) beside the existing `sha256` and
  `md5` of the cleaned file.
- **Compare with a hash you already have.** Paste a SHA-256 or MD5 (spaces, capitals and a `SHA-256:` label are fine) into
  a file's detail and it says whether it is the hash of the file as added or of the cleaned one, or that there is no
  match. An MD5 match carries a reminder that MD5 can be forged.
- **Hash list.** One button downloads `imgstrip-hashes.csv` with every file's name, state and before and after SHA-256
  and MD5. It is built in the page and sent nowhere; file names that a spreadsheet would run as a formula are neutralised.

### Changed

- **The web app is rebuilt as two panes**: the list of files on the left (thumbnail, name, format, size, what it gives
  away, hashes, status), and what the chosen file gives away on the right (plain-language summary, identifying metadata,
  hidden data, colour profile, the pixels, file fingerprints). Below 900 pixels the page is one column and the detail
  opens as a full-screen sheet that holds the keyboard, hides the page behind it, and closes with Escape or *Back to
  list*. It was tested from 320 to 1920 pixels wide, in light and dark, with touch targets of at least 44 pixels.
- *Deep scan* moved from the Options tray to the bottom bar, beside the Clean button. Verified results are teal rather
  than green. A file is removed from the list from its detail (*Remove from list*). *Add* appears only on narrow screens,
  where the drop zone is far from the list. Scanning shows an indeterminate bar, not a percentage, because the work has
  no way of knowing how far along it is.

### Tests

`tests/test_redesign_ui.py` (new) drives a real browser through the (i) buttons, the hashes (checked against `hashlib`
and against the bytes the download link serves), the compare box, the hash list, the selection and the phone sheet, and
twelve screen sizes in light and dark for sideways scrolling, the bubble staying on screen, touch targets and text
contrast. The other browser tests were moved to the new layout, and `tests/test_web.py` checks the hashes the server
sends.

## [1.2.8]

### Added

- **`--scrub-alpha` (and `--alpha-tolerance N`): clean data hidden in the transparency channel.** `--scrub-lsb`
  deliberately keeps alpha 0 and 255 exactly, so a message written as 255-versus-254 over the solid parts of a
  picture, or 0-versus-1 over its clear parts, passed through it (in whole or in large part), and `--check --deep` does
  not look at alpha at all. The new option is **off by default**, and with it off nothing changes. When on:
  - alpha within the tolerance of fully opaque is set to exactly opaque, and alpha within it of fully clear to exactly
    clear, with the colour under it dropped as under any clear pixel;
  - the lowest bit of every alpha level in between is randomised (the remaining levels pair up as even and odd, so a
    value never falls back into the snapped part);
  - colour is never touched where the pixel still shows; the two scrubs are independent and can be combined;
  - the tolerance is 5 levels of 255 by default, 1 to 32 with `--alpha-tolerance` (an even value is rounded up to the
    next odd one, and the report says which was used); it is a usage error without `--scrub-alpha`;
  - 8-bit and 16-bit alpha, grey-with-alpha, RGBA, palette images with per-entry transparency (widened to RGBA so the
    scrub is per pixel), GIF, and every frame of an animation are covered; a picture whose alpha becomes all 255 is
    stored without an alpha channel; images with no transparency channel, and every JPEG mode, report
    "nothing to clean";
  - it runs after the camera-fingerprint warp (which resamples alpha into new in-between values) and before the LSB
    scrub; a transparent picture saved as JPEG is flattened after it, so a message in alpha cannot reach the JPEG's
    pixels either.

  Reported as `"alpha"` in `--json` and the web API (`state`, `headline`, `summary`, `caveat`, `tolerance`, `pixels`), as
  a "transparency" line on the command line, and in the web app's result panel; `Result.alpha_scrub`,
  `Result.alpha_pixels` and `Result.alpha_tolerance` for library users, `Options(scrub_alpha=True,
  alpha_tolerance=5)` to ask. The web app has a "Clean transparency channel" switch, greyed out for an image that has
  no transparency channel (the image facts the server sends now include `alpha`). The self-test matrix runs the new
  option on every fixture. Tests: `tests/test_scrub_alpha.py`.

  **What it does not cover** (documented in `docs/REFERENCE.md`): a message written with a difference larger than the
  tolerance survives (raise `--alpha-tolerance`, or flatten the picture); colour hidden under partly transparent
  pixels is still visible colour and is the business of `--scrub-lsb`; and there is still no detector for alpha in
  `--check --deep`.

### Changed

- **Content Credentials: a new operation, `alpha-scrubbed`,** is recorded (at detail `full`) when the alpha scrub
  changed at least one alpha value, and makes the pixel-integrity claim "altered", like the other deliberate scrubs.
  The set of operation names is closed, so a credential that lists it is not recognised as well-formed by a verifier
  from before 1.2.8; leave `--scrub-alpha` out when signing images that older tools must verify.

## [1.2.7]

### Fixed

- **Six legal, invisible structures were accepted by the output verifier and reported as clean by `--check`.**
  Each could carry data that no viewer shows:
  - a suggested palette (`PLTE`) in a truecolour or RGBA PNG (up to 768 bytes);
  - a PNG `tRNS` colour key with bits above the sample depth or matching no pixel, and a palette `tRNS` in which every
    entry is opaque;
  - empty `IDAT` chunks and `IDAT` chunk boundaries chosen by the writer;
  - a JPEG restart interval (`DRI`) that no restart marker uses;
  - JPEG component identifiers other than 1..n;
  - GIF still images with a frame delay, a loop count or the GIF87a signature.

  Rules that no legitimate input breaks are in the inspector, so `--check` reports them. Choices that other encoders
  make differently and that imgstrip's writers fix (the `IDAT` chunk size, the JPEG component identifiers, the GIF89a
  signature) are an output-only canonical-form check in the verifier, `canonical_form_problems`. A colour key that no
  pixel is transparent through is caught by the independent PNG readers. `--check` still reports an unused colour key
  and non-standard JPEG component identifiers as clean (the first needs the pixels, the second is normal in inputs);
  the verifier refuses both in an output. `--jpeg-lossless` keeps the input's component identifiers, as it keeps the
  rest of the compressed data. Tests: `tests/test_invisible_structures.py`.
- **A valid 1-bit BMP whose palette maps index 0 to white was refused** ("pixels changed during lossless
  re-encoding"). Pillow reads an 8-bit BMP with a two-entry black, white palette as a 1-bit image, so the verifier
  saw different pixels. Such a picture is now written as a 1-bit BMP.
- **A PNG whose text keyword was corrupted into a very long string was refused with the decoder sandbox on but cleaned
  with `--no-sandbox`.** The label of a finding could exceed the 400 characters the sandbox's answer validator
  accepts. Every finding label is now cut at 300 characters where it is made, so both paths agree.

## [1.2.6]

### Fixed

- **Converting to HEIC/HEIF failed with `KeyError: 'HEIF'` when the input was not itself a HEIC/HEIF file** (command
  line and web app, with the default decoder sandbox). The HEIF writer is registered by the plugin set-up that opening
  an image does, and with the decode stage in the sandbox the process that encodes had never opened one. The encode
  stage now registers the plugins itself. Test: `tests/test_sandbox.py` (it runs in a fresh process, because every
  other test has already opened an image).
- **The fuzzing workflow named in 1.2.5 was missing from the repository** (`.github/workflows/fuzz.yml` had never
  been committed). It is there now: every Atheris target in `fuzz/targets.py` runs for a minute on each push and pull
  request and for half an hour each night, and a second job fuzzes the decoders through a Pillow built with
  AddressSanitizer and UndefinedBehaviorSanitizer; a crashing input is kept as an artifact.
  `tests/test_fuzz_targets.py` checks that the workflow lists every target (and skips where the file is not in the
  checkout, as in a source distribution).
- **`--json` now lists a path that cannot be used** (missing, a directory without `-r`, not a regular file) as a
  `failed` record in `files`, with its message, instead of counting it in the summary only.
- `--c2pa-date` and the other credential options without `--c2pa` now say "only works" for one option and "only
  work" for several.
- The web app's save-to-folder no longer reads each cleaned file whole into memory (a batch ZIP can be gigabytes):
  `fileio.write_new` and `replace_atomic` accept the path of a file to copy as well as bytes. An unexpected server
  error on a POST or DELETE now answers with the exception type only, like a GET, because its message can quote a
  path.
- The FFmpeg reader used by `--self-test` and the differential tests asks for every frame with `-fps_mode passthrough`
  where FFmpeg has it (5.1 and later) instead of the deprecated `-vsync 0`. The exiftool cross-check reports a file
  exiftool cannot read, or one it flags with an error, instead of crashing or passing it (`tests/test_selftest.py`).

### Changed

- The layout test that follows a review chip waits for the smooth scroll to stop instead of sleeping 700 ms, which a
  long list on a slow machine overran; a truncation test no longer ends in `... or True`.
- Removed code nothing used: `cli.atomic_write`, the `originals` parameter of `cli.verify_one`,
  `dct.same_coefficients` and `credentials.seal`. `jumbf.extract_store` no longer reports a `KeyError` raised inside
  an extractor as "cannot carry Content Credentials". Added a `.gitignore`.

## [1.2.5]

This release answers the preprint *imgstrip: Sanitising Images by Rebuilding Them from Their Pixels, with Fail-Closed
Verification of the Result* (October 2026), which evaluated 1.2.4 and reported nine findings, F1 to F9, and the review
of it that followed (items 1 to 14 below). Each entry names the finding or item it answers and the tests that pin it.

### Security and verification

- **F1 / item 1: unreferenced JPEG tables and fill bytes are accounted for.** The structural walk now tracks which
  quantisation, Huffman and arithmetic-conditioning tables a scan actually latches (by scan type: sequential,
  progressive DC first and refinement, AC, lossless, arithmetic) and reports any table that no scan uses, or that is
  redefined before use, as hidden data; so are 0xFF fill bytes before a marker or inside entropy-coded data. Both
  are refused in every output (fault injection now catches the three faults the review planted) and reported as
  removed from inputs. imgstrip's coefficient reader and `--jpeg-lossless`'s scan copier now treat fill bytes the
  way libjpeg does (they were counted as data before). Tests: `tests/test_verify_faults.py`,
  `tests/test_coverage_audit.py`.
- **F2 / item 2: lossy outputs are checked block by block.** The mean-error bound for JPEG, lossy WebP, AVIF, HEIF
  and quantised GIF frames is now joined by a bound on the worst 8 x 8 block (luma, chroma and alpha separately),
  calibrated per format, chroma layout and quality by `scripts/calibrate_lossy.py` with a margin of 2 and fixed
  floors. The review's faults (a black rectangle over 1 % or 2 % of the picture, 1 % of the pixels replaced) went
  from 0 of 12 detected to 12 of 12; noisy photographs up to sigma 60 are still accepted. Tests:
  `tests/test_verify_faults.py`.
- **Item 3: a second, independent reader in stage 2.** PNG and APNG output is verified a second time by re-filtering
  the intended scanlines and comparing with the stored bytes, BMP by a direct reader, and the JPEG coefficient
  modes by imgstrip's own coefficient reader (and the canonical form must be a fixed point). Default-mode JPEG output
  can also be decoded by imgstrip's own JPEG decoder with `--independent-jpeg-check` (pure Python, about 0.3 s per
  megapixel, so opt-in). Each result lists what verified it (`verified_by`). Tests: `tests/test_refdecode.py`.
- **Item 4: decoding in a sandbox.** Every input is decoded in a fresh worker process, forked per file from a zygote
  started from a clean interpreter, that cannot write to files (`RLIMIT_FSIZE` 0), dump core, run for more than 15
  minutes of CPU, or gain privileges, and on Linux with Landlock cannot create, delete or execute files, use TCP, or
  attach to other processes. It hands back only pixels or DCT coefficients and a short list of typed values over a
  pipe (JSON and raw blocks, never pickle), which the main process checks field by field before use. On by default;
  `--no-sandbox` (CLI and web app) and `Options(sandbox=False)` decode in-process. Outputs are byte-identical either
  way. Tests: `tests/test_sandbox.py`; CI runs them on macOS and Windows too.
- **Item 5: one safe write path.** Every file imgstrip writes (outputs, the web app's *Save to folder*, the C2PA
  receipt and test identity) goes through `imgstrip.fileio`: a temporary file in the destination's directory, fsync,
  then an atomic publish that never replaces an existing file (a hard link, or `renameat2(RENAME_NOREPLACE)` /
  `renamex_np(RENAME_EXCL)`), so the check-then-write race of 1.2.4 is gone; `--force` and `--in-place` replace with a
  single rename and never open an existing file for writing. A dangling symbolic link at the destination counts as
  taken. Tests: `tests/test_fileio.py`.

### Residual channels

- **Item 6: what the output keeps is normalised or documented.** The colour model now follows the pixels in every
  format (an opaque alpha channel is dropped, grey is stored as grey, 256 colours or fewer get a canonical palette;
  TIFF, BMP and JPEG kept the input's model before, a channel of one to two bits per file); frame durations are
  whole non-negative milliseconds and loop counts 0 to 65535. What remains (format, chroma subsampling, WebP's
  lossless flag, CMYK, 16-bit depth, frames, timing and loop count) is the documented equivalence relation, with its
  capacity, in docs/REFERENCE.md ("What the output keeps"), and every result names what it carried over (`kept` in
  `--json` and the web app; `-v` prints it). Tests: `tests/test_equivalence.py` (minimal pairs both ways).
- **F5 / item 7: the ±1 DCT payload after `--scrub-dct`, explained and documented.** The bit error rate of 0.562
  comes from the scrub's zero zone: a ±1 change at its edge (1 and 2, −2 and −3) decides whether a carrier ends up
  zero, so a reader who knows the carriers recovers about 0.08 bit per carrier (mutual information; the review's
  symmetric-channel estimate was 0.011). Randomising the zone's edge, the measured fix, costs 1.3 to 2.4 dB of extra
  picture quality, above the 1 dB set as the limit for adopting it, so the scrub is unchanged and the docs now say "reduced, not
  closed" and no longer claim that the tool's own extractor reads pure noise. Experiment:
  `scripts/dct_matching_leak.py`; test: `tests/test_dct_scrub.py`.

### Robustness

- **Item 8: coverage-guided fuzzing.** Atheris targets for the structural walk, the JPEG rebuild, the coefficient
  reader and canonical writer (a fixed-point check), the ICC sanitiser, the JUMBF/CBOR parser, the main process's
  reading of a sandbox answer, Pillow's decoders and the whole engine (`fuzz/`), run for a minute each on every push
  and for longer nightly, plus a job that fuzzes the decoders through a Pillow built with AddressSanitizer and
  UndefinedBehaviorSanitizer (`.github/workflows/fuzz.yml`). `tests/test_fuzz_targets.py` runs every target on its
  seeds and on mutations without Atheris.
- **F7 / item 9: the SIGHUP test no longer depends on its environment.** It failed when the test runner itself
  ignored SIGHUP (for example under `nohup`); the server under test now starts with default signal dispositions, and
  the test runs both with an inherited default and an inherited ignored SIGHUP. Test: `tests/test_web.py`.
- **Item 10: a regression test for every finding fixed**, listed with each entry above.

### Usability and wording

- **F4 / item 11: "re-encoding destroys DCT steganography" is gone.** Re-encoding degrades coefficient payloads
  (the review measured bit error rates of 0.37 to 0.45 at known positions); only `--scrub-dct` targets them. The
  README, reference, web app hints and messages say so, and `tests/test_docs_claims.py` refuses the old claim
  anywhere in the docs, sources or web page.
- **Item 12: memory.** Peak memory per pixel is measured for JPEG, PNG, 16-bit RGBA PNG and animated GIF
  (`scripts/memory_table.py`, table in docs/REFERENCE.md). The default `--max-pixels` is now 150 million (was 300
  million; the web app keeps 100 million), and the automatic worker count of a batch is also capped by the memory
  available for the largest file's pixels (an explicit `-j` is unchanged).

### Release hygiene

- **Items 13 and 14:** this changelog and `CITATION.cff`; version 1.2.5. The 1.2.4 tag and release are unchanged.

### Fixed along the way

- CMYK JPEGs were re-encoded with three of their four channels at a quarter of their resolution (Pillow reports no
  subsampling for four components and fell back to 4:2:0); they now keep their own subsampling, and the block check
  compares CMYK channel by channel.
- Very noisy pictures could not be written as JPEG at high qualities ("broken data stream": Pillow's output buffer
  for optimised Huffman tables was too small); they are now written with standard Huffman tables.
- imgstrip's coefficient reader and `--jpeg-lossless` read fill bytes inside entropy-coded data differently from
  libjpeg (see F1).
- Found by the fuzzer: a truncated JPEG segment length raised a bare `struct.error` instead of a JPEG error, and a
  colour profile whose header names an out-of-range rendering intent made the whole file fail instead of falling
  back to the default intent. Found while writing the sandbox-answer target: a deeply nested or type-confused worker
  answer could make the main process raise something other than a refusal. All are fixed and kept as regression
  inputs or tests.

### Not changed (findings that need no code change)

- **F3:** a file produced by `--scrub-lsb` is flagged by the `--deep` detector (312 of 312), because random low bits
  look like a fully loaded payload. A consequence of the design; the tool already warns when it happens and reports
  such a file as "scrubbed".
- **F6:** `--jpeg-lossless` preserves the input's encoding choices (progressive scans, restart intervals, Huffman
  tables): by design and documented; `--jpeg-canonical` is the mode that normalises them.
- **F8:** the LSB detector flagged some clean 192 x 192 crops and tiny whole images, none of the whole images of
  0.02 MP or more: a property of very small test material, in line with the documented calibration ("a false
  positive is possible").
- **F9:** in the review's PRNU simulation a minority of scrubbed images stayed above the PCE threshold of 60, where
  the documented calibration on 1 to 12 MP pictures found none. The simulation differs in several ways at once (grey
  scenes, no shot noise, no JPEG compression, another denoiser); the documentation already says the scrub lowers the
  match without making identification impossible. No change to the scrub; the question is listed as open.

## [1.2.4]

Released before this changelog was started; see the `v1.2.4` tag and its GitHub release. This is the version the
preprint describes.

[2.0.1]: https://github.com/lloydsato/imgstrip/compare/v2.0.0...v2.0.1
[2.0.0]: https://github.com/lloydsato/imgstrip/compare/v1.2.8...v2.0.0
[1.2.8]: https://github.com/lloydsato/imgstrip/compare/v1.2.7...v1.2.8
[1.2.7]: https://github.com/lloydsato/imgstrip/compare/v1.2.6...v1.2.7
[1.2.6]: https://github.com/lloydsato/imgstrip/compare/v1.2.5...v1.2.6
[1.2.5]: https://github.com/lloydsato/imgstrip/compare/v1.2.4...v1.2.5
[1.2.4]: https://github.com/lloydsato/imgstrip/releases/tag/v1.2.4
