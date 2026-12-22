#include "runtime/hd_graphics.h"
#include "platform/path.h"

#include "imgui.h"

#include <algorithm>
#include <cmath>
#include <cstdio>
#include <memory>
#include <stdexcept>
#include <system_error>
#include <utility>

namespace beachlife::runtime
{
namespace
{
constexpr SDL_Scancode switch_key = SDL_SCANCODE_F9;
// How often a shown picture's file is checked for a newer version.
constexpr std::uint64_t check_interval = 1000;
// More separate pieces than any screen draws; beyond it the original is shown.
constexpr std::size_t most_pieces = 40000;

platform::Frame load_picture(const std::filesystem::path& path)
{
    const std::unique_ptr<SDL_Surface, decltype(&SDL_DestroySurface)> loaded(
        SDL_LoadPNG(platform::utf8(path).c_str()), SDL_DestroySurface);
    const std::unique_ptr<SDL_Surface, decltype(&SDL_DestroySurface)> surface(
        loaded ? SDL_ConvertSurface(loaded.get(), SDL_PIXELFORMAT_XBGR8888) : nullptr,
        SDL_DestroySurface);
    if (!surface || surface->w > 16384 || surface->h > 16384)
    {
        throw std::runtime_error(surface ? "the picture is too large" : SDL_GetError());
    }
    platform::Frame picture;
    picture.width = surface->w;
    picture.height = surface->h;
    picture.pixels.resize(static_cast<std::size_t>(surface->w) * surface->h);
    for (int y = 0; y < surface->h; ++y)
    {
        const auto* row = reinterpret_cast<const std::uint32_t*>(
            static_cast<const std::uint8_t*>(surface->pixels) +
            static_cast<std::size_t>(y) * surface->pitch);
        std::transform(row,
            row + surface->w,
            picture.pixels.begin() + static_cast<std::ptrdiff_t>(y) * surface->w,
            [](std::uint32_t pixel)
            {
                return pixel | 0xff000000u;
            });
    }
    return picture;
}

// As the renderer converts its words for presentation.
std::uint32_t pixel_of(std::uint32_t word, bool rgb555)
{
    const std::uint32_t red = word >> (rgb555 ? 10 : 11) & 31, blue = word & 31;
    const std::uint32_t green = word >> 5 & (rgb555 ? 31 : 63);
    return (red << 3 | red >> 2) |
           (rgb555 ? green << 3 | green >> 2 : green << 2 | green >> 4) << 8 |
           (blue << 3 | blue >> 2) << 16 | 0xff000000u;
}
} // namespace

HdGraphics::HdGraphics(platform::Video& video, std::filesystem::path folder)
    : video_(video)
    , folder_(std::move(folder))
{
    // Before the game's own event watches, so a click on the switch is not
    // also a click in the game.
    SDL_GetEventFilter(&previous_filter_, &previous_context_);
    SDL_SetEventFilter(filter_event, this);
}

HdGraphics::~HdGraphics()
{
    SDL_SetEventFilter(previous_filter_, previous_context_);
    for (const auto& [file, picture] : pictures_)
    {
        if (picture.texture)
        {
            video_.destroy_texture(picture.texture);
        }
    }
}

platform::Video::Texture HdGraphics::texture(const std::string& file)
{
    const auto now = SDL_GetTicks();
    auto [entry, added] = pictures_.try_emplace(file);
    auto& picture = entry->second;
    if (!added && now - picture.checked < check_interval)
    {
        return picture.texture;
    }
    picture.checked = now;
    auto path = folder_.find(file);
    if (!path && (!scanned_ || now - scanned_ >= check_interval))
    {
        folder_.scan();
        scanned_ = std::max<std::uint64_t>(now, 1);
        path = folder_.find(file);
    }
    std::error_code error;
    const auto modified =
        path ? std::filesystem::last_write_time(*path, error) : std::filesystem::file_time_type{};
    if (path && !error && *path == picture.path && modified == picture.modified)
    {
        return picture.texture;
    }
    if (picture.texture)
    {
        video_.destroy_texture(std::exchange(picture.texture, 0));
    }
    picture.path = path && !error ? *path : std::filesystem::path{};
    picture.modified = modified;
    if (picture.path.empty())
    {
        return 0;
    }
    try
    {
        const auto loaded = load_picture(picture.path);
        picture.texture = video_.create_texture(loaded);
        std::fprintf(stderr,
            "High-resolution graphics: %s, %d x %d.\n",
            platform::utf8(picture.path).c_str(),
            loaded.width,
            loaded.height);
    }
    catch (const std::exception& problem)
    {
        // The original stays; the file is tried again once it changes.
        std::fprintf(stderr,
            "High-resolution graphics: cannot use %s: %s\n",
            platform::utf8(picture.path).c_str(),
            problem.what());
    }
    return picture.texture;
}

void HdGraphics::game_picture(const char* file,
    std::uint16_t* pixels,
    int stride,
    int rows,
    int width,
    int height,
    bool rgb555)
{
    const auto replacement = texture(file);
    width = std::min(width, stride);
    height = std::min(height, rows);
    if (!replacement || width <= 0 || height <= 0)
    {
        return;
    }
    Drawn drawn{replacement, width, height, {}, {}};
    if (shown_)
    {
        drawn.original.reserve(static_cast<std::size_t>(width) * height);
        drawn.marked.reserve(static_cast<std::size_t>(width) * height);
        for (int y = 0; y < height; ++y)
        {
            std::uint16_t* row = pixels + static_cast<std::ptrdiff_t>(y) * stride * 2;
            for (int x = 0; x < width; ++x)
            {
                std::uint16_t& colour = row[x * 2];
                drawn.original.push_back(pixel_of(colour, rgb555));
                colour = static_cast<std::uint16_t>(colour ^ hd_mark(x, y));
                drawn.marked.push_back(pixel_of(colour, rgb555));
            }
        }
    }
    drawn_.push_back(std::move(drawn));
}

void HdGraphics::preview_picture(const std::string& file, const platform::Frame& frame)
{
    if (const auto replacement = texture(file))
    {
        const auto pixels = shown_ ? frame.pixels : std::vector<std::uint32_t>{};
        drawn_.push_back({replacement, frame.width, frame.height, pixels, pixels});
    }
}

void HdGraphics::draw(const platform::Frame& frame, float top)
{
    const auto drawn = std::exchange(drawn_, {});
    switch_ = {};
    available_ = !drawn.empty();
    const auto view = video_.presentation_transform();
    if (drawn.empty() || !view.valid())
    {
        return;
    }
    // From game pixels to window units, by way of the exact pixels the frame
    // itself is scaled into.
    const auto at = [&](double x, double y)
    {
        const auto point = view.to_window(x, y);
        return ImVec2{static_cast<float>(point.x), static_cast<float>(point.y)};
    };
    const auto end = at(frame.width, frame.height);
    ImDrawList* list = ImGui::GetBackgroundDrawList();
    for (const auto& picture : drawn)
    {
        if (picture.original.empty() || picture.width > frame.width ||
            picture.height > frame.height)
        {
            continue;
        }
        const auto pieces = covered_cells(frame.pixels.data(),
            frame.width,
            picture.original.data(),
            picture.marked.data(),
            picture.width,
            picture.height);
        if (pieces.size() > most_pieces)
        {
            continue;
        }
        list->AddImage(picture.texture, at(0, 0), at(picture.width, picture.height));
        const float width = static_cast<float>(frame.width),
                    height = static_cast<float>(frame.height);
        for (const auto& piece : pieces)
        {
            const int right = piece.x + piece.width, bottom = piece.y + piece.height;
            list->AddImage(video_.frame_texture(),
                at(piece.x, piece.y),
                at(right, bottom),
                {static_cast<float>(piece.x) / width, static_cast<float>(piece.y) / height},
                {static_cast<float>(right) / width, static_cast<float>(bottom) / height});
        }
    }
    const auto start = at(0, 0);
    // Below the main menu's version number, in the picture's top right corner.
    draw_switch(ImGui::GetForegroundDrawList(),
        start.x,
        std::max(start.y + top, at(0, frame.height / 40.0).y),
        end.x,
        std::clamp((end.y - start.y) / 960, 0.8f, 2.5f));
}

void HdGraphics::draw_switch(ImDrawList* list, float left, float top, float right, float scale)
{
    constexpr const char* labels[] = {"Original", "HD"};
    ImFont* font = ImGui::GetFont();
    const float size = std::round(17 * scale), pad = std::round(14 * scale),
                margin = std::round(16 * scale), inset = std::round(3 * scale);
    float widths[2];
    for (int n = 0; n < 2; ++n)
    {
        widths[n] = std::ceil(font->CalcTextSizeA(size, FLT_MAX, 0, labels[n]).x) + 2 * pad;
    }
    const float height = std::round(size * 1.9f);
    switch_ = {right - margin - widths[0] - widths[1] - 2 * inset,
        top + margin,
        widths[0] + widths[1] + 2 * inset,
        height};
    if (switch_.x < left)
    {
        switch_ = {}; // no room: F9 still works
        return;
    }
    const SDL_FPoint pointer{pointer_x_, pointer_y_};
    const bool hovered = SDL_PointInRectFloat(&pointer, &switch_);
    const ImVec2 begin{switch_.x, switch_.y}, end{switch_.x + switch_.w, switch_.y + switch_.h};
    list->AddRectFilled(begin, end, IM_COL32(10, 24, 44, hovered ? 215 : 165), height / 2);
    list->AddRect(begin, end, IM_COL32(255, 255, 255, hovered ? 120 : 60), height / 2);
    float x = begin.x + inset;
    for (int n = 0; n < 2; ++n)
    {
        const bool selected = shown_ == (n == 1);
        if (selected)
        {
            list->AddRectFilled({x, begin.y + inset},
                {x + widths[n], end.y - inset},
                IM_COL32(255, 255, 255, 235),
                height / 2 - inset);
        }
        list->AddText(font,
            size,
            {x + pad, begin.y + std::round((height - size) / 2)},
            selected ? IM_COL32(12, 34, 62, 255) : IM_COL32(255, 255, 255, 220),
            labels[n]);
        x += widths[n];
    }
}

bool SDLCALL HdGraphics::filter_event(void* context, SDL_Event* event)
{
    auto& self = *static_cast<HdGraphics*>(context);
    return self.accept(*event) &&
           (!self.previous_filter_ || self.previous_filter_(self.previous_context_, event));
}

// Whether the event goes on to the game.
bool HdGraphics::accept(const SDL_Event& event)
{
    const auto window = SDL_GetWindowID(video_.window());
    switch (event.type)
    {
    case SDL_EVENT_MOUSE_MOTION:
        if (event.motion.windowID == window)
        {
            pointer_x_ = event.motion.x;
            pointer_y_ = event.motion.y;
        }
        return true;
    case SDL_EVENT_MOUSE_BUTTON_DOWN:
    {
        const SDL_FPoint point{event.button.x, event.button.y};
        if (event.button.windowID != window || event.button.button != SDL_BUTTON_LEFT ||
            !SDL_PointInRectFloat(&point, &switch_))
        {
            return true;
        }
        pressed_ = true;
        shown_ = !shown_;
        return false;
    }
    case SDL_EVENT_MOUSE_BUTTON_UP:
        return event.button.button != SDL_BUTTON_LEFT || !std::exchange(pressed_, false);
    case SDL_EVENT_KEY_DOWN:
        if (event.key.windowID != window || event.key.scancode != switch_key || !available_)
        {
            return true;
        }
        shown_ = event.key.repeat ? shown_ : !shown_;
        return false;
    default:
        return true;
    }
}
} // namespace beachlife::runtime
