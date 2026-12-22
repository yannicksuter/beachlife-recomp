#pragma once

#include <cstdint>
#include <filesystem>
#include <optional>
#include <string>
#include <string_view>
#include <vector>

// The parts of the high-resolution graphics that need no window or GPU: which
// file replaces an original, and which game pixels stay in front of it.
namespace beachlife::runtime
{
// Finds replacements in a folder laid out like the disc: the game's
// `data\screens\FrontScreen.tga` is <folder>/Data/Screens/FrontScreen.png. Case
// and separators do not matter; a missing file means "use the original".
class HdFolder
{
  public:
    explicit HdFolder(std::filesystem::path folder);
    // Looks through the folder again, for files added while the game runs.
    void scan();
    std::optional<std::filesystem::path> find(std::string_view game_file) const;
    std::size_t size() const
    {
        return files_.size();
    }

  private:
    struct File
    {
        std::string key;
        std::filesystem::path path;
    };
    std::filesystem::path folder_;
    std::vector<File> files_; // sorted by key
};

struct CellRect
{
    int x, y, width, height;
    bool operator==(const CellRect&) const = default;
};

// The bits hd_mark flips in three of four pixels: the lowest blue bit and a low
// green bit, in both of the game's 16-bit formats. The change is invisible, but
// it tells the picture itself from the same colours drawn on top of it.
constexpr std::uint16_t hd_mark(int x, int y)
{
    std::uint32_t hash =
        static_cast<std::uint32_t>(x) * 0x9e3779b1u ^ static_cast<std::uint32_t>(y) * 0x85ebca77u;
    hash = (hash ^ (hash >> 15)) * 0x2c1b3c6du;
    hash ^= hash >> 13;
    return static_cast<std::uint16_t>((hash & 1u) | ((hash >> 1 & 1u) << 5));
}

// Which pixels of the finished frame (`stride` pixels per row) something was
// drawn over, as rectangles that do not overlap: those are shown from the game's
// frame, everything else from the high-resolution picture. `original` is the
// picture at the frame's top left, `drawn` the same with hd_mark's changes.
//
// Many of the game's sprites carry a copy of the picture behind them (the main
// menu's buttons). Such a copy counts as the picture, so only what the sprite
// adds stays in front; a plain area that merely has the picture's colour, such
// as a white tooltip over a white sky, does not.
std::vector<CellRect> covered_cells(const std::uint32_t* frame,
    int stride,
    const std::uint32_t* original,
    const std::uint32_t* drawn,
    int width,
    int height);
} // namespace beachlife::runtime
