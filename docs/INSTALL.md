# Using a native package

These packages contain the graphical launcher and the playable decompiled game.
Select your own supported English ISO, prepare its files and press **Play**. The
original executable is never run. Reconstruction and wider language support
remain in progress; macOS coverage is currently CI headless checks only, with
retail gameplay and Metal presentation still requiring verification on a Mac.

Download the archive matching your OS and CPU from the GitHub releases page: a
published release, or a pull request's test build (a prerelease). Extract the
entire archive into its own directory, which the launcher updates in place.

- Windows x86_64: open `beachlife.exe`. Keep the supplied runtime DLLs and
  `assets/` beside it.
- Linux x86_64: run `./beachlife`. Use the compatibility/Steam Deck package
  when the ordinary Linux package requires newer system libraries.
- macOS (Apple silicon or Intel): open the `macos-universal.dmg` disk image and
  drag **Beach Life** onto **Applications**. The one app runs natively on both
  kinds of Mac and updates itself in place. Official images are signed with a
  Developer ID and notarized by Apple, so macOS opens Beach Life after a single
  confirmation; local and fork builds are signed ad hoc and need **Open Anyway**
  under Privacy & Security. If such a copy is still marked as downloaded, macOS
  runs it from a temporary read-only place that cannot update itself; run
  `xattr -dr com.apple.quarantine` on it in Terminal once, then open it again.

`--version` reports the CMake version and compiled commit; `--build-info` emits
JSON identifying the platform, build channel and workflow run. `--help` explains
the current capability. Unknown arguments return an error.

On **Game files**, choose the ISO image of your original CD: use Browse,
paste a path, or drop the file onto the window. ISO selection checks that
the file is an ISO 9660 container. **Prepare files**, or **Play**, checks the
supported game layout and copies verified game data into local user storage.
This work runs in the game window's loading screen. Esc or closing that window
cancels setup and returns to the launcher. Cancelled setup can resume; previously
verified files are reused. **Prepare files** returns to Game files when done;
**Play** continues into the game. Missing, unreadable and unsupported
inputs show a specific status. The original installer is never run.

