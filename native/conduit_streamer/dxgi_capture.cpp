#include "dxgi_capture.h"
#include <stdio.h>

DxgiCapture::DxgiCapture()
    : m_output_index(0)
    , m_width(0)
    , m_height(0)
    , m_last_cursor_x(0)
    , m_last_cursor_y(0)
    , m_cursor_visible(false)
{
}

DxgiCapture::~DxgiCapture() {
    Cleanup();
}

void DxgiCapture::Cleanup() {
    m_cursor_policy.Reset();
    m_duplication.Reset();
    m_output1.Reset();
    m_shared_texture.Reset();
    m_acquired_texture.Reset();
    m_context.Reset();
    m_device.Reset();
}

int DxgiCapture::Initialize(int output_index) {
    Cleanup();
    m_output_index = output_index;

    ComPtr<IDXGIFactory1> dxgiFactory;
    HRESULT hr = CreateDXGIFactory1(__uuidof(IDXGIFactory1), &dxgiFactory);
    if (FAILED(hr)) return -101;

    // Search across adapters for the requested output index
    ComPtr<IDXGIAdapter1> adapter;
    ComPtr<IDXGIAdapter1> targetAdapter;
    ComPtr<IDXGIOutput> targetOutput;
    UINT currentOutputCount = 0;

    for (UINT adapterIdx = 0; dxgiFactory->EnumAdapters1(adapterIdx, &adapter) != DXGI_ERROR_NOT_FOUND; ++adapterIdx) {
        DXGI_ADAPTER_DESC1 adapterDesc;
        adapter->GetDesc1(&adapterDesc);

        ComPtr<IDXGIOutput> output;
        for (UINT outIdx = 0; adapter->EnumOutputs(outIdx, &output) != DXGI_ERROR_NOT_FOUND; ++outIdx) {
            if (static_cast<int>(currentOutputCount) == output_index) {
                targetAdapter = adapter;
                targetOutput = output;
                break;
            }
            currentOutputCount++;
        }
        if (targetOutput) break;
    }

    if (!targetAdapter) return -102;
    if (!targetOutput) return -103;

    // Create D3D11Device specifically on targetAdapter
    D3D_FEATURE_LEVEL featureLevels[] = { D3D_FEATURE_LEVEL_11_1, D3D_FEATURE_LEVEL_11_0 };
    D3D_FEATURE_LEVEL featureLevel;
    hr = D3D11CreateDevice(
        targetAdapter.Get(),
        D3D_DRIVER_TYPE_UNKNOWN, // Required when passing explicit adapter
        nullptr,
        D3D11_CREATE_DEVICE_BGRA_SUPPORT,
        featureLevels,
        2,
        D3D11_SDK_VERSION,
        &m_device,
        &featureLevel,
        &m_context
    );
    if (FAILED(hr)) {
        hr = D3D11CreateDevice(
            targetAdapter.Get(),
            D3D_DRIVER_TYPE_UNKNOWN,
            nullptr,
            D3D11_CREATE_DEVICE_BGRA_SUPPORT,
            nullptr,
            0,
            D3D11_SDK_VERSION,
            &m_device,
            &featureLevel,
            &m_context
        );
        if (FAILED(hr)) return -104;
    }

    hr = targetOutput.As(&m_output1);
    if (FAILED(hr)) return -105;

    DXGI_OUTPUT_DESC desc;
    targetOutput->GetDesc(&desc);
    m_origin = {desc.DesktopCoordinates.left, desc.DesktopCoordinates.top};
    m_width = desc.DesktopCoordinates.right - desc.DesktopCoordinates.left;
    m_height = desc.DesktopCoordinates.bottom - desc.DesktopCoordinates.top;

    HRESULT dup_hr = SetupDuplication();
    if (FAILED(dup_hr)) return (int)dup_hr;
    return 0;
}

HRESULT DxgiCapture::SetupDuplication() {
    m_cursor_policy.Reset();
    m_cursor_visible = false;
    m_have_pixels = false;
    m_duplication.Reset();
    if (!m_output1 || !m_device) return E_POINTER;

    // Attach calling thread to interactive input desktop
    HDESK hDesk = OpenInputDesktop(0, FALSE, GENERIC_ALL);
    if (!hDesk) {
        hDesk = OpenInputDesktop(0, FALSE, DESKTOP_READOBJECTS | DESKTOP_WRITEOBJECTS | DESKTOP_SWITCHDESKTOP);
    }
    if (hDesk) {
        SetThreadDesktop(hDesk);
        CloseDesktop(hDesk);
    }

    HRESULT hr = m_output1->DuplicateOutput(m_device.Get(), &m_duplication);
    if (FAILED(hr)) {
        return hr;
    }

    // Create shared texture to hold the persistent desktop image
    D3D11_TEXTURE2D_DESC texDesc = {};
    texDesc.Width = m_width;
    texDesc.Height = m_height;
    texDesc.MipLevels = 1;
    texDesc.ArraySize = 1;
    texDesc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
    texDesc.SampleDesc.Count = 1;
    texDesc.Usage = D3D11_USAGE_DEFAULT;
    if (m_draw_cursor) texDesc.MiscFlags = D3D11_RESOURCE_MISC_GDI_COMPATIBLE;
    texDesc.BindFlags = D3D11_BIND_RENDER_TARGET | D3D11_BIND_SHADER_RESOURCE;

    hr = m_device->CreateTexture2D(&texDesc, nullptr, &m_shared_texture);
    return hr;
}

