# Architecture

The native host and the matching decompilation develop together. The current
host is a C++20 graphical launcher; its CMake build, native packages and release
pipeline are usable before a game module exists. The launcher uses SDL3 and
Dear ImGui with settings/source logic independent of rendering.

```mermaid
flowchart LR
    decomp[decomp: reconstructed retail source] --> pin[Revision export and patches]
    pin --> tests[Native subsystem tests]
    pin --> game[Future native game module]
    launcher[New launcher and runtime] --> game
    game --> platform[New platform services]
    platform --> gpu[DX12 / Vulkan / Metal]
```

## Repository layout

```text
CMakeLists.txt        native targets and the sole release version
CMakePresets.json     shared local/CI configure, build and test presets
cmake/               platform configuration and toolchains
src/bootstrap/       native entry point and command line
src/data/            read-only game sources and the headless data tool
decomp/              frozen reconstruction baseline and matching setup
src/launcher/        graphical launcher, source selection and preferences
src/platform/        native graphics (the game window), audio, input and file services
src/runtime/         the game loop and reconstructed-game integration
extern/              pinned dependency checkouts; builds use prepared exports
patches/             reconstructed methods, native adaptations and optional tweaks
assets/              launcher resources and their provenance
tools/               versioning, packaging and release helpers
tests/               generated-fixture and native startup checks
docs/                architecture, building, installation and releases
```

