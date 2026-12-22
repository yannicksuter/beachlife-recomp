// Which file replaces an original picture, and which game pixels stay in front of it.
#include "runtime/hd_pictures.h"

#include <chrono>
#include <cstdint>
#include <filesystem>
#include <fstream>
#include <functional>
#include <iostream>
#include <stdexcept>
#include <string>
#include <vector>

using namespace beachlife::runtime;
namespace fs = std::filesystem;
unsigned checks;
void check(bool value, const char* message)
{
    ++checks;
    if (!value)
    {
        throw std::runtime_error(message);
    }
}

constexpr int width = 80, height = 60;
using Pixels = std::vector<std::uint32_t>;
constexpr std::uint32_t white = 0xffffffff, blue = 0xffc08040;

// A picture as the game drew it: hd_mark's changes in three of four pixels.
Pixels marked(Pixels pixels)
{
    for (int y = 0; y < height; ++y)
    {
        for (int x = 0; x < width; ++x)
        {
            pixels[y * width + x] ^= hd_mark(x, y);
        }
    }
    return pixels;
}

void paint(Pixels& frame, CellRect area, const std::function<std::uint32_t(int, int)>& colour)
{
    for (int y = area.y; y < area.y + area.height; ++y)
    {
        for (int x = area.x; x < area.x + area.width; ++x)
        {
            frame[y * width + x] = colour(x, y);
        }
    }
}

// The covered pixels, checking the rectangles on the way.
std::vector<bool> coverage(const Pixels& frame, const Pixels& picture)
{
    std::vector<bool> result(frame.size());
    const auto drawn = marked(picture);
    for (const auto& cell :
        covered_cells(frame.data(), width, picture.data(), drawn.data(), width, height))
    {
        check(cell.x >= 0 && cell.y >= 0 && cell.width > 0 && cell.height > 0 &&
                  cell.x + cell.width <= width && cell.y + cell.height <= height,
            "Rectangles stay inside the picture");
        for (int y = cell.y; y < cell.y + cell.height; ++y)
        {
            for (int x = cell.x; x < cell.x + cell.width; ++x)
            {
                check(!result[y * width + x], "Rectangles do not overlap");
                result[y * width + x] = true;
            }
        }
    }
    return result;
}

int count(const std::vector<bool>& cells, CellRect area)
{
    int result = 0;
    for (int y = area.y; y < area.y + area.height; ++y)
    {
        for (int x = area.x; x < area.x + area.width; ++x)
        {
            result += cells[y * width + x];
        }
    }
    return result;
}

void check_folder(const fs::path& root)
{
    const auto add = [&](const char* name)
    {
        fs::create_directories((root / name).parent_path());
        std::ofstream(root / name) << "x";
    };
    HdFolder missing(root / "nowhere");
    check(!missing.size() && !missing.find("data/screens/a.tga"),
        "A missing folder replaces nothing");
    add("Data/Screens/FrontScreen.png");
    add("Data/Screens/notes.txt");
    add("Data/cursor.PNG");
    HdFolder folder(root);
    check(folder.size() == 2, "Only PNG files are replacements");
    const auto found = folder.find("data\\screens\\frontscreen.TGA");
    check(found && *found == root / "Data/Screens/FrontScreen.png",
        "The game's spelling finds the disc's layout");
    check(folder.find(".\\Data\\cursor.tga").has_value(), "A leading ./ is ignored");
    check(!folder.find("data/screens/mainmenu.tga") && !folder.find("frontscreen.tga") &&
              !folder.find("data/screens/notes.tga") && !folder.find(""),
        "Everything else keeps its original");
    add("Data/Screens/mainmenu.png");
    check(!folder.find("data/screens/mainmenu.tga"), "New files wait for the next scan");
    folder.scan();
    check(folder.find("data/screens/mainmenu.tga").has_value(), "A scan finds new files");
}

