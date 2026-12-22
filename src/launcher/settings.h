#pragma once

#include <cstdint>
#include <filesystem>
#include <string>

namespace beachlife::launcher
{

enum class WindowMode
{
    Windowed,
    Fullscreen
};
enum class Scaling
{
    Fit,
    Stretch
};
enum class GraphicsApi
{
    Automatic,
    Direct3D12,
    Vulkan,
    Metal
};
enum class OverlayCorner
{
    TopLeft,
    TopRight,
    BottomLeft,
    BottomRight
};

// How the native game will open its window. Saved now, applied once the game runs.
struct DisplaySettings
{
    WindowMode mode = WindowMode::Windowed;
    int width = 1280, height = 960;
    int monitor = 0; // 0 is the primary display, otherwise its 1-based position
    Scaling scaling = Scaling::Fit;
    bool vsync = true;
    GraphicsApi api = GraphicsApi::Automatic;
    bool fps_overlay =
        false; // the performance overlay: FPS, GPU and CPU usage over the game picture
    OverlayCorner fps_overlay_corner = OverlayCorner::TopRight;
    // Pictures from the player's own "hd" folder in place of the originals that
    // have one. Off never looks for them: exactly the disc's graphics.
    bool hd_graphics = true;
    bool operator==(const DisplaySettings&) const = default;
};

enum class UpdateChoice
{
    Automatic,
    Release,
    Test
};

// Where updates come from: releases or test builds (Automatic: test builds keep
// to test builds, everything else to releases), and whether the launcher looks at start.
struct UpdateSettings
{
    bool check = true;
    UpdateChoice channel = UpdateChoice::Automatic;
    bool operator==(const UpdateSettings&) const = default;
};

// Optional changes that are not in the original game; each is off by default.
struct TweakSettings
{
    bool skip_intro = false; // start at the main menu: no movie, logo or front screen
    bool wheel_zoom = false; // the mouse wheel zooms the camera in and out
    bool operator==(const TweakSettings&) const = default;
};

// Local troubleshooting aids; no usage data is collected or sent.
struct DiagnosticsSettings
{
    bool log_window = false; // a window that follows the game's log while it runs
    bool operator==(const DiagnosticsSettings&) const = default;
};

// The prepared identity belongs to this exact source selection. Size/time are
// a fast replacement check, not an integrity checksum; the manifest holds the
// full source fingerprint. An absent ISO can still use the last prepared set.
struct ContentBinding
{
    std::string identity, source;
    std::uint64_t size = 0;
    std::int64_t modified = 0;
    bool operator==(const ContentBinding&) const = default;
};

struct Settings
{
    std::string source; // the game's ISO disc image
    // A European disc's game language ("de", "pl", ...); empty selects the
    // disc's first language. The UK disc always plays in English.
    std::string language;
    // An official 1.1 patch executable applied to the disc's data during
    // preparation; empty prepares the disc as it is.
    std::string patch;
    int scale = 100;
    DisplaySettings display;
    DiagnosticsSettings diagnostics;
    TweakSettings tweaks;
    UpdateSettings updates;
    ContentBinding content;
    bool operator==(const Settings&) const = default;
};

struct SourceStatus
{
    bool selected = false;
    bool readable = false;
    std::string title = "No game files selected";
    std::string detail = "Choose the ISO image of your original Beach Life CD.";
    std::uintmax_t bytes = 0;
};

std::filesystem::path path_from_utf8(const std::string& value);
std::string path_utf8(const std::filesystem::path& value);
Settings load_settings(const std::filesystem::path& path);
void save_settings(const std::filesystem::path& path, const Settings& settings);
SourceStatus inspect_source(const Settings& settings);

} // namespace beachlife::launcher