New retail reconstruction belongs in `patches/beachlife-decomp/`. Matching,
the game and optional native subsystem tests consume the pinned baseline plus
ordered patches in build trees. See
[subsystem tests](BUILDING.md#reconstructed-subsystem-tests) and the
[patch rules](../patches/README.md).

## Source and build boundaries

This repository owns both tracks. `src/` contains new bootstrap, launcher,
data, runtime and platform code. `decomp/` is the frozen reconstruction baseline;
new retail methods and changes belong in `patches/beachlife-decomp/`. No sibling
checkout is required. The source preparation tool exports the full local commit
in `patches/beachlife-decomp/source.json` and records its tree and file hashes.
Both builds apply `reconstruction-series`; native builds then apply
`native-pre-series` compatibility patches before the faithful portability
`series`. Matching retains the original compiler and ABI. Normal
Play's configuration and VFS file libraries, plus optional native subsystem
tests, consume that export. The remaining game code uses the same boundary.
Optional gameplay changes stay in a
separate series, with tweaks off by default. Third-party dependencies
remain immutable pins; never edit their checkouts in place.

The optional `BEACHLIFE_ENABLE_EXPERIMENTAL_GAME` build uses the
`native-experimental` export. It inserts `experimental-series` between the
native compatibility and portability series for complete, behavior-tested methods
whose byte matching is still in progress. Matching and ordinary native exports
retain their existing source selection. Build and package metadata identify the
profile.
Missing functions still require real implementations, and experimental native
execution is tracked separately from matching and production integration.

The boot game's `native-game` profile adds the faithful `game-series`, then
`patches/beachlife-decomp-fixes/series`. This always-on layer contains one
Git-format patch per retail bug against the prepared native game sources.
The faithful game tree and matching export retain retail behavior for byte
comparison. The `matching`, `native` and `native-experimental` profiles omit
the fixes. Enabling `BEACHLIFE_ENABLE_TWEAKS` selects `native-game-tweaks`,
which adds `patches/beachlife-decomp-tweaks/series` after the fixes; each tweak
still defaults to off at run time. Prepared-source identities include the
ordered series and patch hashes for every selected layer.

The matching build uses the original 32-bit compiler and compares functions
against the target executable. The native build uses CMake/Ninja and modern
C++20 compilers. These are different build products; a successful native build
is not a matching result.
The initial candidate is Visual C++ 6.0 SP4. Its compiler stamp agrees with
the dominant Rich-header record, and the generated PDB/comparison fixture is
verified. 78 reconstructed game functions match after address normalization,
totaling 7,235 bytes. 37 functions also match all 1,972 raw bytes exactly.
Separate reconstructed library support totals 35 bytes across three methods.
Fifteen methods totaling 1,544 bytes also match after address normalization; their
game/library provenance remains unclassified and is counted separately.
Five of those methods match all 180 raw bytes exactly.
The full game layout remains unknown.
See [matching setup](../decomp/README.md).

Game comparisons verify the prepared target's declared SDK header hashes before
compilation and again after building and comparing. Results record those hashes;
changed headers or pins invalidate the comparison.

Prepared matching targets can opt into `stdcall_imports`, a DLL mapping with
`export_names` (`decorated` or `undecorated`) and a `symbols` mapping from source
names to x86 stack-byte counts. The build generates import metadata and verifies
the requested names against both original and rebuilt PE import tables. It does
not copy DLL code or execute the comparison image. Native service adaptations
remain separate from this original-ABI link support. A DLL that the original
imports only by ordinal uses `export_names` `ordinal` with an `ordinals` mapping
from each source name to its distinct ordinal; the generated `NONAME` import
metadata is verified as LIB.EXE wrote it, and both PE import tables are checked
by ordinal.

The separate `runtime_stdcall_imports` policy currently accepts only
`{"_CxxThrowException": 8}` from `MSVCRT.dll`. It verifies the original export
and generates its exact VC6 import metadata alongside the existing CRT route.
Results distinguish a linked runtime import from one discarded after the
compiler removes its call. Rebuilt CRT import names must exist in the original
image; an omitted import does not establish executed exception handling.

`beachlife_reconstructed_tga` compiles seven matched helpers with the modern
compiler and host CRT. Its generated test executable checks data conversion
and ownership; it does not link those helpers into the production launcher.
`beachlife_reconstructed_files` runs the three allocating/size helpers and the
startup configuration reader through an explicit VFS binding with fixed-width
size arithmetic. `beachlife_reconstructed_config` compiles eight matched helpers
for scanning, counting tokens and classifying values. `beachlife_reconstructed_config_tokens` exercises
token initialization and cleanup through the host allocator.
`beachlife_reconstructed_config_allocation`
qualifies bounded table allocation with the legacy default failure result.
`beachlife_reconstructed_config_parser` combines matched name/value assignment,
decimal-prefix conversion and token parsing with the existing scanner and token
libraries. Generated fixtures qualify bounded records and ownership with
successful allocations; arbitrary fractional arithmetic and allocation failure
remain separate boundaries.
`beachlife_reconstructed_config_loading` connects the matched file orchestration
to those libraries through the existing VFS reader. Generated files qualify the
three-open sequence, fixed-width sizes, bounded complete reads, token allocation
failure and ownership after the mount ends. Uninitialized read tails, unchecked
temporary/payload allocation failure and arbitrary numeric parity remain outside
the executed domain.
The real configuration filename constructor is qualified through the VFS,
including field initialization before the first open and the selected `2.5`
float value. `beachlife_reconstructed_startup_config` adds the actual outer
owner, append and cleanup chain. Its generated tests qualify nonempty typed
records, owner publication, duplicate names, copied strings, bounded values
and global reset after destruction. Configuration lookup, empty-owner cleanup,
general error/unwind paths and general floating-point parity remain separate,
as do the complete image parser and allocating constructor.
The configuration/file libraries now build for normal Play independently of
`BUILD_TESTING`, through the same pinned export and verification target.
`beachlife_startup_configuration` owns the host input/lifetime boundary around
the actual reconstructed constructor. It validates an immutable snapshot of
the audited English configuration before publishing the retail owner; malformed
or unsupported input fails in the host preflight. Allocation failure during
faithful construction terminates the process under a temporary default-allocator
policy, including failures on other threads during that process-wide interval.
It does not repair the original parser or claim arbitrary-input recovery.
Image, input, cursor, surface and pool-lock targets remain behind the optional test flag.
The file helpers and game share the host-only `beachlife_retail_files` library,
so there is one thread-local VFS binding. Reconstructed gameplay remains open.
`beachlife_reconstructed_input` qualifies the two byte-state queries, transition
reset, two signed-integer getters and the first-button transition getter. Its
generated tests cover all valid indices and byte values, bounded 32-bit getter
values, exact returns, clear widths, unchanged storage and idempotence. The
first-button getter is also exercised before and after the actual reset. The observed pointer-bearing prefix is
qualified with valid null and live handles. Input production, device services
and controller integration remain separate qualifications.
The original timestamp methods use x86 assembly and remain outside the modern
native targets until their clock adaptation is qualified.

`beachlife_reconstructed_cursor` runs the matched cursor setter and current-cursor
wrapper through a borrowed host provider. Its native patch preserves resource
IDs, arguments, callback order and cached-state behavior. Generated providers
qualify successful and failed loads, state publication and session lifetimes;
actual cursor resources and platform backends remain separate.

`beachlife_reconstructed_surfaces` exercises the position setter and both surface
cleanup methods through generated ownership and Surface7 providers. Its tests
verify the selected object, callback-visible state and final writes, including
table changes during release. Surface creation and a rendering backend remain
separate dependencies; this library is not connected to production gameplay.

`beachlife_reconstructed_surface_pixels` exercises the pixel-access method and
its actual error sink. Generated lock providers verify descriptor initialization,
signed result handling, software pixels and state changes during a callback.
The same prepared headers retain the existing surface ownership tests. These
headless checks do not initialize a graphics device or connect rendering to the
game; original surface creation and the rendering backend remain open.

`beachlife_reconstructed_pool_lock` tests the exported acquisition method and
cleanup against one shared 32-bit word. Generated providers verify fast and
fallback acquisition, wait values, adaptive state and cleanup after normal or
exceptional host lifetimes. The test providers use distinct symbols so they can
coexist with the host CRT's system imports. Operating-system synchronization,
concurrent access and original parent unwind behavior remain unqualified.

Screen rectangle retrieval, relative movement, saved-position restoration and
preparation-state updates are reconstructed. Positioning starts from the saved
rectangle on each call, then applies the requested horizontal and vertical
offsets. Complete screen construction and remaining dialog behavior are separate
steps.

The base screen-item constructor copies the supplied rectangle into its current
and saved positions, initializes the observed state and marks the item prepared.
Its ordinary destructor releases owned text through scalar deletion. The shared
observed class prefix ends at the preparation state; the child pointer, name and
child ring belong to the observed Dialog tail. Active entries hold Dialog
pointers, and insertion and lookup share the same entry and value-node types.
Native fixtures use the real base lifetime methods and check construction,
cleanup and dispatch; the complete virtual table, derived lifetimes and deleting
wrapper remain unqualified.

`beachlife_reconstructed_screen_item` makes those lifetime and callback checks
repeatable through an optional native test target. Generated objects use the
prepared methods and one shared declaration; paired host allocation providers
belong only to the test executable. Name lookup uses generated Dialog objects
with initialized borrowed fields and a live child sentinel. The native profile's
conditional inherited-constructor declaration is enabled consistently for this
test archive and its consumers; it supplies no original Dialog lifetime.
The target retains placement checks and does not connect these objects to
production screens.

Dialog preparation calls the base state update, then visits its child ring
through the actual virtual preparation callback. It reloads the current link and
sentinel after each callback, preserving changes made during traversal. Generated
native fixtures check those transitions with real base lifetime; complete Dialog
construction, destruction and production screen integration remain unqualified.

Dialog positioning visits children with the observed type values 3 and 8,
passing the parent's current left and top coordinates to their virtual position
callback. It ignores its own two arguments and reloads coordinates, links and
the sentinel as traversal proceeds. The native screen-item target includes the
actual override; generated callback tests cover filtering and traversal changes.
The selected retail child implementations remain separate dependencies.

Linear child-link construction stores the supplied child pointer and clears
the next link. The reconstructed destructor invokes virtual deletion for a
non-null child with a type value from 0 through 22. It leaves other type values
alone and does not release the link's own storage. Construction and destruction
are qualified for matching; native payload and owning-container lifetimes
remain separate integration steps.

Screen-list insertion and node allocation are reconstructed for the matching
target, including the node's compiler-generated cleanup and exception metadata.
Insertion preserves the observed iterator calling convention and link updates.
Allocation shares one inline pool-lock guard definition with the existing
consumers. The native profile derives active-entry pool slots from the actual
node size and explicitly starts the byte-storage, free-link and node lifetimes.

Saved-position node allocation and insertion have their own reconstructed payload
specialization, using the same pool and compiler cleanup contract. Insertion
preserves the typed reference, iterator result and observed link-update order.
These methods are qualified for matching. The native profile sizes saved-node
slots from the host type and explicitly starts node and free-link lifetimes.
The optional `beachlife_reconstructed_screen_placements` archive composes node
allocation, insertion, writes, lookup and recycling. Generated fixtures qualify
first-match updates among owned and borrowed duplicates, unchanged miss outputs,
allocation-free updates, node reuse and repeated cleanup. Teardown returns nodes
and deletes each owned record once while leaving borrowed records alive;
complete store lifetime and production integration remain separate steps.

Saved-position writes update the first record with the requested group, or
allocate a record and append it through the reconstructed insertion method.
The writer matches the complete original body, including both return paths.
The reconstructed manager wrapper suppresses saving when either the current
or previous mode equals 6. Otherwise it forwards the rectangle's left/top and
group through the actual game placement pointer. The optional saved-placement
target exercises this wrapper with generated manager and game prefixes, checking
both suppression gates, routing between stores, first-match updates and unchanged
owner state. Complete manager and game lifetimes and production integration
remain separate steps.

The reconstructed GUI integer argument reader preserves the original whitespace,
delimiter and arithmetic rules for signed input bytes. Its complete body matches
the retail executable byte for byte. The optional native integer-reader target
checks literal and generated inputs, repeated calls, cursor movement and untouched
surrounding state through guarded live prefixes. The bounded cases pass Linux
Release, address/undefined/leak sanitizers and Windows cross-builds under Wine;
a changed multiplier is rejected in each configuration. Complete parser
construction, widget dispatch and production integration remain separate steps.

The GUI whitespace helper advances the parser cursor over spaces, carriage
returns, line feeds and tabs. Its complete body also matches the retail bytes.
The caller remains responsible for providing an accessible terminating byte.
Its optional native target checks every boundary byte, repeated skipping and
sequential use of the integer reader, with guards around the complete observed
state. Both reader tests pass the same native configurations, and controls that
change whitespace classification or arithmetic are rejected.

The GUI text argument reader preserves the original byte-copy, whitespace and
delimiter rules, including copying embedded NUL bytes. Its complete body matches
the retail bytes, and a changed brace delimiter is rejected. Callers must supply
accessible input and enough output storage. The optional native text target checks
literal output and cursor expectations, every byte value, long bounded copies and
sequences with the real whitespace and integer readers. All three targets pass
Linux Release, sanitizers and Windows cross-builds under Wine with their respective
changed-behaviour controls rejected. Full parser construction and production
integration remain separate steps.

The GUI rectangle reader preserves the original coordinate parsing, alignment
flags, parent-relative placement and upper-bound error path. Its complete body
matches with verified call and data addresses; a changed centering shift is
rejected. The original delimiter handling and arithmetic quirks remain intact.
The optional native target checks literal coordinates and cursor positions,
constructed parent bounds, untouched state and three separate fatal exits through
the real reporter. Rectangle and existing reader tests pass Linux Release,
sanitizers and Windows cross-builds under Wine; each changed-behaviour control is
rejected. Complete parser and widget lifetimes and the connection to screen
construction remain separate steps.

The prepared GUI declarations share the observed parser context and registration
fields, a one-item callback argument and the item word written during
registration. Compile-time witnesses verify the observed 32-bit prefix and
generated callback ABI; all existing method matches are retained. Seven native
fixture targets use the same typed declarations and pass Linux Release,
sanitizers and Windows cross-builds under Wine, including their changed-behaviour
controls. These fields prepare the shared types for context and registration
reconstruction. Complete parser construction and the unresolved callback
implementations remain separate work.

`beachlife_reconstructed_screen_list` exercises those prepared methods together,
including insertion, traversal, chunk allocation and recycling. The test
executable supplies scoped scalar allocation and deterministic platform calls;
the archive retains its ordinary allocation expressions. Independent sequence
and allocation checks cover successful bounded storage and labelled host
exceptions. Original allocation-failure behavior, concurrent access, screen
ownership and production integration remain separate gates.

See [reconstructed subsystem tests](BUILDING.md#reconstructed-subsystem-tests)
for the pinned build and verification commands.

The host is 64-bit. x86_64 and ARM64 are distinct architectures, even though
both targets use little-endian storage. File/save layouts, pointer widths,
`long`, `wchar_t`, alignment and floating-point behavior need explicit handling.

## Platform direction

| Service | Native direction |
| --- | --- |
| Window, input, events, timing and audio device | SDL3 |
| Windows graphics | SDL3 GPU on Direct3D 12, with Vulkan selectable |
| macOS graphics, ARM64 and Intel | SDL3 GPU on Metal |
| Linux graphics | SDL3 GPU on Vulkan |
| Game files | ISO/cabinet preparation, then read/seek through a managed local VFS |
| Settings and saves | Writable user storage, separate from read-only game data |

SDL3 and Dear ImGui are integrated for the launcher, with stb decoding the
declared header image. The game window's ImGui text uses FreeType, as Recharged
does; the launcher keeps ImGui's built-in rasterizer. They build from immutable
pinned exports, verified before each build. The game module remains future
work. The host does not need Wii/GX compatibility or a browser runtime.

The launcher uses SDL's 2D rendering interface, preferring DX12, Metal or Vulkan
for its host platform, and can fall back to software. The game window is
separate: `platform::Video` owns the window and the GPU and shows whole frames
the game composes at its own resolution, scaled to fit or stretched, with an
ImGui overlay. Its implementation uses SDL's GPU API on the requested backend
and reports an unavailable one instead of substituting another. Scaling needs
no shaders; the overlay uses Dear ImGui's precompiled SPIR-V, DXBC and metallib
shaders. Another GPU provider, such as Dawn, could implement the same interface
if the game's rendering needs one. `runtime::run` receives the selected source,
cache and settings paths, opens the window and runs the fixed-step game loop,
currently with an empty back buffer. Before the first frame, startup steps
(cache validation, ISO preparation when needed, VFS mounting and the initial
game-file read; later shader preparation) run on one worker behind a minimal loading
screen: a label, percentage and thin bar on black, adapted from Recharged. It
appears only when startup takes longer than 0.3 s and fades out to the black
the game starts from. The optional performance overlay (FPS, system GPU and CPU
usage, also from Recharged) is host presentation only; the game never sees it.
After successful normal-Play loading explicitly joins its worker, a final
loading phase constructs `StartupConfiguration` on the game thread before the
fade. Its binding serves the checked immutable configuration snapshot and
delegates other paths to the retained mount. The actual configuration owner
survives through the loop and is destroyed before the binding, source and window.
Prepare-only and preview omit this phase; cancellation and errors do not enter
the game loop. Generated runtime tests use the same host libraries and loading
path with an internal fixture factory. The application's public entry always
uses the fixed retail identity; no runtime setting bypasses that check.
Renderer-independent settings code handles UTF-8
paths, bounded settings parsing, atomic replacement and basic source checks.

The explicit image-preview mode uses the same worker and prepared VFS to load
a selected TGA into an RGBA frame. It supports the palette-based RLE images in
the game's screen directory. The video layer presents the decoded frame using
the configured Fit/Stretch mode; the overlay identifies it as an image preview.
Normal Play still runs the empty loop. This decoder is new host tooling, separate
from reconstruction of the retail image loader.

The retail DirectDraw/GDI operations determine whether adaptation belongs at
the API boundary or at a narrow game-renderer interface. That mapping remains
open; the native backend requirements are fixed. Synthetic GPU diagnostics
will establish each backend before retail rendering is connected. Compilation
and command-line startup alone do not establish GPU or gameplay compatibility.

## Data and game integration

Native ISO 9660/Joliet indexing and bounded file reads are implemented behind
a read/seek interface and the independent `beachlife-data` tool. Pinned unshield
and zlib provide the cabinet dependency boundary. The tool enumerates guarded
InstallShield 6 metadata from an ISO-backed header snapshot through read-only
callbacks. Game-path mapping selects the supported English Data/ tree and INI.
Preparation verifies and stages cabinet/loose members into persistent user
storage, then publishes a versioned manifest. The runtime uses ordinary local
reads and seeks through `PreparedSource` after setup; those reads never reopen the ISO.
[Logical paths](DATA.md) preserve display spelling and normalize
ASCII case/separators without permitting traversal.

The source picker checks availability and the ISO container signature. A
cancellable startup worker validates and prepares game content after Play opens
the game window. Explicit prepare/repair uses that same loading screen and
returns to the launcher. The launcher only checks source/cache readiness for
its status cards. Settings remember readiness for offline startup; changed
sources invalidate it. The verified profile supplies the game language, with
English currently supported. Installer translations and launcher-interface
translations are separate concerns. See [DATA](DATA.md) for lifecycle and checks.

Asset previews and subsystem harnesses can advance while matching is incomplete.
Full game launch requires all reachable game code and dependencies in source.
An asset viewer, synthetic scene or stubbed menu does not meet that condition.
The original executable and middleware DLLs are never executed by the port.

Audio decoders, video playback, text/font behavior and save interoperability
are separate increments. Remaster assets and player-visible changes remain
optional layers over the faithful baseline.

High-resolution pictures are such a layer. The game draws its original picture,
in which the host then flips a few invisible low colour bits. In the finished
frame those bits tell the untouched picture, shown in high resolution, from what
the game drew over it, which stays in front at its own resolution. Game code,
layout and input never see the replacement.

## Builds and promotion

The same presets serve local builds and Actions. CMake's `project(... VERSION)`
is authoritative; generated identity adds the source SHA, dirty state, channel,
PR and workflow run. Package manifests record provenance and payload hashes.

PRs build native artifacts for every supported package target. Stable promotion
requires all platform jobs, the Windows package smoke and the aggregate package
validation. Stable rebuilds the merged commit and publishes its CMake version
as the latest release. See [BUILDING](BUILDING.md) and
[RELEASES](RELEASES.md). Packages contain declared outputs and notices, never a
recursive copy of the checkout or original game data.

The font rectangle setter is reconstructed as a separate 30-byte matching
method. Its minimal comparison declaration is removed by the early native
compatibility series before experimental font declarations are applied. Native
font drawing retains its complete header and existing combined settings source;
the new matching translation unit is not selected by native targets.

The 323-byte direct font glyph writer has a strict matching reconstruction;
raw bytes differ only at relocated addresses. Its real colour-conversion
dependency is included without additional matching credit. The early native
compatibility series restores the prior declarations and removes both matching
translation units before experimental patches supply their existing owners,
preserving the native glyph implementation and source selections.

The nine-byte menu exit callback has a strict matching reconstruction using
the real USER32 PostQuitMessage import; raw bytes differ at its IAT address.
The early native compatibility series removes this matching-only callback
and its comparison fixture and import declaration before native composition,
preserving native sources and selections. The comparison image is not run.

The 42-byte Extras menu callback has a strict matching reconstruction; raw
bytes differ only at relocated addresses. It reloads the screen-manager
global before closing the active screens, requesting ExtrasScreen and
tail-calling the +0x190 owner release. Those three bodies remain unresolved:
generated comparison-only anchors supply their addresses and the image is
not run. The early native compatibility series removes the callback, its two
declarations and its retention fixture before native composition.

The 45-byte Scenario menu callback has a strict matching reconstruction; raw
bytes differ only at relocated addresses. It passes zero to the game's +0xa4
byte setter, then reloads the screen-manager global to close the active
screens and request ScenarioScreen. The close and request bodies use generated
comparison-only anchors; the setter is reconstructed below. The comparison
image is not run. The early native compatibility series removes the callback,
its setter declaration and its retention fixture before native composition.

The 45-byte Sandbox menu callback has a strict matching reconstruction in the
same form: it passes one to the +0xa4 setter, closes the active screens and
requests the same ScenarioScreen literal, which the comparison image shares
between both callbacks. Its manager children remain comparison-only anchors,
and the early native compatibility series removes the callback and its fixture.

The 18-byte startup-mode setter has a strict matching reconstruction; raw
bytes differ at the relocated call. It stores the exact input byte at +0xa4
before calling the real scenario-progress loader. That 243-byte child remains
a comparison-only anchor in the matching profile. The early native series
restores the previous game prefix and source selection before native
composition. Neither the retention fixture nor its comparison image is run.

The 22-byte `ScreenRadioItem::SetFlag02` reconstruction matches the original
bytes exactly. It changes the flags only when bit 2 is clear, then dispatches
the original virtual preparation slot. Its matching declaration describes a
borrowed receiver with the established base layout; it does not construct or
qualify the complete derived widget. The early native compatibility series
removes this matching-only projection before native source composition. The
retention fixture and comparison image are never executed.

The 22-byte `ScreenRadioItem::SetFlag04` reconstruction matches the original
bytes exactly. It replaces bit 2 with bit 4 when bit 4 is clear, then dispatches
the original virtual preparation slot. Its matching declaration describes a
borrowed receiver with the established base layout; it does not construct or
qualify the complete derived widget. The early native compatibility series
removes this matching-only projection before native source composition. The
retention fixture and comparison image are never executed.

The 19-byte `ScreenRadioItem::SetFlag10` reconstruction matches the original
bytes exactly. When bit 4 is clear it sets that bit and dispatches the original
virtual preparation slot. The matching fixture uses the established borrowed
receiver projection; complete widget lifetime and native integration are
separate. All four consumers of its declaration are rebuilt together. The early
native compatibility series removes this matching-only projection before native
source composition. Comparison images are never executed.

The complete 11-byte `WindowAudioState::ClearRegistration` reconstruction
matches after relocation normalization. It unconditionally clears the audio
owner registration, including when another owner is current. All declaration
consumers rebuild together. The native compatibility series removes this
matching projection before source composition; full audio lifetime and playback
remain separate. Comparison images are never executed.

`ScreenListBoxPrefix::Unresolved0c` (0x004c5240, 16 bytes) forwards slot 0x0c to the ListBox's owned child when present and otherwise returns; it never calls the base slot. The matching profile compiles the unchanged reconstructed source against a matching-only borrowed ListBox receiver on the existing 68-byte, 12-slot item base: only the x86 size 0x98, `owned_item_8c` and the slot0c override are class ABI used there, and the native-pre inverse removes that projection so the native and experimental ListBox header from the experimental storage patch stays authoritative.

`ScreenListBoxPrefix::MoveRectangle` (0x004c53d0, 106 bytes) calls the base `ScreenItem::MoveRectangle`, shifts the inner `rectangle_44` by the same signed offsets, then forwards the move to the owned child and to every row child, reloading the live range end after each call. The matching projection extends the borrowed ListBox receiver with this slot2c override and adds the declaration-only 16-byte row (`item` at +0); the row's inline destructor is deliberately not annotated here because no matching unit emits it yet.

`ScreenListBoxPrefix::ClearEntries` (0x004c41e0, 149 bytes) is a selective erase, not a whole clear: rows whose child kind is non-zero are destroyed (inline row destructor, then `operator delete`) and erased in place through the inline trivial copy, while kind-0 rows stay with `flag_8` cleared. It then zeroes words 64/68/88, deletes and nulls the owned scroll bar and calls the receiver's virtual `MarkPrepared`. In the matching projection the row destructor and the trivial copy are inline but deliberately unannotated, because no matching unit emits their out-of-line instances yet; `memmove` is added to the generated MSVCRT import definition and this source compiles with `/Ob1`.
