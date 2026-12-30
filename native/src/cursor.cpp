#include <any>    // IWYU pragma: keep
#include <chrono> // IWYU pragma: keep
#include <ranges> // IWYU pragma: keep
#define private public
#include <hyprland/src/pointer/cursor/CursorManager.hpp>
#include <hyprland/src/pointer/PointerManager.hpp>
#include <hyprland/src/render/OpenGL.hpp>
#include <hyprland/src/render/Renderer.hpp>
#include <hyprland/src/Compositor.hpp>
#undef private

#include <hyprcursor/hyprcursor.hpp>
#include <hyprland/src/config/ConfigValue.hpp>
#include <hyprland/src/protocols/core/Compositor.hpp>
#include <hyprland/src/state/MonitorState.hpp>
#include <hyprland/src/protocols/core/Seat.hpp>
#include <hyprland/src/debug/log/Logger.hpp>
#include <hyprland/src/helpers/math/Math.hpp>
#include <hyprutils/utils/ScopeGuard.hpp>
#include <algorithm>
#include <cmath>
#include <cstdlib>
#include <climits>
#include <gbm.h>
#include <numbers>

#include "cursor.hpp"
#include "render/renderer.hpp"
#include "config/ConfigManager.hpp"
#include "mode/utils.hpp"
#include "render/CursorPassElement.hpp"

static int monitorHzOr(int fallback) {
    if (!g_pHyprRenderer->m_mostHzMonitor)
        return fallback;
    const double hz = g_pHyprRenderer->m_mostHzMonitor->m_refreshRate;
    if (!std::isfinite(hz) || hz <= 0)
        return fallback;
    return std::clamp(static_cast<int>(std::lround(hz)), 1, kMaxShakeHz);
}

void tickRaw(SP<CEventLoopTimer> self, void* data) {
    if (g_pConfigHandler && g_pConfigHandler->isEnabled() && g_pDynamicCursors)
        g_pDynamicCursors->onTick(Pointer::mgr().get());

    self->updateTimeout(std::chrono::milliseconds(1000 / monitorHzOr(60)));
}

// pixman_box32 is int32_t. Huge or non-finite CBoxes make pixman_region32_union
// abort the compositor (glibc "corrupted size vs. prev_size").
static bool isPixmanSafeBox(const CBox& b) {
    if (!std::isfinite(b.x) || !std::isfinite(b.y) || !std::isfinite(b.w) || !std::isfinite(b.h))
        return false;
    if (b.w <= 0 || b.h <= 0 || b.w > 8192 || b.h > 8192)
        return false;
    constexpr double kLim = 100000.0;
    if (std::abs(b.x) > kLim || std::abs(b.y) > kLim)
        return false;
    if (b.x + b.w > kLim || b.y + b.h > kLim)
        return false;
    return true;
}

CDynamicCursors::CDynamicCursors() {
    this->tick = SP<CEventLoopTimer>(new CEventLoopTimer(std::chrono::microseconds(500), tickRaw, nullptr));
    g_pEventLoopManager->addTimer(this->tick);
}

CDynamicCursors::~CDynamicCursors() {
    // stop and deallocate timer
    g_pEventLoopManager->removeTimer(this->tick);
    this->tick.reset();

    // release software lock
    if (zoomSoftware) {
        Pointer::mgr()->unlockSoftwareAll();
        zoomSoftware = false;
    }
}