void check_coverage()
{
    const Pixels sky(static_cast<std::size_t>(width) * height, white);
    Pixels sea = sky;
    paint(sea,
        {0, 0, width, height},
        [](int x, int y)
        {
            return 0xff800000u | static_cast<std::uint32_t>((x * 7 + y * 13) % 11 * 8);
        });
    const CellRect sprite{0, 10, 25, 20}, inside{0, 10, 25, 20}, everything{0, 0, width, height};
    for (const auto& picture : {sky, sea})
    {
        check(!count(coverage(marked(picture), picture), everything),
            "An untouched picture has nothing in front");
        check(!count(coverage(picture, picture), everything) || picture == sky,
            "A copy of a textured picture is the picture");
        // A sprite in another colour, at the picture's edge.
        auto frame = marked(picture);
        paint(frame,
            sprite,
            [](int, int)
            {
                return blue;
            });
        const auto covered = coverage(frame, picture);
        check(count(covered, inside) == 25 * 20 && count(covered, everything) == 25 * 20,
            "A sprite covers exactly its own pixels");
        const Pixels other(picture.size(), blue);
        check(count(coverage(other, picture), everything) == width * height,
            "A different screen shows nothing of the picture");
    }
    // A tooltip in the picture's own colour, which only the marks give away.
    const CellRect tooltip{30, 35, 45, 20};
    auto frame = marked(sky);
    paint(frame,
        tooltip,
        [](int, int)
        {
            return white;
        });
    auto covered = coverage(frame, sky);
    const int inner = count(covered, {31, 36, 43, 18}), all = count(covered, everything);
    check(inner >= 43 * 18 - 4 && all >= 45 * 20 - 20 && all <= 45 * 20 + 20,
        "A plain area in the picture's colour stays in front");
    // A button: a copy of the picture with an outline and a word on it.
    frame = marked(sea);
    paint(frame,
        tooltip,
        [&](int x, int y)
        {
            const bool outline = x == 30 || x == 74 || y == 35 || y == 54;
            const bool word = x >= 45 && x < 60 && y >= 42 && y < 47;
            return outline || word ? white : sea[y * width + x];
        });
    covered = coverage(frame, sea);
    check(count(covered, {45, 42, 15, 5}) == 15 * 5 && count(covered, {30, 35, 45, 1}) == 45,
        "What a sprite adds to its copy of the picture stays in front");
    check(count(covered, {32, 37, 11, 16}) <= 4 && count(covered, everything) <= 126 + 75 + 20,
        "The copy itself is the picture");
    // The same with a palette of its own, so that half its colours are slightly off.
    paint(frame,
        {32, 37, 11, 16},
        [&](int x, int y)
        {
            return sea[y * width + x] + ((x + y) % 2 ? 0x040404u : 0u);
        });
    check(count(coverage(frame, sea), {32, 37, 11, 16}) <= 4,
        "A copy in slightly different colours is the picture");
    // A sprite's outermost rows, too thin to show any texture.
    frame = marked(sky);
    paint(frame,
        {10, 20, 50, 4},
        [](int, int y)
        {
            return y == 20 || y == 23 ? white : blue;
        });
    covered = coverage(frame, sky);
    check(count(covered, {10, 21, 50, 2}) == 100 && count(covered, everything) <= 104,
        "A copied edge around an outline is the picture");
    // A shade over the picture, close to its colours but not a copy.
    frame = marked(sky);
    paint(frame,
        tooltip,
        [](int, int)
        {
            return 0xfff0f0f0u;
        });
    check(count(coverage(frame, sky), tooltip) == tooltip.width * tooltip.height,
        "A light shade stays in front");
    // The picture in the corner of a wider frame.
    Pixels wide(static_cast<std::size_t>(width + 7) * height, blue);
    const auto drawn = marked(sky);
    for (int y = 0; y < height; ++y)
    {
        for (int x = 0; x < width; ++x)
        {
            wide[y * (width + 7) + x] = drawn[y * width + x];
        }
    }
    check(covered_cells(wide.data(), width + 7, sky.data(), drawn.data(), width, height).empty(),
        "The frame's own row length counts");
}

int main()
{
    const auto root =
        fs::temp_directory_path() /
        ("beachlife-hd-" +
            std::to_string(std::chrono::steady_clock::now().time_since_epoch().count()));
    int result = 0;
    try
    {
        check_folder(root);
        check_coverage();
        std::cout << checks << " high-resolution picture checks passed\n";
    }
    catch (const std::exception& error)
    {
        std::cerr << error.what() << '\n';
        result = 1;
    }
    std::error_code ignored;
    fs::remove_all(root, ignored);
    return result;
}