// Desktop Duplication may already include a software cursor in the pixels.
// Composite only a separate hardware pointer, on the copied frame, never on
// the actual Client desktop. Keep the fast local-pointer path GPU-only.
void DxgiCapture::DrawCursor() {
    CURSORINFO cursor = {sizeof(CURSORINFO)};
    if (!GetCursorInfo(&cursor) || !(cursor.flags & CURSOR_SHOWING)) return;
    ICONINFO icon = {};
    if (!GetIconInfo(cursor.hCursor, &icon)) return;
    ComPtr<IDXGISurface1> surface;
    HDC dc = nullptr;
    if (SUCCEEDED(m_shared_texture.As(&surface)) && SUCCEEDED(surface->GetDC(FALSE, &dc))) {
        DrawIconEx(dc, cursor.ptScreenPos.x - m_origin.x - static_cast<int>(icon.xHotspot),
                   cursor.ptScreenPos.y - m_origin.y - static_cast<int>(icon.yHotspot),
                   cursor.hCursor, 0, 0, 0, nullptr, DI_NORMAL);
        surface->ReleaseDC(nullptr);
    }
    if (icon.hbmMask) DeleteObject(icon.hbmMask);
    if (icon.hbmColor) DeleteObject(icon.hbmColor);
}

bool DxgiCapture::AcquireFrame(CapturedFrame* out_frame, uint32_t timeout_ms) {
    if (!out_frame) return false;
    out_frame->texture.Reset();
    out_frame->has_new_frame = false;
    out_frame->desktop_changed = false;
    out_frame->width = m_width;
    out_frame->height = m_height;
    out_frame->cursor_x = m_last_cursor_x;
    out_frame->cursor_y = m_last_cursor_y;
    out_frame->cursor_visible = m_cursor_visible;
    out_frame->cursor_in_frame = m_draw_cursor ? 1 : m_cursor_policy.Value();

    if (!m_duplication) {
        if (!SetupDuplication()) return false;
    }

    DXGI_OUTDUPL_FRAME_INFO frameInfo = {};
    ComPtr<IDXGIResource> desktopResource;

    HRESULT hr = m_duplication->AcquireNextFrame(timeout_ms, &frameInfo, &desktopResource);
    if (hr == DXGI_ERROR_WAIT_TIMEOUT) {
        // No new frame within timeout, but existing shared texture is still valid
        if (m_have_pixels && m_shared_texture) {
            out_frame->texture = m_shared_texture;
            return true;
        }
        return false;
    }

    if (hr == DXGI_ERROR_ACCESS_LOST) {
        SetupDuplication();
        return false;
    }

    if (FAILED(hr)) {
        return false;
    }

    // Cursor position update
    const bool policy_changed = m_cursor_policy.Update(
        frameInfo.LastMouseUpdateTime.QuadPart != 0, frameInfo.PointerPosition.Visible != FALSE);
    if (frameInfo.PointerPosition.Visible) {
        m_last_cursor_x = frameInfo.PointerPosition.Position.x;
        m_last_cursor_y = frameInfo.PointerPosition.Position.y;
        m_cursor_visible = true;
    } else if (frameInfo.LastMouseUpdateTime.QuadPart != 0) {
        m_cursor_visible = false;
    }
    out_frame->cursor_x = m_last_cursor_x;
    out_frame->cursor_y = m_last_cursor_y;
    out_frame->cursor_visible = m_cursor_visible;
    out_frame->cursor_in_frame = m_draw_cursor ? 1 : m_cursor_policy.Value();

    bool copied = false;
    if (desktopResource) {
        ComPtr<ID3D11Texture2D> acquiredTex;
        hr = desktopResource.As(&acquiredTex);
        if (SUCCEEDED(hr) && acquiredTex && m_shared_texture) {
            m_context->CopyResource(m_shared_texture.Get(), acquiredTex.Get());
            out_frame->texture = m_shared_texture;
            out_frame->has_new_frame = true;
            m_have_pixels = true;
            if (m_draw_cursor && m_cursor_visible) DrawCursor();
            out_frame->desktop_changed = frameInfo.LastPresentTime.QuadPart != 0 || policy_changed ||
                                         (m_draw_cursor && frameInfo.LastMouseUpdateTime.QuadPart != 0);
            copied = true;
        }
        acquiredTex.Reset();
        desktopResource.Reset();
    }

    m_duplication->ReleaseFrame();

    if (!copied && m_have_pixels && m_shared_texture) {
        out_frame->texture = m_shared_texture;
    }

    return (out_frame->texture != nullptr);
}