/*
Reimplements rendering of the software cursor.
Is also largely identical to hyprlands impl, but uses our custom rendering to rotate the cursor.
*/
void CDynamicCursors::renderSoftware(Pointer::CPointerManager* pointers, Render::CRenderContext& ctx, PHLMONITOR pMonitor, const Time::steady_tp& now, CRegion& damage,
                                     std::optional<Vector2D> overridePos, bool screencopy, bool forceRender) {
    if (!pointers->hasCursor())
        return;

    auto state = pointers->stateFor(pMonitor);
    auto zoom  = resultShown.scale;

    if (!state->hardwareFailed && state->softwareLocks == 0 && !screencopy) {
        if (pointers->m_currentCursorImage.surface)
            pointers->m_currentCursorImage.surface->resource()->frame(now);

        return;
    }

    // don't render cursor on screencopy if using sw cursors
    // otherwise we draw the cursor again for screencopy when using sw cursors
    // unless this is toplevel capture and we *actually* have to force render cursors
    if (screencopy && !forceRender && (state->hardwareFailed || state->softwareLocks != 0))
        return;

    auto box = state->box.copy();
    if (overridePos.has_value()) {
        box.x = overridePos->x;
        box.y = overridePos->y;

        box.translate(-pointers->m_currentCursorImage.hotspot);
    }

    auto texture = pointers->getCurrentCursorTexture();
    bool nearest = false;

    if (zoom > 1) {
        // this first has to undo the hotspot transform from getCursorBoxGlobal
        box.x += pointers->m_currentCursorImage.hotspot.x;
        box.y += pointers->m_currentCursorImage.hotspot.y;

        highres.tick();
        if (!highres.getTexture())
            highres.loadShape("");

        auto high = highres.getTexture();

        if (high) {
            texture  = high;
            auto buf = highres.getBuffer();

            // we calculate a more accurate hotspot location if we have bigger shapes
            // note: the box is in logical coordinates, so this must use the logical size
            const auto LOGICALSIZE = pointers->m_currentCursorImage.logicalSize();
            box.x -= (buf->m_hotspot.x / buf->size.x) * LOGICALSIZE.x * zoom;
            box.y -= (buf->m_hotspot.y / buf->size.y) * LOGICALSIZE.y * zoom;

            // only use nearest-neighbour if magnifying over size
            nearest = CONFIG(highresNearest) == 2 && pointers->m_currentCursorImage.size.x * zoom > buf->size.x;

        } else {
            box.x -= pointers->m_currentCursorImage.hotspot.x * zoom;
            box.y -= pointers->m_currentCursorImage.hotspot.y * zoom;

            nearest = CONFIG(highresNearest);
        }
    }

    if (!texture)
        return;

    box.w *= zoom;
    box.h *= zoom;

    if (box.intersection(CBox{{}, {pMonitor->m_size}}).empty())
        return;

    box.scale(pMonitor->m_scale);
    box.x = std::round(box.x);
    box.y = std::round(box.y);

    // we rotate the cursor by our calculated amount
    box.rot = resultShown.rotation;

    CCursorPassElement::SRenderData data;
    data.tex = texture;
    data.box = box;

    data.hotspot          = pointers->m_currentCursorImage.hotspot * state->monitor->m_scale * zoom;
    data.nearest          = nearest;
    data.stretchAngle     = resultShown.stretch.angle;
    data.stretchMagnitude = resultShown.stretch.magnitude;

    g_pHyprRenderer->addPassElement(ctx, makeUnique<CCursorPassElement>(std::move(data)));

    if (pointers->m_currentCursorImage.surface)
        pointers->m_currentCursorImage.surface->resource()->frame(now);
}

/*
This function implements damaging the screen such that the software cursor is drawn.
It is largely identical to hyprlands implementation, but expands the damage region, to accommodate various rotations.
*/
void CDynamicCursors::damageSoftware(Pointer::CPointerManager* pointers) {
    if (!pointers->hasCursor())
        return;

    // we damage a padding of the diagonal around the hotspot, to accommodate for all possible hotspots and rotations
    auto       zoom       = resultShown.scale;
    const auto imageScale = pointers->m_currentCursorImage.scale;
    if (!std::isfinite(zoom) || zoom <= 0)
        zoom = 1;
    else if (zoom > kMaxCursorZoom)
        zoom = kMaxCursorZoom;
    if (!std::isfinite(imageScale) || imageScale <= 0)
        return;

    Vector2D size = pointers->m_currentCursorImage.size / imageScale * zoom;
    if (!std::isfinite(size.x) || !std::isfinite(size.y) || size.x <= 0 || size.y <= 0)
        return;

    double diagonal = size.size();
    if (!std::isfinite(diagonal) || diagonal > 4096)
        return;
    Vector2D padding = {diagonal, diagonal};

    CBox b = CBox{pointers->m_pointerPos, size + (padding * 2)}.translate(-(pointers->m_currentCursorImage.hotspot * zoom + padding));
    b.noNegativeSize();
    if (!isPixmanSafeBox(b))
        return;

    static auto PNOHW = CConfigValue<Config::INTEGER>("cursor:no_hardware_cursors");

    for (auto& mw : pointers->m_monitorStates) {
        if (mw->monitor.expired())
            continue;

        if ((mw->softwareLocks > 0 || mw->hardwareFailed || *PNOHW) && b.overlaps({mw->monitor->m_position, mw->monitor->m_size})) {
            g_pHyprRenderer->damageBox(b, mw->monitor->shouldSkipScheduleFrameOnMouseEvent());
            break;
        }
    }
}

