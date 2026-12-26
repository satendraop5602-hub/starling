#!/usr/bin/env python3
"""Adds the replay mod straight into a Starling 0.9.3 source tree.
usage: python3 replay_patch.py <starling-source-folder>   (run once, on clean source)"""
import pathlib, sys

CORE = r'''//! Game-independent parts of the replay mod: the file format, the timeline,
//! camera paths and the button layout.
use std::io::{Read, Seek, SeekFrom, Write};

pub const MAGIC: &[u8; 5] = b"SRPL\x01";
pub const PACKET: u8 = 1;
pub const META: u8 = 2;
/// A silence longer than this is a paused game, and is cut out.
const GAP_MS: u32 = 2000;
const MAX_RECORD: u32 = 32 << 20;

pub fn write_record(w: &mut impl Write, kind: u8, t: u32, body: &[u8]) -> std::io::Result<()> {
    w.write_all(&(body.len() as u32).to_le_bytes())?;
    w.write_all(&[kind])?;
    w.write_all(&t.to_le_bytes())?;
    w.write_all(body)
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Entry {
    pub kind: u8,
    pub t: u32,
    pub offset: u64,
    pub len: u32,
}

/// Lists a file's records. A cut-off tail (the app was killed) is left out.
pub fn index(f: &mut (impl Read + Seek)) -> Result<Vec<Entry>, String> {
    let end = f.seek(SeekFrom::End(0)).map_err(|e| e.to_string())?;
    f.seek(SeekFrom::Start(0)).map_err(|e| e.to_string())?;
    let mut magic = [0; 5];
    if f.read_exact(&mut magic).is_err() || &magic != MAGIC {
        return Err("not a replay file".into());
    }
    let (mut out, mut at) = (Vec::new(), 5u64);
    let (mut last_raw, mut shown) = (None::<u32>, 0u32);
    while at + 9 <= end {
        let mut head = [0; 9];
        f.seek(SeekFrom::Start(at)).map_err(|e| e.to_string())?;
        f.read_exact(&mut head).map_err(|e| e.to_string())?;
        let len = u32::from_le_bytes([head[0], head[1], head[2], head[3]]);
        let raw = u32::from_le_bytes([head[5], head[6], head[7], head[8]]);
        if len > MAX_RECORD || at + 9 + u64::from(len) > end {
            break;
        }
        if head[4] == PACKET {
            let step = last_raw.map_or(0, |l| raw.saturating_sub(l));
            shown = shown.saturating_add(if step > GAP_MS { 50 } else { step });
            last_raw = Some(raw);
        }
        out.push(Entry {
            kind: head[4],
            t: shown,
            offset: at + 9,
            len,
        });
        at += 9 + u64::from(len);
    }
    Ok(out)
}

pub fn read_body(f: &mut (impl Read + Seek), e: Entry) -> std::io::Result<Vec<u8>> {
    let mut body = vec![0; e.len as usize];
    f.seek(SeekFrom::Start(e.offset))?;
    f.read_exact(&mut body)?;
    Ok(body)
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Key {
    pub t: u32,
    pub pos: [f64; 3],
    pub yaw: f32,
    pub pitch: f32,
}

/// Adds a keyframe in time order; one at the same moment is replaced.
pub fn add_key(keys: &mut Vec<Key>, mut key: Key) {
    keys.retain(|k| k.t.abs_diff(key.t) > 100);
    let at = keys.partition_point(|k| k.t < key.t);
    // Keep the turn from the keyframe before it the short way round.
    if at > 0 {
        let prev = keys[at - 1].yaw;
        key.yaw = prev + (key.yaw - prev + 180.0).rem_euclid(360.0) - 180.0;
    }
    keys.insert(at, key);
    for i in at + 1..keys.len() {
        let prev = keys[i - 1].yaw;
        keys[i].yaw = prev + (keys[i].yaw - prev + 180.0).rem_euclid(360.0) - 180.0;
    }
}

fn catmull(p: [f64; 4], u: f64) -> f64 {
    let [a, b, c, d] = p;
    0.5 * (2.0 * b
        + (c - a) * u
        + (2.0 * a - 5.0 * b + 4.0 * c - d) * u * u
        + (3.0 * b - a - 3.0 * c + d) * u * u * u)
}

/// The camera at time `t` on a smooth path through the keyframes.
pub fn sample(keys: &[Key], t: f64) -> Option<Key> {
    let first = *keys.first()?;
    let last = *keys.last()?;
    if t <= f64::from(first.t) {
        return Some(first);
    }
    if t >= f64::from(last.t) {
        return Some(last);
    }
    let i = keys.partition_point(|k| f64::from(k.t) <= t) - 1;
    let k = [
        keys[i.saturating_sub(1)],
        keys[i],
        keys[i + 1],
        keys[(i + 2).min(keys.len() - 1)],
    ];
    let u = (t - f64::from(k[1].t)) / f64::from(k[2].t - k[1].t);
    let mut pos = [0.0; 3];
    for (axis, out) in pos.iter_mut().enumerate() {
        *out = catmull(k.map(|k| k.pos[axis]), u);
    }
    Some(Key {
        t: t as u32,
        pos,
        yaw: catmull(k.map(|k| f64::from(k.yaw)), u) as f32,
        pitch: (catmull(k.map(|k| f64::from(k.pitch)), u) as f32).clamp(-90.0, 90.0),
    })
}

pub fn clock_text(ms: u32) -> String {
    format!("{}:{:02}", ms / 60_000, ms / 1000 % 60)
}

pub const SPEEDS: [f32; 5] = [0.25, 0.5, 1.0, 2.0, 4.0];

pub fn next_speed(speed: f32) -> f32 {
    let at = SPEEDS.iter().position(|s| *s == speed).unwrap_or(2);
    SPEEDS[(at + 1) % SPEEDS.len()]
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Action {
    Menu,
    ToggleAuto,
    Play(usize),
    Pause,
    Skip(i32),
    /// A spot on the timeline, filled in from where the bar was touched.
    Seek(u32),
    Speed,
    View,
    AddKey,
    ClearKeys,
    Path,
    Hide,
    Exit,
}

/// A button, in fractions of the screen.
#[derive(Clone, Copy, Debug)]
pub struct Zone {
    pub action: Action,
    pub x: f32,
    pub y: f32,
    pub w: f32,
    pub h: f32,
}

/// What a touch at (x, y), in fractions of the screen, hits.
pub fn hit(zones: &[Zone], x: f32, y: f32, duration: u32) -> Option<Action> {
    let z = zones
        .iter()
        .find(|z| x >= z.x && x < z.x + z.w && y >= z.y && y < z.y + z.h)?;
    Some(match z.action {
        Action::Seek(_) => Action::Seek((((x - z.x) / z.w) * duration as f32).round() as u32),
        other => other,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;

    fn file(records: &[(u8, u32, &[u8])]) -> Vec<u8> {
        let mut out = MAGIC.to_vec();
        for (kind, t, body) in records {
            write_record(&mut out, *kind, *t, body).unwrap();
        }
        out
    }

    #[test]
    fn round_trip_cuts_pauses_and_torn_tails() {
        let mut data = file(&[
            (PACKET, 500, b"a"),
            (PACKET, 1500, b"bb"),
            (PACKET, 90_000, b"c"),
        ]);
        data.extend_from_slice(&[9, 0, 0, 0, 1]);
        let mut c = Cursor::new(data);
        let idx = index(&mut c).unwrap();
        assert_eq!(idx.iter().map(|e| e.t).collect::<Vec<_>>(), [0, 1000, 1050]);
        assert_eq!(read_body(&mut c, idx[1]).unwrap(), b"bb");
        assert!(index(&mut Cursor::new(b"nope!".to_vec())).is_err());
    }

    #[test]
    fn path_passes_through_keys_and_turns_the_short_way() {
        let key = |t, x, yaw| Key {
            t,
            pos: [x, 0.0, 0.0],
            yaw,
            pitch: 0.0,
        };
        let mut keys = Vec::new();
        add_key(&mut keys, key(2000, 10.0, -170.0));
        add_key(&mut keys, key(0, 0.0, 170.0));
        assert_eq!(keys[1].yaw, 190.0);
        assert_eq!(sample(&keys, 0.0).unwrap().pos[0], 0.0);
        assert_eq!(sample(&keys, 9000.0).unwrap().pos[0], 10.0);
        let mid = sample(&keys, 1000.0).unwrap();
        assert!((mid.pos[0] - 5.0).abs() < 1e-9 && (mid.yaw - 180.0).abs() < 1e-3);
    }

    #[test]
    fn buttons_and_timeline() {
        let z = [Zone {
            action: Action::Seek(0),
            x: 0.2,
            y: 0.0,
            w: 0.5,
            h: 0.1,
        }];
        assert_eq!(hit(&z, 0.45, 0.05, 1000), Some(Action::Seek(500)));
        assert_eq!(hit(&z, 0.9, 0.05, 1000), None);
        assert_eq!(clock_text(125_000), "2:05");
        assert_eq!(next_speed(4.0), 0.25);
    }
}
'''
REPLAY = r'''//! Replay: every joined world is recorded from the packets the client gets,
//! and played back into an offline session with a spectator camera.
use super::replay_core as core;
use core::{Action, Key, Zone};
use std::cell::RefCell;
use std::collections::VecDeque;
use std::fs::File;
use std::io::BufWriter;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{Sender, channel};
use std::sync::{Arc, Mutex, Weak};
use std::time::{Duration, Instant};
use sunrise_client::net::{PacketRecorder, RecorderStatus, Session};
use sunrise_core::vanilla_bytes::Writer;
use sunrise_protocol::buf::Reader;
use sunrise_protocol::entity_data::{Value, serializer};
use sunrise_protocol::packets::play::{self, Clientbound as C};

/// The camera's own entity and profile, so the recorded player can be another.
const CAMERA_ID: i32 = 0x7FFF_0001;
const CAMERA_UUID: u128 = 0x5354_524C_5245_504C_4159_0000_0000_0001;
const BRAND: &str = "starling-replay";
const KEEP_FILES: usize = 10;
/// Shorter recordings are not kept (a world opened just to watch a replay).
const MIN_MS: u32 = 20_000;
const MAX_BYTES: u64 = 512 << 20;

type Feed = Mutex<Sender<(u8, u32, Vec<u8>)>>;

struct Recorder {
    began: Instant,
    path: PathBuf,
    on: AtomicBool,
    feed: Arc<Feed>,
}

fn send(feed: &Feed, kind: u8, t: u32, body: Vec<u8>) {
    if let Ok(feed) = feed.lock() {
        let _ = feed.send((kind, t, body));
    }
}

impl Recorder {
    fn keep(&self, id: i32, payload: &[u8]) {
        if !self.on.load(Ordering::Relaxed) {
            return;
        }
        let mut body = id.to_le_bytes().to_vec();
        body.extend_from_slice(payload);
        send(
            &self.feed,
            core::PACKET,
            self.began.elapsed().as_millis() as u32,
            body,
        );
    }
}

impl PacketRecorder for Recorder {
    fn is_active(&self) -> bool {
        self.on.load(Ordering::Relaxed)
    }
    fn received(&self, packet: &C, id: i32, payload: &[u8]) {
        // Custom payloads belong to a live connection.
        if !matches!(packet, C::CustomPayload(_)) {
            self.keep(id, payload);
        }
    }
    fn record_packet(&self, id: i32, payload: &[u8]) {
        self.keep(id, payload);
    }
    fn status(&self) -> RecorderStatus {
        RecorderStatus {
            active: self.is_active(),
            path: self.path.clone(),
            elapsed: self.began.elapsed(),
            packet_count: 0,
            bytes_written: 0,
            error: None,
        }
    }
    fn stop(self: Box<Self>) -> std::io::Result<PathBuf> {
        self.on.store(false, Ordering::Relaxed);
        Ok(self.path.clone())
    }
}

fn dir() -> PathBuf {
    sunrise_level::logging::game_home().join("replays")
}

fn auto_record() -> bool {
    !dir().join("auto_record_off").exists()
}

/// Recordings, newest first.
fn recordings() -> Vec<PathBuf> {
    let mut all: Vec<PathBuf> = std::fs::read_dir(dir())
        .into_iter()
        .flatten()
        .flatten()
        .map(|e| e.path())
        .filter(|p| p.extension().is_some_and(|e| e == "srpl"))
        .collect();
    all.sort();
    all.reverse();
    all
}

fn new_recorder() -> std::io::Result<Recorder> {
    std::fs::create_dir_all(dir())?;
    for old in recordings().into_iter().skip(KEEP_FILES - 1) {
        let _ = std::fs::remove_file(old);
    }
    let name = chrono::Local::now().format("%Y-%m-%d_%H-%M-%S.srpl");
    let path = dir().join(name.to_string());
    let mut out = BufWriter::new(File::create(&path)?);
    let file = path.clone();
    std::io::Write::write_all(&mut out, core::MAGIC)?;
    let (feed, records) = channel::<(u8, u32, Vec<u8>)>();
    // Ends, and closes the file, once the session drops the recorder.
    std::thread::Builder::new()
        .name("replay-writer".into())
        .spawn(move || {
            let (mut written, mut last) = (0u64, 0u32);
            loop {
                match records.recv_timeout(Duration::from_secs(1)) {
                    Ok((kind, t, body)) => {
                        written += body.len() as u64;
                        last = last.max(t);
                        if written > MAX_BYTES {
                            break;
                        }
                        if let Err(e) = core::write_record(&mut out, kind, t, &body) {
                            log::warn!("replay: stopped recording: {e}");
                            break;
                        }
                    }
                    Err(std::sync::mpsc::RecvTimeoutError::Timeout) => {
                        let _ = std::io::Write::flush(&mut out);
                    }
                    Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => break,
                }
            }
            let _ = std::io::Write::flush(&mut out);
            drop(out);
            if last < MIN_MS {
                let _ = std::fs::remove_file(file);
            }
        })?;
    Ok(Recorder {
        began: Instant::now(),
        path,
        on: AtomicBool::new(true),
        feed: Arc::new(Mutex::new(feed)),
    })
}

struct Recording {
    feed: Weak<Feed>,
    began: Instant,
    meta: bool,
    gear: Vec<u8>,
}

/// What the recording says about who made it and the server's registries.
struct Meta {
    uuid: u128,
    registries: Arc<sunrise_protocol::registry::Dynamic>,
}

fn write_meta(uuid: u128, name: &str, reg: &sunrise_protocol::registry::Dynamic) -> Vec<u8> {
    let mut w = Writer::new();
    w.uuid(uuid);
    w.string(name);
    w.varint(reg.registries.len() as i32);
    for (key, entries) in &reg.registries {
        w.string(key);
        w.varint(entries.len() as i32);
        for (entry, tag) in entries {
            w.string(entry);
            w.bool(tag.is_some());
            if let Some(tag) = tag {
                w.nbt(tag);
            }
        }
    }
    w.varint(reg.tags.len() as i32);
    for (key, tags) in &reg.tags {
        w.string(key);
        w.varint(tags.len() as i32);
        for (tag, ids) in tags {
            w.string(tag);
            w.varint(ids.len() as i32);
            for id in ids {
                w.varint(*id);
            }
        }
    }
    w.data
}

fn read_meta(body: &[u8]) -> sunrise_protocol::Result<Meta> {
    let mut r = Reader::new(body);
    let uuid = r.uuid()?;
    r.string(64)?;
    let mut reg = sunrise_protocol::registry::Dynamic::default();
    for _ in 0..r.varint()? {
        let key = r.string(32767)?;
        let mut entries = Vec::new();
        for _ in 0..r.varint()? {
            let entry = r.string(32767)?;
            let tag = if r.bool()? {
                Some(r.nbt_within(sunrise_core::nbt::Limits::unlimited_heap())?)
            } else {
                None
            };
            entries.push((entry, tag));
        }
        reg.registries.insert(key, entries);
    }
    for _ in 0..r.varint()? {
        let key = r.string(32767)?;
        let mut tags = std::collections::HashMap::new();
        for _ in 0..r.varint()? {
            let tag = r.string(32767)?;
            let mut ids = Vec::new();
            for _ in 0..r.varint()? {
                ids.push(r.varint()?);
            }
            tags.insert(tag, ids);
        }
        reg.tags.insert(key, tags);
    }
    Ok(Meta {
        uuid,
        registries: Arc::new(reg),
    })
}

/// The recorded player, shown as another entity.
#[derive(Default)]
struct Avatar {
    id: i32,
    spawned: bool,
    listed: bool,
    pos: [f64; 3],
    yaw: f32,
    pitch: f32,
    placed: bool,
    gear: Option<play::SetEquipment>,
    data: Option<play::SetEntityData>,
}

struct Playback {
    file: File,
    index: Vec<core::Entry>,
    meta: Meta,
    next: usize,
    clock: f64,
    duration: u32,
    paused: bool,
    speed: f32,
    ticked: Instant,
    told: Option<(f32, bool)>,
    catching_up: bool,
    avatar: Avatar,
    /// The next recorded position also places the camera.
    place_camera: bool,
    view: bool,
    keys: Vec<Key>,
    pathing: bool,
    /// The camera to put back after a seek backwards.
    restore: Option<([f64; 3], f32, f32)>,
}

#[derive(Default)]
struct State {
    recording: Option<Recording>,
    playing: Option<Playback>,
    pending: Option<(PathBuf, Instant)>,
    actions: VecDeque<Action>,
    menu: bool,
    hidden: bool,
    zones: Vec<Zone>,
    drawn: Option<Instant>,
    finger: Option<u64>,
    files: Vec<(PathBuf, String)>,
}

thread_local! {
    static STATE: RefCell<State> = RefCell::default();
}

/// Lends the state out, so game code called meanwhile can't borrow it twice.
fn with<R>(f: impl FnOnce(&mut State) -> R) -> R {
    let mut state = STATE.take();
    let result = f(&mut state);
    STATE.set(state);
    result
}

pub(crate) fn joined(session: &Session) {
    with(|s| {
        s.recording = None;
        if !auto_record() {
            return;
        }
        match new_recorder() {
            Ok(recorder) => {
                let recording = Recording {
                    feed: Arc::downgrade(&recorder.feed),
                    began: recorder.began,
                    meta: false,
                    gear: Vec::new(),
                };
                session.start_recording(recorder, |_| {});
                s.recording = Some(recording);
            }
            Err(e) => log::warn!("replay: cannot record: {e}"),
        }
    });
}

struct DecodeNames<'a> {
    reg: &'a sunrise_protocol::registry::Dynamic,
    items: &'a sunrise_world::item_defaults::ItemData,
    states: usize,
}

impl sunrise_protocol::item::Names for DecodeNames<'_> {
    fn name(&self, registry: &str, id: i32) -> Option<String> {
        sunrise_protocol::item::Names::name(self.reg, registry, id)
    }
    fn consume_effect_kind(
        &self,
        id: i32,
    ) -> Option<sunrise_protocol::item::consume_effects::Kind> {
        self.reg.consume_effect_kind(id)
    }
    fn registry_entry(
        &self,
        registry: &str,
        id: i32,
    ) -> Option<(&str, Option<&sunrise_core::nbt::Tag>)> {
        self.reg.registry_entry(registry, id)
    }
    fn contains_entry(&self, registry: &str, name: &str) -> bool {
        if registry == "minecraft:item" {
            return self.items.defaults().entries().contains_key(name);
        }
        self.reg.contains_entry(registry, name)
    }
    fn block_state_count(&self) -> Option<usize> {
        Some(self.states)
    }
}

/// Packets about the recorded player's own screen, controls and connection.
const SKIP: &[&str] = &[
    "SetHealth",
    "SetExperience",
    "SetHeldSlot",
    "PlayerAbilities",
    "PlayerCombatKill",
    "PlayerCombatEnter",
    "PlayerCombatEnd",
    "SetCamera",
    "PlayerRotation",
    "PlayerLookAt",
    "OpenScreen",
    "OpenBook",
    "OpenSignEditor",
    "MountScreenOpen",
    "MerchantOffers",
    "ContainerClose",
    "ContainerSetContent",
    "ContainerSetData",
    "ContainerSetSlot",
    "SetCursorItem",
    "SetPlayerInventory",
    "ShowDialog",
    "ClearDialog",
    "TickingState",
    "TickingStep",
    "ResourcePackPush",
    "ResourcePackPop",
    "Transfer",
    "Disconnect",
    "CookieRequest",
    "StoreCookie",
    "Ping",
    "KeepAlive",
    "StartConfiguration",
    "BundleDelimiter",
    "ChunkBatchStart",
    "ChunkBatchFinished",
];

/// Degrees as the protocol's one-byte angle.
fn angle(degrees: f32) -> i8 {
    (degrees * 256.0 / 360.0).floor() as i32 as i8
}

impl crate::game::ClientGame<'_> {
    pub(crate) fn replay_tick(&mut self) {
        with(|s| {
            while let Some(action) = s.actions.pop_front() {
                self.replay_act(s, action);
            }
            self.replay_record_tick(s);
            if let Some((path, since)) = s.pending.clone() {
                // The world we left must have finished saving first.
                if self.client.title.0.is_some()
                    && self.client.remote.is_none()
                    && self.client.pending_save.0.is_none()
                    && self.client.integrated.as_ref().is_none_or(|i| i.stopped())
                {
                    s.pending = None;
                    self.replay_open(s, &path);
                } else if since.elapsed() > Duration::from_secs(60) {
                    s.pending = None;
                }
            }
            if let Some(mut p) = s.playing.take() {
                if self
                    .client
                    .remote
                    .as_ref()
                    .is_some_and(|r| r.brand == BRAND)
                {
                    self.replay_advance(&mut p);
                    s.playing = Some(p);
                }
            }
        });
    }

    fn replay_record_tick(&mut self, s: &mut State) {
        let Some(rec) = s.recording.as_mut() else {
            return;
        };
        let Some(feed) = rec.feed.upgrade() else {
            s.recording = None;
            return;
        };
        let Some(r) = self
            .client
            .remote
            .as_ref()
            .filter(|r| r.logged_in && r.brand != BRAND)
        else {
            return;
        };
        if !rec.meta {
            rec.meta = true;
            send(
                &feed,
                core::META,
                0,
                write_meta(r.profile, &r.profile_name, &r.registries),
            );
        }
        let held = self
            .common
            .inventory
            .get(self.common.selected)
            .cloned()
            .flatten();
        let armor = &self.common.armor;
        let slots: Vec<(u8, _)> = [
            (0, &held),
            (1, &self.common.offhand),
            (5, &armor[0]),
            (4, &armor[1]),
            (3, &armor[2]),
            (2, &armor[3]),
        ]
        .into_iter()
        .map(|(slot, stack)| (slot, self.to_network(stack)))
        .collect();
        let Some(r) = self.client.remote.as_ref() else {
            return;
        };
        let gear = C::SetEquipment(play::SetEquipment {
            id: r.entity_id,
            slots,
        });
        let encoded = gear.encode();
        if encoded != rec.gear {
            rec.gear = encoded;
            r.session.record_clientbound(&gear);
        }
    }

    fn replay_act(&mut self, s: &mut State, action: Action) {
        match action {
            Action::Menu => {
                s.menu = !s.menu;
                s.files = recordings()
                    .into_iter()
                    .take(5)
                    .map(|p| {
                        let label = p
                            .file_stem()
                            .unwrap_or_default()
                            .to_string_lossy()
                            .replace('_', "  ");
                        (p, label)
                    })
                    .collect();
            }
            Action::ToggleAuto => {
                let marker = dir().join("auto_record_off");
                let _ = std::fs::create_dir_all(dir());
                if auto_record() {
                    let _ = std::fs::write(marker, b"");
                } else {
                    let _ = std::fs::remove_file(marker);
                }
            }
            Action::Play(i) => {
                let Some((path, _)) = s.files.get(i).cloned() else {
                    return;
                };
                s.menu = false;
                s.recording = None;
                if let Some(r) = self.client.remote.as_ref() {
                    let _ = r.session.stop_recording();
                }
                s.pending = Some((path, Instant::now()));
                if let Err(e) = self.leave_server(None) {
                    log::warn!("replay: cannot leave the world: {e}");
                    s.pending = None;
                }
            }
            Action::Hide => s.hidden = !s.hidden,
            Action::Exit => {
                s.playing = None;
                if let Err(e) = self.leave_server(None) {
                    log::warn!("replay: cannot close: {e}");
                }
            }
            other => {
                let Some(mut p) = s.playing.take() else {
                    return;
                };
                match other {
                    Action::Pause => p.paused = !p.paused,
                    Action::Speed => p.speed = core::next_speed(p.speed),
                    Action::Skip(ms) => {
                        let t = (p.clock as i64 + i64::from(ms)).clamp(0, i64::from(p.duration));
                        self.replay_seek(&mut p, t as u32);
                    }
                    Action::Seek(t) => {
                        let t = t.min(p.duration);
                        self.replay_seek(&mut p, t);
                    }
                    Action::View => {
                        p.view = !p.view && p.avatar.spawned;
                        let camera_id = if p.view { p.avatar.id } else { CAMERA_ID };
                        self.replay_apply(C::SetCamera(play::SetCamera { camera_id }));
                    }
                    Action::AddKey => {
                        if let Some(player) = self.common.player.as_ref() {
                            let at = player.position;
                            core::add_key(
                                &mut p.keys,
                                Key {
                                    t: p.clock as u32,
                                    pos: [at.x, at.y, at.z],
                                    yaw: self.common.yaw,
                                    pitch: self.common.pitch,
                                },
                            );
                        }
                    }
                    Action::ClearKeys => {
                        p.keys.clear();
                        p.pathing = false;
                    }
                    Action::Path => {
                        p.pathing = !p.pathing && p.keys.len() > 1;
                        if p.pathing {
                            let start = p.keys[0].t;
                            self.replay_seek(&mut p, start);
                            p.paused = false;
                        }
                    }
                    _ => {}
                }
                s.playing = Some(p);
            }
        }
    }

    fn replay_open(&mut self, s: &mut State, path: &std::path::Path) {
        let open = || -> Result<Playback, String> {
            let mut file = File::open(path).map_err(|e| e.to_string())?;
            let index = core::index(&mut file)?;
            let meta = index
                .iter()
                .find(|e| e.kind == core::META)
                .ok_or("the recording never finished joining")?;
            let body = core::read_body(&mut file, *meta).map_err(|e| e.to_string())?;
            let meta = read_meta(&body).map_err(|e| e.to_string())?;
            let duration = index.iter().map(|e| e.t).max().unwrap_or(0);
            Ok(Playback {
                file,
                index,
                meta,
                next: 0,
                clock: 0.0,
                duration,
                paused: false,
                speed: 1.0,
                ticked: Instant::now(),
                told: None,
                catching_up: true,
                avatar: Avatar::default(),
                place_camera: true,
                view: false,
                keys: Vec::new(),
                pathing: false,
                restore: None,
            })
        };
        match open() {
            Ok(mut p) => {
                if self.replay_reset(&mut p) {
                    s.hidden = false;
                    s.playing = Some(p);
                }
            }
            Err(e) => log::warn!("replay: cannot open {}: {e}", path.display()),
        }
    }

    /// A fresh offline world, at the start of the recording.
    fn replay_reset(&mut self, p: &mut Playback) -> bool {
        if let Err(e) = self.init_remote_for_replay() {
            log::warn!("replay: cannot open a world: {e}");
            return false;
        }
        if let Some(r) = self.client.remote.as_mut() {
            r.brand = BRAND.into();
            r.joined = true;
            r.profile = CAMERA_UUID;
            r.profile_name = "Camera".into();
        }
        if let Err(e) = self.set_registries(p.meta.registries.clone()) {
            log::warn!("replay: registries refused: {e}");
            return false;
        }
        p.next = 0;
        p.clock = 0.0;
        p.avatar = Avatar::default();
        p.place_camera = true;
        p.view = false;
        p.told = None;
        true
    }

    fn replay_seek(&mut self, p: &mut Playback, t: u32) {
        if f64::from(t) < p.clock {
            let camera = self.common.player.as_ref().map(|pl| {
                let at = pl.position;
                ([at.x, at.y, at.z], self.common.yaw, self.common.pitch)
            });
            if !self.replay_reset(p) {
                return;
            }
            p.restore = camera.or(p.restore);
        }
        p.clock = f64::from(t);
        p.catching_up = true;
    }

    fn replay_advance(&mut self, p: &mut Playback) {
        let passed = p.ticked.elapsed().as_secs_f64().min(0.25);
        p.ticked = Instant::now();
        if !p.catching_up && !p.paused {
            p.clock = (p.clock + passed * 1000.0 * f64::from(p.speed)).min(f64::from(p.duration));
        }
        // A long seek is spread over ticks so the app stays responsive.
        let budget = Instant::now();
        while let Some(entry) = p.index.get(p.next).copied() {
            if f64::from(entry.t) > p.clock {
                break;
            }
            if budget.elapsed() > Duration::from_millis(40) {
                p.catching_up = true;
                return;
            }
            p.next += 1;
            if entry.kind != core::PACKET || entry.len < 4 {
                continue;
            }
            match core::read_body(&mut p.file, entry) {
                Ok(body) => self.replay_packet(p, &body),
                Err(e) => log::warn!("replay: read failed: {e}"),
            }
        }
        p.catching_up = false;
        if self.common.player.is_some() {
            if let Some((pos, yaw, pitch)) = p.restore.take() {
                self.replay_camera(pos, yaw, pitch);
            }
            // Slows or freezes the world's animation with the timeline.
            let wanted = (p.speed, p.paused);
            if p.told != Some(wanted) {
                p.told = Some(wanted);
                self.replay_apply(C::TickingState(play::TickingState {
                    rate: (20.0 * p.speed).max(1.0),
                    frozen: p.paused,
                }));
            }
        }
    }

    fn replay_apply(&mut self, packet: C) {
        let name = packet.name();
        if let Err(e) = self.apply_packet(packet) {
            log::warn!("replay: {name}: {e}");
        }
    }

    fn replay_packet(&mut self, p: &mut Playback, body: &[u8]) {
        let id = i32::from_le_bytes([body[0], body[1], body[2], body[3]]);
        let decoded = {
            let names = DecodeNames {
                reg: &p.meta.registries,
                items: &self.common.res.core.item_data,
                states: self.common.pack.assets.registry.len(),
            };
            C::decode_reader(id, Reader::new(&body[4..]).with_names(&names))
        };
        let packet = match decoded {
            Ok(packet) => packet,
            Err(e) => {
                log::warn!("replay: packet {id}: {e}");
                return;
            }
        };
        if SKIP.contains(&packet.name()) {
            return;
        }
        match packet {
            C::CustomPayload(_) => {}
            // Game mode and the end-of-game screen are the recorded player's.
            C::GameEvent(ref g) if g.event == 3 || g.event == 4 => {}
            C::Login(mut login) => {
                p.avatar.id = login.player_id;
                login.player_id = CAMERA_ID;
                self.replay_apply(C::Login(login));
                self.replay_spectate(p);
            }
            C::Respawn(_) => {
                self.replay_apply(packet);
                p.avatar.spawned = false;
                p.view = false;
                self.replay_spectate(p);
            }
            C::PlayerPosition(at) => self.replay_position(p, at),
            C::SetEquipment(gear) if gear.id == p.avatar.id => {
                p.avatar.gear = Some(gear.clone());
                if p.avatar.spawned {
                    self.replay_apply(C::SetEquipment(gear));
                }
            }
            C::SetEntityData(data) if data.id == p.avatar.id && !p.avatar.spawned => {
                p.avatar.data = Some(data);
            }
            C::PlayerInfoUpdate(info) => {
                if info.actions & 1 != 0 && info.entries.iter().any(|e| e.uuid == p.meta.uuid) {
                    p.avatar.listed = true;
                }
                self.replay_apply(C::PlayerInfoUpdate(info));
                self.replay_spawn(p);
            }
            other => self.replay_apply(other),
        }
    }

    /// Makes the camera a flying spectator.
    fn replay_spectate(&mut self, p: &mut Playback) {
        p.place_camera = true;
        // ADD_PLAYER, UPDATE_GAME_MODE, UPDATE_LISTED.
        self.replay_apply(C::PlayerInfoUpdate(play::PlayerInfoUpdate {
            actions: 0x01 | 0x04 | 0x08,
            entries: vec![play::PlayerInfo {
                uuid: CAMERA_UUID,
                name: Some("Camera".into()),
                game_mode: Some(3),
                listed: Some(false),
                ..Default::default()
            }],
        }));
        self.replay_apply(C::GameEvent(play::GameEvent {
            event: 3,
            param: 3.0,
        }));
        self.replay_spectate_abilities();
    }

    fn replay_spectate_abilities(&mut self) {
        // Invulnerable, flying, allowed to fly.
        self.replay_apply(C::PlayerAbilities(play::PlayerAbilities {
            flags: 0x07,
            flying_speed: 0.05,
            walking_speed: 0.1,
        }));
    }

    fn replay_position(&mut self, p: &mut Playback, at: play::PlayerPosition) {
        use play::relative as rel;
        let a = &mut p.avatar;
        for (axis, bit) in [rel::X, rel::Y, rel::Z].into_iter().enumerate() {
            a.pos[axis] = if at.relatives & bit != 0 {
                a.pos[axis]
            } else {
                0.0
            } + at.position[axis];
        }
        a.yaw = if at.relatives & rel::Y_ROT != 0 {
            a.yaw
        } else {
            0.0
        } + at.yaw;
        a.pitch = if at.relatives & rel::X_ROT != 0 {
            a.pitch
        } else {
            0.0
        } + at.pitch;
        a.placed = true;
        let (id, pos, yaw, pitch, spawned) = (a.id, a.pos, a.yaw, a.pitch, a.spawned);
        if p.place_camera {
            p.place_camera = false;
            let mut camera = at;
            camera.position = pos;
            camera.relatives = 0;
            camera.yaw = yaw;
            camera.pitch = pitch;
            if let Err(e) = self.remote_teleport(&camera) {
                log::warn!("replay: camera: {e}");
            }
            // The camera now exists, so it can be told to fly.
            self.replay_spectate_abilities();
        }
        if spawned {
            self.replay_apply(C::EntityPositionSync(play::EntityPositionSync {
                id,
                path: play::PositionPath::Linear(pos),
                yaw,
                pitch,
                on_ground: true,
            }));
            self.replay_apply(C::RotateHead(play::RotateHead {
                id,
                head_yaw: angle(yaw),
            }));
        } else {
            self.replay_spawn(p);
        }
    }

    fn replay_spawn(&mut self, p: &mut Playback) {
        let a = &mut p.avatar;
        if a.spawned || !a.listed || !a.placed || self.common.player.is_none() {
            return;
        }
        let Some(kind) = self.client.remote.as_ref().and_then(|r| {
            r.builtin
                .get("minecraft:entity_type")?
                .id("minecraft:player")
        }) else {
            return;
        };
        a.spawned = true;
        let (id, pos, yaw, pitch) = (a.id, a.pos, a.yaw, a.pitch);
        let (gear, data) = (a.gear.clone(), a.data.clone());
        self.replay_apply(C::AddEntity(play::AddEntity {
            id,
            uuid: p.meta.uuid,
            kind,
            position: pos,
            velocity: [0.0; 3],
            pitch: angle(pitch),
            yaw: angle(yaw),
            head_yaw: angle(yaw),
            data: 0,
        }));
        // All the outer skin layers.
        self.replay_apply(C::SetEntityData(play::SetEntityData {
            id,
            values: vec![(16, serializer::BYTE, Value::Byte(0x7F))],
        }));
        if let Some(data) = data {
            self.replay_apply(C::SetEntityData(data));
        }
        if let Some(gear) = gear {
            self.replay_apply(C::SetEquipment(gear));
        }
    }

    fn replay_camera(&mut self, pos: [f64; 3], yaw: f32, pitch: f32) {
        let Some(player) = self.common.player.as_mut() else {
            return;
        };
        player.position = sunrise_core::geometry::Vec3::new(pos[0], pos[1], pos[2]);
        player.velocity = sunrise_core::geometry::Vec3::ZERO;
        player.flying = true;
        self.common.previous_position = player.position;
        self.common.yaw = yaw;
        self.common.pitch = pitch;
    }

    /// Once a frame: moves the camera along its path.
    pub(crate) fn replay_frame(&mut self) {
        with(|s| {
            let Some(p) = s.playing.as_mut() else { return };
            if !p.pathing || p.catching_up {
                return;
            }
            let ahead = if p.paused {
                0.0
            } else {
                p.ticked.elapsed().as_secs_f64().min(0.25)
            };
            let t = p.clock + ahead * 1000.0 * f64::from(p.speed);
            if let Some(k) = core::sample(&p.keys, t) {
                self.replay_camera(k.pos, k.yaw, k.pitch);
            }
            if p.keys.last().is_some_and(|k| t >= f64::from(k.t)) {
                p.pathing = false;
                p.paused = true;
            }
        });
    }

    pub(crate) fn replay_draw(&self, batch: &mut sunrise_client_render::hud::HudBatch) {
        with(|s| {
            s.zones.clear();
            if self.client.screen != sunrise_gameplay_common::game::Screen::Playing
                || self.client.remote.is_none()
            {
                return;
            }
            s.drawn = Some(Instant::now());
            let (w, h) = (batch.width, batch.height);
            let atlas = &self.client.gui.atlas;
            let zones = &mut s.zones;
            let mut button = |batch: &mut sunrise_client_render::hud::HudBatch,
                              action: Action,
                              label: &str,
                              x: f32,
                              y: f32,
                              bw: f32| {
                batch.fill(atlas, x, y, bw, 18.0, 0xA000_0000);
                let tw = sunrise_client_render::hud::HudBatch::text_width(atlas, label);
                batch.text(atlas, label, x + (bw - tw) / 2.0, y + 5.0, u32::MAX, true);
                zones.push(Zone {
                    action,
                    x: x / w,
                    y: y / h,
                    w: bw / w,
                    h: 18.0 / h,
                });
            };
            let top = (h * 0.14).round();
            if let Some(p) = s.playing.as_ref() {
                if s.hidden {
                    button(batch, Action::Hide, "+", 2.0, top, 18.0);
                    return;
                }
                let play = if p.paused { "Play" } else { "Pause" };
                let speed = format!("{}x", p.speed);
                let path = if p.pathing { "Stop" } else { "Path" };
                let keys = format!("+Key {}", p.keys.len());
                let row = [
                    (Action::Pause, play),
                    (Action::Skip(-10_000), "-10s"),
                    (Action::Skip(10_000), "+10s"),
                    (Action::Speed, speed.as_str()),
                    (Action::View, "View"),
                    (Action::AddKey, keys.as_str()),
                    (Action::Path, path),
                    (Action::ClearKeys, "Clear"),
                    (Action::Hide, "Hide"),
                    (Action::Exit, "Exit"),
                ];
                // Two rows of five fit a narrow phone screen.
                let bw = ((w - 4.0) / 5.0).min(56.0);
                let left = (w - bw * 5.0) / 2.0;
                for (i, (action, label)) in row.into_iter().enumerate() {
                    button(
                        batch,
                        action,
                        label,
                        left + (i % 5) as f32 * bw,
                        top + (i / 5) as f32 * 20.0,
                        bw - 2.0,
                    );
                }
                let (bx, by, bwide) = (left, top + 42.0, bw * 5.0 - 2.0);
                let done = if p.duration == 0 {
                    0.0
                } else {
                    (p.clock / f64::from(p.duration)) as f32
                };
                batch.fill(atlas, bx, by, bwide, 10.0, 0xA000_0000);
                batch.fill(atlas, bx, by, bwide * done, 10.0, 0xFF40_A0FF);
                zones.push(Zone {
                    action: Action::Seek(0),
                    x: bx / w,
                    y: by / h,
                    w: bwide / w,
                    h: 14.0 / h,
                });
                let loading = if p.catching_up { "  loading..." } else { "" };
                let time = format!(
                    "{} / {}{loading}",
                    core::clock_text(p.clock as u32),
                    core::clock_text(p.duration)
                );
                batch.text(atlas, &time, bx, by + 13.0, u32::MAX, true);
            } else {
                let label = match s.recording.as_ref() {
                    Some(r) => format!(
                        "REC {}",
                        core::clock_text(r.began.elapsed().as_millis() as u32)
                    ),
                    None => "Replay".into(),
                };
                button(batch, Action::Menu, &label, 2.0, top, 58.0);
                if s.menu {
                    let auto = if auto_record() {
                        "Auto record: ON"
                    } else {
                        "Auto record: OFF"
                    };
                    button(batch, Action::ToggleAuto, auto, 2.0, top + 20.0, 140.0);
                    for (i, (_, name)) in s.files.iter().enumerate() {
                        button(
                            batch,
                            Action::Play(i),
                            name,
                            2.0,
                            top + 40.0 + i as f32 * 20.0,
                            140.0,
                        );
                    }
                }
            }
        });
    }

    /// Whether the touch was on a replay button.
    pub(crate) fn replay_touch(&mut self, event: &winit::event::WindowEvent) -> bool {
        use winit::event::{TouchPhase, WindowEvent};
        let WindowEvent::Touch(touch) = event else {
            return false;
        };
        with(|s| {
            if s.finger == Some(touch.id) {
                if matches!(touch.phase, TouchPhase::Ended | TouchPhase::Cancelled) {
                    s.finger = None;
                }
                return true;
            }
            if touch.phase != TouchPhase::Started
                || self.client.screen != sunrise_gameplay_common::game::Screen::Playing
                || s.drawn
                    .is_none_or(|at| at.elapsed() > Duration::from_millis(500))
            {
                return false;
            }
            let size = self.client.window.0.as_ref().map(|w| w.inner_size());
            let Some(size) = size.filter(|s| s.width > 0 && s.height > 0) else {
                return false;
            };
            let x = (touch.location.x / f64::from(size.width)) as f32;
            let y = (touch.location.y / f64::from(size.height)) as f32;
            let duration = s.playing.as_ref().map_or(0, |p| p.duration);
            let Some(action) = core::hit(&s.zones, x, y, duration) else {
                return false;
            };
            s.finger = Some(touch.id);
            s.actions.push_back(action);
            true
        })
    }
}
'''

