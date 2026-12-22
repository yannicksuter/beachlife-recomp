#pragma once

#include "platform/video.h"
#include "runtime/hd_pictures.h"

#include <cstdint>
#include <filesystem>
#include <map>
#include <string>
#include <vector>

struct ImDrawList;

namespace beachlife::runtime
{
// High-resolution versions of the game's pictures (display.hd_graphics), shown
// over the frame the game composes at its own resolution. The game keeps
// drawing its originals; whatever it draws on top of a picture stays in front.
// A switch in the top right corner (or F9) compares both while the current
// screen has a high-resolution version. Without one, nothing is added.
//
// Belongs to the thread that runs the game and SDL's events.
class HdGraphics
{
  public:
    HdGraphics(platform::Video& video, std::filesystem::path folder);
    ~HdGraphics();
    HdGraphics(const HdGraphics&) = delete;
    HdGraphics& operator=(const HdGraphics&) = delete;

    // The game drew original `file` at the top left of its back buffer, which
    // holds two 16-bit words per pixel, the colour first; `stride` and the sizes
    // count pixels. While the high-resolution version is shown, this flips
    // hd_mark's bits.
    void game_picture(const char* file,
        std::uint16_t* pixels,
        int stride,
        int rows,
        int width,
        int height,
        bool rgb555);
    // The same for a frame that is nothing but the picture (the image preview).
    void preview_picture(const std::string& file, const platform::Frame& frame);

    // Whether the frame being composed has a picture with a new version.
    bool active() const
    {
        return !drawn_.empty();
    }
    // Inside the ImGui frame drawn over `frame`: the new pictures and the
    // switch, `top` window units below the picture's upper edge. Ends the frame.
    void draw(const platform::Frame& frame, float top);

  private:
    struct Picture
    {
        std::filesystem::path path;
        std::filesystem::file_time_type modified{};
        platform::Video::Texture texture = 0;
        std::uint64_t checked = 0; // when the file was last looked at, in ms
    };
    struct Drawn
    {
        platform::Video::Texture texture;
        int width, height;
        // The picture as the game has it and with hd_mark's changes; empty while
        // the original is shown.
        std::vector<std::uint32_t> original, marked;
    };
    platform::Video::Texture texture(const std::string& file);
    void draw_switch(ImDrawList* list, float left, float top, float right, float scale);
    static bool SDLCALL filter_event(void* context, SDL_Event* event);
    bool accept(const SDL_Event& event);

    platform::Video& video_;
    HdFolder folder_;
    std::uint64_t scanned_ = 0;
    std::map<std::string, Picture> pictures_;
    std::vector<Drawn> drawn_;
    bool shown_ = true;
    // The switch as last drawn, in window units; empty while there is none.
    SDL_FRect switch_{};
    bool available_ = false; // the last frame had a picture to compare
    float pointer_x_ = -1, pointer_y_ = -1;
    bool pressed_ = false; // a press on the switch hides its release too
    SDL_EventFilter previous_filter_ = nullptr;
    void* previous_context_ = nullptr;
};
} // namespace beachlife::runtime