/*
This function reimplements the hardware cursor buffer drawing.
It is largely copied from hyprland, but adjusted to allow the cursor to be rotated.
*/
SP<Aquamarine::IBuffer> CDynamicCursors::renderHardware(Pointer::CPointerManager* pointers, SP<Pointer::CPointerManager::SMonitorPointerState> state,
                                                        SP<Render::ITexture> texture) {
    if (g_pHyprRenderer->context().active())
        return nullptr;

    auto output = state->monitor->m_output;

    auto maxSize = output->cursorPlaneSize();
    auto zoom    = resultShown.scale;
    if (!std::isfinite(zoom) || zoom <= 0)
        zoom = 1;
    else if (zoom > kMaxCursorZoom)
        zoom = kMaxCursorZoom;

    auto cursorSize     = pointers->m_currentCursorImage.size * zoom;
    if (!std::isfinite(cursorSize.x) || !std::isfinite(cursorSize.y) || cursorSize.x <= 0 || cursorSize.y <= 0)
        return nullptr;
    double cursorDiagonal = cursorSize.size();
    if (!std::isfinite(cursorDiagonal) || cursorDiagonal > 4096)
        return nullptr;
    auto cursorPadding  = Vector2D{cursorDiagonal, cursorDiagonal};
    auto targetSize     = cursorSize + cursorPadding * 2;

    if (maxSize == Vector2D{})
        return nullptr;

    if (maxSize != Vector2D{-1, -1}) {
        if (targetSize.x > maxSize.x || targetSize.y > maxSize.y) {
            LOG(Log::TRACE, "hardware cursor too big! {} > {}", pointers->m_currentCursorImage.size, maxSize);
            return nullptr;
        }
    } else {
        maxSize = targetSize;
        if (maxSize.x < 16 || maxSize.y < 16)
            maxSize = {16, 16}; // fix some annoying crashes in nest
    }

    if (!state->monitor->m_cursorSwapchain || maxSize != state->monitor->m_cursorSwapchain->currentOptions().size ||
        state->monitor->m_cursorSwapchain->currentOptions().length != 3) {

        if (!state->monitor->m_cursorSwapchain) {
            auto backend = state->monitor->m_output->getBackend();
            auto primary = backend->getPrimary();

            state->monitor->m_cursorSwapchain = Aquamarine::CSwapchain::create(state->monitor->m_output->getBackend()->preferredAllocator(), primary ? primary.lock() : backend);
        }

        auto options = state->monitor->m_cursorSwapchain->currentOptions();
        options.size = maxSize;
        // we still have to create a triple buffering swapchain, as we seem to be running into some sort of race condition
        // or something. I'll continue debugging this when I find some energy again, I've spent too much time here already.
        options.length   = 3;
        options.scanout  = true;
        options.cursor   = true;
        options.multigpu = state->monitor->m_output->getBackend()->preferredAllocator()->drmFD() != g_pCompositor->m_drm.fd;
        // We do not set the format. If it's unset (DRM_FORMAT_INVALID) then the swapchain will pick for us,
        // but if it's set, we don't wanna change it.

        if (!state->monitor->m_cursorSwapchain->reconfigure(options)) {
            LOG(Log::TRACE, "Failed to reconfigure cursor swapchain");
            return nullptr;
        }
    }

    // if we already rendered the cursor, revert the swapchain to avoid rendering the cursor over
    // the current front buffer
    // this flag will be reset in the preRender hook, so when we commit this buffer to KMS
    // see https://github.com/hyprwm/Hyprland/commit/4c3b03516209a49244a8f044143c1162752b8a7a
    // this is however still not enough, see above
    if (state->cursorRendered)
        state->monitor->m_cursorSwapchain->rollback();

    state->cursorRendered = true;

    auto buf = state->monitor->m_cursorSwapchain->next(nullptr);
    if (!buf) {
        LOG(Log::TRACE, "Failed to acquire a buffer from the cursor swapchain");
        return nullptr;
    }

    const Vector2D bufferSize = state->monitor->m_cursorSwapchain->currentOptions().size;
    if (!std::isfinite(bufferSize.x) || !std::isfinite(bufferSize.y) || bufferSize.x <= 0 || bufferSize.y <= 0)
        return nullptr;
    CRegion damage = CBox{{}, bufferSize};

    auto RBO = g_pHyprRenderer->getOrCreateRenderbuffer(buf, state->monitor->m_cursorSwapchain->currentOptions().format);

    // we just fail if we cannot create a render buffer, this will force hl to render software cursors, which we support
    if (!RBO)
        return nullptr;

    RBO->bind();
    auto FB = RBO->getFB();

    CRegion damageRegion = {0, 0, INT_MAX, INT_MAX};

    FB->setImageDescription(state->monitor->m_imageDescription);
    if (!g_pHyprRenderer->beginFullFakeRender(state->monitor.lock(), damageRegion, RBO->getFB()))
        return nullptr;

    auto& ctx         = g_pHyprRenderer->context();
    ctx.m_data.fbSize = FB->m_size;
    g_pHyprRenderer->setProjectionType(ctx, Render::RPT_FB);
    ctx.m_data.transformDamage = true;
    g_pHyprRenderer->startRenderPass(ctx);

    if (CONFIG(hwDebug))
        g_pHyprRenderer->draw(ctx, CClearPassElement::SClearData{CHyprColor{rand() / float(RAND_MAX), rand() / float(RAND_MAX), rand() / float(RAND_MAX), 1.F}});
    else
        g_pHyprRenderer->draw(ctx, CClearPassElement::SClearData{{0.F, 0.F, 0.F, 0.F}});

    CBox   xbox      = {cursorPadding, Vector2D{Pointer::mgr()->m_currentCursorImage.size / Pointer::mgr()->m_currentCursorImage.scale * state->monitor->m_scale * zoom}.round()};
    Mat3x3 transform = toTransform(xbox, resultShown.rotation, Pointer::mgr()->m_currentCursorImage.hotspot * state->monitor->m_scale * zoom, resultShown.stretch.angle,
                                   resultShown.stretch.magnitude);

    drawCursor(ctx, transform, texture, xbox, damageRegion, zoom > 1 && CONFIG(highresNearest));

    g_pHyprRenderer->endRender();

    return buf;
}

