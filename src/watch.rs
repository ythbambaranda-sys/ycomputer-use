use crate::{args::Args, capture::*, desktop::*, *};
use anyhow::{Result, ensure};
use image::{DynamicImage, imageops};
use std::{
    collections::VecDeque,
    sync::Mutex,
    time::{Duration, Instant},
};
use windows::Win32::{
    Media::Audio::{Endpoints::IAudioMeterInformation, *},
    System::Com::*,
};

struct Frame {
    time: f64,
    img: DynamicImage,
    motion: f64,
    peak: Option<f32>,
}
#[derive(Default)]
struct Stats {
    count: u64,
    total: f64,
    cuts: Vec<f64>,
    flashes: u64,
    fades: u64,
    beats: Vec<f64>,
    prev_peak: f32,
    prev_luma: f64,
    delta: f64,
    fade_start: Option<(f64, f64)>,
}
impl Stats {
    fn sample(&mut self, t: f64, motion: f64, luma: f64, peak: Option<f32>) {
        if self.count > 0 {
            let delta = luma - self.prev_luma;
            if delta.abs() > 0.25 && self.delta.abs() > 0.25 && self.delta * delta < 0. {
                self.flashes += 1;
            } else if motion > 0.20 && self.cuts.last().is_none_or(|c| t - c > 0.15) {
                self.cuts.push(t)
            }
            if delta.abs() > 0.005 && delta.abs() < 0.15 {
                if self.delta * delta <= 0. {
                    self.fade_start = Some((t, self.prev_luma))
                }
                if self
                    .fade_start
                    .is_some_and(|(start, y)| t - start > 0.15 && (luma - y).abs() > 0.24)
                {
                    self.fades += 1;
                    self.fade_start = None
                }
            } else {
                self.fade_start = None
            }
            self.delta = delta;
        }
        if let Some(p) = peak {
            if p > 0.08
                && p > self.prev_peak * 1.5
                && self.beats.last().is_none_or(|b| t - b > 0.24)
            {
                self.beats.push(t)
            }
            self.prev_peak = p;
        }
        self.prev_luma = luma;
        self.total += motion;
        self.count += 1;
    }
    fn report(&self, from: f64, to: f64) -> String {
        let cuts = self
            .cuts
            .iter()
            .filter(|&&t| t > from && t <= to)
            .map(|t| format!("{t:.2}"))
            .collect::<Vec<_>>();
        let mut intervals = self
            .beats
            .windows(2)
            .map(|p| p[1] - p[0])
            .filter(|i| *i < 1.2)
            .collect::<Vec<_>>();
        let mut summary = format!(
            "Estimated cuts at [{}]. Session totals: {} samples, {:.1}% mean motion, {} possible cuts, {} flashes, {} fades.",
            cuts.join(", "),
            self.count,
            100. * self.total / self.count.max(1) as f64,
            self.cuts.len(),
            self.flashes,
            self.fades
        );
        if intervals.len() >= 4 {
            intervals.sort_by(f64::total_cmp);
            let aligned = self
                .cuts
                .iter()
                .filter(|&&t| {
                    let i = self.beats.partition_point(|b| *b < t - 0.08);
                    self.beats.get(i).is_some_and(|b| *b < t + 0.08)
                })
                .count();
            summary += &format!(
                " Approximate pulse {:.0} BPM, {aligned} cuts within 80 ms of a sound onset.",
                60. / intervals[intervals.len() / 2]
            );
        }
        summary
    }
}
pub struct Watch {
    stats: Arc<Mutex<Stats>>,
    last_call: Arc<Mutex<Instant>>,
    frames: Arc<Mutex<VecDeque<Frame>>>,
    end: Flag,
    last: f64,
    start: Instant,
}
impl Drop for Watch {
    fn drop(&mut self) {
        self.end.store(true, Ordering::Release)
    }
}
fn meter() -> windows::core::Result<IAudioMeterInformation> {
    unsafe {
        let devices: IMMDeviceEnumerator = CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL)?;
        devices
            .GetDefaultAudioEndpoint(eRender, eMultimedia)?
            .Activate(CLSCTX_ALL, None)
    }
}
fn start(d: &Desktop, a: &Value, monitor: usize) -> Result<Watch> {
    let cfg = d.binding();
    let pause = d.pause.clone();
    let window = match a.s("window") {
        "" | "auto" => None,
        q => Some(format!("#{}", d.window(q)?.h as usize)),
    };
    let region = (a.i("x"), a.i("y"), a.i("width"), a.i("height"));
    let monitor = if a.i("monitor") > 0 {
        a.i("monitor") as _
    } else {
        monitor
    };
    let watch = Watch {
        stats: Default::default(),
        last_call: Arc::new(Mutex::new(Instant::now())),
        frames: Default::default(),
        end: Flag::default(),
        last: -1.,
        start: Instant::now(),
    };
    let stats = watch.stats.clone();
    let last_call = watch.last_call.clone();
    let frames = watch.frames.clone();
    let stop = watch.end.clone();
    let start = watch.start;
    thread::spawn(move || {
        let Ok(d) = Desktop::new(cfg, pause) else {
            return;
        };
        let sound = if d.cfg.sound { meter().ok() } else { None };
        let mut prev: Option<Vec<u8>> = None;
        while !stop.load(Ordering::Acquire) {
            if last_call.lock().unwrap().elapsed().as_secs() > 90 {
                stop.store(true, Ordering::Release);
                break;
            }
            let tick = Instant::now();
            let sample = || -> Result<DynamicImage> {
                d.check(false)?;
                let win = window.as_deref().map(|q| d.window(q)).transpose()?;
                let (v, mut img) = capture(&d, monitor, win.as_ref())?;
                if region.0 >= 0 {
                    let (x, y, w, h) = v.region(region.0, region.1, region.2, region.3)?;
                    img = img.crop_imm(x, y, w, h)
                }
                Ok(img.thumbnail(384, 216))
            };
            if let Ok(img) = sample() {
                let time = start.elapsed().as_secs_f64();
                let peak = sound
                    .as_ref()
                    .and_then(|s| unsafe { s.GetPeakValue().ok() });
                let pixels = img.thumbnail_exact(48, 27).to_luma8().into_raw();
                let motion = prev.as_ref().map_or(0., |p| {
                    pixels
                        .iter()
                        .zip(p)
                        .map(|(a, b)| a.abs_diff(*b) as f64)
                        .sum::<f64>()
                        / pixels.len() as f64
                        / 255.
                });
                let luma =
                    pixels.iter().map(|&x| x as f64).sum::<f64>() / pixels.len() as f64 / 255.;
                stats.lock().unwrap().sample(time, motion, luma, peak);
                prev = Some(pixels);
                let mut buf = frames.lock().unwrap();
                if buf.back().is_none_or(|f| time - f.time >= 0.19) || motion > 0.20 {
                    buf.push_back(Frame {
                        time,
                        img,
                        motion,
                        peak,
                    });
                    while buf.len() > 480 || buf.front().is_some_and(|f| time - f.time > 60.) {
                        buf.pop_front();
                    }
                }
            }
            thread::sleep(Duration::from_millis(33).saturating_sub(tick.elapsed()));
        }
    });
    Ok(watch)
}
pub fn request(
    d: &Desktop,
    slot: &mut Option<Watch>,
    a: &Value,
    monitor: usize,
) -> Result<Vec<Value>> {
    let stop = a.b("stop");
    if slot.as_ref().is_some_and(|w| w.end.load(Ordering::Acquire))
        || stop && d.check(false).is_err()
    {
        *slot = None
    }
    if stop && slot.is_none() {
        return Ok(vec![json!({"type":"text","text":"Watching stopped"})]);
    }
    d.check(false)?;
    if slot.is_none() {
        *slot = Some(start(d, a, monitor)?)
    }
    let w = slot.as_mut().unwrap();
    *w.last_call.lock().unwrap() = Instant::now();
    let replay = a.n("replay_from") >= 0.;
    let from = if replay { a.n("replay_from") } else { w.last };
    let until = if replay && a.n("replay_to") >= 0. {
        a.n("replay_to")
    } else {
        f64::INFINITY
    };
    let wait = Instant::now();
    while !stop && !replay && wait.elapsed().as_secs_f64() < a.n("seconds").clamp(1., 20.) {
        d.check(false)?;
        thread::sleep(Duration::from_millis(50))
    }
    let buf = w.frames.lock().unwrap();
    let samples = buf
        .iter()
        .filter(|f| f.time > from && f.time <= until)
        .collect::<Vec<_>>();
    let n = samples.len().min(a.i("frames").clamp(1, 16) as usize);
    let mut out = vec![];
    let mut report = format!(
        "{:.2}s elapsed, {} samples. Times in seconds, motion and audio peak in percent.\n",
        w.start.elapsed().as_secs_f64(),
        samples.len()
    );
    report += &w.stats.lock().unwrap().report(from, until);
    report += "\n";
    if n > 0 {
        let cols = (n as f64).sqrt().ceil() as usize;
        let mut sheet = DynamicImage::new_rgba8(384 * cols as u32, 216 * n.div_ceil(cols) as u32);
        for i in 0..n {
            let group = &samples[i * samples.len() / n..(i + 1) * samples.len() / n];
            let f = group
                .iter()
                .max_by(|a, b| a.motion.total_cmp(&b.motion))
                .unwrap();
            let x = (i % cols * 384) as u32;
            let y = (i / cols * 216) as u32;
            imageops::overlay(&mut sheet, &f.img, x as _, y as _);
            mark(&mut sheet, x, y, i + 1);
            report += &format!(
                "{} @ {:.2}, motion {:.1}, peak {}\n",
                i + 1,
                f.time,
                f.motion * 100.,
                f.peak.map_or("n/a".into(), |p| format!("{:.1}", p * 100.))
            );
        }
        out.push(picture(&sheet, &d.cfg)?);
        if !replay {
            w.last = samples.last().unwrap().time
        }
    }
    drop(buf);
    if stop {
        *slot = None
    }
    ensure!(stop || n > 0, "No frames available");
    out.insert(0, json!({"type":"text","text":report}));
    Ok(out)
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn detects_pulse_and_cuts() {
        let mut stats = Stats::default();
        for i in 0..100 {
            let beat = i % 10 == 0;
            stats.sample(
                i as f64 / 20.,
                if i == 30 { 0.4 } else { 0. },
                0.5,
                Some(if beat { 0.9 } else { 0.1 }),
            );
        }
        assert_eq!(stats.cuts, vec![1.5]);
        assert!(stats.report(0., 5.).contains("120 BPM, 1 cuts"));
    }
}
