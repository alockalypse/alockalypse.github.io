//! The glass look shared by the bar and the island: dark and see-through, with light
//! catching the top edge. Windows blurs what is behind the bar. The island is only
//! tinted, because Windows would blur its whole window and not just the pill.

use eframe::egui::{
    self, Color32, CornerRadius, Mesh, Painter, Rangef, Rect, Shape, Stroke, StrokeKind, pos2,
};

/// Matches the corners that Windows 11 gives the window.
pub const CORNER: f32 = 8.0;

pub fn style(context: &egui::Context) {
    context.set_theme(egui::Theme::Dark);
    context.all_styles_mut(|style| {
        style.visuals.override_text_color = Some(crate::BRIGHT);
        style.spacing.button_padding = egui::vec2(10.0, 5.0);
        style.spacing.item_spacing = egui::vec2(10.0, 6.0);
        for widget in [
            &mut style.visuals.widgets.inactive,
            &mut style.visuals.widgets.hovered,
            &mut style.visuals.widgets.active,
        ] {
            widget.corner_radius = CornerRadius::same(7);
            widget.bg_stroke = Stroke::new(1.0, Color32::from_white_alpha(30));
        }
        style.visuals.widgets.inactive.weak_bg_fill = Color32::from_white_alpha(18);
        style.visuals.widgets.inactive.bg_fill = Color32::from_white_alpha(18);
        style.visuals.widgets.hovered.weak_bg_fill = Color32::from_white_alpha(36);
        style.visuals.widgets.hovered.bg_fill = Color32::from_white_alpha(36);
    });
}

pub fn panel(painter: &Painter, area: Rect, corner: f32, blurred: bool) {
    let round = CornerRadius::same(corner as u8);
    // Dark enough to read over a white window, even without the blur.
    let tint = if blurred { 170 } else { 212 };
    painter.rect_filled(area, round, Color32::from_rgba_unmultiplied(16, 22, 32, tint));

    // Light on the top edge, with a sheen below it. Both fade out before the round corners.
    let across = area.x_range().shrink(corner * 0.5);
    let down = area.height().min(54.0) * 0.5;
    sheen(painter, across, area.top() + 1.0, down, 16);
    sheen(painter, across, area.top(), 1.5, 90);
    painter.rect_stroke(
        area,
        round,
        Stroke::new(1.0, Color32::from_white_alpha(46)),
        StrokeKind::Inside,
    );
}

/// A light patch that fades towards the bottom and both ends.
fn sheen(painter: &Painter, across: Rangef, top: f32, height: f32, strength: u8) {
    let inset = (across.span() * 0.2).min(40.0);
    let columns = [
        (across.min, 0),
        (across.min + inset, strength),
        (across.max - inset, strength),
        (across.max, 0),
    ];
    let mut mesh = Mesh::default();
    for (x, light) in columns {
        mesh.colored_vertex(pos2(x, top), Color32::from_white_alpha(light));
        mesh.colored_vertex(pos2(x, top + height), Color32::TRANSPARENT);
    }
    for left in [0, 2, 4] {
        mesh.add_triangle(left, left + 1, left + 2);
        mesh.add_triangle(left + 1, left + 2, left + 3);
    }
    painter.add(Shape::mesh(mesh));
}

/// A faint line across the window, this far down.
pub fn divider(painter: &Painter, window: Rect, down: f32) {
    let across = window.x_range().shrink(14.0);
    painter.hline(
        across,
        window.top() + down,
        Stroke::new(1.0, Color32::from_white_alpha(26)),
    );
}

/// Ask Windows 11 to blur what is behind the window. False if it can't.
#[cfg(windows)]
pub fn blur(creation: &eframe::CreationContext<'_>) -> bool {
    use raw_window_handle::{HasWindowHandle, RawWindowHandle};
    use windows_sys::Win32::Graphics::Dwm::{
        DWMSBT_TRANSIENTWINDOW, DWMWA_SYSTEMBACKDROP_TYPE, DWMWA_USE_IMMERSIVE_DARK_MODE,
        DWMWA_WINDOW_CORNER_PREFERENCE, DWMWCP_ROUND, DwmSetWindowAttribute,
    };

    let Ok(handle) = creation.window_handle() else {
        return false;
    };
    let RawWindowHandle::Win32(handle) = handle.as_raw() else {
        return false;
    };
    let set = |setting: i32, value: i32| {
        // SAFETY: a plain Win32 call on our own window, with a setting that is 4 bytes long.
        unsafe {
            DwmSetWindowAttribute(
                handle.hwnd.get() as _,
                setting as u32,
                (&raw const value).cast(),
                4,
            ) == 0
        }
    };
    set(DWMWA_USE_IMMERSIVE_DARK_MODE, 1);
    set(DWMWA_WINDOW_CORNER_PREFERENCE, DWMWCP_ROUND);
    set(DWMWA_SYSTEMBACKDROP_TYPE, DWMSBT_TRANSIENTWINDOW)
}

#[cfg(not(windows))]
pub fn blur(_creation: &eframe::CreationContext<'_>) -> bool {
    false
}