/*
Implements the hardware cursor setting.
It is also mostly the same as stock hyprland, but with the hotspot translated more into the middle.
*/
bool CDynamicCursors::setHardware(Pointer::CPointerManager* pointers, SP<Pointer::CPointerManager::SMonitorPointerState> state, SP<Aquamarine::IBuffer> buf) {
    if (!(state->monitor->m_output->getBackend()->capabilities() & Aquamarine::IBackendImplementation::eBackendCapabilities::AQ_BACKEND_CAPABILITY_POINTER))
        return false;

    if (!state->monitor->m_cursorSwapchain)
        return false;

    // we need to transform the hotspot manually as we need to indent it by the padding
    int      diagonal = pointers->m_currentCursorImage.size.size();
    Vector2D padding  = {diagonal, diagonal};

    const auto HOTSPOT = CBox{((pointers->m_currentCursorImage.hotspot * state->monitor->m_scale) + padding) * resultShown.scale, {0, 0}}
                             .transform(Math::wlTransformToHyprutils(Math::invertTransform(state->monitor->m_transform)),
                                        state->monitor->m_cursorSwapchain->currentOptions().size.x, state->monitor->m_cursorSwapchain->currentOptions().size.y)
                             .pos();

    LOG(Log::TRACE, "[pointer] hw transformed hotspot for {}: {}", state->monitor->m_name, HOTSPOT);

    if (!state->monitor->m_output->setCursor(buf, HOTSPOT))
        return false;

    state->cursorFrontBuffer = buf;

    if (!state->monitor->shouldSkipScheduleFrameOnMouseEvent())
        state->monitor->scheduleFrame(Aquamarine::IOutput::AQ_SCHEDULE_CURSOR_SHAPE);

    state->monitor->m_scanoutNeedsCursorUpdate = true;

    return true;
}

