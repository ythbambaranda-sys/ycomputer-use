use crate::{Config, desktop::*};
use anyhow::{Context, Result, ensure};
use image::{DynamicImage, ImageFormat, RgbaImage};
use std::{io::Cursor, ptr::null_mut};
use windows::{Graphics::Imaging::*, Media::Ocr::OcrEngine, Storage::Streams::DataWriter};
use windows_sys::Win32::{Foundation::*, Graphics::Gdi::*, Storage::Xps::PrintWindow};

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct View {
    pub left: i32,
    pub top: i32,
    pub w: u32,
    pub h: u32,
    pub width: u32,
    pub height: u32,
    pub hwnd: usize,
}
impl View {
    pub fn point(self, x: i32, y: i32) -> Result<(i32, i32)> {
        ensure!(
            x >= 0 && y >= 0 && (x as u32) < self.width && (y as u32) < self.height,
            "Outside screenshot"
        );
        Ok((
            self.left + (x as i64 * self.w as i64 / self.width as i64) as i32,
            self.top + (y as i64 * self.h as i64 / self.height as i64) as i32,
        ))
    }
    pub fn region(self, x: i32, y: i32, w: i32, h: i32) -> Result<(u32, u32, u32, u32)> {
        let (a, b) = self.point(x, y)?;
        ensure!(w > 0 && h > 0, "Invalid region");
        self.point(x.saturating_add(w - 1), y.saturating_add(h - 1))?;
        let c = self.left + ((x + w) as i64 * self.w as i64 / self.width as i64) as i32 - 1;
        let d = self.top + ((y + h) as i64 * self.h as i64 / self.height as i64) as i32 - 1;
        Ok((
            (a - self.left) as _,
            (b - self.top) as _,
            (c - a + 1) as _,
            (d - b + 1) as _,
        ))
    }
}
fn monitor(n: usize) -> Result<RECT> {
    unsafe extern "system" fn add(m: HMONITOR, _: HDC, _: *mut RECT, data: isize) -> i32 {
        unsafe {
            let mut info = MONITORINFO {
                cbSize: size_of::<MONITORINFO>() as _,
                ..Default::default()
            };
            if GetMonitorInfoW(m, &mut info) != 0 {
                let v = &mut *(data as *mut Vec<RECT>);
                if info.dwFlags == 1 {
                    v.insert(0, info.rcMonitor)
                } else {
                    v.push(info.rcMonitor)
                }
            }
        }
        1
    }
    let mut v: Vec<RECT> = vec![];
    unsafe {
        EnumDisplayMonitors(null_mut(), null_mut(), Some(add), &mut v as *mut _ as isize);
    }
    v.get(n.saturating_sub(1))
        .copied()
        .context("Unknown monitor")
}
/// Resolve the same bounds and scaling for screenshots and pointer validation.
/// A pointer action needs this geometry, but no pixels from the screen.
pub fn view_geometry(d: &Desktop, number: usize, window: Option<&Window>) -> Result<View> {
    let rect = match window {
        Some(win) => {
            ensure!(d.owns(win.h), "Window left desktop");
            win.rect
        }
        None => monitor(number)?,
    };
    let (w, h) = (rect.right - rect.left, rect.bottom - rect.top);
    ensure!(
        w > 0 && h > 0 && w as i64 * h as i64 <= 50_000_000,
        "Invalid screen dimensions"
    );
    let (width, height) = (w as u32, h as u32);
    let scale = (d.cfg.max_width as f64 / width as f64)
        .min(d.cfg.max_height as f64 / height as f64)
        .min(1.);
    Ok(View {
        left: rect.left,
        top: rect.top,
        w: width,
        h: height,
        width: ((width as f64 * scale).round() as u32).max(1),
        height: ((height as f64 * scale).round() as u32).max(1),
        hwnd: window.map_or(0, |win| win.h as usize),
    })
}

