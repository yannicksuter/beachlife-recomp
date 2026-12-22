#include "runtime/hd_pictures.h"
#include "platform/path.h"

#include <algorithm>
#include <system_error>
#include <utility>

namespace beachlife::runtime
{
namespace
{
// Lower case, '/' separators, no leading "./" and no extension.
std::string file_key(std::string_view name)
{
    std::string key(name);
    for (char& c : key)
    {
        c = c == '\\' ? '/' : c >= 'A' && c <= 'Z' ? static_cast<char>(c - 'A' + 'a') : c;
    }
    while (key.starts_with("./"))
    {
        key.erase(0, 2);
    }
    const auto dot = key.rfind('.');
    const auto slash = key.rfind('/');
    if (dot != std::string::npos && (slash == std::string::npos || dot > slash))
    {
        key.erase(dot);
    }
    return key;
}

// As close as a sprite's own palette comes to the picture's colours.
bool close_colours(std::uint32_t first, std::uint32_t second)
{
    for (int shift = 0; shift < 24; shift += 8)
    {
        const int difference =
            static_cast<int>(first >> shift & 0xff) - static_cast<int>(second >> shift & 0xff);
        if (difference < -16 || difference > 16)
        {
            return false;
        }
    }
    return true;
}
} // namespace

HdFolder::HdFolder(std::filesystem::path folder)
    : folder_(std::move(folder))
{
    scan();
}

void HdFolder::scan()
{
    files_.clear();
    std::error_code error;
    for (std::filesystem::recursive_directory_iterator it(folder_, error), end; !error && it != end;
        it.increment(error))
    {
        std::error_code ignored;
        const auto extension = platform::utf8(it->path().extension());
        if (it->is_regular_file(ignored) && (extension == ".png" || extension == ".PNG"))
        {
            files_.push_back(
                {file_key(platform::utf8(it->path().lexically_relative(folder_))), it->path()});
        }
    }
    std::sort(files_.begin(),
        files_.end(),
        [](const File& a, const File& b)
        {
            return a.key != b.key ? a.key < b.key : a.path < b.path;
        });
}

std::optional<std::filesystem::path> HdFolder::find(std::string_view game_file) const
{
    const auto key = file_key(game_file);
    const auto found = std::lower_bound(files_.begin(),
        files_.end(),
        key,
        [](const File& file, const std::string& value)
        {
            return file.key < value;
        });
    if (found == files_.end() || found->key != key)
    {
        return std::nullopt;
    }
    return found->path;
}

std::vector<CellRect> covered_cells(const std::uint32_t* frame,
    int stride,
    const std::uint32_t* original,
    const std::uint32_t* drawn,
    int width,
    int height)
{
    enum Cell : std::uint8_t
    {
        Outside, // the edge around the picture, so that every cell has neighbours
        Picture, // the picture as drawn
        Either,  // an unmarked pixel in the picture's colour
        Copy,    // the picture's colour, but drawn again
        Near,    // almost the picture's colour
        Plain,   // a copy or near colour that turned out to be something else
        Other    // something else is drawn here
    };
    if (width <= 0 || height <= 0)
    {
        return {};
    }
    const auto w = static_cast<std::ptrdiff_t>(width) + 2;
    std::vector<std::uint8_t> cells(static_cast<std::size_t>(w * (height + 2)));
    const auto index = [&](int x, int y)
    {
        return static_cast<std::size_t>((y + 1) * w + x + 1);
    };
    const auto colour = [&](std::size_t cell)
    {
        const auto at = static_cast<std::ptrdiff_t>(cell);
        return original[(at / w - 1) * width + at % w - 1];
    };
    const auto around = [&](std::size_t cell, const auto& visit)
    {
        for (const auto row : {-w, std::ptrdiff_t{0}, w})
        {
            for (std::ptrdiff_t column = -1; column <= 1; ++column)
            {
                visit(static_cast<std::size_t>(static_cast<std::ptrdiff_t>(cell) + row + column));
            }
        }
    };
    // Only the surroundings of pixels that differ need a closer look.
    int left = width, top = height, right = -1, bottom = -1;
    for (int y = 0; y < height; ++y)
    {
        const auto row = static_cast<std::ptrdiff_t>(y) * width;
        const std::uint32_t *game = frame + static_cast<std::ptrdiff_t>(y) * stride,
                            *before = original + row, *marked = drawn + row;
        std::uint8_t* out = cells.data() + index(0, y);
        for (int x = 0; x < width; ++x)
        {
            if (game[x] == marked[x])
            {
                out[x] = marked[x] == before[x] ? Either : Picture;
                continue;
            }
            out[x] = game[x] == before[x] ? Copy : close_colours(game[x], before[x]) ? Near : Other;
            left = std::min(left, x);
            right = std::max(right, x);
            top = std::min(top, y);
            bottom = y;
        }
    }
    if (right < 0)
    {
        return {};
    }
    // Every connected area of copies and near colours is one or the other: a
    // copy of the picture repeats its texture, which a plain area cannot. One
    // too thin to tell goes with the picture it lies beside.
    std::vector<std::size_t> area;
    std::vector<std::uint8_t> seen(cells.size());
    for (int y = top; y <= bottom; ++y)
    {
        for (int x = left; x <= right; ++x)
        {
            const auto first = index(x, y);
            if (seen[first] || (cells[first] != Copy && cells[first] != Near))
            {
                continue;
            }
            area.assign(1, first);
            seen[first] = 1;
            std::size_t texture = 0, beside = 0;
            for (std::size_t n = 0; n < area.size(); ++n)
            {
                const auto here = area[n];
                const bool copy = cells[here] == Copy;
                const auto own = copy ? colour(here) : 0;
                around(here,
                    [&](std::size_t next)
                    {
                        const auto cell = cells[next];
                        beside += cell == Picture;
                        if (cell != Copy && cell != Near)
                        {
                            return;
                        }
                        texture += copy && cell == Copy && next > here && own != colour(next);
                        if (!seen[next])
                        {
                            seen[next] = 1;
                            area.push_back(next);
                        }
                    });
            }
            const bool copied =
                texture >= std::max<std::size_t>(4, area.size() / 8) || beside >= area.size();
            for (const auto cell : area)
            {
                cells[cell] = copied ? Picture : Plain;
            }
        }
    }
    // How much of each cell's surroundings is something in front.
    std::vector<std::uint8_t> fronts(cells.size());
    for (int y = top; y <= bottom; ++y)
    {
        for (int x = left; x <= right; ++x)
        {
            if (cells[index(x, y)] >= Plain)
            {
                around(index(x, y),
                    [&](std::size_t next)
                    {
                        ++fronts[next];
                    });
            }
        }
    }
    const auto covered = [&](int x, int y)
    {
        const auto cell = index(x, y);
        // Beside the straight edge of something in front, a third of the
        // surroundings is covered. More, and the match is a coincidence.
        if (cells[cell] >= Plain || fronts[cell] > 4)
        {
            return true;
        }
        if (!fronts[cell] || cells[cell] != Either)
        {
            return false;
        }
        int pictures = 0, plain = 0;
        around(cell,
            [&](std::size_t next)
            {
                pictures += cells[next] == Picture;
                plain += cells[next] == Plain;
            });
        return plain > pictures;
    };
    // Runs of covered pixels; a run with the same columns as one in the row
    // above extends that rectangle.
    std::vector<CellRect> result;
    std::vector<std::size_t> above, current;
    left = std::max(0, left - 1);
    right = std::min(width, right + 2);
    for (int y = std::max(0, top - 1); y < std::min(height, bottom + 2); ++y)
    {
        current.clear();
        std::size_t candidate = 0;
        for (int x = left; x < right;)
        {
            if (!covered(x, y))
            {
                ++x;
                continue;
            }
            const int start = x;
            while (x < right && covered(x, y))
            {
                ++x;
            }
            while (candidate < above.size() && result[above[candidate]].x < start)
            {
                ++candidate;
            }
            if (candidate < above.size() && result[above[candidate]].x == start &&
                result[above[candidate]].width == x - start)
            {
                ++result[above[candidate]].height;
                current.push_back(above[candidate]);
            }
            else
            {
                current.push_back(result.size());
                result.push_back({start, y, x - start, 1});
            }
        }
        std::swap(above, current);
    }
    return result;
}
} // namespace beachlife::runtime