/*
Handles cursor move events.
*/
void CDynamicCursors::onCursorMoved(Pointer::CPointerManager* pointers) {
    if (!pointers->hasCursor())
        return;

    const auto CURSORBOX = pointers->getCursorBoxGlobal();
    bool       recalc    = false;

    for (auto& m : State::monitorState()->monitors()) {
        auto state = pointers->stateFor(m);

        state->box = pointers->getCursorBoxLogicalForMonitor(state->monitor.lock());

        auto CROSSES = !m->logicalBox().intersection(CURSORBOX).empty();

        if (!CROSSES && state->cursorFrontBuffer) {
            LOG(Log::TRACE, "onCursorMoved for output {}: cursor left the viewport, removing it from the backend", m->m_name);
            pointers->setHWCursorBuffer(state, nullptr);
            continue;
        } else if (CROSSES && !state->cursorFrontBuffer) {
            LOG(Log::TRACE, "onCursorMoved for output {}: cursor entered the output, but no front buffer, forcing recalc", m->m_name);
            recalc = true;
        }

        if (!state->entered)
            continue;

        Hyprutils::Utils::CScopeGuard x([m] { m->onCursorMovedOnMonitor(); });

        if (state->hardwareFailed)
            continue;

        const auto CURSORPOS = pointers->getCursorPosForMonitor(m);
        m->m_output->moveCursor(CURSORPOS);

        state->monitor->m_scanoutNeedsCursorUpdate = true;
    }

    if (recalc)
        pointers->updateCursorBackend();

    if (!isMove && CONFIG(ignoreWarps)) {
        if (CONFIG(shakeEnabled))
            shake.warp(lastPos, pointers->m_pointerPos);
    }

    calculate(MOVE);

    isMove  = false;
    lastPos = pointers->m_pointerPos;
}

void CDynamicCursors::setShape(const std::string& shape) {
    highres.loadShape(shape);
}

void CDynamicCursors::unsetShape() {
    setShape("clientside");
}

void CDynamicCursors::updateTheme() {
    highres.update();
}

/*
Handle cursor tick events.
*/
void CDynamicCursors::onTick(Pointer::CPointerManager* pointers) {
    highres.tick();
    calculate(TICK);
}

void CDynamicCursors::calculate(EModeUpdate type) {
    resultMode = SModeResult();

    if (CONFIG(shakeEnabled)) {
        if (type == TICK)
            resultShake = shake.update(Pointer::mgr()->m_pointerPos);
    } else
        resultShake = 1;

    auto result = resultMode;
    result.scale *= resultShake;
    if (!std::isfinite(result.scale) || result.scale < 1)
        result.scale = 1;
    else if (result.scale > kMaxCursorZoom)
        result.scale = kMaxCursorZoom;

    if (resultShown.hasDifference(&result, CONFIG(threshold) * (std::numbers::pi / 180.0), 0.01, 0.01)) {
        resultShown = result;
        resultShown.clamp(CONFIG(threshold) * (std::numbers::pi / 180.0), 0.01, 0.01); // clamp low values so it is rendered pixel-perfectly when no effect

        // lock software cursors if zooming
        if (resultShown.scale > 1) {
            if (!zoomSoftware) {
                Pointer::mgr()->lockSoftwareAll();
                zoomSoftware = true;
            }
        } else {
            if (zoomSoftware) {
                // damage so it is cleared properly
                Pointer::mgr()->damageIfSoftware();

                Pointer::mgr()->unlockSoftwareAll();
                zoomSoftware = false;
            }
        }

        // damage software and change hardware cursor shape
        Pointer::mgr()->damageIfSoftware();

        bool entered = false;

        for (auto& m : State::monitorState()->monitors()) {
            auto state = Pointer::mgr()->stateFor(m);

            if (state->entered)
                entered = true;
            if (state->hardwareFailed || !state->entered)
                continue;

            Pointer::mgr()->attemptHardwareCursor(state);
        }

        // there should always be one monitor entered
        // this fixes an issue where the cursor shape would not properly update after change
        if (!entered) {
            LOG(Log::INFO, "[omacursorshake] updating because none entered");
            Pointer::mgr()->recheckEnteredOutputs();
            Pointer::mgr()->updateCursorBackend();
        }
    }
}

void CDynamicCursors::setMove() {
    isMove = true;
}

void CDynamicCursors::dispatchMagnify(std::optional<int> duration, std::optional<float> size) {
    if (!CONFIG(shakeEnabled))
        return;

    shake.force(duration, size);
}