**Display** holds the window mode, window size, display, scaling, VSync and,
on Windows, the graphics API (DirectX 12 or Vulkan). Play's game window uses
them. **High-resolution graphics** (on by default) shows your own pictures from
the [`hd` folder](#high-resolution-pictures); switched off, the game shows
exactly the disc's graphics.
**Gameplay** offers **Skip intro** (start at the main menu) and **Mouse wheel
zoom** (up zooms in, down zooms out). Both are off by default. Save changes or
press Play to apply them.
**Advanced** has a Diagnostics & analytics section: a log window for the game
(saved for later), the settings file's location and the game log. No usage data
is collected or sent.

Each game session writes `game.log` in a `logs` folder beside the game (the
folder holding `beachlife.exe` or `beachlife`), on macOS in
`~/Library/Logs/Beach Life`, where Console.app lists it; the session before it
stays as `game-previous.log`. It records the game's own messages and,
if the game stops unexpectedly, what stopped it with the call stack. The
launcher mentions such a stop at its next start. **Advanced → Game log → Open
log** opens the last session's log, ready to send on, and **Open folder** opens
the folder with both logs. When the game's folder cannot be written, the logs
go beside the launcher settings instead. They stay on your computer.

Click **Save changes** to remember the path, display, diagnostics, update and
interface settings, or **Revert** to restore the saved values. Preferences live
in SDL's user configuration directory (BeachLife/BeachLife/launcher.cfg).
`--config file` overrides that location. The ISO is never modified.
Closing with unsaved changes offers save, discard and cancel.

Supported discs are the UK English disc, the European disc (French,
Italian, German, Spanish and Polish), the US *Virtual Resort: Spring Break*
disc and the 2006 PLAY magazine cover disc (UK English data in a Wise installer). For a European disc choose the language
under **Game files → Game language**; each language is prepared once and then
reused. Options, saves and photos are kept per language (folders `BeachLife-pl`,
`BeachLife-de` and so on next to `BeachLife`; `BeachLife-us` for the US disc). This
launcher's interface is English.

After setup, the local files work with the ISO disconnected. **Verify and repair**
on Game files needs the original ISO and restores missing or damaged files in
the same loading screen, then returns to the launcher.
A 1.0 disc can be updated to the 1.1 game data while it is prepared: choose
the official patch (`UKBeachLifePatch.exe`, `EuroBeachLifePatch.exe` or
`BeachLifePolishPatch.exe`) under **Game files → Official 1.1 patch**. The patch
is read, never run, and a patch for another edition is rejected.
An image changed in place requires setup again. Settings and saves live
outside the game-data cache. See [DATA](DATA.md) for cache locations and checks.

## Play

**Play**, at the bottom right of every page, is available once a readable ISO
image is selected or prepared files are ready; its tooltip says why otherwise.
It saves unsaved settings, closes the launcher and opens the game window with
the Display settings:
window or fullscreen, size, display, Fit or Stretch, VSync and the graphics API
(Direct3D 12 or Vulkan on Windows, Metal on macOS, Vulkan on Linux). A graphics
API that is not available is reported, never replaced by another one. Startup
checks, ISO preparation and VFS loading run behind the in-game loading screen;
its progress appears when the work takes longer than a moment. Play then runs
the decompiled intro, main menu and game using your prepared files. Use the
in-game menus to start a scenario or sandbox island and to save or load games.
Closing the game returns to the launcher.

**Game files → Preview title screen** remains a separate image viewer. It displays
the title artwork from your copy with the selected display settings; Esc returns
to Game files.

### High-resolution pictures

The game can show your own, larger versions of its full-screen pictures. None are
included. Put them as PNG files in a folder named `hd` beside the game, with the
same folders and names as on the disc: `Data/Screens/FrontScreen.tga` is replaced
by `hd/Data/Screens/FrontScreen.png`. Any size works; keep the original's 4:3
shape. Everything without a file there stays as it is, so pictures can be added
one at a time, also while the game runs.

While a screen has such a picture, a switch at the top right (or F9) changes
between **Original** and **HD**. Buttons, text and everything else the game draws
over the picture stay in front, in their original resolution. Only full-screen
pictures (title, menus, loading screens) can be replaced so far, not buildings,
guests or buttons.

The Display page's **Performance overlay** (off by default) currently applies to
the image preview and independent runtime, not the decompiled game. It adds a
compact row
with the frame rate and the system's GPU and CPU usage in the chosen corner of
the game window, also in fullscreen. A reading the system does not provide shows
N/A: GPU usage comes from Windows' performance counters, macOS IOKit, NVIDIA's
driver library or AMD/Intel kernel counters on Linux (Intel's need system-wide
performance monitoring access).

## Updates

The footer's left side checks for updates: the refresh button checks now, the
**Release / Test** switch chooses between published releases and pull requests'
test builds (saved at once), and the status shows what the last check found.
When the check at start finds a newer build, the **Update** dialog opens with
its release notes (or, for a test build, its pull request's description); the
refresh button and the switch also open it for a switch to a test build or back
to a release. **Later** closes it (after the switch it also restores the previous
choice); the footer's button opens it again. Nothing is installed without asking.
**Update** (or **Install**, for a switch to a test build or back to a release)
downloads the package for your system, checks it against GitHub's SHA-256,
verifies every file against its `SOURCE-MANIFEST.json`, replaces only the
package's own files and restarts the launcher at once, in front of other
windows; launcher settings you have not saved yet are still there, unsaved.
Anything else in the folder stays. A failed or interrupted replacement is rolled back or completed at the
next start. Copies that were not unpacked from a package (local builds) or a
read-only folder get **Download**, which opens the release page instead.

The launcher checks once at every start; **Advanced → Updates → Check at
start** turns that off. A check reads GitHub's public release list
(`api.github.com`); downloads come from GitHub. HTTPS uses WinHTTP on Windows
and the system's libcurl on Linux and macOS.

Release archives have SHA256SUMS and each package contains SOURCE-MANIFEST.json.
No original executables, game DLLs, disc images or gameplay data are supplied. The
game requires a copy of the original game's data. Downloading a package provides
the decompiled executable, but does not provide that data. The header
artwork (a remaster of Beach Life art), the game's logo, original application
icon and font have separate notices in the package. Windows uses the original
icon in the executable; macOS uses it in the app bundle. Linux window icons
depend on desktop support. The source icon is 32×32 pixels.

See [RELEASES](RELEASES.md) for release promotion and [BUILDING](BUILDING.md)
for building the same executable yourself.