pub fn capture(
    d: &Desktop,
    number: usize,
    window: Option<&Window>,
) -> Result<(View, DynamicImage)> {
    let away = d.away();
    ensure!(
        !d.pause.get() && !d.cancel.load(std::sync::atomic::Ordering::Acquire),
        "Paused or cancelled"
    );
    if !away {
        d.check(false)?;
    }
    let view = view_geometry(d, number, window)?;
    let (width, height) = (view.w, view.h);
    let (w, h) = (width as i32, height as i32);
    // Off-screen desktops have no display surface. Compose only verified agent windows.
    if away && window.is_none() {
        let mut canvas = DynamicImage::new_rgba8(width, height);
        for win in d.windows().iter().rev() {
            if unsafe { windows_sys::Win32::UI::WindowsAndMessaging::IsIconic(win.h) } != 0 {
                continue;
            }
            if let Ok((_, img)) = capture(d, number, Some(win)) {
                image::imageops::overlay(
                    &mut canvas,
                    &img,
                    (win.rect.left - view.left) as i64,
                    (win.rect.top - view.top) as i64,
                );
            }
        }
        ensure!(d.away() && !d.pause.get(), "Desktop changed");
        return Ok((view, canvas));
    }
    let mut pixels = vec![0u8; (w * h * 4) as usize];
    unsafe {
        let src = GetDC(null_mut());
        ensure!(!src.is_null(), "No display DC");
        let dc = CreateCompatibleDC(src);
        let bmp = CreateCompatibleBitmap(src, w, h);
        let old = SelectObject(dc, bmp);
        PatBlt(dc, 0, 0, w, h, BLACKNESS);
        let ok = if let Some(win) = window {
            PrintWindow(win.h, dc, 2)
        } else {
            BitBlt(dc, 0, 0, w, h, src, view.left, view.top, SRCCOPY)
        };
        if window.is_none() && shared("VirtualDesktopTaskbarFilter") {
            for hwnd in all() {
                if matches!(
                    class(hwnd).as_str(),
                    "Shell_TrayWnd" | "Shell_SecondaryTrayWnd"
                ) {
                    let mut r = RECT::default();
                    if windows_sys::Win32::UI::WindowsAndMessaging::GetWindowRect(hwnd, &mut r) != 0
                    {
                        PatBlt(
                            dc,
                            r.left - view.left,
                            r.top - view.top,
                            r.right - r.left,
                            r.bottom - r.top,
                            BLACKNESS,
                        );
                    }
                }
            }
        }
        SelectObject(dc, old);
        let mut info = BITMAPINFO {
            bmiHeader: BITMAPINFOHEADER {
                biSize: size_of::<BITMAPINFOHEADER>() as _,
                biWidth: w,
                biHeight: -h,
                biPlanes: 1,
                biBitCount: 32,
                ..Default::default()
            },
            ..Default::default()
        };
        let rows = GetDIBits(
            dc,
            bmp,
            0,
            h as _,
            pixels.as_mut_ptr().cast(),
            &mut info,
            DIB_RGB_COLORS,
        );
        DeleteObject(bmp);
        DeleteDC(dc);
        ReleaseDC(null_mut(), src);
        ensure!(ok != 0 && rows == h, "Screen capture failed");
    }
    if away {
        ensure!(d.away() && !d.pause.get(), "Desktop changed")
    } else {
        d.check(false)?;
    }
    if let Some(win) = window {
        ensure!(d.owns(win.h), "Window moved desktops")
    }
    for p in pixels.as_chunks_mut::<4>().0 {
        p.swap(0, 2);
        p[3] = 255
    }
    let (w, h) = (width, height);
    Ok((
        view,
        DynamicImage::ImageRgba8(RgbaImage::from_raw(w, h, pixels).unwrap()),
    ))
}
pub fn encode(img: &DynamicImage, jpeg: bool) -> Result<Vec<u8>> {
    let mut data = Cursor::new(vec![]);
    if jpeg {
        img.to_rgb8().write_to(&mut data, ImageFormat::Jpeg)?
    } else {
        img.write_to(&mut data, ImageFormat::Png)?
    }
    Ok(data.into_inner())
}
pub fn picture(img: &DynamicImage, cfg: &Config) -> Result<serde_json::Value> {
    use base64::{Engine, engine::general_purpose::STANDARD};
    let bytes = encode(img, cfg.image_format == "jpeg")?;
    Ok(
        serde_json::json!({"type":"image","mimeType":format!("image/{}",cfg.image_format),"data":STANDARD.encode(bytes)}),
    )
}
pub fn ocr(img: &DynamicImage) -> Result<Vec<(String, i32, i32)>> {
    let writer = DataWriter::new()?;
    let mut bytes = img.to_rgba8().into_raw();
    for p in bytes.as_chunks_mut::<4>().0 {
        p.swap(0, 2)
    }
    writer.WriteBytes(&bytes)?;
    let bitmap = SoftwareBitmap::CreateCopyFromBuffer(
        &writer.DetachBuffer()?,
        BitmapPixelFormat::Bgra8,
        img.width() as _,
        img.height() as _,
    )?;
    let result = OcrEngine::TryCreateFromUserProfileLanguages()?
        .RecognizeAsync(&bitmap)?
        .join()?;
    let mut out = vec![];
    for line in result.Lines()? {
        let words = line.Words()?;
        let n = words.Size()?;
        if n == 0 {
            continue;
        }
        let first = words.GetAt(0)?.BoundingRect()?;
        let last = words.GetAt(n - 1)?.BoundingRect()?;
        out.push((
            line.Text()?.to_string(),
            ((first.X + last.X + last.Width) / 2.) as _,
            (first.Y + first.Height / 2.) as _,
        ));
    }
    Ok(out)
}

pub fn mark(img: &mut DynamicImage, x: u32, y: u32, id: usize) {
    use image::{GenericImage, Rgba};
    let digits = [
        0x7b6f, 0x2492, 0x73e7, 0x73cf, 0x5bc9, 0x79cf, 0x79ef, 0x7249, 0x7bef, 0x7bcf,
    ];
    let s = id.to_string();
    for (i, c) in s.bytes().enumerate() {
        for row in 0..14 {
            for col in 0..8 {
                let a = x + i as u32 * 8 + col;
                let b = y + row;
                if a < img.width() && b < img.height() {
                    let lit = (2..12).contains(&row)
                        && col < 6
                        && digits[(c - 48) as usize] & (1 << (14 - ((row - 2) / 2 * 3 + col / 2)))
                            != 0;
                    img.put_pixel(
                        a,
                        b,
                        if lit {
                            Rgba([255, 255, 255, 255])
                        } else {
                            Rgba([170, 24, 60, 255])
                        },
                    );
                }
            }
        }
    }
}