src = pathlib.Path(sys.argv[1]) / "crates/sunrise-client-gameplay/src"
game = src / "game.rs"
if "mod replay;" in game.read_text():
    sys.exit("already applied")

# (file, function, code put at the start of its body)
HOOKS = [
    ("game/network/remote/session_client.rs", "install_remote_session",
     "crate::game::replay::joined(&opening.session);"),
    ("game/native_hooks/client_tick_pre.rs", "native_client_tick_pre", "self.replay_tick();"),
    ("game/native_hooks/render_frame_pre.rs", "native_render_frame_pre", "self.replay_frame();"),
    ("game/native_hooks/render_gui_post.rs", "native_render_gui_post", "self.replay_draw(&mut *draw);"),
    ("game/starling/touch/mod.rs", "touch_event", "if self.replay_touch(event) { return true; }"),
]
edits = []
for rel, function, code in HOOKS:
    path = src / rel
    text = path.read_text()
    at = text.index(f"fn {function}(")
    depth, i = 0, text.index("(", at)
    # Skip the parameter list, then find the body's opening brace.
    while True:
        depth += {"(": 1, ")": -1}.get(text[i], 0)
        i += 1
        if depth == 0:
            break
    brace = text.index("{", i)
    edits.append((path, text[: brace + 1] + "\n        " + code + text[brace + 1 :]))
for path, text in edits:
    path.write_text(text)
(src / "game/replay_core.rs").write_text(CORE)
(src / "game/replay.rs").write_text(REPLAY)
with game.open("a") as f:
    f.write('\n#[path = "game/replay_core.rs"]\npub(crate) mod replay_core;\n'
            '#[path = "game/replay.rs"]\npub(crate) mod replay;\n')
print("replay mod added")
