//! Minimal text stamping for depth sheets: 8x8 bitmap font, integer scale.
use font8x8::{UnicodeFonts, BASIC_FONTS};

pub fn draw_text(buf: &mut [u8], w: usize, h: usize, x0: usize, y0: usize, scale: usize, s: &str) {
    let mut x = x0;
    for ch in s.chars() {
        let glyph = BASIC_FONTS.get(ch).or_else(|| BASIC_FONTS.get('?'));
        if let Some(g) = glyph {
            for (row, bits) in g.iter().enumerate() {
                for col in 0..8 {
                    if bits & (1 << col) != 0 {
                        for dy in 0..scale {
                            for dx in 0..scale {
                                let px = x + col * scale + dx;
                                let py = y0 + row * scale + dy;
                                if px < w && py < h {
                                    buf[py * w + px] = 255;
                                }
                            }
                        }
                    }
                }
            }
        }
        x += 8 * scale;
    }
}

pub fn text_width(s: &str, scale: usize) -> usize { s.chars().count() * 8 * scale }
